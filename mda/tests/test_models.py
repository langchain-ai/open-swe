import asyncio
from collections.abc import Iterator
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import anthropic
import httpx
import httpx2
import pytest
import rt.gateway as gateway_module
import runtime_api.models as shared
from aiohttp import web
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import HumanMessage
from langchain_openai import ChatOpenAI
from pydantic import JsonValue
from rt.backend import BackendCallError, Run, RunContext
from rt.gateway import GATEWAY_BEARER, GatewaySignInRequired, RunGateway
from rt.loop import RunLoop
from rt.middleware import BackendRunMiddleware, RunState
from rt.models import _SDK_RETRY_DISABLE, _build, build_model
from rt.phase_routing import PhaseRouter
from rt.run_tools import RunSubagentMiddleware, RunToolsets
from runtime_api.catalog import Catalog, LoopRules, ModelSpec, RoutingRules, RunModels
from runtime_api.gateway_auth import (
    GatewayBearer,
    GatewayFailure,
    _Httpx2BearerAuth,
    _HttpxBearerAuth,
)
from runtime_api.loop import GATEWAY_CREDENTIAL, GatewayCredential
from runtime_api.model_errors import is_model_failure_reply
from runtime_api.models import (
    DEFAULT_MODEL_ID,
    DEFAULT_ROUTING_PERFORMANCE_MODEL,
    SUPPORTED_MODELS,
    model_init_kwargs,
    provider_model_kwargs,
)

_ENV = (
    "MDA_LOCAL_DEV",
    "LANGSMITH_API_KEY",
    "LANGSMITH_GATEWAY_API_KEY",
    "LANGSMITH_GATEWAY_ENABLED",
    "LANGSMITH_GATEWAY_BASE_URL",
    "LANGSMITH_GATEWAY_OPENAI_USE_RESPONSES",
    "OPENAI_API_BASE",
    "OPENAI_BASE_URL",
    "BASETEN_API_KEY",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    _build.cache_clear()
    yield
    _build.cache_clear()


def _spec(model_id: str, effort: str) -> ModelSpec:
    # As the backend sends it: the provider settings as JSON.
    kwargs = provider_model_kwargs(model_id, effort, max_tokens=64_000)
    return ModelSpec.model_validate({"model_id": model_id, "kwargs": kwargs})


@pytest.mark.parametrize(
    "option", SUPPORTED_MODELS, ids=[option["id"] for option in SUPPORTED_MODELS]
)
def test_the_runtime_builds_each_model_with_the_backends_settings(
    monkeypatch: pytest.MonkeyPatch, option: Any
) -> None:
    """What reaches ``init_chat_model`` is what the backend's ``make_model`` sends it, but
    for the SDK retries of a provider whose retries MDA's model middleware owns."""
    monkeypatch.setenv("LANGSMITH_API_KEY", "ls-key")
    built: list[tuple[str, dict[str, object]]] = []

    def init_chat_model(model: str, **kwargs: object) -> object:
        built.append((model, kwargs))
        return object()

    monkeypatch.setattr(shared, "init_chat_model", init_chat_model)
    spec = _spec(option["id"], option["default_effort"])

    build_model(spec)

    # The spec's kwargs crossed the wire as JSON, as the backend's never do.
    kwargs = provider_model_kwargs(option["id"], option["default_effort"], max_tokens=64_000)
    provider = option["id"].split(":", 1)[0]
    if provider in _SDK_RETRY_DISABLE:
        kwargs = {**kwargs, "max_retries": _SDK_RETRY_DISABLE[provider]}
    expected_id, expected = model_init_kwargs(option["id"], kwargs, gateway=GATEWAY_BEARER)
    # Clients that carry the run's credential are built anew for each model.
    fresh = {"async_client", "client_args", "http_async_client"}
    assert [
        (model_id, {k: v for k, v in sent.items() if k not in fresh}) for model_id, sent in built
    ] == [(expected_id, {k: v for k, v in expected.items() if k not in fresh})]


@pytest.mark.parametrize(
    "model_id", [m["id"] for m in SUPPORTED_MODELS if m["id"].startswith("openai:")]
)
def test_an_openai_model_has_the_window_codex_serves_it_at(model_id: str) -> None:
    model = build_model(_spec(model_id, "xhigh"))

    assert isinstance(model, ChatOpenAI)
    assert model.profile is not None and model.profile["max_input_tokens"] == 272_000
    assert model.openai_api_base == "https://gateway.smith.langchain.com/openai/v1"
    assert model.use_responses_api is True


def test_an_anthropic_model_streams() -> None:
    model = build_model(_spec(DEFAULT_ROUTING_PERFORMANCE_MODEL[0], "high"))
    assert type(model) is ChatAnthropic
    assert model.streaming is True
    assert model.max_retries == 0


@pytest.mark.parametrize(
    "model_id",
    [
        DEFAULT_MODEL_ID,
        next(m["id"] for m in SUPPORTED_MODELS if m["id"].startswith("google_genai:")),
        next(m["id"] for m in SUPPORTED_MODELS if m["id"].startswith("fireworks:")),
        "baseten:moonshot/kimi",
    ],
)
def test_every_gateway_model_streams(model_id: str) -> None:
    assert getattr(build_model(_spec(model_id, "high")), "streaming", None) is True


def test_an_anthropic_model_builds_with_an_anthropic_proxy_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_PROXY", "http://proxy.example:8080")
    model = build_model(_spec(DEFAULT_ROUTING_PERFORMANCE_MODEL[0], "high"))
    assert type(model) is ChatAnthropic
    assert model.anthropic_proxy is None


def test_a_baseten_model_uses_the_gateway() -> None:
    model = build_model(ModelSpec(model_id="baseten:moonshot/kimi", kwargs={}))
    assert isinstance(model, ChatOpenAI)
    assert model.model_name == "moonshot/kimi"
    assert model.openai_api_base == "https://gateway.smith.langchain.com/baseten/v1"


def test_an_xai_model_uses_gateway_responses_and_catalog_window() -> None:
    model = build_model(_spec("xai:grok-4.7", "xhigh"))
    assert isinstance(model, ChatOpenAI)
    assert model.model_name == "grok-4.7"
    assert model.openai_api_base == "https://gateway.smith.langchain.com/xai/v1"
    assert model.use_responses_api is True
    assert model.max_retries == 0
    assert model.reasoning == {"effort": "xhigh"}
    assert model.profile is not None and model.profile["max_input_tokens"] == 500_000


@pytest.mark.parametrize("local", [False, True], ids=["deployed", "local"])
@pytest.mark.parametrize("subagent", [False, True])
@pytest.mark.parametrize(
    ("rules", "held_route", "routed"),
    [
        (LoopRules(routing=RoutingRules(mode="auto")), "fast", "auto"),
        (LoopRules(routing=RoutingRules(mode="fast")), "fast", "default"),
        (LoopRules(routing=RoutingRules(shadow=True)), "fast", "default"),
        (LoopRules(routing=RoutingRules(mode="auto")), "performance", "default"),
    ],
)
async def test_a_shared_model_calls_the_gateway_as_each_run_acts_for(
    monkeypatch: pytest.MonkeyPatch,
    rules: LoopRules,
    held_route: str,
    routed: str,
    subagent: bool,
    local: bool,
) -> None:
    """A cached model carries each call's credential and Auto attribution, never its builder's."""
    seen: list[tuple[str | None, str | None]] = []

    async def gateway(request: web.Request) -> web.Response:
        seen.append(
            (request.headers.get("Authorization"), request.headers.get("X-Gateway-Model-Route"))
        )
        if request.path == "/v1/systemone":
            body = await request.json()
            if body["model"] != "typesafe/jev-1.13.0":
                return web.json_response({"error": "No TypeSafe workspace secret"}, status=424)
            return web.json_response(
                {
                    "model": "jev-1.13.0",
                    "answers": {
                        name: {
                            "type": "choice",
                            "choice": choice,
                            "confidence": 0.95,
                            "probabilities": {choice: 1.0},
                        }
                        for name, choice in {
                            "task_type": "investigation",
                            "investigate": "yes",
                            "carve_out": "none",
                            "task_changed": "yes",
                        }.items()
                    },
                }
            )
        return web.json_response({"error": {"message": "stop here"}}, status=401)

    monkeypatch.setenv("OPEN_SWE_BACKEND_URL", "http://backend.invalid")
    asked: list[str] = []

    spec = _spec(DEFAULT_ROUTING_PERFORMANCE_MODEL[0], "medium")
    catalog = Catalog(
        loop=rules,
        models=RunModels(model=spec, subagent_model=spec, routes={"fast": spec}),
    )

    def run_for(credential: GatewayCredential) -> Run:
        run = Run(
            RunContext.model_validate(
                {"__run_token": "run-token", "__catalog": catalog.model_dump(mode="json")}
            )
        )

        async def post(path: str, body: dict[str, JsonValue], **_: object) -> JsonValue:
            asked.append(path.rsplit("/", 1)[-1])
            return credential.model_dump(mode="json")

        monkeypatch.setattr(run.backend, "post", post)
        return run

    person = run_for(GatewayCredential(token="person-token"))
    system = run_for(GatewayCredential())
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", gateway)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    try:
        monkeypatch.setenv("LANGSMITH_GATEWAY_BASE_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("LANGSMITH_GATEWAY_API_KEY", "lsv2-deployment-key")
        if local:
            monkeypatch.setenv("MDA_LOCAL_DEV", "1")
        model = build_model(spec)
        monkeypatch.setattr("rt.loop.get_stream_writer", lambda: lambda _: None)
        monkeypatch.setattr("rt.run_tools.run_id", lambda: "run-1")

        async def invoke(request: ModelRequest) -> ModelResponse:
            answer = await model.ainvoke(request.messages)
            return ModelResponse(result=[answer])

        for run, held, expected in (
            (person, {"model_route": held_route}, routed),
            (person, {"model_route": held_route, "requested_model": spec.model_id}, "default"),
            (person, {"model_route": held_route}, routed),
            (system, {"model_route": "default", "requested_model": spec.model_id}, "default"),
        ):
            monkeypatch.setattr(gateway_module, "current_run", lambda run=run: run)
            monkeypatch.setattr("rt.run_tools.current_run", lambda run=run: run)
            planned = await RunLoop(run.backend).before_model({"open_swe_state": held})
            assert planned.call is not None
            request = ModelRequest(
                model=model,
                messages=[HumanMessage("hi")],
                state=cast(RunState, {"open_swe_call": planned.call.model_dump()}),
            )
            tools = RunToolsets(run.backend, MagicMock())
            main = BackendRunMiddleware(run.backend)
            child = RunSubagentMiddleware(tools, "general-purpose")
            call = child.awrap_model_call if subagent else main._call_planned
            before = len(seen)
            answers = await asyncio.gather(
                call(request, invoke),
                model.ainvoke([HumanMessage("summarize")]),
                return_exceptions=True,
            )
            planned_answer, direct_answer = answers
            assert isinstance(direct_answer, anthropic.AuthenticationError), answers
            if subagent:
                assert isinstance(planned_answer, anthropic.AuthenticationError), answers
            else:
                # The run's planned call answers the person with the credential failure.
                assert isinstance(planned_answer, tuple), answers
                planned_answer, _ = planned_answer
                assert isinstance(planned_answer, ModelResponse), answers
                [reply] = planned_answer.result
                assert is_model_failure_reply(reply), answers
                assert reply.content == GatewayFailure(401, "").access_message
            assert sorted(route for _, route in seen[before:] if route is not None) == sorted(
                [expected, "default"]
            )
            with pytest.raises(anthropic.AuthenticationError):
                await model.ainvoke([HumanMessage("summarize after failure")])
            assert seen[-1][1] == "default"
            assert await PhaseRouter().classify([], "balanced") == "performance"
            token = "person-token" if run is person and not local else "lsv2-deployment-key"
            assert seen[-1] == (f"Bearer {token}", "default")
        monkeypatch.delenv("LANGSMITH_GATEWAY_API_KEY")
        unavailable = run_for(GatewayCredential(token="person-token"))
        monkeypatch.setattr(gateway_module, "current_run", lambda: unavailable)
        monkeypatch.setattr(
            unavailable.backend, "post", AsyncMock(side_effect=BackendCallError("Unavailable"))
        )
        assert await PhaseRouter().classify([], "balanced") is None
    finally:
        await runner.cleanup()

    person_token = "lsv2-deployment-key" if local else "person-token"
    assert [token for token, _ in seen] == [f"Bearer {person_token}"] * 12 + [
        "Bearer lsv2-deployment-key"
    ] * 4
    assert asked == ([] if local else [GATEWAY_CREDENTIAL.name] * 2)


@pytest.mark.parametrize("use_httpx2", [False, True])
@pytest.mark.parametrize(
    ("status", "message"),
    [
        (401, "API key not valid. Please pass a valid API key."),
        (401, "invalid_api_key: private-provider-key"),
        (424, 'Required workspace secret "OPENAI_API_KEY" is missing.'),
        (401, "OAuth login expired"),
        (401, "unauthorized"),
        (402, "blocked by gateway policies"),
        (403, "forbidden"),
        (424, "unrelated dependency failure"),
        (503, "credential validation failed"),
    ],
)
@pytest.mark.parametrize("person", [False, True])
async def test_gateway_rejections_preserve_the_original_credential(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    use_httpx2: bool,
    status: int,
    message: str,
    person: bool,
) -> None:
    gateway = RunGateway()
    credential = GatewayCredential(token="private-person-token") if person else GatewayCredential()
    monkeypatch.setattr(gateway, "credential", AsyncMock(return_value=credential))
    monkeypatch.setenv("LANGSMITH_GATEWAY_API_KEY", "private-deployment-key")
    bearer = GatewayBearer(gateway.token)
    seen: list[str] = []

    async def reject_httpx(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["Authorization"])
        return httpx.Response(status, json={"error": {"message": message}})

    async def reject_httpx2(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.headers["Authorization"])
        return httpx2.Response(status, json={"error": {"message": message}})

    if use_httpx2:
        async with httpx2.AsyncClient(
            auth=_Httpx2BearerAuth(bearer), transport=httpx2.MockTransport(reject_httpx2)
        ) as connection2:
            for _ in range(2):
                response2 = await connection2.post(
                    "https://gateway.example.com", json={"model": "example"}
                )
                assert response2.status_code == status
                assert response2.json() == {"error": {"message": message}}
    else:
        async with httpx.AsyncClient(
            auth=_HttpxBearerAuth(bearer), transport=httpx.MockTransport(reject_httpx)
        ) as connection:
            for _ in range(2):
                response = await connection.post(
                    "https://gateway.example.com", json={"model": "example"}
                )
                assert response.status_code == status
                assert response.json() == {"error": {"message": message}}

    original = "Bearer private-person-token" if person else "Bearer private-deployment-key"
    assert seen == [original] * 2
    for record in caplog.records:
        assert "private-" not in str(record.__dict__)


async def test_gateway_sign_in_required_does_not_use_the_deployment_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = RunGateway()
    monkeypatch.setattr(
        gateway,
        "credential",
        AsyncMock(return_value=GatewayCredential(unavailable="Sign in again")),
    )
    monkeypatch.setenv("LANGSMITH_GATEWAY_API_KEY", "private-deployment-key")
    with pytest.raises(GatewaySignInRequired, match="Sign in again"):
        await gateway.token(strict=True)
