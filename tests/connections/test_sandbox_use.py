import pytest

from openswe.connections import routes
from openswe.connections.hosts import HostPattern
from openswe.connections.sandbox_use import (
    BotSandboxUse,
    EnabledConnection,
    KitConnections,
    PersonSandboxUse,
    ThreadConnections,
)
from openswe.connections.views import ConnectionRows, Eligibility
from openswe.mcp import managed
from openswe.utils import ttl_cache
from tests.conftest import LangSmithUsers
from tests.connections.conftest import BOT
from tests.connections.test_views import lmt_server
from tests.lmt_fake import server

PERSONAL = {"owner_type": "user", "visibility": "private", "owner_login": "alice"}


def row(slug, *, source=None, secret=False):
    item = server("s1", "Server", connected=True)
    item["connection"]["slug"] = slug
    item["connection"]["type"] = "secret" if secret else "oauth"
    if source:
        item["credential_source"] = source
    [found] = ConnectionRows.of([s for s in [managed.ManagedServer.from_lmt(item)] if s])
    return found


def kit_server(server_id, slug, *, upstream=None, source=None, enabled=True):
    return managed.ManagedServer(
        id=server_id,
        name=server_id,
        kind="oauth",
        enabled=enabled,
        connected=True,
        connection_slug=slug,
        credential_source=source,
        upstream_url=upstream,
    )


def kit(*servers, hidden=()):
    return KitConnections(servers=tuple(servers), hidden=frozenset(hidden))


def conn(slug, *hosts):
    return EnabledConnection(
        slug=slug,
        hosts=tuple(HostPattern(h) for h in hosts),
        header="Authorization",
        scheme="Bearer",
        env_var=None,
        owner="bot",
    )


@pytest.mark.asyncio
async def test_personal_thread_follows_its_pinned_owner(
    registry_db, user_records, langsmith_users: LangSmithUsers, monkeypatch
):
    """A private thread uses the opt-ins and kit of the owner it pins by id, whoever its
    ``owner_login`` names now; one that pins no owner uses none."""
    alice, bob = langsmith_users.add("alice"), langsmith_users.add("bob")
    read_as: list[str] = []

    async def kit_servers(self, **_):
        read_as.append(self.login)
        return [kit_server("gmail", "langsmith-google"), kit_server("graph", "langsmith-microsoft")]

    monkeypatch.setattr(managed.PersonalTools, "configured", lambda self: True)
    monkeypatch.setattr(managed.PersonalTools, "kit_servers", kit_servers)
    await PersonSandboxUse(alice.id).set("langsmith-google", enabled=True, hosts=None)
    await PersonSandboxUse(bob.id).set("langsmith-microsoft", enabled=True, hosts=None)
    await BotSandboxUse().set("langsmith-microsoft", enabled=True, hosts=None)

    found = await ThreadConnections.for_sandbox(
        {**PERSONAL, "owner_login": "bob", "owner_user_id": str(alice.id)}
    )

    assert [(c.slug, c.owner) for c in found] == [("langsmith-google", "person")]
    assert read_as == ["alice"]
    assert await ThreadConnections.for_sandbox(PERSONAL) == []
    assert read_as == ["alice"]


@pytest.mark.asyncio
async def test_shared_thread_uses_bot_connections(registry_db, user_records):
    await BotSandboxUse().set("langsmith-linear", enabled=True, hosts=None)
    await BotSandboxUse().set("langsmith-microsoft", enabled=True, hosts=None)
    await BotSandboxUse().set("langsmith-linear", enabled=False, hosts=None)
    await BotSandboxUse().set("langsmith-linear", enabled=True, hosts=None)
    bot_kit = kit(
        kit_server("linear", "langsmith-linear"), kit_server("graph", "langsmith-microsoft")
    )

    found = ThreadConnections.of("bot", await BotSandboxUse().enabled(), bot_kit)

    assert [c.slug for c in found] == ["langsmith-microsoft", "langsmith-linear"]
    assert found[1].env_var == "LINEAR_API_KEY"
    assert found[0].owner == "bot"


def test_only_connections_the_kit_lists_and_allows_answer():
    """An opt-in answers only while its connection is still on the kit's page and still
    eligible: not once its servers leave the kit, are hidden or turned off, or move to a
    workspace credential."""
    enabled = {
        "langsmith-google": [],
        "langsmith-linear": [],
        "langsmith-linkedin": [],
        "langsmith-microsoft": [],
        "acme-ws": ["api.ws.example.com"],
    }
    page = kit(
        kit_server("gmail", "langsmith-google"),
        kit_server("linkedin", "langsmith-linkedin"),
        kit_server("graph", "langsmith-microsoft", enabled=False),
        kit_server("ws", "acme-ws", upstream="https://mcp.ws.example.com/mcp", source="workspace"),
        hidden={"linkedin"},
    )

    assert [c.slug for c in ThreadConnections.of("person", enabled, page)] == ["langsmith-google"]


def test_modal_answers_its_api_with_its_own_header():
    """Modal's OAuth connection, which its people-kit MCP server uses, answers Modal's gRPC
    API with the raw access token in x-modal-access-token, never its MCP host."""
    page = kit(kit_server("modal", "modal", upstream="https://mcp.modal.com/mcp"))

    [modal] = ThreadConnections.of("person", {"modal": []}, page)

    assert modal.hosts == ("api.modal.com",)
    assert (modal.header, modal.env_var) == ("x-modal-access-token", "MODAL_ACCESS_TOKEN")
    assert modal.header_value("access-token") == "access-token"
    assert ThreadConnections.answering([modal], "api.modal.com") is modal
    assert ThreadConnections.answering([modal], "mcp.modal.com") is None


def test_mcp_upstream_hosts_are_dropped():
    """A connection never answers its own MCP servers' hosts, nor GitHub's; one whose server
    LMT lists without an upstream URL answers nothing, since those hosts are unknown."""
    enabled = {
        "acme-1": ["mcp.example.com", "api.example.com"],
        "acme-2": ["api.github.com"],
        "acme-3": ["api.hidden.example.com"],
    }
    page = kit(
        kit_server("one", "acme-1", upstream="https://mcp.example.com/mcp"),
        kit_server("two", "acme-2", upstream="https://mcp.two.example.com/mcp"),
        kit_server("three", "acme-3"),
    )

    found = ThreadConnections.of("bot", enabled, page)

    assert [(c.slug, list(c.hosts)) for c in found] == [("acme-1", ["api.example.com"])]


def test_most_specific_connection_answers():
    wide, narrow, twin = (
        conn("a", "*.example.com"),
        conn("b", "api.example.com"),
        conn("c", "api.example.com"),
    )

    assert ThreadConnections.answering([wide, narrow, twin], "api.example.com") is narrow
    assert ThreadConnections.answering([wide, narrow], "x.example.com") is wide
    assert ThreadConnections.answering([wide], "other.org") is None


def test_eligibility():
    """LMT's own connections never answer in the sandbox: its API keys are internal, and its
    OAuth apps' tokens work only on their MCP servers. A custom connection bound to a kit
    server, or an API key, answers once it has hosts; a built-in answers its own."""
    hosts = ["a.example.com"]
    assert Eligibility.of(row("acme-1", source="workspace")) == (
        False,
        "Uses a workspace credential",
    )
    assert Eligibility.of(row("mt-1", secret=True), stored_hosts=hosts) == (
        False,
        "Internal API key",
    )
    assert Eligibility.of(row("mt-1"), stored_hosts=hosts) == (
        False,
        "Its sign-in only works for its MCP server",
    )
    assert Eligibility.of(row("langsmith-github"))[0] is False
    assert Eligibility.of(row("acme-1")) == (False, "Pick the hosts it may answer for")
    assert Eligibility.of(row("acme-1"), stored_hosts=hosts) == (True, None)
    assert Eligibility.of(row("acme-key", secret=True), stored_hosts=hosts) == (True, None)
    assert Eligibility.of(row("langsmith-google")) == (True, None)


@pytest.mark.asyncio
async def test_editing_hosts_keeps_enable_order(registry_db, user_records):
    """Only a fresh turn-on moves a connection to the end of the enable order, which breaks
    ties between equally specific hosts; changing its hosts keeps its place."""
    store = BotSandboxUse()
    await store.set("acme-1", enabled=True, hosts=["a.example.com"])
    await store.set("acme-2", enabled=True, hosts=["b.example.com"])
    await store.set("acme-1", enabled=True, hosts=["c.example.com"])

    assert list(await store.enabled()) == ["acme-1", "acme-2"]

    await store.set("acme-1", enabled=False, hosts=None)
    await store.set("acme-1", enabled=True, hosts=["a.example.com"])
    assert list(await store.enabled()) == ["acme-2", "acme-1"]


@pytest.mark.asyncio
async def test_builtin_refuses_custom_hosts(registry_db, user_records):
    with pytest.raises(ValueError):
        await BotSandboxUse().set("langsmith-google", enabled=True, hosts=["x.com"])
    with pytest.raises(ValueError):
        await BotSandboxUse().set("acme-1", enabled=True, hosts=None)
    with pytest.raises(ValueError):
        await BotSandboxUse().set("acme-1", enabled=True, hosts=["https://x.com/a"])


def test_wildcard_never_answers_github_or_own_mcp_host():
    page = kit(kit_server("one", "acme-1", upstream="https://MCP.example.com./mcp"))

    found = ThreadConnections.of("bot", {"acme-1": ["*.github.com", "*.example.com"]}, page)

    assert ThreadConnections.answering(found, "api.github.com") is None
    assert ThreadConnections.answering(found, "mcp.example.com") is None
    assert ThreadConnections.answering(found, "api.example.com") is found[0]


@pytest.mark.asyncio
async def test_bot_profile_connection_with_no_mcp_server_shows_and_answers(
    lmt, registry_db, user_records, agent_auth_api, monkeypatch
):
    """The bot's page lists a connection with no MCP server that Robin's bot profile holds
    a credential for, read by id, and a shared thread's sandbox answers its stored hosts;
    the callback path looks up only the opted-in slugs. One the profile holds nothing for,
    LMT's own and a LangSmith service's never do. When Agent Auth can't be read none
    answers, and the kit's connections still do."""
    lmt.servers["bot"] = [lmt_server("linear", "Linear", slug="langsmith-linear", connected=True)]
    lmt.bot_kit_links = [{"server_id": "linear", "tool_name": "linear_list"}]
    agent_auth_api.add("notion-api", "Notion API", kind="secret", held_by=(BOT,))
    agent_auth_api.add(
        "notion-oauth", "Notion OAuth", origins=("https://api.notion.com",), held_by=(BOT,)
    )
    agent_auth_api.add("linear-api", "Linear API", held_by=(("user", "principal-ls-alice"),))
    agent_auth_api.add("mt-9", "LMT's own", held_by=(BOT,))
    agent_auth_api.add("fleet-notion", "Fleet's", internal=True, held_by=(BOT,))

    view = await routes.api_bot_connections({"sub": "alice"})

    assert [(r.slug, r.kind, r.status) for r in view.connections] == [
        ("langsmith-linear", "oauth", "connected"),
        ("notion-api", "secret", "connected"),
        ("notion-oauth", "oauth", "connected"),
    ]
    assert view.connections[2].suggested_hosts == ["api.notion.com"]
    # Rows the page leaves out cost no provider read.
    providers = {
        r.url.path.rsplit("/", 1)[-1]
        for r in agent_auth_api.requests
        if "/oauth-providers/" in r.url.path
    }
    assert providers == {"prov-notion-oauth"}

    store = BotSandboxUse()
    await store.set("langsmith-linear", enabled=True, hosts=None)
    for slug in ("notion-api", "linear-api", "mt-9", "fleet-notion"):
        await store.set(slug, enabled=True, hosts=[f"api.{slug}.example.com"])
    agent_auth_api.requests.clear()

    async def kit_servers(self, **_):
        return [kit_server("linear", "langsmith-linear")]

    monkeypatch.setattr(managed.BotTools, "kit_servers", kit_servers)
    found = await ThreadConnections.for_sandbox({})

    assert [(c.slug, c.owner) for c in found] == [
        ("langsmith-linear", "bot"),
        ("notion-api", "bot"),
    ]
    looked_up = sorted(
        r.url.params["slug"]
        for r in agent_auth_api.requests
        if r.url.path == "/v1/agent-auth/connections"
    )
    assert looked_up == ["fleet-notion", "linear-api", "notion-api"]

    ttl_cache.clear()
    agent_auth_api.status = 503
    assert [c.slug for c in await ThreadConnections.for_sandbox({})] == ["langsmith-linear"]
