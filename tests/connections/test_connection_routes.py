from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import BackgroundTasks, HTTPException
from starlette.routing import Match

from openswe.connections import live, routes
from openswe.connections.hosts import HostPattern
from openswe.connections.live import LiveSandboxes
from openswe.connections.routes import SandboxToggle
from openswe.connections.sandbox_use import BotSandboxUse, PersonSandboxUse
from openswe.connections.views import ConnectionRows
from openswe.dashboard.deps import admin_session
from tests.conftest import LangSmithUsers
from tests.connections.test_views import lmt_server

PERSONAL = {"owner_type": "user", "visibility": "private", "owner_login": "alice"}


def acme(server_id="acme", name="Acme", slug="acme-1"):
    """A connected custom server whose upstream LMT shows."""
    item = lmt_server(server_id, name, slug=slug, connected=True)
    item["upstream_url"] = f"https://mcp.{server_id}.example.com/mcp"
    return item


def thread(thread_id, sandbox_id, *, metadata=None, age=0):
    return SimpleNamespace(
        thread_id=thread_id,
        metadata={"sandbox_id": sandbox_id, **(metadata or {})},
        updated_at=datetime.now(UTC) - timedelta(seconds=age),
    )


@pytest.fixture
def refreshed(monkeypatch):
    refresh = AsyncMock()
    monkeypatch.setattr(live, "refresh_sandbox_identity", refresh)
    return refresh


@pytest.mark.asyncio
async def test_turning_off_reapplies_owner_sandboxes(
    lmt, registry_db, user_records, monkeypatch, refreshed, langsmith_users: LangSmithUsers
):
    """The session person's opt-ins are kept by their id, and turning one off rewrites the
    sandboxes of the private threads that pin them by id."""
    alice = langsmith_users.add("alice")
    lmt.servers["alice"] = [lmt_server("gmail", "Gmail", slug="langsmith-google", connected=True)]
    search = AsyncMock(
        return_value=[
            thread("t1", "sb-1", metadata=PERSONAL),
            thread("t2", "sb-1", metadata=PERSONAL),
            thread("t3", "sb-2", metadata={"owner_login": "alice"}),
            thread("t4", "sb-3", metadata=PERSONAL),
        ]
    )
    monkeypatch.setattr(live.THREADS, "search", search)
    session = {"sub": "alice"}

    on = await routes.api_set_my_connection_sandbox(
        "langsmith-google", SandboxToggle(enabled=True), BackgroundTasks(), session
    )
    assert on.sandbox and on.sandbox.enabled and on.sandbox.builtin
    tasks = BackgroundTasks()
    off = await routes.api_set_my_connection_sandbox(
        "langsmith-google", SandboxToggle(enabled=False), tasks, session
    )
    assert off.sandbox and not off.sandbox.enabled
    await tasks()

    assert [call.args[0] for call in refreshed.await_args_list] == ["t1", "t4"]
    assert search.await_args.args[0].metadata == {"owner_user_id": str(alice.id)}
    assert {person for _, person, _ in user_records.items} == {f"user:{alice.id}"}

    await PersonSandboxUse(alice.id).set("langsmith-linkedin", enabled=True, hosts=None)
    stale = BackgroundTasks()
    assert (
        await routes.api_set_my_connection_sandbox(
            "langsmith-linkedin", SandboxToggle(enabled=False), stale, session
        )
        is None
    )
    assert "langsmith-linkedin" not in await PersonSandboxUse(alice.id).enabled()
    assert len(stale.tasks) == 1


@pytest.mark.asyncio
async def test_admin_turns_a_bot_connection_on_and_off(lmt, registry_db, monkeypatch):
    """An admin's toggle on the bot's page is kept in the bot's store, and turning it off
    has the shared threads' live sandboxes forget it."""
    lmt.servers["bot"] = [lmt_server("gmail", "Gmail", slug="langsmith-google", connected=True)]
    lmt.bot_kit_links = [{"server_id": "gmail", "tool_name": "gmail_send"}]
    reapply = AsyncMock(return_value=1)
    monkeypatch.setattr(LiveSandboxes, "reapply_shared", reapply)
    session = {"sub": "alice"}

    on_tasks = BackgroundTasks()
    on = await routes.api_set_bot_connection_sandbox(
        "langsmith-google", SandboxToggle(enabled=True), on_tasks, session
    )

    assert on is not None and on.sandbox is not None and on.sandbox.enabled
    assert list(await BotSandboxUse().enabled()) == ["langsmith-google"]
    assert on_tasks.tasks == []
    off_tasks = BackgroundTasks()
    await routes.api_set_bot_connection_sandbox(
        "langsmith-google", SandboxToggle(enabled=False), off_tasks, session
    )
    await off_tasks()
    assert await BotSandboxUse().enabled() == {}
    reapply.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_shared_reapply_skips_private_and_idle_threads(monkeypatch, refreshed):
    monkeypatch.setattr(
        live.THREADS,
        "search",
        AsyncMock(
            return_value=[
                thread("t1", "sb-1"),
                thread("t2", "sb-2", metadata=PERSONAL),
                thread("t3", "sb-3", age=24 * 3600),
            ]
        ),
    )

    assert await LiveSandboxes.reapply_shared() == 1
    assert [call.args[0] for call in refreshed.await_args_list] == ["t1"]


@pytest.mark.asyncio
async def test_toggle_refuses_ineligible_connection(
    lmt, registry_db, user_records, langsmith_users: LangSmithUsers
):
    alice = langsmith_users.add("alice")
    lmt.servers["alice"] = [
        acme("a", "A"),
        lmt_server("b", "B", slug="langsmith-google", connected=True),
        lmt_server("notion", "Notion", slug="mt-notion", connected=True),
        lmt_server("hidden", "Hidden", slug="acme-hidden", connected=True),
    ]
    session = {"sub": "alice"}

    async def put(slug, **body):
        return await routes.api_set_my_connection_sandbox(
            slug, SandboxToggle(**body), BackgroundTasks(), session
        )

    for slug, body, status, detail in [
        ("acme-1", {}, 400, "Pick the hosts it may answer for"),
        (
            "mt-notion",
            {"hosts": ["api.notion.com"]},
            400,
            "Its sign-in only works for its MCP server",
        ),
        # LMT lists its server without a URL, so it could never answer: don't let it look on.
        ("acme-hidden", {"hosts": ["api.hidden.example.com"]}, 400, "doesn't show where Hidden"),
        ("nope", {}, 404, "Unknown connection"),
    ]:
        with pytest.raises(HTTPException) as refused:
            await put(slug, enabled=True, **body)
        assert refused.value.status_code == status
        assert detail in refused.value.detail

    await PersonSandboxUse(alice.id).set("acme-1", enabled=True, hosts=["api.example.com"])
    page = await routes.api_my_connections(session)
    assert [r.sandbox.hosts for r in page.connections if r.slug == "acme-1" and r.sandbox] == [
        ["api.example.com"]
    ]
    assert {r.slug: r.sandbox.enabled for r in page.connections if r.sandbox} == {
        "acme-1": True,
        "langsmith-google": False,
        "mt-notion": False,
        "acme-hidden": False,
    }


def test_admin_toggle_requires_admin():
    with pytest.raises(HTTPException) as denied:
        admin_session({"sub": "mallory"})
    assert denied.value.status_code == 403


@pytest.mark.asyncio
async def test_toggle_refuses_a_bad_host(
    lmt, registry_db, user_records, langsmith_users: LangSmithUsers, agent_auth_api
):
    """Every host is checked before it is stored: a malformed one, one that matches or
    covers a host GitHub or the connection's own MCP server answers, any custom host on a
    built-in, more than 20, and one outside the origins Agent Auth binds the connection's
    OAuth provider to, is a 422."""
    langsmith_users.add("alice")
    lmt.servers["alice"] = [
        acme(),
        lmt_server("gmail", "Gmail", slug="langsmith-google", connected=True),
    ]
    agent_auth_api.add("acme-1", "Acme", origins=("https://*.acme.example.com",))
    too_many = [f"h{i}.acme.example.com" for i in range(21)]

    for slug, hosts, message in [
        ("acme-1", ["https://api.acme.example.com/v1"], "give a hostname, not a URL"),
        ("acme-1", ["api.github.com"], "api.github.com"),
        ("acme-1", ["uploads.github.com"], "*.github.com"),
        ("acme-1", ["MCP.acme.example.com"], "mcp.acme.example.com"),
        ("acme-1", ["*.acme.example.com"], "mcp.acme.example.com"),
        ("langsmith-google", ["api.example.com"], "built-in hosts"),
        ("acme-1", too_many, "at most 20 hosts"),
        ("acme-1", ["api.other.example.com"], "outside the HTTPS origins Agent Auth allows"),
    ]:
        with pytest.raises(HTTPException) as refused:
            await routes.api_set_my_connection_sandbox(
                slug, SandboxToggle(enabled=True, hosts=hosts), BackgroundTasks(), {"sub": "alice"}
            )
        assert refused.value.status_code == 422
        assert message in refused.value.detail

    on = await routes.api_set_my_connection_sandbox(
        "acme-1",
        SandboxToggle(enabled=True, hosts=["API.acme.example.com", "*.files.acme.example.com"]),
        BackgroundTasks(),
        {"sub": "alice"},
    )
    assert on is not None and on.sandbox is not None
    assert on.sandbox.hosts == ["api.acme.example.com", "*.files.acme.example.com"]


@pytest.mark.asyncio
async def test_dropping_a_host_reapplies_live_sandboxes(
    lmt, registry_db, user_records, monkeypatch, langsmith_users: LangSmithUsers
):
    """A live sandbox must forget a host its connection no longer answers, as it does a
    connection turned off; adding hosts waits for the next run, as turning one on does."""
    alice = langsmith_users.add("alice")
    lmt.servers["alice"] = [acme()]
    reapply = AsyncMock(return_value=1)
    monkeypatch.setattr(LiveSandboxes, "reapply_personal", reapply)

    async def put(*hosts):
        tasks = BackgroundTasks()
        await routes.api_set_my_connection_sandbox(
            "acme-1", SandboxToggle(enabled=True, hosts=list(hosts)), tasks, {"sub": "alice"}
        )
        await tasks()

    await put("a.example.com")
    await put("a.example.com", "b.example.com")
    reapply.assert_not_awaited()
    await put("b.example.com")

    reapply.assert_awaited_once_with(alice.id)
    assert await PersonSandboxUse(alice.id).enabled() == {"acme-1": ["b.example.com"]}


@pytest.mark.asyncio
async def test_toggle_refuses_hosts_whose_origin_is_not_default_https(
    lmt, registry_db, user_records, langsmith_users: LangSmithUsers, agent_auth_api
):
    """The callback reads a token for ``https://<host>`` and Agent Auth matches whole
    origins, so a host Agent Auth allows only on ``http`` or another port can't be picked,
    and isn't suggested."""
    langsmith_users.add("alice")
    lmt.servers["alice"] = [acme()]
    agent_auth_api.add(
        "acme-1",
        "Acme",
        origins=("https://alt.acme.example.com:8443", "http://plain.acme.example.com"),
    )

    for hosts in (["alt.acme.example.com"], ["plain.acme.example.com"]):
        with pytest.raises(HTTPException) as refused:
            await routes.api_set_my_connection_sandbox(
                "acme-1",
                SandboxToggle(enabled=True, hosts=hosts),
                BackgroundTasks(),
                {"sub": "alice"},
            )
        assert refused.value.status_code == 422
        assert "no HTTPS origin on the default port" in refused.value.detail

    assert ConnectionRows.origin_hosts(
        [
            "https://api.acme.example.com",
            "https://api.acme.example.com:443",
            "https://alt.acme.example.com:8443",
            "http://plain.acme.example.com",
        ]
    ) == [HostPattern.parse("api.acme.example.com")]


@pytest.mark.parametrize(
    "path", ["/my-connections/team/notion/sandbox", "/admin/bot-connections/team/notion/sandbox"]
)
def test_sandbox_routes_take_slash_separated_slugs(path):
    """Agent Auth allows ``/``-separated connection slugs, and the router matches the
    decoded path, so the slug must take the rest of the path up to ``/sandbox``."""
    scope = {"type": "http", "path": path, "method": "PUT"}
    params = [
        child["path_params"]
        for route in routes.router.routes
        for match, child in [route.matches(scope)]
        if match is Match.FULL
    ]
    assert params == [{"slug": "team/notion"}]
