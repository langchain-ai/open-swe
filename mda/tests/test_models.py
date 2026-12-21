import asyncio
import json
from collections.abc import Iterator
from types import SimpleNamespace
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
from rt.backend import Run, RunContext
from rt.gateway import GATEWAY_BEARER, GatewaySignInRequired, RunGateway, _KeptCredential
from rt.loop import RunLoop
from rt.middleware import BackendRunMiddleware, RunState
from rt.models import _SDK_RETRY_DISABLE, _build, build_model
from rt.run_tools import RunSubagentMiddleware, RunToolsets
from runtime_api import gateway_auth, model_errors
from runtime_api.agent_access_tokens import AGENT_ACCESS_TOKEN_HEADER, AgentAccessTokens
from runtime_api.catalog import Catalog, LoopRules, ModelSpec, RoutingRules, RunModels
from runtime_api.gateway_auth import (
    GatewayBearer,
    GatewayFailure,
    _Httpx2BearerAuth,
    _HttpxBearerAuth,
)
from runtime_api.loop import GATEWAY_CREDENTIAL, GatewayCredential, GatewayPerson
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


def test_a_langsmith_hosted_model_uses_the_gateway() -> None:
    model = build_model(ModelSpec(model_id="langsmith:moonshotai/Kimi-K3", kwargs={}))
    assert isinstance(model, ChatOpenAI)
    assert model.model_name == "moonshotai/Kimi-K3"
    assert model.openai_api_base == "https://gateway.smith.langchain.com/langchain/v1"
    assert model.streaming is True
    assert model.max_retries == 0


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
        (LoopRules(routing=RoutingRules(mode="fast")), "fast", "auto"),
        (LoopRules(routing=RoutingRules(shadow=True)), "fast", "default"),
        # Auto falls back to the default model for a tier the catalog lacks.
        (LoopRules(routing=RoutingRules(mode="auto")), "performance", "auto"),
        (LoopRules(model_experiment="balanced"), "default", "auto"),
        (LoopRules(model_experiment="performance"), "default", "auto"),
        (LoopRules(routing=RoutingRules(), inherited_auto=True), "default", "auto"),
        (LoopRules(), "fast", "default"),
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
    finally:
        await runner.cleanup()

    person_token = "lsv2-deployment-key" if local else "person-token"
    assert [token for token, _ in seen] == [f"Bearer {person_token}"] * 9 + [
        "Bearer lsv2-deployment-key"
    ] * 3
    assert asked == ([] if local else [GATEWAY_CREDENTIAL.name] * 2)


class _GatewayError(Exception):
    def __init__(self, status: int, message: str, metadata: dict[str, str] | None) -> None:
        super().__init__(message)
        self.status_code = status
        headers = {gateway_auth.GATEWAY_METADATA_HEADER: json.dumps(metadata)} if metadata else {}
        self.response = SimpleNamespace(headers=headers)


@pytest.mark.parametrize(
    ("status", "message", "metadata", "want"),
    [
        pytest.param(
            401,
            "invalid x-api-key",
            {"outcome": "upstream_error", "error_source": "upstream", "provider": "anthropic"},
            "Anthropic rejected this workspace's API key.",
            id="provider rejected the workspace key",
        ),
        pytest.param(
            401,
            "unauthorized",
            {"error_source": "request"},
            "The model gateway did not accept this agent's LangSmith credential.",
            id="gateway rejected the login",
        ),
        pytest.param(
            401,
            "unauthorized",
            None,
            "The model provider or the model gateway rejected this request's credentials.",
            id="no gateway metadata",
        ),
        pytest.param(
            424,
            'Required workspace secret "OPENAI_API_KEY" is missing.',
            None,
            "The model gateway has no OPENAI_API_KEY for this workspace.",
            id="missing provider key",
        ),
        pytest.param(403, "forbidden", None, "denied access to this model.", id="access denied"),
    ],
)
def test_a_gateway_failure_tells_the_person_its_cause(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    message: str,
    metadata: dict[str, str] | None,
    want: str,
) -> None:
    monkeypatch.setattr(model_errors, "_custom_replies", {})
    failure = GatewayFailure.of(_GatewayError(status, message, metadata))
    assert failure is not None
    assert want in failure.access_message
    assert "Robin" not in failure.access_message


def test_a_product_replaces_the_reply_for_a_model_failure_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(model_errors, "_custom_replies", {})
    model_errors.set_model_failure_replies(
        {"provider_key_invalid": "{provider} said no; ping #help-ai."}
    )
    failure = GatewayFailure(401, "", outcome="upstream_error", provider="openai")
    assert failure.access_message == "OpenAI said no; ping #help-ai."
    assert (
        GatewayFailure(403, "").access_message
        == model_errors.DEFAULT_MODEL_FAILURE_REPLIES["model_access_denied"]
    )
    with pytest.raises(ValueError, match="Known causes: provider_key_invalid"):
        model_errors.set_model_failure_replies(cast("Any", {"no_such_cause": "x"}))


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
@pytest.mark.parametrize("person", ["deployment", "login", "named"])
async def test_gateway_rejections_preserve_the_original_credential(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    use_httpx2: bool,
    status: int,
    message: str,
    person: str,
) -> None:
    """A named person's calls carry only the token this deployment minted for them, never
    a key beside it."""
    gateway = RunGateway()
    credential = {
        "deployment": GatewayCredential(),
        "login": GatewayCredential(token="private-person-token"),
        "named": GatewayCredential(person=GatewayPerson(ls_user_id="ls-1", workspace_id="ws")),
    }[person]
    monkeypatch.setattr(gateway, "credential", AsyncMock(return_value=credential))
    monkeypatch.setenv("LANGSMITH_GATEWAY_API_KEY", "private-deployment-key")
    minted: list[bytes] = []

    def agent_auth(request: httpx2.Request) -> httpx2.Response:
        minted.append(request.content)
        return httpx2.Response(200, json={"access_token": "private-minted", "expires_in": 300})

    tokens = AgentAccessTokens(
        token_url="https://langsmith.test/token",
        deployment_key="private-runtime-key",
        transport=httpx2.MockTransport(agent_auth),
    )
    monkeypatch.setattr(gateway._tokens, "client", lambda: tokens)
    bearer = GatewayBearer(gateway.token)
    seen: list[str] = []

    def sent(headers: httpx.Headers | httpx2.Headers) -> str:
        if AGENT_ACCESS_TOKEN_HEADER in headers:
            assert "Authorization" not in headers
            return f"token {headers[AGENT_ACCESS_TOKEN_HEADER]}"
        return headers["Authorization"]

    async def reject_httpx(request: httpx.Request) -> httpx.Response:
        seen.append(sent(request.headers))
        return httpx.Response(status, json={"error": {"message": message}})

    async def reject_httpx2(request: httpx2.Request) -> httpx2.Response:
        seen.append(sent(request.headers))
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

    original = {
        "deployment": "Bearer private-deployment-key",
        "login": "Bearer private-person-token",
        "named": "token private-minted",
    }[person]
    assert seen == [original] * 2
    # Minted once with this deployment's key, naming the person the backend named.
    assert len(minted) == (1 if person == "named" else 0)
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
        await gateway.token()


@pytest.mark.parametrize(
    ("ls_error", "told"), [("user_not_in_workspace", "no longer a member"), ("agent_disabled", "")]
)
async def test_a_person_agent_auth_wont_name_is_told_before_any_call(
    monkeypatch: pytest.MonkeyPatch, ls_error: str, told: str
) -> None:
    gateway = RunGateway()
    named = GatewayCredential(person=GatewayPerson(ls_user_id="ls-1", workspace_id="ws"))
    monkeypatch.setattr(gateway, "credential", AsyncMock(return_value=named))
    monkeypatch.setenv("LANGSMITH_GATEWAY_API_KEY", "private-deployment-key")
    refusing = AgentAccessTokens(
        token_url="https://langsmith.test/token",
        deployment_key="runtime-key",
        transport=httpx2.MockTransport(lambda _: httpx2.Response(400, json={"ls_error": ls_error})),
    )
    monkeypatch.setattr(gateway._tokens, "client", lambda: refusing)

    reason = await gateway.unavailable()

    assert reason is not None and told in reason
    with pytest.raises(GatewaySignInRequired):
        await gateway.token()


@pytest.mark.parametrize(
    ("age", "kept", "waits"),
    [
        # A minute old and still safe to send: the call keeps it while it is read again.
        (70.0, GatewayCredential(token="old-token"), False),
        # Too near the token's refresh to send: the call waits for the new one.
        (95.0, GatewayCredential(token="old-token"), True),
        # A lapsed login waits too, so signing in again takes effect on the next call.
        (70.0, GatewayCredential(unavailable="Sign in again"), True),
    ],
)
async def test_a_stale_gateway_credential_is_read_again_off_the_call_path_while_safe(
    monkeypatch: pytest.MonkeyPatch, age: float, kept: GatewayCredential, waits: bool
) -> None:
    answered = asyncio.Event()
    asked: list[str] = []

    async def call(backend: object, endpoint: object, request: object) -> GatewayCredential:
        asked.append("credential")
        await answered.wait()
        return GatewayCredential(token="new-token")

    monkeypatch.setattr("rt.gateway.call", call)
    credential = _KeptCredential()
    credential._credential = kept
    credential._fetched_at = asyncio.get_running_loop().time() - age
    run = MagicMock()

    pending = asyncio.ensure_future(credential.get(run))
    await asyncio.sleep(0)
    assert pending.done() is not waits
    answered.set()
    assert (await pending).token == ("new-token" if waits else kept.token)
    # Read once either way, and the read's answer is what the next call sends.
    await asyncio.sleep(0)
    assert asked == ["credential"]
    assert (await credential.get(run)).token == "new-token"


async def test_a_call_past_the_stale_limit_waits_on_the_read_under_way(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A background read still out when the kept credential gets too old to send is
    waited on, not raced by a second read whose answer it could later overwrite."""
    answered = asyncio.Event()
    asked: list[str] = []

    async def call(backend: object, endpoint: object, request: object) -> GatewayCredential:
        asked.append("credential")
        await answered.wait()
        return GatewayCredential(token="new-token")

    monkeypatch.setattr("rt.gateway.call", call)
    clock = asyncio.get_running_loop()
    credential = _KeptCredential()
    credential._credential = GatewayCredential(token="old-token")
    credential._fetched_at = clock.time() - 70.0
    run = MagicMock()

    assert (await credential.get(run)).token == "old-token"
    # The kept credential crosses the stale limit while its read is still out.
    credential._fetched_at = clock.time() - 95.0
    pending = asyncio.ensure_future(credential.get(run))
    await asyncio.sleep(0)
    assert not pending.done()
    answered.set()

    assert (await pending).token == "new-token"
    assert asked == ["credential"]
