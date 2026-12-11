"""LMT as plain data: a fake LangSmith managed-tools service shared by the MCP and connections tests."""

from types import SimpleNamespace

import httpx
import pytest

from openswe.mcp import managed

ORIGINAL_PAGES = managed.ManagedTools._pages
ORIGINAL_CACHED = managed.ManagedTools._cached
LINEAR_ID = "01a0f8da-0000-7000-8000-000000000001"
NOTION_ID = "01a0f8da-0000-7000-8000-000000000002"


def server(server_id, name, *, connected, kind="oauth", enabled=True):
    return {
        "id": server_id,
        "name": name,
        "connection": {"type": kind},
        "connected": connected,
        "has_credential": connected,
        "enabled": enabled,
    }


BOT_KIT_ID = "01a1a619-0000-7000-8000-00000000b0c1"
PEOPLE_KIT_ID = "01a11414-ed0f-79f6-b282-f7c7dc563801"
PROFILE_ID = "01a1a619-0000-7000-8000-0000000b0700"


@pytest.fixture(autouse=True)
def lmt(monkeypatch):
    """LMT as plain data: each caller's server list and the kit's links, with no cache."""
    monkeypatch.delenv("LMT_TENANT_ID", raising=False)
    monkeypatch.delenv("LMT_KIT_ID", raising=False)
    monkeypatch.setenv("LANGSMITH_API_KEY", "openswe-key")
    monkeypatch.setenv("LMT_BOT_KIT_ID", BOT_KIT_ID)
    monkeypatch.setenv("LMT_BOT_PROFILE_ID", PROFILE_ID)
    monkeypatch.setattr(managed, "langsmith_oauth_configured", lambda: True)

    async def access_token(login):
        return {"alice": "alice-langsmith-token"}.get(login.lower())

    monkeypatch.setattr(managed, "langsmith_access_token", access_token)
    state = SimpleNamespace(
        servers={
            "alice": [
                server(LINEAR_ID, "Linear", connected=True),
                server(NOTION_ID, "Notion", connected=False),
                server("exa", "Exa", connected=False, kind="secret"),
                server("off", "Off", connected=True, enabled=False),
                server("sentry", "Sentry", connected=False),
            ],
        },
        bot_kit_links=[],
        bot_kit_servers=[],
        people_kit_links=[],
        listed_as=[],
        bot_listing_status=None,
        kit_headers=[],
        posts=[],
        registered=[],
    )

    async def cached(self, listing, *, fresh=False):
        return await self._loaders()[listing]()

    async def pages(self, path, headers=None):
        # A person reads the people kit's servers from its connections.
        if path == f"{managed.KITS_PATH}/{PEOPLE_KIT_ID}/connections":
            linked = {link["server_id"] for link in state.people_kit_links}
            return [{"id": server_id, "tool_names": []} for server_id in sorted(linked)]
        assert path == managed.SERVERS_PATH
        caller = getattr(self, "login", "bot")
        profile = (headers or {}).get("X-LangSmith-Profile")
        state.listed_as.append(f"{caller} as {profile}" if profile else caller)
        if caller == "bot" and state.bot_listing_status:
            raise managed.ManagedToolsError("refused", state.bot_listing_status)
        return state.servers.get("bot" if profile else caller, [])

    async def request(self, method, path, *, body=None, ok=()):
        # An admin reads the bot kit's record.
        if (method, path) == ("GET", f"{managed.KITS_PATH}/{BOT_KIT_ID}"):
            state.kit_headers.append(await self.headers())
            record = {"id": BOT_KIT_ID, "tools": state.bot_kit_links}
            if state.bot_kit_servers:
                record["servers"] = state.bot_kit_servers
            return httpx.Response(200, json=record)
        if (method, path) == ("POST", managed.SERVERS_PATH):
            kind = body["connection"]["type"]
            added = server(f"own-{len(state.registered)}", body["name"], connected=kind == "none")
            added |= {"connection": body["connection"], "scope": body["scope"]}
            state.registered.append(body)
            state.servers[self.login].append(added)
            return httpx.Response(201, json=added)
        state.posts.append((method, path))
        return httpx.Response(
            201, json={"verification_url": "https://smith.langchain.com/c/1", "auth_id": "a1"}
        )

    monkeypatch.setattr(managed.ManagedTools, "_cached", cached)
    monkeypatch.setattr(managed.ManagedTools, "_pages", pages)
    monkeypatch.setattr(managed.ManagedTools, "_request", request)
    return state
