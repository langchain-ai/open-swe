"""Unit tests for LangSmith LLM Gateway routing (agent/utils/gateway.py + make_model)."""

import json
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import patch

import anthropic
import httpx2
import pytest
from aiohttp import web
from fireworks import AsyncFireworks
from langchain_core.messages import AIMessage, HumanMessage
from langchain_openai import ChatOpenAI
from pydantic import SecretStr
from runtime_api import model_catalog
from runtime_api import models as model
from runtime_api.gateway_auth import GatewayBearer, GatewayFailure

from tests.support.models import TestModels

_GATEWAY_ENV_VARS = (
    "LANGSMITH_API_KEY",
    "LANGSMITH_GATEWAY_API_KEY",
    "LANGSMITH_GATEWAY_ENABLED",
    "LANGSMITH_GATEWAY_BASE_URL",
    "LANGSMITH_GATEWAY_OPENAI_USE_RESPONSES",
    "OPENAI_API_BASE",
    "OPENAI_BASE_URL",
)


@asynccontextmanager
async def _http_server(
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> AsyncIterator[str]:
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    server = site._server
    assert server is not None
    port = server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        await runner.cleanup()


@pytest.fixture(autouse=True)
def _clean_gateway_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start each test from a known env: no gateway key, default base URL."""
    for name in _GATEWAY_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


# --- gateway_overrides --------------------------------------------------------


async def test_openai_sdk_uses_gateway_responses_path() -> None:
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(
            200,
            json={
                "id": "resp_test",
                "object": "response",
                "created_at": 0,
                "status": "completed",
                "model": "gpt-5.6-sol",
                "output": [
                    {
                        "id": "msg_test",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "ok", "annotations": []}],
                    }
                ],
                "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
            },
        )

    http_client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    try:
        chat_model = ChatOpenAI(
            model="gpt-5.6-sol",
            api_key=SecretStr("dummy"),
            base_url="https://gateway.smith.langchain.com/openai/v1",
            use_responses_api=True,
            http_async_client=http_client,
            max_retries=0,
        )
        await chat_model.ainvoke([HumanMessage(content="hi")])
    finally:
        await http_client.aclose()

    assert len(requests) == 1
    assert requests[0].url.path == "/openai/v1/responses"


async def test_fireworks_sdk_uses_allowlisted_gateway_path() -> None:
    paths: list[str] = []

    async def handler(request: web.Request) -> web.Response:
        paths.append(request.path)
        return web.json_response(
            {
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "created": 0,
                "model": "accounts/fireworks/models/glm-5p2",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }
        )

    async with _http_server(handler) as base_url:
        client = AsyncFireworks(
            api_key="dummy",
            base_url=f"{base_url}/fireworks",
            max_retries=0,
        )
        try:
            await client.chat.completions.create(
                model="accounts/fireworks/models/glm-5p2",
                messages=[{"role": "user", "content": "hi"}],
            )
        finally:
            await client.close()

    assert paths == ["/fireworks/v1/chat/completions"]


@pytest.mark.parametrize(
    "gateway_url",
    ["https://beta.gateway.smith.langchain.com", "https://gateway.smith.langchain.com"],
    ids=["staging", "production"],
)
def test_neon_is_available_and_manual(gateway_url: str) -> None:
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
from runtime_api.model_catalog import NEON_MODEL_ID, model_is_disabled
from openswe.dashboard.options import available_requested_models, default_model_pair
from openswe.dashboard.settings import normalize_settings_for_response
from openswe.utils.thread_settings import normalize_thread_settings

options = available_requested_models(fable_enabled=True)
assert {m for m in options if m.startswith('google_genai:')} == {NEON_MODEL_ID}
assert not model_is_disabled(NEON_MODEL_ID)
assert model_is_disabled('google_genai:gemini-4-carbon')
assert model_is_disabled('google_genai:gemini-4-hydrogen')
assert default_model_pair()[0] != NEON_MODEL_ID
assert normalize_settings_for_response({'default_agent_routing_balanced_model': NEON_MODEL_ID})['default_agent_routing_balanced_model'] is None
stored = {
    'model_id': NEON_MODEL_ID, 'effort': 'high',
    'routing_models': {'balanced': {'model_id': NEON_MODEL_ID, 'effort': 'high'}},
}
normalized, _ = normalize_thread_settings(stored)
assert 'model_id' not in normalized
assert normalized['routing_models'] == {}
normalized, _ = normalize_thread_settings({**stored, 'explicit_model': True})
assert options[NEON_MODEL_ID]['can_be_default'] is False
assert normalized['model_id'] == NEON_MODEL_ID
assert normalized['effort'] == 'high'
""",
        ],
        env={
            **os.environ,
            "LANGSMITH_GATEWAY_BASE_URL": gateway_url,
            "LLM_MODEL_ID": model_catalog.NEON_MODEL_ID,
        },
        check=True,
        timeout=30,
    )


@pytest.mark.parametrize("effort", ["high", None], ids=["primary", "fallback"])
async def test_anthropic_replay_requests_drop_on_prefix_mismatch(
    monkeypatch: pytest.MonkeyPatch, effort: str | None
) -> None:
    async def handler(request: web.Request) -> web.Response:
        return web.json_response({"error": {"message": "stop here"}}, status=400)

    model_id = "anthropic:claude-opus-5-6"
    kwargs = model.provider_model_kwargs(model_id, effort, max_tokens=64_000)
    reply = AIMessage(
        content=[
            {"type": "thinking", "thinking": "plan", "signature": "original"},
            {"type": "text", "text": "Checking."},
        ]
    )
    monkeypatch.setenv("LANGSMITH_GATEWAY_API_KEY", "dummy")
    async with _http_server(handler) as base_url:
        monkeypatch.setenv("LANGSMITH_GATEWAY_BASE_URL", base_url)
        chat = model.make_model(model_id, **kwargs)
        with pytest.raises(anthropic.BadRequestError) as error:
            await chat.ainvoke([HumanMessage("Updated context"), reply, HumanMessage("Continue")])

    request = error.value.request
    body = json.loads(request.content)
    assert body["messages"][1]["content"][0]["signature"] == "original"
    assert "thinking-binding-controls-2026-08-01" in request.headers["anthropic-beta"]
    thinking = body["thinking"]
    assert thinking["block_binding"] == {"prefix_mismatch_behavior": "drop_block"}
    assert thinking["type"] == "adaptive"
    if effort:
        assert thinking["display"] == "summarized"


@pytest.mark.parametrize("model_name", ["gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen"])
@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh"])
async def test_gemini_sdk_uses_allowlisted_gateway_path(
    monkeypatch: pytest.MonkeyPatch, model_name: str, effort: str
) -> None:
    if model_name != "gemini-4-neon":
        monkeypatch.setattr(model_catalog, "DISABLED_MODEL_PREFIXES", ())
        monkeypatch.setattr(model_catalog, "SUPPORTED_MODELS", model_catalog._ALL_MODELS)
    paths: list[str] = []
    services: list[str | None] = []
    routes: list[str | None] = []
    auth_headers: list[str | None] = []
    goog_key_headers: list[str | None] = []
    expected_path = f"/vertex/v1beta1/publishers/google/models/{model_name}:streamGenerateContent"
    thinking_configs: list[dict[str, object]] = []

    async def handler(request: web.Request) -> web.Response:
        paths.append(request.path)
        body = await request.json()
        thinking_configs.append(body["generationConfig"]["thinkingConfig"])
        services.append(request.headers.get(model.GATEWAY_SERVICE_HEADER))
        routes.append(request.headers.get(model.GATEWAY_MODEL_ROUTE_HEADER))
        auth_headers.append(request.headers.get("Authorization"))
        goog_key_headers.append(request.headers.get("x-goog-api-key"))
        if request.path != expected_path:
            return web.json_response({"error": "path not allow-listed by gateway"}, status=501)
        return web.Response(
            content_type="text/event-stream",
            text='data: {"candidates":[{"content":{"parts":[{"text":"ok"}],'
            '"role":"model"},"finishReason":"STOP"}]}\n\n',
        )

    monkeypatch.setenv("LANGSMITH_GATEWAY_API_KEY", "dummy")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "ambient-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "us-central1")
    monkeypatch.setenv("GOOGLE_API_KEY", "ambient-google-key")
    monkeypatch.setenv("GEMINI_API_KEY", "ambient-gemini-key")
    async with _http_server(handler) as base_url:
        monkeypatch.setenv("LANGSMITH_GATEWAY_BASE_URL", base_url)
        model_id = f"google_genai:{model_name}"
        kwargs = model.provider_model_kwargs(model_id, effort, max_tokens=64_000)
        chat_model = model.build_chat_model(model_id, {**kwargs, "max_retries": 1})
        chunks = [chunk async for chunk in chat_model.astream("hi")]

    assert "".join(str(chunk.content) for chunk in chunks) == "ok"
    assert paths == [expected_path]
    expected_effort = "high" if model_name == "gemini-4-carbon" and effort == "xhigh" else effort
    assert [config["thinking_level"].lower() for config in thinking_configs] == [expected_effort]
    assert [config.get("include_thoughts") for config in thinking_configs] == [True]
    assert services == ["robin"]
    assert routes == ["default"]
    assert auth_headers == ["Bearer dummy"]
    assert goog_key_headers == [None]


@pytest.mark.parametrize(
    ("model_id", "kwargs"),
    [
        ("openai:gpt-5.6-sol", {}),
        ("anthropic:claude-opus-5-5", {}),
        ("baseten:zai-org/GLM-5", {}),
        (
            "fireworks:accounts/fireworks/models/glm-5p2",
            {"model_kwargs": {"reasoning_effort": "high"}},
        ),
    ],
)
async def test_gateway_calls_name_robin_as_the_service(
    monkeypatch: pytest.MonkeyPatch, model_id: str, kwargs: dict[str, object]
) -> None:
    """Every gateway-routed provider sends the service header, keeping its own request settings."""
    requests: list[tuple[str | None, str | None, bytes]] = []

    async def handler(request: web.Request) -> web.Response:
        requests.append(
            (
                request.headers.get(model.GATEWAY_SERVICE_HEADER),
                request.headers.get(model.GATEWAY_MODEL_ROUTE_HEADER),
                await request.read(),
            )
        )
        return web.json_response({"error": {"message": "stop"}}, status=400)

    monkeypatch.setenv("LANGSMITH_GATEWAY_API_KEY", "dummy")
    async with _http_server(handler) as base_url:
        monkeypatch.setenv("LANGSMITH_GATEWAY_BASE_URL", base_url)
        chat_model = model.build_chat_model(model_id, {"max_retries": 0, **kwargs})
        with pytest.raises(Exception):  # noqa: B017, PT011 - the stub always answers 400
            await chat_model.ainvoke("hi")

    assert [(service, route) for service, route, _ in requests] == [("robin", "default")]
    if "model_kwargs" in kwargs:
        assert b'"reasoning_effort":"high"' in requests[0][2].replace(b" ", b"")


# --- make_model integration ---------------------------------------------------


def _capture_init_chat_model() -> tuple[dict[str, Any], Any]:
    """Patch init_chat_model to record the kwargs make_model builds."""
    captured: dict[str, Any] = {}

    def _fake(model: str, **kwargs: Any) -> str:
        captured["model"] = model
        captured.update(kwargs)
        return "MODEL"

    return captured, _fake


def test_make_model_ignores_direct_provider_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANGSMITH_API_KEY", "ls-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://provider.example/v1")
    monkeypatch.setenv("OPENAI_API_BASE", "https://legacy.example/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "provider-key")
    monkeypatch.setenv("LANGSMITH_GATEWAY_ENABLED", "false")
    monkeypatch.setenv("LANGSMITH_GATEWAY_OPENAI_USE_RESPONSES", "false")
    captured, fake = _capture_init_chat_model()
    with patch.object(model, "init_chat_model", fake):
        model.make_model(TestModels.OPENAI, reasoning={"effort": "high"})
    assert captured["base_url"] == "https://gateway.smith.langchain.com/openai/v1"
    assert captured["api_key"] == "ls-key"
    assert captured["use_responses_api"] is True
    assert captured["reasoning"] == {"effort": "high"}


def test_make_model_gateway_openai_preserves_reasoning_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LANGSMITH_API_KEY", "ls-key")
    captured, fake = _capture_init_chat_model()
    with patch.object(model, "init_chat_model", fake):
        model.make_model(
            "openai:gpt-5.6-sol",
            reasoning={"effort": "none"},
        )
    assert captured["use_responses_api"] is True
    assert captured["store"] is False
    assert captured["include"] == ["reasoning.encrypted_content"]
    assert captured["reasoning"] == {"effort": "none"}
    assert "reasoning_effort" not in captured


def test_make_model_without_gateway_key_refuses_direct_provider_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "provider-key")
    with patch.object(model, "init_chat_model") as init:
        with pytest.raises(ValueError, match="LANGSMITH_GATEWAY_API_KEY or LANGSMITH_API_KEY"):
            model.make_model(TestModels.OPENAI)
    init.assert_not_called()


def test_make_model_refuses_unsupported_gateway_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANGSMITH_API_KEY", "ls-key")
    with pytest.raises(ValueError, match="not supported by the LangSmith gateway"):
        model.make_model("groq:llama")


@pytest.mark.parametrize(
    ("model_id", "path_prefix"),
    [
        (TestModels.OPENAI, "/openai/v1/responses"),
        ("baseten:zai-org/GLM-5", "/baseten/v1/chat/completions"),
        (TestModels.ANTHROPIC, "/anthropic/v1/messages"),
        ("fireworks:accounts/fireworks/models/glm-5p2", "/fireworks/v1/chat/completions"),
        (
            "google_genai:gemini-3.5-flash",
            "/vertex/v1beta1/publishers/google/models/gemini-3.5-flash:",
        ),
    ],
)
async def test_gateway_bearer_sends_a_fresh_token_per_request(
    monkeypatch: pytest.MonkeyPatch, model_id: str, path_prefix: str
) -> None:
    monkeypatch.setattr(model_catalog, "DISABLED_MODEL_PREFIXES", ())
    seen: list[tuple[str, dict[str, str]]] = []

    async def handler(request: web.Request) -> web.Response:
        seen.append((request.path, {k.lower(): v for k, v in request.headers.items()}))
        return web.json_response({"error": {"message": "stop here"}}, status=401)

    tokens = iter(["person-token-1", "person-token-2", "person-token-3"])
    route: model.GatewayModelRoute = "default"

    async def token() -> str:
        return next(tokens)

    async def model_route() -> model.GatewayModelRoute:
        return route

    async with _http_server(handler) as base_url:
        monkeypatch.setenv("LANGSMITH_GATEWAY_BASE_URL", base_url)
        monkeypatch.setenv("LANGSMITH_GATEWAY_API_KEY", "lsv2_deployment_key")
        chat = model.make_model(
            model_id,
            gateway=GatewayBearer(token, route=model_route),
            max_retries=0,
        )
        for next_route in ("default", "auto", "default"):
            route = next_route
            with pytest.raises(Exception):  # noqa: B017 - each SDK raises its own 401 type
                await chat.ainvoke([HumanMessage("hi")])

    assert [path.startswith(path_prefix) for path, _ in seen] == [True, True, True]
    assert [headers.get("authorization") for _, headers in seen] == [
        "Bearer person-token-1",
        "Bearer person-token-2",
        "Bearer person-token-3",
    ]
    assert [headers.get(model.GATEWAY_SERVICE_HEADER.lower()) for _, headers in seen] == [
        "robin",
        "robin",
        "robin",
    ]
    assert [headers.get(model.GATEWAY_MODEL_ROUTE_HEADER.lower()) for _, headers in seen] == [
        "default",
        "auto",
        "default",
    ]
    assert not any("x-api-key" in h or "x-goog-api-key" in h for _, h in seen)


def test_gateway_failure_classifies_vertex_missing_credentials_400() -> None:
    class _StatusError(Exception):
        def __init__(self, status_code: int, message: str) -> None:
            super().__init__(message)
            self.status_code = status_code

    for msg in (
        "add VERTEX_PROJECT or service account JSON credentials with project_id to workspace secrets",
        "add Vertex service account JSON credentials to workspace secrets",
    ):
        failure = GatewayFailure.of(_StatusError(400, msg))
        assert failure is not None
        assert "VERTEX_SERVICE_ACCOUNT_JSON" in failure.access_message

    assert (
        GatewayFailure.of(
            _StatusError(
                400,
                "add VERTEX_PROJECT or a valid service account JSON key with project_id to workspace secrets",
            )
        )
        is None
    )
    assert GatewayFailure.of(_StatusError(400, "INVALID_ARGUMENT")) is None
