from dataclasses import dataclass, field
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx2
import pytest
from managed_deepagents._agent_auth import AgentAuth, AgentAuthContext

from openswe.connections import tokens
from openswe.utils import ttl_cache
from tests.lmt_fake import PROFILE_ID, lmt

__all__ = ["lmt"]

WORKSPACE = "ws-1"


class _NoAgentAuth:
    async def workspace_agent_auth(self) -> None:
        return None


@pytest.fixture(autouse=True)
def no_agent_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    """Agent Auth unconfigured unless a test asks for ``agent_auth_api``."""
    monkeypatch.setattr(tokens, "RUNTIMES", SimpleNamespace(mda_runtime=_NoAgentAuth()))


class _FakeAgentAuth(AgentAuth):
    def __init__(self) -> None:
        super().__init__(
            AgentAuthContext(
                base_url="https://agent-auth.test",
                principal_id="",
                api_key="fake-deployment-key",
                workspace_id=WORKSPACE,
            )
        )

    def resolve_principal(self, identity) -> str:
        assert identity["provider"] == "langsmith" and identity["issuer"] == WORKSPACE
        return f"principal-{identity['subject']}"


@dataclass
class AgentAuthApi:
    """Agent Auth as plain data: connections, their OAuth providers, and who holds credentials."""

    connections: list[dict[str, object]] = field(default_factory=list)
    providers: dict[str, dict[str, object]] = field(default_factory=dict)
    credentials: list[dict[str, str]] = field(default_factory=list)
    requests: list[httpx2.Request] = field(default_factory=list)
    status: int | None = None

    def add(
        self,
        slug: str,
        name: str,
        *,
        kind: str = "oauth2",
        origins: tuple[str, ...] = (),
        held_by: tuple[tuple[str, str], ...] = (),
        internal: bool = False,
    ) -> None:
        connection_id = f"conn-{slug}"
        credential: dict[str, object] = {"kind": kind}
        if kind == "oauth2":
            credential["oauth_provider_id"] = f"prov-{slug}"
            self.providers[f"prov-{slug}"] = {
                "grant_type": "authorization_code",
                "allowed_origins": list(origins),
            }
        self.connections.append(
            {
                "id": connection_id,
                "slug": slug,
                "display_name": name,
                "credential": credential,
                "internal": internal,
            }
        )
        for owner_type, owner_id in held_by:
            self.credentials.append(
                {
                    "credential_id": f"cred-{slug}-{owner_id}",
                    "connection_id": connection_id,
                    "kind": kind,
                    "owner_type": owner_type,
                    "owner_id": owner_id,
                }
            )

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if self.status is not None:
            return httpx2.Response(self.status, json={"detail": "unavailable"})
        path = request.url.path
        query = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        if path == "/v1/agent-auth/connections":
            # Robin looks connections up by slug, never lists the workspace's.
            assert "slug" in query, "listed every connection"
            items = [c for c in self.connections if c["slug"] == query["slug"]]
            return httpx2.Response(200, json={"items": items, "next_cursor": None})
        if path.startswith("/v1/agent-auth/connections/"):
            connection_id = path.rsplit("/", 1)[-1]
            found = next((c for c in self.connections if c["id"] == connection_id), None)
            return httpx2.Response(200, json=found) if found else httpx2.Response(404)
        if path.startswith("/v1/agent-auth/oauth-providers/"):
            found = self.providers.get(path.rsplit("/", 1)[-1])
            return httpx2.Response(200, json=found) if found else httpx2.Response(404)
        if path == "/v1/agent-auth/credentials":
            assert request.headers["x-api-key"] == "fake-deployment-key"
            items = [
                c
                for c in self.credentials
                if (c["owner_type"], c["owner_id"]) == (query["owner_type"], query["owner_id"])
            ]
            return httpx2.Response(200, json={"items": items, "next_cursor": None})
        return httpx2.Response(404)


@pytest.fixture
def agent_auth_api(monkeypatch: pytest.MonkeyPatch):
    ttl_cache.clear()
    api = AgentAuthApi()

    class Runtime:
        async def workspace_agent_auth(self) -> AgentAuth:
            return _FakeAgentAuth()

    monkeypatch.setattr(tokens, "RUNTIMES", SimpleNamespace(mda_runtime=Runtime()))
    monkeypatch.setattr(
        tokens, "pooled_transport", lambda *a, **k: httpx2.MockTransport(api.handle)
    )
    yield api
    ttl_cache.clear()


BOT = ("profile", PROFILE_ID)
