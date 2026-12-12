from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncConnection

from openswe.threads import handlers, index, listing, plan_api, summary, workflow_approval_api
from openswe.users.models import User
from tests.support.models import TestModels

pytestmark = pytest.mark.usefixtures("registry_db")


_ADMINS = {"admin"}


@pytest.fixture
def bot_thread(monkeypatch):
    thread = {
        "thread_id": "bot-thread",
        "status": "idle",
        "metadata": {
            "source": "slack",
            "visibility": "public",
            "owner_type": "system",
            "trigger_kind": "slack_bot",
            "triggering_bot": "T123:B123",
            "sandbox_id": "sbx",
            "source_context": {
                "slack_thread": {
                    "team_id": "T123",
                    "triggering_bot_id": "B123",
                    "triggering_user_name": "Release bot",
                }
            },
        },
    }
    client = SimpleNamespace(
        threads=SimpleNamespace(get=AsyncMock(return_value=thread), update=AsyncMock()),
        runs=SimpleNamespace(cancel_many=AsyncMock(), list=AsyncMock(return_value=[])),
    )
    for module in (handlers, listing):
        monkeypatch.setattr(module, "langgraph_client", lambda: client)
    for module in (plan_api, workflow_approval_api):
        monkeypatch.setattr(
            module, "fetch_thread_metadata", AsyncMock(return_value=thread["metadata"])
        )
    monkeypatch.setattr(summary, "is_admin", lambda email, login=None: login in _ADMINS)
    monkeypatch.setattr(
        "openswe.dashboard.admin.is_admin", lambda email, login=None: login in _ADMINS
    )
    return thread, client


def test_bot_thread_is_readable_and_still_promptable_from_slack(bot_thread):
    metadata = bot_thread[0]["metadata"]
    assert summary.thread_is_readable(metadata, "bob")
    # Slack and GitHub webhooks share this check; only the dashboard is read-only.
    assert summary.thread_is_promptable(metadata, "bob")
    with pytest.raises(HTTPException) as exc:
        summary._assert_thread_promptable(metadata, "bob")
    assert exc.value.status_code == 403
    assert exc.value.detail == summary.BOT_THREAD_READ_ONLY


@pytest.mark.parametrize("login", ["bob", "admin"])
async def test_dashboard_cannot_steer_a_bot_thread(bot_thread, login, monkeypatch):
    _, client = bot_thread
    session = {"sub": login}
    operations = [
        lambda: handlers.get_dashboard_terminal_sandbox("bot-thread", login),
        lambda: handlers.delete_dashboard_thread("bot-thread", login),
        lambda: plan_api.post_plan_comment(
            "bot-thread", plan_api.CommentBody(body="comment"), session
        ),
        lambda: plan_api.update_plan(
            "bot-thread", plan_api.PlanUpdate(html="<p>edit</p>"), session
        ),
    ]
    for operation in operations:
        with pytest.raises(HTTPException) as exc:
            await operation()
        assert exc.value.status_code == 403
    client.threads.update.assert_not_awaited()
    client.runs.cancel_many.assert_not_awaited()

    monkeypatch.setattr(handlers, "_thread_summary", AsyncMock(return_value={}))
    await handlers.cancel_dashboard_thread("bot-thread", login)
    assert client.threads.update.await_args.kwargs["metadata"]["latest_run_status"] == "interrupted"


@pytest.mark.parametrize("approved", [True, False])
@pytest.mark.parametrize("login", ["bob", "admin"])
async def test_only_admin_decides_bot_thread_workflow_push(
    bot_thread, monkeypatch, login, approved
):
    decide = AsyncMock(return_value=({}, True))
    resume = AsyncMock()
    monkeypatch.setattr(workflow_approval_api, "decide_workflow_push_approval", decide)
    monkeypatch.setattr(workflow_approval_api, "dispatch_agent_run", resume)
    operation = (
        workflow_approval_api.approve_workflow_push
        if approved
        else workflow_approval_api.reject_workflow_push
    )
    if login != "admin":
        with pytest.raises(HTTPException) as exc:
            await operation("bot-thread", "fp", {"sub": login})
        assert exc.value.status_code == 403
        decide.assert_not_awaited()
        resume.assert_not_awaited()
        return

    result = await operation("bot-thread", "fp", {"sub": login, "email": "admin@example.com"})
    assert result == {"status": "approved" if approved else "rejected", "fingerprint": "fp"}
    decide.assert_awaited_once_with("bot-thread", "fp", approved=approved, actor=login)
    if approved:
        assert resume.await_args.args[0] == "bot-thread"
        config = resume.await_args.args[2]
        assert config["github_login"] is None
        assert config["user_email"] is None
        assert config["source"] == "slack"
        assert config["slack_thread"]["triggering_bot_id"] == "B123"
        assert resume.await_args.kwargs["context"] == {
            "sender_id": "system:workflow-push-approval",
            "surface": "automation",
            "kind": "system",
        }
    else:
        resume.assert_not_awaited()


@pytest.mark.parametrize(
    ("route", "selection", "expected"),
    [
        ("fast", None, "auto"),
        ("balanced", "explicit", "auto"),
        ("performance", None, "auto"),
        ("default", "explicit", "explicit"),
        (None, "explicit", "explicit"),
        (None, "auto", "auto"),
        ("default", None, "auto"),
        (None, None, "auto"),
    ],
)
async def test_summary_reports_effective_model_selection(
    bot_thread, monkeypatch, route, selection, expected
):
    monkeypatch.setattr(summary, "get_langsmith_trace_url", AsyncMock(return_value=None))
    thread = bot_thread[0]
    thread["metadata"].update(
        model=TestModels.DEFAULT,
        effort="high",
        model_route=route,
        model_selection=selection,
    )
    result = await summary._thread_summary(thread)
    assert result["modelSelection"] == expected
    assert result["model"] == TestModels.DEFAULT


async def test_summary_names_the_starting_bot(bot_thread, monkeypatch):
    monkeypatch.setattr(summary, "get_langsmith_trace_url", AsyncMock(return_value=None))
    result = await summary._thread_summary(bot_thread[0])
    assert result["triggerKind"] == "slack_bot"
    assert result["triggeringBot"] == {"key": "T123:B123", "name": "Release bot"}
    other = {**bot_thread[0], "metadata": {"source": "slack", "trigger_kind": "user"}}
    assert (await summary._thread_summary(other))["triggeringBot"] is None


async def test_bot_scope_lists_bot_threads_for_any_user(bot_thread, monkeypatch):
    thread, _ = bot_thread
    await index.create("bot-thread", runtime="mda", metadata=thread["metadata"])
    await index.create("person-thread", runtime="mda", metadata={"source": "slack"})
    await index.create(
        "other-bot-thread",
        runtime="mda",
        metadata={**thread["metadata"], "triggering_bot": "T123:B999"},
    )
    searches: list[index.ThreadSearch] = []
    search = listing.THREADS.search

    async def record(
        query: index.ThreadSearch, *, conn: AsyncConnection | None = None
    ) -> list[index.IndexedThread]:
        searches.append(query)
        return await search(query, conn=conn)

    monkeypatch.setattr(listing.THREADS, "search", record)
    monkeypatch.setattr(
        listing,
        "_summarize_threads",
        AsyncMock(
            side_effect=lambda _client, threads, **_: [{"id": t["thread_id"]} for t in threads]
        ),
    )
    page = await listing.list_dashboard_threads_page("bob", scope="bot")
    assert [query.metadata for query in searches] == [{"trigger_kind": "slack_bot"}]
    assert {item["id"] for item in page["items"]} == {"bot-thread", "other-bot-thread"}

    searches.clear()
    page = await listing.list_dashboard_threads_page("bob", scope="bot", bot="T123:B123")
    assert [query.metadata for query in searches] == [
        {"trigger_kind": "slack_bot", "triggering_bot": "T123:B123"}
    ]
    assert [item["id"] for item in page["items"]] == ["bot-thread"]


async def test_owned_automation_scope_searches_only_the_viewers_runs(monkeypatch):
    monkeypatch.setenv("ALLOWED_GITHUB_USERS", "alice,bob")
    monkeypatch.setenv("ALLOWED_GITHUB_ORGS", "")
    alice = await User.sign_in("github", "1", login="alice")
    bob = await User.sign_in("github", "2", login="bob")
    for owner in (alice, bob):
        await index.create(
            f"{owner.github_login}-run",
            runtime="mda",
            metadata={
                "source": "schedule",
                "thread_category": "automation",
                "owner_type": "user",
                "owner_user_id": str(owner.id),
                "owner_login": owner.github_login,
            },
        )
    searches: list[index.ThreadSearch] = []
    search = listing.THREADS.search

    async def record(
        query: index.ThreadSearch, *, conn: AsyncConnection | None = None
    ) -> list[index.IndexedThread]:
        searches.append(query)
        return await search(query, conn=conn)

    monkeypatch.setattr(listing.THREADS, "search", record)
    monkeypatch.setattr(
        listing,
        "_summarize_threads",
        AsyncMock(
            side_effect=lambda _client, threads, **_: [{"id": t["thread_id"]} for t in threads]
        ),
    )

    page = await listing.list_dashboard_threads_page("alice", scope="automation", owned=True)

    assert [item["id"] for item in page["items"]] == ["alice-run"]
    assert all(query.metadata["owner_user_id"] == str(alice.id) for query in searches)
