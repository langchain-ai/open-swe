from contextlib import asynccontextmanager
from functools import partial
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import httpx2
import pytest
from fastapi import HTTPException
from langgraph_sdk.errors import APIStatusError
from runtime_api.provenance import Provenance

from openswe import dispatch
from openswe.dashboard import profiles
from openswe.github.http import GitHubError
from openswe.github.pull_request_status import PullRequestClient
from openswe.threads import pr_fixes, proxy
from openswe.threads.store import SANDBOX_DELETED
from tests.conftest import ThreadStoreOverClient

pytestmark = pytest.mark.usefixtures("no_local_threads")

CAMEL_CASE_CONTEXT: dict[str, Any] = {
    "title": "Broken build",
    "headRef": "feature/fix",
    "headSha": "abc123",
    "mergeable": False,
    "mergeState": "dirty",
    "ci": "failing",
    "failingChecks": ["lint", "unit", "build", "integration"],
    "pendingChecks": ["e2e"],
    "statusAvailable": True,
    "updatedAt": "2026-09-12T12:00:00Z",
    "reviewDecision": "changes_requested",
}

OPEN = pr_fixes.OpenThreadIntent(intent="open", title="Fix broken build")
FIX = pr_fixes.FixIntent(intent="fix")
ADDRESS_COMMENTS = pr_fixes.AddressCommentsIntent(intent="address-comments")

PR_URL = "https://github.com/acme/app/pull/12"


@asynccontextmanager
async def unlocked(*args):
    yield


class FakeRegistry:
    """Stands in for the ``pull_request`` record and its thread links."""

    thread_ids: list[str] = []
    linked: list[tuple[str, str]] = []
    unavailable: bool = False
    discovered: list[str] = []

    def __init__(self, owner: str, repo: str, number: int) -> None:
        self.owner = owner
        self.repo = repo
        self.number = number

    @classmethod
    async def get(cls, owner: str, repo: str, number: int) -> FakeRegistry:
        return cls(owner, repo, number)

    @classmethod
    async def load(cls, owner: str, repo: str, number: int) -> FakeRegistry:
        if cls.unavailable:
            raise RuntimeError("postgres unavailable")
        return cls(owner, repo, number)

    async def linked_threads(self) -> list[str]:
        return list(type(self).thread_ids)

    async def discover_threads(self) -> list[str]:
        return list(type(self).discovered)

    async def link_thread(self, thread_id: str, *, source: str = "") -> FakeRegistry:
        type(self).linked.append((thread_id, source))
        return self


@pytest.fixture
def setup(monkeypatch):
    threads: dict[str, dict[str, Any]] = {
        "existing": {"thread_id": "existing", "metadata": {"source": "dashboard"}}
    }
    FakeRegistry.thread_ids = ["existing"]
    FakeRegistry.linked = []
    FakeRegistry.discovered = []
    FakeRegistry.unavailable = False
    monkeypatch.setattr(profiles, "get_valid_access_token", AsyncMock(return_value="token"))
    monkeypatch.setattr(PullRequestClient, "pull", AsyncMock(return_value={"number": 12}))

    async def get(thread_id: str) -> dict[str, Any]:
        return threads[thread_id]

    client = SimpleNamespace(
        threads=SimpleNamespace(get=AsyncMock(side_effect=get), update=AsyncMock())
    )
    monkeypatch.setattr(pr_fixes, "langgraph_client", lambda: client)
    monkeypatch.setattr(proxy, "langgraph_client", lambda: client)
    monkeypatch.setattr(pr_fixes, "THREADS", ThreadStoreOverClient())
    monkeypatch.setattr(pr_fixes, "agent_thread_pr_state_lock", unlocked)
    monkeypatch.setattr(pr_fixes, "PullRequest", FakeRegistry)
    for name in (
        "require_repo_access_for_user",
        "_ensure_dashboard_github_token",
        "dispatch_agent_run",
    ):
        monkeypatch.setattr(pr_fixes, name, AsyncMock())
    monkeypatch.setattr(pr_fixes, "_build_dashboard_configurable", AsyncMock(return_value={}))
    monkeypatch.setattr(
        pr_fixes,
        "create_dashboard_thread_record",
        AsyncMock(return_value={"thread_id": "new", "metadata": {}}),
    )
    threads["new"] = {"thread_id": "new", "metadata": {"source": "dashboard"}}
    return SimpleNamespace(client=client, threads=threads)


async def test_every_intent_locks_on_the_same_key_so_only_one_thread_is_created(setup, monkeypatch):
    keys: list[str] = []

    @asynccontextmanager
    async def recording_lock(key: str):
        keys.append(key)
        yield

    monkeypatch.setattr(pr_fixes, "agent_thread_pr_state_lock", recording_lock)

    for intent in (OPEN, FIX, ADDRESS_COMMENTS):
        await pr_fixes.start_pull_request_thread("acme", "app", 12, "alice", intent=intent)

    assert [key for key in keys if key.startswith("pr-thread:")] == [
        f"pr-thread:alice:{PR_URL}"
    ] * 3


async def test_linked_thread_the_caller_cannot_post_to_is_never_reused(setup, monkeypatch):
    monkeypatch.setenv("CONFIGURED_ADMINS", "")
    setup.threads["admin"] = {
        "thread_id": "admin",
        "metadata": {"source": "dashboard", "admin_thread": True},
    }
    setup.threads["private"] = {
        "thread_id": "private",
        "metadata": {"source": "dashboard", "visibility": "private", "owner_login": "bob"},
    }
    FakeRegistry.thread_ids = ["admin", "private"]

    assert await pr_fixes.find_pr_threads("acme", "app", 12, "alice", None) == []
    assert await pr_fixes.pull_request_thread_running(
        "acme", "app", 12, "alice"
    ) == pr_fixes.PullRequestThreadStatus(running=False)
    assert await pr_fixes.start_pull_request_thread(
        "acme", "app", 12, "alice", intent=FIX
    ) == pr_fixes.PullRequestThreadRun(thread_id="new")


async def test_internal_pr_dispatch_does_not_hide_or_reuse_user_thread(setup, monkeypatch):
    queued = AsyncMock()
    monkeypatch.setattr(dispatch, "create_durable_run", queued)
    monkeypatch.setattr(pr_fixes, "dispatch_agent_run", dispatch.dispatch_agent_run)
    thread_id = await pr_fixes.dispatch_pull_request_prompt(
        "acme",
        "app",
        12,
        "alice",
        "Pick a reviewer",
        title="Reviewer assignment",
        before_dispatch=AsyncMock(),
        system={
            "id": "system:human-review",
            "display_name": "Human review",
            "platform": "open-swe",
        },
        unlisted=True,
        run_configurable={"reviewer_pick_wake_id": "wake-1"},
    )
    assert queued.await_args.kwargs["config"]["configurable"]["reviewer_pick_wake_id"] == "wake-1"
    messages = queued.await_args.kwargs["input"]["messages"]
    assert Provenance.of(messages[-1]) == Provenance(
        kind="system", sender="system:human-review", surface="automation"
    )
    assert not any((source := Provenance.of(message)) and source.human for message in messages)
    assert thread_id == "new"
    metadata = setup.client.threads.update.await_args_list[0].kwargs["metadata"]
    assert metadata["unlisted"] is True
    assert setup.threads["existing"]["metadata"].get("unlisted") is None
    setup.threads["new"]["metadata"].update(metadata)
    FakeRegistry.thread_ids.append("new")
    assert [
        t.thread_id for t in await pr_fixes.find_pr_threads("acme", "app", 12, "alice", None)
    ] == ["existing"]
    assert [
        t.thread_id
        for t in await pr_fixes.find_pr_threads("acme", "app", 12, "alice", None, unlisted=True)
    ] == ["new"]


async def test_review_open_preserves_existing_task_and_fix_lists_review_chat(setup):
    from openswe.review.routes import api_get_review_chat

    chat = await api_get_review_chat("acme", "app", 12, {"sub": "alice"})
    assert chat == {"available": True, "assistant_id": "agent", "thread_id": "existing"}
    pr_fixes.require_repo_access_for_user.assert_awaited_once_with("alice", "acme/app")
    setup.client.threads.get.assert_awaited_once_with("existing")
    setup.client.threads.update.assert_not_awaited()
    setup.threads["existing"]["metadata"]["review_chat"] = True
    await pr_fixes.start_pull_request_thread(
        "acme",
        "app",
        12,
        "alice",
        intent=pr_fixes.MessageIntent(intent="message", title="Discuss PR", message="Explain this"),
    )
    assert "review_chat" not in setup.client.threads.update.await_args.kwargs["metadata"]
    await pr_fixes.start_pull_request_thread("acme", "app", 12, "alice", intent=FIX)
    assert setup.client.threads.update.await_args.kwargs["metadata"]["review_chat"] is False


async def test_a_linked_thread_that_cannot_be_read_fails_the_open_instead_of_starting_another(
    setup,
):
    setup.client.threads.get.side_effect = RuntimeError("thread index unavailable")

    with pytest.raises(RuntimeError):
        await pr_fixes.start_pull_request_thread("acme", "app", 12, "alice", intent=OPEN)
    pr_fixes.create_dashboard_thread_record.assert_not_awaited()


async def test_a_number_github_has_no_pull_request_for_gets_no_thread_or_record(setup, monkeypatch):
    from openswe.review.routes import api_get_review_chat

    FakeRegistry.thread_ids = []
    monkeypatch.setattr(FakeRegistry, "load", AsyncMock())
    not_found = httpx2.Response(
        404, request=httpx2.Request("GET", "https://api.github.com/repos/acme/app/pulls/12")
    )
    monkeypatch.setattr(PullRequestClient, "pull", AsyncMock(side_effect=GitHubError(not_found)))

    with pytest.raises(GitHubError):
        await api_get_review_chat("acme", "app", 12, {"sub": "alice"})
    FakeRegistry.load.assert_not_awaited()
    pr_fixes.create_dashboard_thread_record.assert_not_awaited()


@pytest.mark.parametrize("intent", [OPEN, FIX])
async def test_denied_repo_never_reads_or_starts_threads(setup, intent):
    from openswe.review.routes import api_get_review_chat

    pr_fixes.require_repo_access_for_user.side_effect = HTTPException(403, "denied")
    with pytest.raises(HTTPException) as error:
        if intent is OPEN:
            await api_get_review_chat("acme", "app", 12, {"sub": "alice"})
        else:
            await pr_fixes.start_pull_request_thread("acme", "app", 12, "alice", intent=intent)
    assert error.value.status_code == 403
    setup.client.threads.get.assert_not_awaited()
    pr_fixes.create_dashboard_thread_record.assert_not_awaited()
    pr_fixes.dispatch_agent_run.assert_not_awaited()


@pytest.mark.parametrize(
    "comment_url",
    [
        "https://github.com/acme/app/pull/13#discussion_r42",
        "https://github.com/acme/other/pull/12#discussion_r42",
        "https://evil.example/acme/app/pull/12#discussion_r42",
    ],
)
async def test_single_comment_run_rejects_a_comment_from_another_pull_request(setup, comment_url):
    intent = pr_fixes.AddressCommentIntent(intent="address-comment", comment_url=comment_url)

    with pytest.raises(HTTPException) as exc:
        await pr_fixes.start_pull_request_thread("acme", "app", 12, "alice", intent=intent)

    assert exc.value.status_code == 422
    pr_fixes.dispatch_agent_run.assert_not_awaited()


async def test_new_thread_supplies_pr_context_to_first_user_run(
    setup, monkeypatch, langsmith_users
):
    from openswe.dashboard import profiles
    from openswe.threads import runs

    langsmith_users.add("alice")
    monkeypatch.setattr(profiles, "get_valid_access_token", AsyncMock(return_value="github-token"))
    FakeRegistry.thread_ids = []
    await pr_fixes.start_pull_request_thread("acme", "app", 12, "alice", intent=OPEN)
    metadata = setup.client.threads.update.await_args.kwargs["metadata"]
    assert metadata["review_chat"] is True
    monkeypatch.setattr(runs, "resolve_run_email", AsyncMock(return_value=None))
    configurable = await runs._build_dashboard_configurable(
        "new",
        "alice",
        {**metadata, "repo_owner": "acme", "repo_name": "app", "source": "dashboard"},
        profile={},
    )
    assert configurable["pr_number"] == 12
    assert configurable["repo"] == {"owner": "acme", "name": "app"}
    pr_fixes.dispatch_agent_run.assert_not_awaited()


async def test_a_busy_thread_is_reported_instead_of_being_sent_another_run(setup):
    setup.threads["slack-thread"] = {
        "thread_id": "slack-thread",
        "status": "busy",
        "metadata": {"source": "slack", "graph_id": "agent"},
    }
    FakeRegistry.thread_ids = ["slack-thread", "existing"]

    assert await pr_fixes.pull_request_thread_running(
        "acme", "app", 12, "alice"
    ) == pr_fixes.PullRequestThreadStatus(running=True)
    assert await pr_fixes.start_pull_request_thread(
        "acme", "app", 12, "alice", intent=FIX
    ) == pr_fixes.PullRequestThreadRun(thread_id="slack-thread", already_running=True)
    assert await pr_fixes.start_pull_request_thread(
        "acme", "app", 12, "alice", intent=OPEN
    ) == pr_fixes.PullRequestThreadRun(thread_id="slack-thread", already_running=False)
    pr_fixes.dispatch_agent_run.assert_not_awaited()
    pr_fixes.create_dashboard_thread_record.assert_not_awaited()
    setup.client.threads.update.assert_not_awaited()


async def test_a_thread_whose_sandbox_was_deleted_refuses_the_run_with_its_reason(setup):
    response = httpx.Response(
        410,
        json={"detail": SANDBOX_DELETED},
        request=httpx.Request("POST", "http://runtime/threads/existing/runs"),
    )
    pr_fixes.dispatch_agent_run.side_effect = APIStatusError(
        SANDBOX_DELETED, response=response, body={"detail": SANDBOX_DELETED}
    )

    with pytest.raises(HTTPException) as refused:
        await pr_fixes.start_pull_request_thread("acme", "app", 12, "alice", intent=FIX)

    assert refused.value.status_code == 410
    assert refused.value.detail == SANDBOX_DELETED


async def test_fix_up_is_announced_as_a_button_click_with_open_findings(
    setup, monkeypatch, langsmith_users
):
    from openswe.dashboard import profiles
    from openswe.threads import runs

    langsmith_users.add("alice")
    setup.threads["existing"]["metadata"].update(repo_owner="acme", repo_name="app", pr_number=12)
    monkeypatch.setattr(profiles, "get_valid_access_token", AsyncMock(return_value="github-token"))
    monkeypatch.setattr(runs, "resolve_run_email", AsyncMock(return_value=None))
    monkeypatch.setattr(
        pr_fixes,
        "_build_dashboard_configurable",
        partial(runs._build_dashboard_configurable, profile={}),
    )
    finding = {
        "title": "Off by one",
        "severity": "high",
        "file": "app.py",
        "end_line": 3,
        "description": "Loop skips the last item.",
        "suggestion": None,
    }
    monkeypatch.setattr(
        pr_fixes,
        "list_findings",
        AsyncMock(
            return_value=[
                {**finding, "status": "open"},
                {**finding, "title": "Already fixed", "status": "resolved"},
            ]
        ),
    )
    await pr_fixes.start_pull_request_thread(
        "acme", "app", 12, "alice", intent=pr_fixes.FixUpIntent(intent="fix-up")
    )
    call = pr_fixes.dispatch_agent_run.await_args
    assert call.args[1] is None
    assert call.args[2]["pr_number"] == 12
    assert call.args[2]["repo"] == {"owner": "acme", "name": "app"}
    message = call.kwargs["input"]["messages"][-1]["content"]
    assert 'sender="system:pull-request-fix-up"' in message
    assert "@alice clicked **Fix up**" in message
    assert "Off by one" in message
    assert "Already fixed" not in message


@pytest.mark.parametrize("status", ["idle", "busy"])
async def test_a_thread_linked_later_never_replaces_the_one_that_opened_the_pr(setup, status):
    setup.threads["opener"] = {
        "thread_id": "opener",
        "status": "idle",
        "updated_at": "2026-11-10T12:00:00Z",
        "metadata": {"source": "slack", "graph_id": "agent"},
    }
    setup.threads["github-comment"] = {
        "thread_id": "github-comment",
        "status": status,
        "updated_at": "2099-01-01",
        "metadata": {"source": "github", "graph_id": "agent"},
    }
    FakeRegistry.thread_ids = ["opener", "github-comment"]

    for intent in (OPEN, FIX):
        thread = await pr_fixes.start_pull_request_thread("acme", "app", 12, "alice", intent=intent)
        assert thread.thread_id == "opener"
    pr_fixes.create_dashboard_thread_record.assert_not_awaited()


async def test_fix_up_keeps_findings_owned_by_the_recovered_reviewer(monkeypatch):
    from openswe.thread_ids import mda_successor_thread_id, reviewer_thread_id

    original = reviewer_thread_id("acme", "app", 12)
    successor = mda_successor_thread_id(original)
    findings = [{"id": "f-recovered", "status": "open"}]
    monkeypatch.setattr(pr_fixes.index, "current_thread_id", AsyncMock(return_value=successor))
    monkeypatch.setattr(
        pr_fixes,
        "list_findings",
        AsyncMock(side_effect=lambda thread: findings if thread == successor else []),
    )

    assert await pr_fixes._open_findings("acme", "app", 12) == findings
