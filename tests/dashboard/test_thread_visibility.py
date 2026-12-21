import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid7

import httpx
import httpx2
import pytest
from fastapi import HTTPException
from langgraph_sdk.errors import NotFoundError

from openswe.input_messages import human_input, system_input
from openswe.sandboxes.browsers import ThreadBrowser
from openswe.schedules import store as schedules
from openswe.threads import (
    access,
    handlers,
    listing,
    plan_api,
    runtimes,
    store,
    summary,
    workflow_approval_api,
)
from openswe.tools import threads as tools
from openswe.ui_invalidations.topics import Topic
from openswe.users import User
from openswe.utils.dashboard_handoff import PassageReply, dashboard_input_context
from openswe.utils.json_types import ThreadLike
from tests.conftest import LangSmithUsers, serve_threads_from

_ADMINS = {"admin", "admin@example.com"}


@pytest.fixture(params=["dashboard", "web"])
def private_thread(monkeypatch, request):
    thread = {
        "thread_id": "private-thread",
        "status": "idle",
        "metadata": {
            "source": request.param,
            "visibility": "private",
            "owner_login": "alice",
            "participant_logins": {"alice": True, "bob": True},
        },
    }
    client = SimpleNamespace(
        threads=SimpleNamespace(
            get=AsyncMock(return_value=thread),
            update=AsyncMock(),
            create=AsyncMock(),
            get_state=AsyncMock(return_value={"values": {}}),
            update_state=AsyncMock(),
        ),
        runs=SimpleNamespace(cancel_many=AsyncMock(), list=AsyncMock(return_value=[])),
    )
    for module in (handlers, listing, tools):
        monkeypatch.setattr(module, "langgraph_client", lambda: client)
    serve_threads_from(monkeypatch, client.threads.get)
    monkeypatch.setattr(store.THREADS, "state_of", client.threads.get_state)
    monkeypatch.setattr(
        handlers, "_thread_summary", AsyncMock(side_effect=lambda t, **_: t["metadata"])
    )
    monkeypatch.setattr(
        summary,
        "is_admin",
        lambda email, login=None: bool({email, login} & _ADMINS),
    )
    return thread, client


async def test_langsmith_identity_is_private_owner_only_and_cannot_inherit_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from uuid import uuid7

    from openswe.run_config import RunConfig
    from openswe.threads.principals import Principal
    from openswe.tools.admin_gate import actor_is_admin

    subject = f"user:{uuid7()}"
    monkeypatch.setenv("CONFIGURED_ADMINS", "admin@example.com")
    metadata = {
        "source": "dashboard",
        "visibility": "private",
        "owner_login": subject,
    }
    assert summary.thread_is_readable(metadata, subject)
    assert summary.thread_is_promptable(metadata, subject)
    assert not summary.thread_is_readable(metadata, f"user:{uuid7()}", "admin@example.com")
    shared = {**metadata, "visibility": "public"}
    assert summary.thread_is_readable(shared, subject)
    assert summary.thread_is_promptable(shared, subject)
    assert not summary.thread_is_readable(shared, f"user:{uuid7()}")
    public_slack = {**metadata, "source": "slack", "visibility": "public"}
    assert summary.thread_is_readable(public_slack, subject)
    assert summary.thread_is_promptable(public_slack, subject)
    assert not summary.thread_is_readable(
        {**public_slack, "visibility": "private"}, f"user:{uuid7()}"
    )
    assert not Principal.of_login(subject, "admin@example.com").admin
    assert not await actor_is_admin(RunConfig(github_linked=False, user_email="admin@example.com"))
    with pytest.raises(HTTPException) as rejected:
        await handlers.get_dashboard_pull_request_checks(
            [{"repo_full_name": "private/repo", "number": 1}], subject
        )
    assert rejected.value.status_code == 403


def test_private_readable_by_owner_and_admin_but_promptable_by_owner_only(private_thread):
    thread, _ = private_thread
    metadata = thread["metadata"]
    assert summary.thread_is_readable(metadata, "ALICE")
    assert summary.thread_is_readable(metadata, "admin")
    assert summary.thread_is_readable(metadata, "someone", "admin@example.com")
    assert not summary.thread_is_readable(metadata, "bob")
    assert not summary.thread_is_readable(metadata, None)
    assert summary.thread_is_promptable(metadata, "alice")
    assert not summary.thread_is_promptable(metadata, "admin")
    assert summary.thread_is_readable({"source": "dashboard"}, "bob")
    assert summary.thread_is_promptable({"source": "dashboard"}, "bob")


def test_historical_mirrored_session_stays_private_and_read_only(private_thread):
    thread, _ = private_thread
    metadata = {**thread["metadata"], "source": "claude_code"}
    assert summary.thread_is_readable(metadata, "alice")
    assert summary.thread_is_readable(metadata, "admin")
    assert not summary.thread_is_readable(metadata, "bob")
    for login in ("alice", "admin", "bob"):
        assert not summary.thread_is_promptable(metadata, login)


@pytest.mark.parametrize("github_linked", [True, False])
async def test_personal_automation_owner_can_reply_after_automation_is_deleted(
    monkeypatch: pytest.MonkeyPatch, langsmith_users: LangSmithUsers, github_linked: bool
) -> None:
    owner = langsmith_users.add("alice" if github_linked else "user:owner")
    langsmith_users.add("bob")
    login = owner.github_login or f"user:{owner.id}"
    metadata = {
        "source": "schedule",
        "thread_category": "automation",
        "schedule_id": str(uuid7()),
        "owner_type": "user",
        "visibility": "private",
        "owner_login": login,
        "owner_user_id": str(owner.id),
        "automation_creator_user_id": str(owner.id),
    }
    monkeypatch.setattr(schedules, "get_agent_schedule", AsyncMock(return_value=None))
    assert summary.thread_is_readable(metadata, login)
    assert not summary.thread_is_readable(metadata, "bob")
    await summary.assert_thread_postable(metadata, login)
    with pytest.raises(HTTPException) as denied:
        await summary.assert_thread_postable(metadata, "bob")
    assert denied.value.status_code == 404


@pytest.mark.parametrize(
    ("case", "allowed"),
    [
        ("legacy", True),
        ("snapshot", True),
        ("deleted", False),
        ("creator_mismatch", False),
        ("malformed_snapshot", False),
        ("deleted_owner", False),
        ("system", False),
    ],
)
async def test_automation_replies_resolve_ownership_without_reassigning_orphans(
    monkeypatch: pytest.MonkeyPatch, langsmith_users: LangSmithUsers, case: str, allowed: bool
) -> None:
    owner = langsmith_users.add("alice")
    other = langsmith_users.add("bob")
    langsmith_users.add("admin")
    monkeypatch.setenv("CONFIGURED_ADMINS", "admin")
    metadata: dict[str, object] = {
        "source": "schedule",
        "thread_category": "automation",
        "schedule_id": str(uuid7()),
        "created_by": "alice",
        "visibility": "public",
    }
    record: dict[str, object] | None = {
        "created_by": "alice",
        "created_by_user_id": str(owner.id),
    }
    if case == "snapshot":
        metadata["automation_creator_user_id"] = str(owner.id)
        record = None
    elif case == "deleted":
        record = None
    elif case == "creator_mismatch":
        record["created_by_user_id"] = str(other.id)
    elif case == "malformed_snapshot":
        metadata["automation_creator_user_id"] = "not-a-user-id"
    elif case == "deleted_owner":
        metadata["automation_creator_user_id"] = str(uuid7())
        monkeypatch.setattr(User, "get", AsyncMock(return_value=None))
    elif case == "system":
        metadata["automation_system"] = True
        metadata["automation_creator_user_id"] = str(owner.id)
    monkeypatch.setattr(schedules, "get_agent_schedule", AsyncMock(return_value=record))

    if allowed:
        await summary.assert_thread_postable(metadata, "alice")
    else:
        with pytest.raises(HTTPException) as denied:
            await summary.assert_thread_postable(metadata, "alice")
        assert denied.value.status_code == 403
    with pytest.raises(HTTPException) as denied:
        await summary.assert_thread_postable(metadata, "bob")
    assert denied.value.status_code == 403
    await summary.assert_thread_postable(metadata, "admin")


def test_review_chat_is_hidden_without_hiding_normal_pr_threads():
    metadata = {
        "source": "dashboard",
        "pr_url": "https://github.com/langchain-ai/open-swe/pull/3795",
        "title": "A renamed review chat",
        "review_chat": True,
        "unlisted": False,
    }
    assert not listing._metadata_matches_filters(metadata, resolved=None, source=None, query=None)
    assert summary.thread_is_readable(metadata, "alice")
    assert summary.thread_is_promptable(metadata, "alice")
    metadata["review_chat"] = False
    assert listing._metadata_matches_filters(metadata, resolved=None, source=None, query=None)


@pytest.mark.parametrize(
    ("is_im", "thread_ts", "listed"),
    [(True, "0", False), (True, "123.456", True), (False, "0", True)],
)
async def test_only_concierge_dms_are_unlisted(
    is_im: bool,
    thread_ts: str,
    listed: bool,
    monkeypatch: pytest.MonkeyPatch,
    langsmith_users: LangSmithUsers,
):
    langsmith_users.add("alice")
    metadata = {
        "source": "slack",
        "visibility": "private",
        "owner_login": "alice",
        "source_context": {
            "slack_thread": {
                "channel_id": "D123" if is_im else "C123",
                "thread_ts": thread_ts,
                "channel_context": {"is_im": is_im},
            }
        },
    }
    assert (
        listing._metadata_matches_filters(metadata, resolved=None, source=None, query=None)
        is listed
    )
    assert summary.thread_is_readable(metadata, "alice")
    assert summary.thread_is_promptable(metadata, "alice")
    assert not summary.thread_is_readable(metadata, "bob")
    monkeypatch.setattr(summary, "get_langsmith_trace_url", AsyncMock(return_value=None))
    detail = await summary._thread_summary({"thread_id": "concierge", "metadata": metadata})
    assert detail["concierge"] is (not listed)


@pytest.mark.parametrize(
    "operation",
    [
        handlers.get_dashboard_thread_state,
        handlers.get_dashboard_terminal_sandbox,
        handlers.delete_dashboard_thread,
        handlers.cancel_dashboard_thread,
    ],
)
async def test_private_routes_deny_nonowner_before_side_effects(private_thread, operation):
    _, client = private_thread
    with pytest.raises(HTTPException) as exc:
        await operation("private-thread", "bob")
    assert exc.value.status_code == 404
    client.threads.update.assert_not_awaited()
    client.runs.cancel_many.assert_not_awaited()


async def test_thread_lookup_does_not_disclose_private_existence(private_thread, monkeypatch):
    _, client = private_thread
    monkeypatch.setattr(tools, "_actor", AsyncMock(return_value=tools._Actor("bob", None, "bob")))
    monkeypatch.setattr(
        tools, "get_open_swe_thread_id_from_langsmith", AsyncMock(return_value=None)
    )
    thread_id = "11111111-1111-4111-8111-111111111111"

    denied = await tools.get_thread(thread_id)
    client.threads.get.side_effect = NotFoundError(
        "not found",
        response=httpx.Response(404, request=httpx.Request("GET", "http://test")),
        body=None,
    )
    missing = await tools.get_thread(thread_id)

    assert denied == missing
    assert denied["status_code"] == 404
    assert "not found or inaccessible" in denied["error"]
    assert "may be private" in denied["error"]
    client.threads.get_state.assert_not_awaited()


async def test_admin_can_view_but_not_open_terminal(private_thread):
    thread, _ = private_thread
    thread["metadata"]["sandbox_id"] = "sbx"
    assert await access._readable_thread_metadata("private-thread", login="admin") is not None
    with pytest.raises(HTTPException) as exc:
        await handlers.get_dashboard_terminal_sandbox("private-thread", "admin")
    assert exc.value.status_code == 404
    assert await handlers.get_dashboard_terminal_sandbox("private-thread", "alice") == ("sbx", None)


async def test_admin_can_read_artifact_but_not_mutate(private_thread, monkeypatch):
    thread, _ = private_thread
    for module in (plan_api, workflow_approval_api):
        monkeypatch.setattr(
            module, "fetch_thread_metadata", AsyncMock(return_value=thread["metadata"])
        )
    monkeypatch.setattr(plan_api, "get_plan_content", AsyncMock(return_value={}))
    monkeypatch.setattr(plan_api, "list_plan_comments", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        workflow_approval_api, "get_workflow_push_approvals", AsyncMock(return_value={})
    )
    admin = {"sub": "admin"}
    assert await plan_api.get_plan_comments("private-thread", admin) == {"comments": []}
    await workflow_approval_api.list_workflow_push_approvals("private-thread", admin)
    with pytest.raises(HTTPException) as exc:
        await plan_api.post_plan_comment(
            "private-thread", plan_api.CommentBody(body="comment"), admin
        )
    assert exc.value.status_code == 404
    with pytest.raises(HTTPException) as exc:
        await plan_api.update_plan("private-thread", plan_api.PlanUpdate(html="<p>edit</p>"), admin)
    assert exc.value.status_code == 404
    with pytest.raises(HTTPException) as exc:
        await workflow_approval_api.approve_workflow_push("private-thread", "fp", admin)
    assert exc.value.status_code == 404


@pytest.mark.usefixtures("registry_db")
async def test_private_candidates_filtered_before_pagination(private_thread, monkeypatch):
    thread, client = private_thread
    public = {"thread_id": "public-thread", "metadata": {"source": "dashboard"}}
    threads: list[ThreadLike] = [
        *({**thread, "thread_id": f"private-{i}"} for i in range(2535)),
        public,
    ]

    class Search:
        calls: int = 0
        scanned: int = 0

        async def page(
            self, metadata: object, *, limit: int, offset: int, **kwargs: object
        ) -> list[ThreadLike]:
            self.calls += 1
            self.scanned += len(threads[offset : offset + limit])
            return threads[offset : offset + limit]

    search = Search()
    monkeypatch.setattr(listing, "_search_threads_batch", search.page)
    result = await listing._collect_thread_candidates(
        client, [{}], viewer_login="bob", target_per_search=1
    )
    assert [item["thread_id"] for item in result] == ["public-thread"]
    assert search.calls <= 7
    assert search.scanned == len(threads)
    for viewer in ("alice", "admin"):
        result = await listing._collect_thread_candidates(client, [{}], viewer_login=viewer)
        assert len(result) == len(threads)
    result = await listing._collect_thread_candidates(
        client, [{}], viewer_login="alice", include_private=False
    )
    assert [item["thread_id"] for item in result] == ["public-thread"]

    search.calls = search.scanned = 0
    await listing._collect_thread_candidates(
        client, [{}], viewer_login="alice", target_per_search=1
    )
    assert search.calls == 1
    assert search.scanned == listing._THREADS_SEARCH_PAGE

    monkeypatch.setattr(listing, "_THREADS_PAGE_SCAN_CAP", 2000)
    search.scanned = 0
    result = await listing._collect_thread_candidates(client, [{}], viewer_login="bob")
    assert result == []
    assert search.scanned == 2000


@pytest.mark.usefixtures("registry_db")
@pytest.mark.parametrize(("viewed", "status"), [(False, None), (None, "finished")])
async def test_filtered_hierarchy_bounds_run_summaries(
    monkeypatch: pytest.MonkeyPatch, viewed: bool | None, status: str | None
) -> None:
    threads: list[ThreadLike] = [
        {"thread_id": f"thread-{i}", "metadata": {"source": "dashboard"}} for i in range(1550)
    ]

    class Search:
        summarized: int = 0

        async def page(
            self, metadata: object, *, limit: int, offset: int, **kwargs: object
        ) -> list[ThreadLike]:
            return threads[offset : offset + limit]

        async def summaries(
            self, client: object, batch: list[ThreadLike], **kwargs: object
        ) -> list[dict[str, object]]:
            self.summarized += len(batch)
            return [
                {
                    "id": thread["thread_id"],
                    "viewed": int(str(thread["thread_id"]).split("-")[1]) < 750,
                    "status": (
                        "running"
                        if int(str(thread["thread_id"]).split("-")[1]) < 750
                        else "finished"
                    ),
                }
                for thread in batch
            ]

    search = Search()
    monkeypatch.setattr(listing, "_search_threads_batch", search.page)
    monkeypatch.setattr(listing, "_summarize_threads", search.summaries)
    monkeypatch.setattr(listing, "sidebar_memberships", AsyncMock(return_value={}))
    result = await listing._collect_thread_candidates(
        None, [{}], hierarchy=True, viewed=viewed, status=status, target_per_search=1
    )
    assert {thread["thread_id"] for thread in result} == {f"thread-{i}" for i in range(750, 800)}
    assert search.summarized == 800


@pytest.fixture
async def sharing_store(private_thread, monkeypatch):
    thread, client = private_thread
    original = await store.THREADS.get(thread["thread_id"])
    assert original is not None
    created = None

    async def get(thread_id):
        return original if thread_id == original.thread_id else created

    async def create(thread_id, *, title, metadata, if_exists):
        nonlocal created
        created = original.model_copy(
            update={"thread_id": thread_id, "metadata": {**metadata, "title": title}}
        )
        return created

    async def publish(thread_id, metadata):
        assert created is not None and thread_id == created.thread_id
        return created.model_copy(update={"metadata": {**created.metadata, **metadata}})

    monkeypatch.setattr(store.THREADS, "get", get)
    monkeypatch.setattr(store.THREADS, "create", AsyncMock(side_effect=create))
    monkeypatch.setattr(store.THREADS, "update", AsyncMock(side_effect=publish))
    monkeypatch.setattr(store.THREADS, "delete", AsyncMock())
    monkeypatch.setattr(store.THREADS, "state_of", client.threads.get_state)
    monkeypatch.setattr(
        handlers,
        "RUNTIMES",
        SimpleNamespace(
            runs_on=lambda _runtime, _metadata: SimpleNamespace(
                has_active_run=AsyncMock(return_value=False)
            ),
            mda=SimpleNamespace(seed_messages=AsyncMock()),
        ),
    )
    return original, client


async def test_owner_shares_only_title_and_conversation_text(sharing_store):
    original, client = sharing_store
    original.metadata.update(
        title="Example",
        sandbox_id="sbx",
        user_mount_scope="tenant:owner",
        browser_name="browser",
        admin_thread=True,
        source_context={"private": True},
        repo_owner="acme",
        repo_name="private",
        continued_from_thread_id="other",
        plan="private",
        visibility="private",
    )
    wrote = human_input(
        "Please help",
        {
            "kind": "human",
            "sender_id": "github:alice",
            "surface": "web",
            "data": {"attached_file": {"sandbox_path": "/private/file"}},
        },
    )
    replies = [
        PassageReply(
            source="file",
            file="private.txt",
            before="private before",
            selection="private selection\ncomment: still private",
            after="private after",
            comment="Use <small> batches.\nThen retry.",
        ),
        PassageReply(source="terminal", selection="private output", comment="Check the count."),
        PassageReply(source="file", selection="private selection\rcomment: still private"),
    ]
    reply_only = human_input("", dashboard_input_context("github:alice", None, replies))
    mixed = human_input(
        [{"type": "text", "text": "Thanks."}, {"type": "text", "text": "One more thing."}],
        dashboard_input_context("github:alice", None, replies[:1]),
    )
    system = system_input(
        "Private reminder", {"kind": "system", "sender_id": "system:reminder", "surface": "web"}
    )
    client.threads.get_state.return_value = {
        "values": {
            "messages": [
                {**wrote, "type": "human"},
                {**reply_only, "type": "human"},
                {**mixed, "type": "human"},
                {**system, "type": "human"},
                {"type": "human", "content": "<dynamic-context>private prompt</dynamic-context>"},
                {
                    "type": "ai",
                    "content": [
                        {"type": "thinking", "text": "private reasoning"},
                        {"type": "text", "text": "Here is an answer"},
                        {"type": "image", "url": "private picture"},
                    ],
                    "tool_calls": [{"name": "private tool"}],
                },
                {"type": "tool", "content": "private output"},
            ]
        }
    }
    shared = await handlers.share_thread("private-thread", "ALICE")

    assert summary.thread_is_readable(shared, "bob")
    assert shared["visibility"] == "public"
    assert shared["title"] == "Example"
    assert shared["owner_login"] == "ALICE"
    for key in (
        "sandbox_id",
        "browser_name",
        "admin_thread",
        "source_context",
        "repo_owner",
        "repo_name",
        "continued_from_thread_id",
        "plan",
    ):
        assert key not in shared
    copy_id = store.THREADS.create.await_args.args[0]
    assert copy_id != original.thread_id
    assert store.THREADS.create.await_args.kwargs["metadata"]["visibility"] == "private"
    assert "user_mount_scope" not in store.THREADS.create.await_args.kwargs["metadata"]
    handlers.RUNTIMES.mda.seed_messages.assert_awaited_once_with(
        copy_id,
        [
            {"type": "human", "content": "Please help"},
            {"type": "human", "content": "Use <small> batches.\nThen retry.\n\nCheck the count."},
            {
                "type": "human",
                "content": "Thanks.\n\nOne more thing.\n\nUse <small> batches.\nThen retry.",
            },
            {"type": "ai", "content": "Here is an answer"},
        ],
    )
    store.THREADS.update.assert_awaited_once_with(
        copy_id, {"visibility": "public", "unlisted": False}
    )
    assert original.metadata["visibility"] == "private"
    assert original.metadata["sandbox_id"] == "sbx"
    assert original.metadata["browser_name"] == "browser"
    client.threads.update.assert_not_awaited()


async def test_langsmith_only_owner_cannot_publish_unreadable_copy(sharing_store):
    original, _ = sharing_store
    subject = f"user:{uuid7()}"
    original.metadata["owner_login"] = subject

    with pytest.raises(HTTPException) as exc:
        await handlers.share_thread(original.thread_id, subject)

    assert exc.value.status_code == 403
    assert exc.value.detail == "Connect GitHub to share transcripts."
    store.THREADS.create.assert_not_awaited()
    assert original.metadata["visibility"] == "private"


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_failed_copy_never_publishes(sharing_store, error):
    original, client = sharing_store
    client.threads.get_state.return_value = {
        "values": {"messages": [{"type": "human", "content": "hi"}]}
    }
    handlers.RUNTIMES.mda.seed_messages.side_effect = error
    with pytest.raises(HTTPException if error is RuntimeError else error):
        await handlers.share_thread("private-thread", "alice")
    store.THREADS.update.assert_not_awaited()
    store.THREADS.delete.assert_awaited_once()
    deleted = store.THREADS.delete.await_args.args[0]
    assert deleted.thread_id != original.thread_id
    assert deleted.metadata["visibility"] == "private"


async def test_a_run_starting_never_undoes_a_browse(private_thread, monkeypatch):
    from openswe.threads.store import THREADS

    updated = AsyncMock()
    monkeypatch.setattr(THREADS, "update", updated)
    monkeypatch.setattr(Topic.THREAD_BROWSERS, "invalidate", AsyncMock())

    await ThreadBrowser(browser="browser-1", opened=False).report("private-thread")
    assert updated.call_args.args == ("private-thread", {"browser_name": "browser-1"})

    await ThreadBrowser(browser="browser-1", opened=True).report("private-thread")
    assert updated.call_args.args == (
        "private-thread",
        {"browser_name": "browser-1", "browser_opened": True},
    )


@pytest.mark.parametrize("login", ["bob", "admin"])
async def test_only_owner_can_publish_even_when_admin_can_read(private_thread, login):
    _, client = private_thread
    with pytest.raises(HTTPException):
        await handlers.share_thread("private-thread", login)
    client.threads.update.assert_not_awaited()


async def test_publish_refuses_live_runs(private_thread, monkeypatch):
    _, client = private_thread
    monkeypatch.setattr(
        store.RUNTIMES,
        "runs_on",
        lambda _runtime, _metadata: SimpleNamespace(has_active_run=AsyncMock(return_value=True)),
    )
    with pytest.raises(HTTPException) as exc:
        await handlers.share_thread("private-thread", "alice")
    assert exc.value.status_code == 409
    client.threads.update.assert_not_awaited()


async def test_continue_privately_copies_transcript_and_drops_linkage(private_thread):
    thread, client = private_thread
    thread["metadata"] = {
        "source": "slack",
        "origin": "slack",
        "title": "Fix the flaky build",
        "model": "gpt",
        "sandbox_id": "sbx",
        "latest_run_id": "run-1",
        "latest_run_status": "success",
        "source_context": {"slack_thread": {"channel_id": "C1", "thread_ts": "1.0"}},
        "participant_logins": {"alice": True, "bob": True},
        "repo_owner": "acme",
        "repo_name": "app",
    }
    client.threads.get_state.return_value = {
        "values": {
            "messages": [
                {"type": "human", "content": "hi", "additional_kwargs": {"x": 1}},
                {"type": "ai", "content": "hello"},
            ]
        }
    }
    await handlers.continue_thread_privately("private-thread", "Bob", email="bob@x")

    metadata = client.threads.create.call_args.kwargs["metadata"]
    assert metadata["visibility"] == "private"
    assert metadata["owner_type"] == "user"
    assert metadata["owner_login"] == "Bob"
    assert metadata["source"] == metadata["origin"] == "dashboard"
    assert metadata["continued_from_thread_id"] == "private-thread"
    assert metadata["title"] == "Fix the flaky build"
    assert metadata["repo_owner"] == "acme"
    assert metadata["participant_logins"] == {"bob": True}
    assert metadata["graph_id"] == "agent"
    for key in ("source_context", "sandbox_id", "latest_run_id", "latest_run_status"):
        assert key not in metadata
    state_call, _ = client.threads.update_state.await_args_list
    assert state_call.args[0] == client.threads.create.call_args.kwargs["thread_id"]
    copied = state_call.kwargs["values"]["messages"]
    assert [m["content"] for m in copied] == ["hi", "hello"]
    assert all(
        m["additional_kwargs"]["collaborative_origin_thread_id"] == "private-thread" for m in copied
    )
    assert copied[0]["additional_kwargs"]["x"] == 1


@pytest.fixture
def _on_an_agent_server(monkeypatch) -> None:
    """MDA runs on an Agent Server, which serves the thread's offloaded images itself."""
    monkeypatch.setattr(
        runtimes.Runtimes,
        "mda_runtime",
        property(lambda _self: runtimes.MdaRuntime("http://mda.test", sandbox=False)),
    )


@pytest.mark.usefixtures("_on_an_agent_server")
async def test_continue_privately_inlines_images_mda_offloaded(
    private_thread, registry_db, monkeypatch
):
    thread, client = private_thread
    thread["metadata"]["visibility"] = "public"
    served, gone = "c" * 64, "d" * 64

    async def blob_of(_thread: object, digest: str) -> tuple[bytes, str] | None:
        return (b"\x89PNG", "image/png") if digest == served else None

    monkeypatch.setattr(handlers.THREADS, "blob_of", blob_of)
    image = {"type": "image", "mime_type": "image/png"}
    client.threads.get_state.return_value = {
        "values": {
            "messages": [
                {
                    "type": "tool",
                    "content": [
                        {**image, "extras": {"deepagents_blob": served}},
                        {**image, "extras": {"deepagents_blob": served, "note": 1}},
                        {**image, "deepagents_blob": served},
                        {**image, "extras": {"deepagents_blob": gone}},
                    ],
                }
            ]
        }
    }

    await handlers.continue_thread_privately("private-thread", "bob")

    state_call, _ = client.threads.update_state.await_args_list
    # The continuation has no sandbox of its own holding the image, so it carries the bytes.
    # Stubs keep the digest under ``extras``; ones deepagents wrote before 0.7.45 hold it on
    # the block, and the copy reads both.
    assert state_call.kwargs["values"]["messages"][0]["content"] == [
        {**image, "base64": "iVBORw=="},
        {**image, "extras": {"note": 1}, "base64": "iVBORw=="},
        {**image, "base64": "iVBORw=="},
        {**image, "extras": {"deepagents_blob": gone}},
    ]


@pytest.mark.usefixtures("_on_an_agent_server")
async def test_continue_privately_stops_reading_images_once_the_sandbox_times_out(
    private_thread, registry_db, monkeypatch
):
    thread, client = private_thread
    thread["metadata"]["visibility"] = "public"
    monkeypatch.setattr(store, "MDA_BLOB_CONNECTIONS", 1)
    asked: list[str] = []

    async def blob_of(_thread: object, digest: str) -> tuple[bytes, str] | None:
        asked.append(digest)
        raise httpx2.ReadTimeout("the sandbox did not answer")

    monkeypatch.setattr(handlers.THREADS, "blob_of", blob_of)
    images = [{"type": "image", "deepagents_blob": digit * 64} for digit in "abc"]
    client.threads.get_state.return_value = {
        "values": {"messages": [{"type": "tool", "content": images}]}
    }

    await handlers.continue_thread_privately("private-thread", "bob")

    # The first read's timeout says the source sandbox isn't answering, so the copy keeps
    # every digest without waiting out the timeout for each.
    assert asked == ["a" * 64]
    state_call, _ = client.threads.update_state.await_args_list
    assert state_call.kwargs["values"]["messages"][0]["content"] == images


async def test_continue_privately_rolls_back_when_copy_fails(private_thread):
    thread, client = private_thread
    thread["metadata"]["visibility"] = "public"
    client.threads.get_state.return_value = {"values": {"messages": [{"type": "human"}]}}
    client.threads.update_state.side_effect = RuntimeError("boom")
    client.threads.delete = AsyncMock()
    with pytest.raises(HTTPException) as exc:
        await handlers.continue_thread_privately("private-thread", "bob")
    assert exc.value.status_code == 502
    client.threads.delete.assert_awaited_once()


async def test_manage_thread_denies_private_thread_outside_private_context(
    private_thread, monkeypatch
):
    thread, _ = private_thread
    cancel = AsyncMock()
    monkeypatch.setattr(tools, "cancel_dashboard_thread", cancel)
    monkeypatch.setattr(
        tools,
        "get_dashboard_thread",
        AsyncMock(return_value={"id": "private-thread", "visibility": "private"}),
    )
    monkeypatch.setattr(tools, "_config", lambda: {"configurable": {"thread_id": "current"}})
    actor = tools._Actor(login="alice", email=None, name="alice")
    monkeypatch.setattr(tools, "_actor", AsyncMock(return_value=actor))

    thread["metadata"]["visibility"] = "public"
    result = await tools.manage_thread("private-thread", "cancel")
    assert result == {
        "success": False,
        "error": "this private thread can only be reached from its owner's private conversation",
        "status_code": 403,
    }
    cancel.assert_not_awaited()

    thread["metadata"]["visibility"] = "private"
    cancel.return_value = {"id": "private-thread", "metadata": thread["metadata"]}
    result = await tools.manage_thread("private-thread", "cancel")
    assert result["success"] is True
    cancel.assert_awaited_once()


async def test_admin_cancel_reaches_private_thread_without_exporting_details(
    private_thread, monkeypatch
):
    cancel = AsyncMock(return_value={"id": "private-thread", "title": "Secret", "status": "idle"})
    monkeypatch.setattr(tools, "admin_cancel_dashboard_thread", cancel)
    monkeypatch.setattr(
        tools,
        "get_dashboard_thread",
        AsyncMock(
            return_value={"id": "private-thread", "visibility": "private", "title": "Secret"}
        ),
    )
    monkeypatch.setattr(tools, "_config", lambda: {"configurable": {"thread_id": "current"}})
    monkeypatch.setattr(tools, "is_admin", lambda email, login=None: login == "admin")
    monkeypatch.setattr(
        tools, "_actor", AsyncMock(return_value=tools._Actor(login="admin", email=None, name="a"))
    )

    result = await tools.manage_thread("private-thread", "admin_cancel")

    assert result == {"success": True, "thread": {"id": "private-thread", "status": "idle"}}
    cancel.assert_awaited_once_with("private-thread", "admin", email=None)


async def test_email_admin_can_cancel_private_thread(private_thread, monkeypatch):
    monkeypatch.setattr(handlers, "_cancel_active_thread_runs", AsyncMock(return_value=[]))
    with pytest.raises(HTTPException):
        await handlers.admin_cancel_dashboard_thread("private-thread", "someone")
    result = await handlers.admin_cancel_dashboard_thread(
        "private-thread", "someone", email="admin@example.com"
    )
    assert result["privateRedacted"] is True
    assert result["title"] == "Private thread"
    assert result["repoFullName"] == ""
    assert result["ownerLogin"] is None
    assert result["finalMessage"] is None
