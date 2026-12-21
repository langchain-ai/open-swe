import json
from urllib.parse import parse_qs

import httpx2
import pytest
from runtime_api.agent_access_tokens import (
    AGENT_ACCESS_TOKEN_HEADER,
    ActingFor,
    AgentAccessTokenRefused,
    AgentAccessTokens,
    AgentAuthUnavailable,
    AgentNotInstalled,
    NotAMember,
    WorkspaceNotAllowed,
)

TOKEN_URL = "https://langsmith.test/v1/agent-auth/token"
GATEWAY = "https://gateway.test"
MANAGED_TOOLS = "https://langsmith.test/v1/managed-tools"
WORKSPACE = "11111111-1111-4111-8111-111111111111"
PERSON = ActingFor("22222222-2222-4222-8222-222222222222", WORKSPACE)
OTHER = ActingFor("33333333-3333-4333-8333-333333333333", WORKSPACE)
CRON = "44444444-4444-4444-8444-444444444444"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class AgentAuth:
    """Agent Auth's token endpoint: issues numbered tokens, or answers ``refusal``."""

    def __init__(self) -> None:
        self.forms: list[dict[str, str]] = []
        self.keys: list[str | None] = []
        self.refusal: tuple[int, dict[str, object] | str] | None = None
        self.expires_in = 300

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        assert str(request.url) == TOKEN_URL
        self.keys.append(request.headers.get("x-api-key"))
        self.forms.append({k: v for k, [v] in parse_qs(request.content.decode()).items()})
        if self.refusal is not None:
            status, body = self.refusal
            content = body if isinstance(body, str) else json.dumps(body)
            return httpx2.Response(status, content=content)
        return httpx2.Response(
            200,
            json={
                "access_token": f"token-{len(self.forms)}",
                "issued_token_type": "urn:ietf:params:oauth:token-type:access_token",
                "token_type": "Bearer",
                "expires_in": self.expires_in,
            },
        )


@pytest.fixture
def agent_auth() -> AgentAuth:
    return AgentAuth()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def tokens(agent_auth: AgentAuth, clock: Clock) -> AgentAccessTokens:
    return AgentAccessTokens(
        token_url=TOKEN_URL,
        deployment_key="deployment-key",
        transport=httpx2.MockTransport(agent_auth),
        clock=clock,
        retry_delays=(0.0, 0.0),
    )


async def test_mints_with_the_deployment_key_naming_the_person(
    tokens: AgentAccessTokens, agent_auth: AgentAuth
) -> None:
    headers = await tokens.headers(GATEWAY, PERSON)
    scheduled = await tokens.token(MANAGED_TOOLS, ActingFor(PERSON.ls_user_id, WORKSPACE, CRON))

    assert headers == {AGENT_ACCESS_TOKEN_HEADER: "token-1"}
    assert scheduled == "token-2"
    assert agent_auth.keys == ["deployment-key", "deployment-key"]
    assert agent_auth.forms == [
        {
            "grant_type": "client_credentials",
            "resource": GATEWAY,
            "ls_workspace_id": WORKSPACE,
            "ls_user_id": PERSON.ls_user_id,
        },
        {
            "grant_type": "client_credentials",
            "resource": MANAGED_TOOLS,
            "ls_workspace_id": WORKSPACE,
            "ls_user_id": PERSON.ls_user_id,
            "ls_trigger_kind": "cron",
            "ls_trigger_id": CRON,
        },
    ]


async def test_keeps_each_token_until_a_minute_before_it_expires(
    tokens: AgentAccessTokens, agent_auth: AgentAuth, clock: Clock
) -> None:
    assert await tokens.token(GATEWAY, PERSON) == "token-1"
    assert await tokens.token(GATEWAY, OTHER) == "token-2"
    assert await tokens.token(MANAGED_TOOLS, PERSON) == "token-3"

    clock.now += 239
    assert await tokens.token(GATEWAY, PERSON) == "token-1"
    clock.now += 1
    assert await tokens.token(GATEWAY, PERSON) == "token-4"
    assert len(agent_auth.forms) == 4


@pytest.mark.parametrize(
    ("ls_error", "refusal"),
    [
        ("user_not_in_workspace", NotAMember),
        ("workspace_not_allowed", WorkspaceNotAllowed),
        ("workspace_not_found", WorkspaceNotAllowed),
        ("agent_not_registered", AgentNotInstalled),
        ("agent_disabled", AgentNotInstalled),
        ("workload_unverified", AgentAccessTokenRefused),
    ],
)
async def test_a_refusal_raises_its_reason_and_is_never_kept(
    tokens: AgentAccessTokens,
    agent_auth: AgentAuth,
    ls_error: str,
    refusal: type[AgentAccessTokenRefused],
) -> None:
    agent_auth.refusal = (400, {"error": "invalid_request", "ls_error": ls_error})

    with pytest.raises(refusal) as raised:
        await tokens.token(GATEWAY, PERSON)

    assert type(raised.value) is refusal
    assert raised.value.ls_error == ls_error
    agent_auth.refusal = None
    assert await tokens.token(GATEWAY, PERSON) == "token-2"


@pytest.mark.parametrize(
    "answer",
    [
        (503, {"ls_error": "dependency_down"}),
        (429, "slow down"),
        (502, "<html>bad gateway</html>"),
        (200, {"token_type": "Bearer"}),
    ],
)
async def test_a_failure_says_nothing_about_access(
    tokens: AgentAccessTokens, agent_auth: AgentAuth, answer: tuple[int, dict[str, object] | str]
) -> None:
    agent_auth.refusal = answer

    with pytest.raises(AgentAuthUnavailable):
        await tokens.token(GATEWAY, PERSON)


@pytest.mark.parametrize(
    "error_cls",
    [httpx2.ReadError, httpx2.ReadTimeout, httpx2.RemoteProtocolError],
)
async def test_transient_transport_errors_retry_and_recover(
    agent_auth: AgentAuth,
    clock: Clock,
    error_cls: type[httpx2.TransportError],
) -> None:
    attempts = 0

    def flaky(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise error_cls("transient", request=request)
        return agent_auth(request)

    tokens = AgentAccessTokens(
        token_url=TOKEN_URL,
        deployment_key="deployment-key",
        transport=httpx2.MockTransport(flaky),
        clock=clock,
        retry_delays=(0.0, 0.0),
    )

    assert await tokens.token(GATEWAY, PERSON) == "token-1"
    assert attempts == 2


async def test_an_unreachable_agent_auth_is_unavailable() -> None:
    attempts = 0

    def unreachable(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        raise httpx2.ConnectError("refused", request=request)

    tokens = AgentAccessTokens(
        token_url=TOKEN_URL,
        deployment_key="k",
        transport=httpx2.MockTransport(unreachable),
        retry_delays=(0.0, 0.0),
    )

    with pytest.raises(AgentAuthUnavailable, match="ConnectError"):
        await tokens.token(GATEWAY, PERSON)
    assert attempts == 3


async def test_non_retryable_http_errors_do_not_retry() -> None:
    attempts = 0

    def unsupported(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        raise httpx2.UnsupportedProtocol("bad scheme", request=request)

    tokens = AgentAccessTokens(
        token_url=TOKEN_URL,
        deployment_key="k",
        transport=httpx2.MockTransport(unsupported),
        retry_delays=(0.0, 0.0),
    )

    with pytest.raises(AgentAuthUnavailable, match="UnsupportedProtocol"):
        await tokens.token(GATEWAY, PERSON)
    assert attempts == 1
