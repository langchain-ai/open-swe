from openswe.connections import routes
from openswe.connections.sandbox_use import PersonSandboxUse, ThreadConnections
from openswe.connections.views import ConnectionRows
from openswe.mcp import managed
from tests.lmt_fake import PEOPLE_KIT_ID, server


def lmt_server(server_id, name, *, slug=None, connected=False, status=None):
    item = server(server_id, name, connected=connected)
    if slug is not None:
        item["connection"]["slug"] = slug
    if status is not None:
        item["credential_status"] = status
    return item


def servers_of(*items):
    return [s for item in items if (s := managed.ManagedServer.from_lmt(item))]


def test_servers_on_one_connection_share_a_row():
    rows = ConnectionRows.of(
        servers_of(
            lmt_server("gmail", "Gmail", slug="langsmith-google"),
            lmt_server("linear", "Linear", slug="mt-1"),
            lmt_server("calendar", "Calendar", slug="langsmith-google"),
        )
    )

    assert [row.slug for row in rows] == ["langsmith-google", "mt-1"]
    assert rows[0].name == "Google"
    assert [s.id for s in rows[0].servers] == ["gmail", "calendar"]
    assert [s.id for s in rows[1].servers] == ["linear"]


def test_a_server_without_a_connection_slug_is_its_own_row():
    rows = ConnectionRows.of(servers_of(lmt_server("a", "A"), lmt_server("b", "B")))

    assert [row.slug for row in rows] == ["server:a", "server:b"]


def test_row_status_follows_its_servers():
    def status(*items):
        return ConnectionRows.of(servers_of(*items))[0].status

    google = {"slug": "langsmith-google"}
    assert (
        status(
            lmt_server("gmail", "Gmail", **google, status="needs_reconnect"),
            lmt_server("calendar", "Calendar", **google, connected=True),
        )
        == "connected"
    )
    assert (
        status(
            lmt_server("gmail", "Gmail", **google, status="needs_connect"),
            lmt_server("calendar", "Calendar", **google, status="needs_reconnect"),
        )
        == "expired"
    )
    assert status(lmt_server("gmail", "Gmail", **google)) == "needs_connect"


async def test_my_connections_lists_enabled_kit_servers(lmt, user_records, langsmith_users):
    langsmith_users.add("alice")
    lmt.servers["alice"] = [
        lmt_server("gmail", "Gmail", slug="langsmith-google", connected=True),
        lmt_server("calendar", "Calendar", slug="langsmith-google", connected=True),
        lmt_server("linear", "Linear", slug="mt-1"),
        server("off", "Off", connected=True, enabled=False),
    ]

    view = await routes.api_my_connections({"sub": "alice"})

    assert view.configured and view.langsmith_connected
    assert [(row.slug, row.status) for row in view.connections] == [
        ("langsmith-google", "connected"),
        ("mt-1", "needs_connect"),
    ]


async def test_bot_connections_lists_the_bot_kit(lmt, registry_db):
    lmt.servers["bot"] = [lmt_server("linear", "Linear", slug="mt-1", connected=True)]
    lmt.bot_kit_links = [{"server_id": "linear", "tool_name": "linear_list"}]

    view = await routes.api_bot_connections({"sub": "alice"})

    assert [row.slug for row in view.connections] == ["mt-1"]


async def test_a_persons_page_lists_only_kit_servers(
    lmt, monkeypatch, registry_db, user_records, langsmith_users, agent_auth_api
):
    """A person's page lists their kit's servers only. Their stored opt-in for anything
    else, a server the kit leaves out or a connection with no MCP server they hold a
    credential for, is no row and never answers; Agent Auth isn't read for either."""
    alice = langsmith_users.add("alice")
    monkeypatch.setenv("LMT_KIT_ID", PEOPLE_KIT_ID)
    lmt.people_kit_links = []
    lmt.servers["alice"] = [lmt_server("acme", "Acme", slug="acme-api", connected=True)]
    agent_auth_api.add("notion-api", "Notion API", held_by=(("user", "principal-ls-alice"),))
    for slug in ("acme-api", "notion-api"):
        await PersonSandboxUse(alice.id).set(slug, enabled=True, hosts=[f"api.{slug}.example.com"])

    view = await routes.api_my_connections({"sub": "alice"})

    assert view.connections == []
    private = {"owner_type": "user", "visibility": "private", "owner_user_id": str(alice.id)}
    assert await ThreadConnections.for_sandbox(private) == []
    assert agent_auth_api.requests == []
