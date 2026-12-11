import json
import logging
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx2
import pytest
from managed_deepagents._agent_auth import AgentAuth, AgentAuthContext

from openswe.connections import tokens
from openswe.connections.tokens import ConnectionTokens
from openswe.utils import ttl_cache

CONNECTION_ID = "conn-1"
CREDENTIAL_ID = "cred-1"
PRINCIPAL = "principal-1"
PROFILE = "profile-1"

Handler = Callable[[httpx2.Request], httpx2.Response]


class FakeAgentAuth(AgentAuth):
    def __init__(self) -> None:
        super().__init__(
            AgentAuthContext(
                base_url="https://agent-auth.test",
                principal_id="",
                api_key="fake-api-key",
                workspace_id="ws-1",
            )
        )

    def resolve_principal(self, identity) -> str:
        assert identity == {"provider": "langsmith", "issuer": "ws-1", "subject": "ls-user"}
        return PRINCIPAL


@pytest.fixture(autouse=True)
def agent_auth(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    ttl_cache.clear()

    class FakeRuntime:
        async def workspace_agent_auth(self) -> AgentAuth:
            return FakeAgentAuth()

    monkeypatch.setattr(tokens, "RUNTIMES", SimpleNamespace(mda_runtime=FakeRuntime()))
    monkeypatch.setenv("LMT_BOT_PROFILE_ID", PROFILE)
    yield
    ttl_cache.clear()


def serve(monkeypatch: pytest.MonkeyPatch, kind: str, credential: Handler) -> list[httpx2.Request]:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        assert request.headers["x-api-key"] == "fake-api-key"
        assert request.headers["x-tenant-id"] == "ws-1"
        path = request.url.path
        if path == "/v1/agent-auth/connections":
            return httpx2.Response(
                200, json={"items": [{"id": CONNECTION_ID, "slug": "gmail", "kind": kind}]}
            )
        if path == f"/v1/agent-auth/connections/{CONNECTION_ID}":
            return httpx2.Response(200, json={"credential": {"credential_id": CREDENTIAL_ID}})
        return credential(request)

    monkeypatch.setattr(tokens, "pooled_transport", lambda *a, **k: httpx2.MockTransport(handler))
    return seen


async def test_person_oauth_read_passes_target_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    def credential(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == f"/v1/agent-auth/credentials/{CREDENTIAL_ID}/oauth2"
        return httpx2.Response(
            200,
            json={
                "oauth2": {
                    "access_token": "fake-access-token",
                    "expires_at": "2030-01-02T03:04:05Z",
                }
            },
        )

    seen = serve(monkeypatch, "oauth2", credential)

    token = await ConnectionTokens.for_person("ls-user", "gmail", "gmail.googleapis.com")

    assert token is not None
    assert token.value == "fake-access-token"
    assert token.expires_at is not None
    assert token.expires_at.isoformat() == "2030-01-02T03:04:05+00:00"
    assert parse_qs(seen[-1].url.query.decode()) == {
        "target_origin": ["https://gmail.googleapis.com"]
    }
    owner = parse_qs(seen[1].url.query.decode())
    assert owner == {"credential_owner_type": ["user"], "credential_owner_id": [PRINCIPAL]}


async def test_bot_reads_profile_owned_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    def credential(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == f"/v1/agent-auth/credentials/{CREDENTIAL_ID}/secret"
        return httpx2.Response(200, json={"format": "raw", "secret": "fake-secret"})

    seen = serve(monkeypatch, "secret", credential)

    token = await ConnectionTokens.for_bot("gmail", "api.example.com")

    assert token is not None
    assert token.value == "fake-secret"
    assert token.expires_at is None
    owner = parse_qs(seen[1].url.query.decode())
    assert owner == {"credential_owner_type": ["profile"], "credential_owner_id": [PROFILE]}


@pytest.mark.parametrize(
    ("status", "level"),
    [(404, logging.INFO), (403, logging.WARNING), (503, logging.WARNING)],
)
async def test_refused_read_is_none(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, status: int, level: int
) -> None:
    serve(monkeypatch, "oauth2", lambda _request: httpx2.Response(status, json={"detail": "no"}))

    with caplog.at_level(logging.INFO, logger="openswe.connections.tokens"):
        token = await ConnectionTokens.for_person("ls-user", "gmail", "gmail.googleapis.com")

    assert token is None
    [record] = [r for r in caplog.records if r.name == tokens.__name__]
    assert record.levelno == level
    extra = vars(record)
    assert (extra["slug"], extra["host"], extra["status"]) == (
        "gmail",
        "gmail.googleapis.com",
        status,
    )
    assert "fake" not in record.getMessage()


async def test_multi_field_secret_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    body = {"format": "json", "secret": {"user": "fake-user", "password": "fake-password"}}
    serve(monkeypatch, "secret", lambda _request: httpx2.Response(200, content=json.dumps(body)))

    assert await ConnectionTokens.for_bot("gmail", "api.example.com") is None


@pytest.mark.parametrize("owner", ["person", "bot"])
async def test_a_failed_lookup_logs_its_type_without_a_traceback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, owner: str
) -> None:
    """A failure around the read logs only its exception type: a traceback's frames and
    messages could carry the token."""

    class Broken:
        async def workspace_agent_auth(self) -> AgentAuth:
            raise RuntimeError("Bearer fake-leaked-token")

    monkeypatch.setattr(tokens, "RUNTIMES", SimpleNamespace(mda_runtime=Broken()))

    with caplog.at_level(logging.INFO, logger="openswe.connections.tokens"):
        if owner == "person":
            token = await ConnectionTokens.for_person("ls-user", "gmail", "gmail.googleapis.com")
        else:
            token = await ConnectionTokens.for_bot("gmail", "gmail.googleapis.com")

    assert token is None
    [record] = [r for r in caplog.records if r.name == tokens.__name__]
    assert record.exc_info is None
    assert vars(record)["error"] == "RuntimeError"
    assert "fake-leaked-token" not in logging.Formatter().format(record)
