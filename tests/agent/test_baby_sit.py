import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid7

import httpx2
import pytest
from runtime_api.slack import SlackNotice

from openswe import baby_sit
from openswe.github import app as github_app
from openswe.github.ci import CheckFailure, CommitChecks, RequiredCheck
from openswe.github.http import CommitCI, GitHubError, GraphQLError, RepoClient
from openswe.github.pull_request_status import PullRequestCI, PullRequestClient, QueueRemoval
from openswe.human_review.requests import HumanReviewRequest
from openswe.slack.client import GitHubPrRef
from openswe.source_context import SourceContext
from openswe.tasks.store import Task
from openswe.utils.time import now_iso
from tests.support.github_sdk import mock_github_sdk


@pytest.fixture(autouse=True)
def _every_poll_reads_github(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests poll back to back as if half an hour passed between polls; resting tests opt out."""
    monkeypatch.setattr(baby_sit, "PENDING_RECHECK", timedelta(0))


async def _start_watch(
    *, auto_fix: bool = False, address_comments: bool | None = None
) -> baby_sit.BabySitWatch:
    return await baby_sit.start_watch(
        pr_ref=GitHubPrRef("Acme", "Repo", 7, "https://github.com/Acme/Repo/pull/7"),
        title="Fix the build",
        head_sha="head-1",
        head_ref="feature",
        installation_id=42,
        thread_id="thread-1",
        run_config={
            "thread_id": "thread-1",
            "source": "slack",
            "slack_thread": {"channel_id": "C1", "thread_ts": "1.2"},
        },
        source_context=SourceContext.parse(
            {"slack_thread": {"channel_id": "C1", "thread_ts": "1.2"}}
        ),
        auto_fix=auto_fix,
        address_comments=address_comments,
    )


@pytest.mark.parametrize(
    ("requester", "writers", "flag_on", "expected"),
    [
        ("alice", {"alice"}, False, False),
        ("alice", set(), True, False),
        ("alice", {"alice"}, True, True),
        ("bob", {"alice"}, True, False),
        ("bob", {"bob"}, True, False),
        ("bob", {"alice", "bob"}, True, True),
    ],
)
async def test_new_pr_auto_fix_requires_write_access(
    monkeypatch: pytest.MonkeyPatch,
    requester: str,
    writers: set[str],
    flag_on: bool,
    expected: bool,
) -> None:
    monkeypatch.setattr(
        "openswe.dashboard.profiles.get_profile",
        AsyncMock(return_value={"experimental_auto_fix": flag_on}),
    )
    monkeypatch.setattr(
        "openswe.dashboard.user_preferences.get_user_preferences",
        AsyncMock(side_effect=lambda login: {"auto_fix_new_prs": login == "alice"}),
    )
    monkeypatch.setattr(RepoClient, "can_write", AsyncMock(side_effect=writers.__contains__))
    monkeypatch.setattr(
        github_app, "get_github_app_installation_id_for_repo", AsyncMock(return_value=42)
    )
    start = AsyncMock()
    monkeypatch.setattr(baby_sit, "start_watch", start)
    pr = {
        "user": {"login": "alice"},
        "number": 7,
        "html_url": "https://github.com/Acme/Repo/pull/7",
        "head": {"sha": "head-1", "ref": "feature"},
    }
    armed = await baby_sit.BabySitWatch.arm_for_new_pr(
        author_token="author-grant",
        requester=requester,
        thread_id="thread-1",
        owner="Acme",
        repo="Repo",
        pr=pr,
        run_config={},
        source_context=SourceContext.parse({}),
    )
    assert armed is expected and start.await_count == int(expected)


def _check_run(run_id: int, name: str, conclusion: str | None) -> dict[str, object]:
    return {
        "id": run_id,
        "name": name,
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
        "details_url": f"https://github.com/Acme/Repo/actions/runs/{run_id}",
    }


def _ci(
    runs: list[dict[str, object]],
    *,
    head_sha: str = "head-1",
    head_ref: str = "",
    state: str = "open",
) -> AsyncMock:
    """``PullRequestClient.ci`` answering ``runs``, which a test may change in place."""
    return AsyncMock(
        return_value=PullRequestCI(
            state="open" if state == "open" else "closed",
            merged=False,
            head_sha=head_sha,
            head_ref=head_ref,
            base_ref="main",
            checks=CommitCI(runs, []),
        )
    )


def _failure(name: str, run_id: int | None = None) -> CheckFailure:
    return CheckFailure(name=name, conclusion="failure", url="", run_id=run_id)


_A_RUN = _failure("a", 1)
_A_RERUN = _failure("a", 4)
_B_RUN = _failure("b", 2)
_C_RUN = _failure("c", 3)
_DEPLOY_STATUS = _failure("deploy")
_DEPLOY_POSTED = CheckFailure("deploy", "failure", "", None, posted_at="2026-12-07T10:00:00Z")
_DEPLOY_REPOSTED = CheckFailure("deploy", "failure", "", None, posted_at="2026-12-07T10:20:00Z")

_Step = tuple[str, list[CheckFailure], bool, list[str]]


@pytest.mark.parametrize(
    ("read_method", "status_code", "body", "retryable"),
    [
        ("token", 404, "Not Found", False),
        ("token", 403, "Installation suspended", False),
        ("token", 503, "Service unavailable", True),
        ("token", 403, "API rate limit exceeded", True),
        ("token", None, "Connection failed", True),
        ("ci", 403, "API rate limit exceeded for installation", True),
        ("ci", 403, "secondary rate limit", True),
        ("ci", 503, "Service unavailable", True),
        ("ci", None, "Connection failed", True),
        ("ci", None, "RATE_LIMITED", True),
        ("ci", 404, "Not Found", False),
        ("ci", 401, "Bad credentials", False),
        ("ci", 403, "Resource not accessible", False),
        ("ci", None, "NOT_FOUND", False),
        ("ci", None, "FORBIDDEN", False),
    ],
)
async def test_github_read_failures_only_end_watches_when_persistent(
    registry_db: None,
    monkeypatch: pytest.MonkeyPatch,
    read_method: str,
    status_code: int | None,
    body: str,
    retryable: bool,
) -> None:
    watch = await _start_watch()
    token = AsyncMock(return_value="t")
    if read_method != "token":
        monkeypatch.setattr(github_app, "get_github_app_installation_token", token)
    reads = {"ci": _ci([{"name": "tests", "status": "in_progress"}])}
    monkeypatch.setattr(PullRequestClient, "ci", reads["ci"])
    failure = (
        GitHubError(
            httpx2.Response(
                status_code,
                text=body,
                request=httpx2.Request("GET", "https://api.github.com/test"),
            )
        )
        if status_code is not None
        else GraphQLError([{"type": body, "message": body}])
        if body.isupper()
        else httpx2.ConnectError(body)
    )
    read = reads.get(read_method, token)
    token_failed = True
    if read_method == "token":
        monkeypatch.setattr(github_app, "GITHUB_APP_ID", "1")
        monkeypatch.setattr(github_app, "GITHUB_APP_PRIVATE_KEY", "test-key")
        monkeypatch.setattr(github_app, "_TOKEN_CACHE", {})

        def handle(request: httpx2.Request) -> httpx2.Response:
            if token_failed:
                if status_code is None:
                    raise httpx2.ConnectError(body, request=request)
                return httpx2.Response(status_code, json={"message": body})
            return httpx2.Response(201, json={"token": "t", "expires_at": "2099-01-01T00:00:00Z"})

        mock_github_sdk(monkeypatch, handle)
    else:
        read.side_effect = failure
    notify = AsyncMock(return_value=True)
    monkeypatch.setattr(baby_sit, "_notify_watch", notify)
    dispatch = AsyncMock()
    monkeypatch.setattr(baby_sit, "dispatch_agent_run", dispatch)

    for attempt in range(1, 4):
        result = await baby_sit.evaluate_watch(watch.key)
        stored = await baby_sit.WATCHES.get(watch.key)
        if retryable or attempt < 3:
            assert result == "error"
            assert stored is not None and stored.active
            assert stored.evaluation_errors == (0 if retryable else attempt)
        else:
            assert result == "stopped"
            assert stored is None

    if retryable:
        notify.assert_not_awaited()
        dispatch.assert_not_awaited()
        read.side_effect = None
        token_failed = False
        assert await baby_sit.evaluate_watch(watch.key) == "pending"
        stored = await baby_sit.WATCHES.get(watch.key)
        assert stored is not None and stored.active
    else:
        # A Slack-started watch hands its terminal notice to the owning agent thread.
        assert dispatch.await_args is not None
        message = dispatch.await_args.args[1]
        assert (
            "GitHub App token unavailable"
            if read_method == "token"
            else "not found"
            if status_code == 404 or body == "NOT_FOUND"
            else "denied access"
        ) in message


async def test_completion_refreshes_pending_rest_ci_when_graphql_is_denied(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    watch = await _start_watch()
    monkeypatch.setattr(
        github_app, "get_github_app_installation_token", AsyncMock(return_value="t")
    )
    monkeypatch.setattr(
        PullRequestClient,
        "_ci_over_graphql",
        AsyncMock(side_effect=GraphQLError([{"type": "FORBIDDEN", "message": "denied"}])),
    )
    monkeypatch.setattr(
        PullRequestClient,
        "pull",
        AsyncMock(
            return_value={
                "state": "open",
                "head": {"sha": "head-1", "ref": "feature"},
                "base": {"ref": "main"},
            }
        ),
    )

    async def rest_ci(_: RepoClient, sha: str, *, fresh: bool = False) -> CommitCI:
        assert sha == "head-1"
        return CommitCI([_check_run(1, "tests", "success" if fresh else None)], [])

    monkeypatch.setattr(RepoClient, "commit_ci_over_rest", rest_ci)
    monkeypatch.setattr(
        RequiredCheck, "for_branch", AsyncMock(return_value={RequiredCheck("tests")})
    )
    monkeypatch.setattr(baby_sit, "dispatch_agent_run", AsyncMock(return_value={"run_id": "run-1"}))

    assert await baby_sit.evaluate_watch(watch.key) == "pending"
    payload = {
        "repository": {"owner": {"login": "acme"}, "name": "repo"},
        "check_run": {"status": "completed", "conclusion": "success", "head_sha": "head-1"},
    }
    await baby_sit.handle_ci_webhook(payload, "check_run")

    stored = await baby_sit.WATCHES.get(watch.key)
    assert stored is not None and stored.active
    assert stored.ready_head_sha == "head-1"
    assert stored.evaluation_errors == 0


async def test_a_dispatch_error_is_retried_with_only_unsent_failures(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _start_watch()
    monkeypatch.setattr(
        github_app, "get_github_app_installation_token", AsyncMock(return_value="t")
    )
    checks = [_check_run(1, "approval", "failure"), _check_run(2, "tests", None)]
    monkeypatch.setattr(PullRequestClient, "ci", _ci(checks))
    dispatch = AsyncMock(
        side_effect=[RuntimeError("Agent service unavailable"), *[{"run_id": "run-1"}] * 2]
    )
    monkeypatch.setattr(baby_sit, "dispatch_agent_run", dispatch)

    assert await baby_sit.evaluate_watch("acme/repo#7") == "error"
    assert await baby_sit.evaluate_watch("acme/repo#7") == "dispatched"
    assert dispatch.await_args is not None
    assert dispatch.await_args.kwargs["multitask_strategy"] == "enqueue"

    checks[1] = _check_run(2, "tests", "cancelled")
    assert await baby_sit.evaluate_watch("acme/repo#7") == "dispatched"
    assert "- tests (cancelled)" in dispatch.await_args.args[1]
    assert "- approval (failure)" not in dispatch.await_args.args[1]


async def test_spent_rerun_budget_stops_the_watch_only_on_a_new_failure(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _start_watch()
    monkeypatch.setattr(
        github_app, "get_github_app_installation_token", AsyncMock(return_value="t")
    )
    checks = [_check_run(1, "approval", "failure"), _check_run(2, "tests", None)]
    monkeypatch.setattr(PullRequestClient, "ci", _ci(checks))
    dispatch = AsyncMock(return_value={"run_id": "run-1"})
    monkeypatch.setattr(baby_sit, "dispatch_agent_run", dispatch)
    monkeypatch.setattr(baby_sit, "post_slack_thread_reply", AsyncMock(return_value=True))

    assert await baby_sit.evaluate_watch("acme/repo#7") == "dispatched"
    for _ in range(3):
        await baby_sit.record_retry(
            "acme/repo#7",
            thread_id="thread-1",
            head_sha="head-1",
            check_name="tests",
            evidence="runner timeout",
        )
    await _start_watch()
    checks[1] = _check_run(3, "tests", "success")
    assert await baby_sit.evaluate_watch("acme/repo#7") == "duplicate"
    watch = await baby_sit.WATCHES.get("acme/repo#7")
    assert watch is not None
    assert watch.active
    assert dispatch.await_count == 1

    checks[1] = _check_run(4, "tests", "cancelled")
    assert await baby_sit.evaluate_watch("acme/repo#7") == "stopped"


async def test_an_in_flight_failure_dispatch_holds_off_every_other_watch_writer(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _start_watch()
    monkeypatch.setattr(
        github_app, "get_github_app_installation_token", AsyncMock(return_value="t")
    )
    monkeypatch.setattr(
        PullRequestClient,
        "ci",
        _ci([{"id": 11, "name": "tests", "status": "completed", "conclusion": "failure"}]),
    )
    dispatch_started = asyncio.Event()
    release_dispatch = asyncio.Event()

    async def dispatch_run(*_args: Any, **_kwargs: Any) -> dict[str, str]:
        dispatch_started.set()
        await release_dispatch.wait()
        return {"run_id": "run-1"}

    dispatch = AsyncMock(side_effect=dispatch_run)
    monkeypatch.setattr(baby_sit, "dispatch_agent_run", dispatch)

    first = asyncio.create_task(baby_sit.evaluate_watch("acme/repo#7"))
    await dispatch_started.wait()
    assert await baby_sit.evaluate_watch("acme/repo#7") == "busy"
    monkeypatch.setattr(baby_sit, "WATCH_LOCK_WAIT", timedelta(milliseconds=100))
    with pytest.raises(baby_sit.WatchBusy):
        await baby_sit.stop_watch("acme/repo#7", thread_id="thread-1")
    with pytest.raises(baby_sit.WatchBusy):
        await _start_watch()
    with pytest.raises(baby_sit.WatchBusy):
        await baby_sit.adopt_agent_server_cron("acme/repo#7")
    monkeypatch.setattr(baby_sit, "WATCH_LOCK_WAIT", timedelta(seconds=60))
    stop = asyncio.create_task(baby_sit.stop_watch("acme/repo#7", thread_id="thread-1"))
    await asyncio.sleep(0.3)
    assert not stop.done()
    release_dispatch.set()

    assert await first == "dispatched"
    dispatch.assert_awaited_once()
    assert await stop
    assert await baby_sit.WATCHES.get("acme/repo#7") is None


@pytest.mark.parametrize("card_state", ["none", "ready", "draft", "other_thread", "posted"])
async def test_green_webhook_keeps_watching_without_waking_for_draft_card(
    registry_db: None, monkeypatch: pytest.MonkeyPatch, card_state: str
) -> None:
    await _start_watch()
    approval = (
        HumanReviewRequest(
            pull_request_id=uuid7(),
            head_sha="head-1",
            kind="posted" if card_state == "posted" else "expedited",
            thread_id={"posted": "", "other_thread": "other-thread"}.get(card_state, "thread-1"),
            awaiting_ready=card_state in {"draft", "other_thread"},
        )
        if card_state != "none"
        else None
    )
    monkeypatch.setattr(HumanReviewRequest, "active_for", AsyncMock(return_value=approval))
    monkeypatch.setattr(
        github_app, "get_github_app_installation_token", AsyncMock(return_value="t")
    )
    required = AsyncMock(return_value={RequiredCheck("tests"), RequiredCheck("e2e")})
    monkeypatch.setattr(RequiredCheck, "for_branch", required)
    monkeypatch.setattr(
        PullRequestClient,
        "ci",
        _ci([{"id": 1, "name": "tests", "status": "completed", "conclusion": "success"}]),
    )
    notify = AsyncMock(return_value=True)
    monkeypatch.setattr(baby_sit, "post_slack_thread_reply", notify)
    dispatch = AsyncMock(return_value={"run_id": "run-1"})
    monkeypatch.setattr(baby_sit, "dispatch_agent_run", dispatch)
    payload = {
        "installation": {"id": 99},
        "repository": {"owner": {"login": "acme"}, "name": "repo"},
        "check_run": {"status": "completed", "conclusion": "success", "head_sha": "head-1"},
    }

    assert await baby_sit.evaluate_watch("acme/repo#7") == "pending"
    dispatch.assert_not_awaited()

    required.return_value = {RequiredCheck("tests")}
    assert await baby_sit.handle_ci_webhook(payload, "check_run") == {
        "matched": 1,
        "dispatched": 0,
    }
    if card_state == "draft":
        dispatch.assert_not_awaited()
    else:
        dispatch.assert_awaited_once()
        assert dispatch.await_args is not None
        expected = "merge_expedited_pr" if card_state == "ready" else "checks are green"
        assert expected in dispatch.await_args.args[1]
    notify.assert_not_awaited()
    assert len(await baby_sit.WATCHES.list_active()) == 1
    dispatch.reset_mock()
    assert await baby_sit.evaluate_watch("acme/repo#7") == "resting"
    dispatch.assert_not_awaited()

    if card_state == "draft":
        # A green draft rests until its author marks it ready, which wakes the watch.
        assert approval is not None
        approval.awaiting_ready = False
        assert await baby_sit.evaluate_watch("acme/repo#7") == "resting"
        ready = {"action": "ready_for_review", **payload, "pull_request": {"number": 7}}
        assert await baby_sit.handle_pull_request_webhook(ready) == "watching"
        assert await baby_sit.evaluate_watch("acme/repo#7") == "watching"
        dispatch.assert_awaited_once()
        dispatch.reset_mock()

    monkeypatch.setattr(
        PullRequestClient,
        "ci",
        _ci(
            [{"id": 2, "name": "tests", "status": "completed", "conclusion": "failure"}],
            head_sha="head-2",
            head_ref="feature",
        ),
    )
    payload["check_run"]["head_sha"] = "head-2"
    payload["check_run"]["conclusion"] = "failure"
    payload["check_run"]["check_suite"] = {"head_branch": "feature"}
    assert await baby_sit.handle_ci_webhook(payload, "check_run") == {
        "matched": 1,
        "dispatched": 1,
    }
    dispatch.assert_awaited_once()
    assert dispatch.await_args is not None
    assert "head-2" in dispatch.await_args.args[1]
    dispatch.reset_mock()
    monkeypatch.setattr(
        PullRequestClient,
        "ci",
        _ci(
            [{"id": 3, "name": "tests", "status": "completed", "conclusion": "success"}],
            head_sha="head-2",
            head_ref="feature",
        ),
    )
    assert await baby_sit.evaluate_watch("acme/repo#7") == "watching"
    dispatch.assert_awaited_once()
    dispatch.reset_mock()
    closed = _ci([], state="closed")
    monkeypatch.setattr(PullRequestClient, "ci", closed)
    assert await baby_sit.evaluate_watch("acme/repo#7") == "resting"
    closed.assert_not_awaited()
    dispatch.assert_not_awaited()

    monkeypatch.setattr(
        PullRequestClient,
        "ci",
        _ci(
            [{"id": 4, "name": "tests", "status": "in_progress"}],
            head_sha="head-2",
            head_ref="feature",
        ),
    )
    assert await baby_sit.handle_ci_webhook(payload, "check_run") == {
        "matched": 1,
        "dispatched": 0,
    }
    assert await baby_sit.evaluate_watch("acme/repo#7") == "pending"

    monkeypatch.setattr(PullRequestClient, "ci", closed)
    assert await baby_sit.evaluate_watch("acme/repo#7") == "stopped"
    assert await baby_sit.WATCHES.get("acme/repo#7") is None


@pytest.mark.parametrize("recovers", [False, True])
async def test_ready_wakeup_failures_are_bounded_and_reset_on_recovery(
    registry_db: None, monkeypatch: pytest.MonkeyPatch, recovers: bool
) -> None:
    await _start_watch()
    dispatch = AsyncMock(side_effect=RuntimeError("Agent service unavailable"))
    monkeypatch.setattr(baby_sit, "dispatch_agent_run", dispatch)
    notify = AsyncMock()
    monkeypatch.setattr(baby_sit, "post_slack_thread_reply", notify)

    for expected in range(1, baby_sit.MAX_EVALUATION_ERRORS):
        watch = await baby_sit.WATCHES.get("acme/repo#7")
        assert watch is not None
        assert await baby_sit._finish_ready(watch) == "error"
        saved = await baby_sit.WATCHES.get(watch.key)
        assert saved is not None
        assert saved.ready_dispatch_errors == expected
        assert saved.ready_head_sha == ""

    dispatch.side_effect = None
    watch = await baby_sit.WATCHES.get("acme/repo#7")
    assert watch is not None
    if recovers:
        assert await baby_sit._finish_ready(watch) == "watching"
        saved = await baby_sit.WATCHES.get(watch.key)
        assert saved is not None
        assert saved.ready_dispatch_errors == 0
        assert saved.ready_head_sha == "head-1"
    else:
        dispatch.side_effect = [RuntimeError("Agent service unavailable"), {"run_id": "notice"}]
        assert await baby_sit._finish_ready(watch) == "stopped"
        assert await baby_sit.WATCHES.get(watch.key) is None
        assert dispatch.await_args is not None
        message = dispatch.await_args.args[1]
        assert "/baby-sit --terminal" in message
        assert "could not resume its agent after 3 attempts" in message
        assert "restart the CI watch" in message
    notify.assert_not_awaited()


async def test_terminal_notification_falls_back_to_originating_agent_thread(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    watch = await _start_watch()
    watch.source_context = SourceContext()
    watch.run_config = {"thread_id": "thread-1", "source": "dashboard"}
    await baby_sit.WATCHES.save(watch)
    monkeypatch.setattr(
        github_app, "get_github_app_installation_token", AsyncMock(return_value="t")
    )
    monkeypatch.setattr(
        PullRequestClient,
        "ci",
        _ci([{"id": 1, "name": "tests", "status": "completed", "conclusion": "stale"}]),
    )
    dispatch = AsyncMock(return_value={"run_id": "run-1"})
    monkeypatch.setattr(baby_sit, "dispatch_agent_run", dispatch)

    assert await baby_sit.evaluate_watch("acme/repo#7") == "stopped"
    dispatch.assert_awaited_once()
    assert dispatch.await_args is not None
    assert dispatch.await_args.args[0] == "thread-1"
    assert "/baby-sit --terminal" in dispatch.await_args.args[1]


async def test_record_retry_caps_attempts_and_deduplicates_flake_alert(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _start_watch()
    notify = AsyncMock(return_value=True)
    monkeypatch.setattr(baby_sit, "post_slack_thread_reply", notify)

    for expected in range(1, 4):
        result = await baby_sit.record_retry(
            "acme/repo#7",
            thread_id="thread-1",
            head_sha="head-1",
            check_name="tests",
            evidence="runner timeout",
            details_url="https://github.com/Acme/Repo/actions/runs/1",
        )
        assert result["success"] is True
        assert result["retry_count"] == expected

    with pytest.raises(baby_sit.BabySitError, match="Flaky rerun limit reached"):
        await baby_sit.record_retry(
            "acme/repo#7",
            thread_id="thread-1",
            head_sha="head-1",
            check_name="tests",
            evidence="runner timeout",
        )
    assert notify.await_count == 1
    assert notify.await_args is not None
    notice = notify.await_args.kwargs["notice"]
    assert isinstance(notice, SlackNotice)
    assert notice.kind == "baby_sit_flaky"


async def test_new_head_resets_retry_budget(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _start_watch()
    monkeypatch.setattr(baby_sit, "post_slack_thread_reply", AsyncMock(return_value=True))
    for _ in range(3):
        await baby_sit.record_retry(
            "acme/repo#7",
            thread_id="thread-1",
            head_sha="head-1",
            check_name="tests",
            evidence="runner timeout",
        )
    monkeypatch.setattr(
        github_app, "get_github_app_installation_token", AsyncMock(return_value="t")
    )
    monkeypatch.setattr(
        PullRequestClient,
        "ci",
        _ci([{"id": 2, "name": "tests", "status": "in_progress"}], head_sha="head-2"),
    )

    assert await baby_sit.evaluate_watch("acme/repo#7") == "pending"
    watch = await baby_sit.WATCHES.get("acme/repo#7")
    assert watch is not None
    assert watch.head_sha == "head-2"
    assert watch.retry_count == 0


@pytest.mark.parametrize(
    "action", ["synchronize", "closed", "ready_for_review", "enqueued", "dequeued"]
)
async def test_pull_request_webhooks_make_a_resting_watch_read_github(
    registry_db: None, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    watch = await _start_watch()
    watch.ready_head_sha = "head-1"
    watch.green_at = now_iso()
    await baby_sit.WATCHES.save(watch)
    monkeypatch.setattr(
        github_app, "get_github_app_installation_token", AsyncMock(return_value="t")
    )
    ci = _ci([{"id": 2, "name": "tests", "status": "in_progress"}], head_sha="head-2")
    monkeypatch.setattr(PullRequestClient, "ci", ci)
    payload = {
        "action": action,
        "repository": {"owner": {"login": "Acme"}, "name": "Repo"},
        "pull_request": {"number": 7},
    }

    assert await baby_sit.evaluate_watch("acme/repo#7") == "resting"
    # A delayed close of a pull request reopened since must not end the watch on its own.
    assert await baby_sit.handle_pull_request_webhook(payload) == "watching"
    ci.assert_not_awaited()
    assert await baby_sit.evaluate_watch("acme/repo#7") == "pending"
    ci.assert_awaited_once()
    watch = await baby_sit.WATCHES.get("acme/repo#7")
    assert watch is not None
    assert watch.head_sha == "head-2"


async def test_only_the_watching_task_can_take_over_stop_or_record_retries(
    registry_db: None,
) -> None:
    watch = await _start_watch()
    assert watch.thread_id == "thread-1"
    task = await Task.for_thread("thread-1", title="")
    assert watch.task_id == task.id

    with pytest.raises(baby_sit.WatchOwnedElsewhere):
        await baby_sit.start_watch(
            pr_ref=GitHubPrRef("Acme", "Repo", 7, "https://github.com/Acme/Repo/pull/7"),
            title="Fix the build",
            head_sha="head-1",
            head_ref="feature",
            installation_id=42,
            thread_id="thread-2",
            run_config={"thread_id": "thread-2"},
            source_context=SourceContext(),
        )
    with pytest.raises(baby_sit.WatchOwnedElsewhere):
        await baby_sit.record_retry(
            "acme/repo#7",
            thread_id="thread-2",
            head_sha="head-1",
            check_name="tests",
            evidence="runner timeout",
        )
    with pytest.raises(baby_sit.WatchOwnedElsewhere):
        await baby_sit.stop_watch("acme/repo#7", thread_id="thread-2")
    assert await baby_sit.WATCHES.get("acme/repo#7") is not None


async def test_a_failing_watch_lock_claim_skips_only_that_watch_on_a_ci_webhook(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _start_watch()
    monkeypatch.setattr(
        baby_sit.event_claims, "claim", AsyncMock(side_effect=RuntimeError("database unavailable"))
    )
    payload = {
        "repository": {"owner": {"login": "acme"}, "name": "repo"},
        "check_run": {"status": "completed", "conclusion": "failure", "head_sha": "head-1"},
    }

    assert await baby_sit.handle_ci_webhook(payload, "check_run") == {
        "matched": 1,
        "dispatched": 0,
    }


async def test_a_failing_watch_lock_claim_is_raised_not_waited_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claim = AsyncMock(side_effect=RuntimeError("database unavailable"))
    monkeypatch.setattr(baby_sit.event_claims, "claim", claim)

    with pytest.raises(RuntimeError, match="database unavailable"):
        await baby_sit.stop_watch("acme/repo#7", thread_id="thread-1")

    claim.assert_awaited_once()


@pytest.mark.parametrize(
    "steps",
    [
        pytest.param([("h1", [], True, [])], id="no failures"),
        pytest.param([("h1", [_A_RUN], True, ["a"])], id="first failure while ci runs"),
        pytest.param([("h1", [_A_RUN], False, ["a"])], id="first failure after ci settles"),
        pytest.param(
            [
                ("h1", [_A_RUN], True, ["a"]),
                ("h1", [_A_RUN], True, []),
                ("h1", [_A_RUN], False, []),
            ],
            id="sent failure seen again",
        ),
        pytest.param(
            [
                ("h1", [_A_RUN], True, ["a"]),
                ("h1", [_A_RUN, _B_RUN], True, []),
                ("h1", [_A_RUN, _B_RUN], False, ["b"]),
            ],
            id="new failure waits for ci to settle",
        ),
        pytest.param(
            [
                ("h1", [_A_RUN], True, ["a"]),
                ("h1", [_A_RUN, _B_RUN], True, []),
                ("h1", [_A_RUN, _B_RUN, _C_RUN], True, []),
                ("h1", [_A_RUN, _B_RUN, _C_RUN], False, ["b", "c"]),
            ],
            id="failures one by one wake once at settle",
        ),
        pytest.param(
            [("h1", [_A_RUN, _B_RUN], False, ["a", "b"]), ("h1", [_A_RUN], False, [])],
            id="shrinking set",
        ),
        pytest.param(
            [
                ("h1", [_A_RUN], True, ["a"]),
                ("h1", [], True, []),
                ("h1", [_B_RUN], True, []),
                ("h1", [_B_RUN], False, ["b"]),
            ],
            id="recovered failure still waits for ci to settle",
        ),
        pytest.param(
            [
                ("h1", [_A_RUN], False, ["a"]),
                ("h1", [], True, []),
                ("h1", [_A_RERUN], False, ["a"]),
            ],
            id="rerun fails again",
        ),
        pytest.param(
            [("h1", [_A_RUN], False, ["a"]), ("h1", [], True, []), ("h1", [], False, [])],
            id="rerun passes",
        ),
        pytest.param(
            [("h1", [_DEPLOY_STATUS], False, ["deploy"]), ("h1", [_DEPLOY_STATUS], False, [])],
            id="status reposted",
        ),
        pytest.param(
            [
                ("h1", [_DEPLOY_STATUS], False, ["deploy"]),
                ("h1", [], False, []),
                ("h1", [_DEPLOY_STATUS], False, ["deploy"]),
            ],
            id="status recovers and fails again",
        ),
        pytest.param(
            [
                ("h1", [_DEPLOY_POSTED], False, ["deploy"]),
                ("h1", [_DEPLOY_REPOSTED], False, ["deploy"]),
            ],
            id="status fails again with no poll seeing it pending",
        ),
        pytest.param(
            [("h1", [_A_RUN], False, ["a"]), ("h1", [_A_RERUN], False, ["a"])],
            id="still red check rerun",
        ),
        pytest.param(
            [
                ("h1", [_DEPLOY_STATUS], False, ["deploy"]),
                ("h2", [_DEPLOY_STATUS], True, ["deploy"]),
            ],
            id="new commit",
        ),
        pytest.param(
            [
                ("h1", [_A_RUN], False, ["a"]),
                ("h1", [], False, []),
                ("h1", [_A_RERUN], True, []),
                ("h1", [_A_RERUN], False, ["a"]),
            ],
            id="rerun fails after a failure wake and green",
        ),
        pytest.param(
            [("h1", [], False, []), ("h1", [_A_RERUN], True, ["a"])],
            id="rerun fails after a green-only commit",
        ),
    ],
)
def test_failures_to_send(steps: list[_Step]) -> None:
    watch = baby_sit.BabySitWatch(key="acme/repo#7")

    for head_sha, failures, has_pending, expected in steps:
        watch.head_sha = head_sha
        watch.forget_recovered(failures)
        to_send = watch.failures_to_send(failures, has_pending=has_pending)
        if to_send:
            watch.record_sent(to_send)

        assert [failure.name for failure in to_send] == expected


def test_a_status_sent_before_post_times_were_kept_is_not_sent_again() -> None:
    watch = baby_sit.BabySitWatch(
        key="acme/repo#7", head_sha="h1", sent_head_sha="h1", sent_failures={"status:deploy"}
    )

    watch.forget_recovered([_DEPLOY_POSTED])

    assert watch.failures_to_send([_DEPLOY_POSTED], has_pending=False) == []


def test_a_status_read_over_rest_after_graphql_is_the_same_failure() -> None:
    # GraphQL reads hand over ``+00:00`` times and REST keeps GitHub's ``Z``; a watch
    # whose PR outgrows the GraphQL page switches between them on the same failure.
    status = {"context": "deploy", "state": "failure", "target_url": ""}
    graphql = CommitChecks(
        runs=[], statuses=[{**status, "created_at": "2026-12-07T10:00:00+00:00"}]
    )
    rest = CommitChecks(runs=[], statuses=[{**status, "created_at": "2026-12-07T10:00:00Z"}])
    watch = baby_sit.BabySitWatch(key="acme/repo#7", head_sha="h1")

    watch.record_sent(watch.failures_to_send(graphql.failures, has_pending=False))
    watch.forget_recovered(rest.failures)

    assert watch.failures_to_send(rest.failures, has_pending=False) == []


async def test_the_cron_rechecks_a_pending_watch_only_every_half_hour(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(baby_sit, "PENDING_RECHECK", timedelta(minutes=30))
    await _start_watch()
    monkeypatch.setattr(
        github_app, "get_github_app_installation_token", AsyncMock(return_value="t")
    )
    ci = _ci([_check_run(1, "tests", None)])
    monkeypatch.setattr(PullRequestClient, "ci", ci)

    assert await baby_sit.evaluate_watch("acme/repo#7") == "pending"
    assert await baby_sit.evaluate_watch("acme/repo#7") == "resting"
    assert ci.await_count == 1

    watch = await baby_sit.WATCHES.get("acme/repo#7")
    assert watch is not None
    watch.checked_at = (datetime.now(UTC) - timedelta(minutes=31)).isoformat()
    await baby_sit.WATCHES.save(watch)
    assert await baby_sit.evaluate_watch("acme/repo#7") == "pending"
    assert ci.await_count == 2


@pytest.mark.parametrize("since", ["start", "before_upgrade"])
async def test_a_watch_nobody_pushed_to_for_days_stops_and_says_so(
    registry_db: None, monkeypatch: pytest.MonkeyPatch, since: str
) -> None:
    watch = await _start_watch()
    assert watch.head_moved_at
    monkeypatch.setattr(
        github_app, "get_github_app_installation_token", AsyncMock(return_value="t")
    )
    monkeypatch.setattr(PullRequestClient, "ci", _ci([_check_run(1, "tests", None)]))
    dispatch = AsyncMock(return_value={"run_id": "run-1"})
    monkeypatch.setattr(baby_sit, "dispatch_agent_run", dispatch)

    if since == "before_upgrade":
        # Watches from before heads were timed get the full limit from their next poll.
        watch.head_moved_at = ""
        await baby_sit.WATCHES.save(watch)
        assert await baby_sit.evaluate_watch(watch.key) == "pending"
        stored = await baby_sit.WATCHES.get(watch.key)
        assert stored is not None and stored.head_moved_at
        dispatch.assert_not_awaited()
        watch = stored

    watch.head_moved_at = (datetime.now(UTC) - baby_sit.IDLE_LIMIT).isoformat()
    await baby_sit.WATCHES.save(watch)
    assert await baby_sit.evaluate_watch(watch.key) == "stopped"
    assert await baby_sit.WATCHES.get(watch.key) is None
    dispatch.assert_awaited_once()
    assert dispatch.await_args is not None
    assert "nobody has pushed" in dispatch.await_args.args[1]


@pytest.mark.parametrize("restarted", [False, True])
async def test_a_rerun_the_watch_started_keeps_it_going_past_the_idle_limit(
    registry_db: None, monkeypatch: pytest.MonkeyPatch, restarted: bool
) -> None:
    watch = await _start_watch()
    monkeypatch.setattr(
        github_app, "get_github_app_installation_token", AsyncMock(return_value="t")
    )
    runs = [_check_run(1, "tests", "failure")]
    monkeypatch.setattr(PullRequestClient, "ci", _ci(runs))
    dispatch = AsyncMock(return_value={"run_id": "run-1"})
    monkeypatch.setattr(baby_sit, "dispatch_agent_run", dispatch)

    # Nobody pushed for almost the limit, then the watch started a rerun of the failure.
    watch.head_moved_at = (datetime.now(UTC) - baby_sit.IDLE_LIMIT + timedelta(hours=1)).isoformat()
    await baby_sit.WATCHES.save(watch)
    assert await baby_sit.evaluate_watch(watch.key) == "dispatched"

    # The rerun fails again after the push's limit has passed: the watch reports it.
    stored = await baby_sit.WATCHES.get(watch.key)
    assert stored is not None
    stored.head_moved_at = (datetime.now(UTC) - baby_sit.IDLE_LIMIT).isoformat()
    await baby_sit.WATCHES.save(stored)
    if restarted:
        # Running `/baby-sit` again on the same head keeps the rerun it started.
        await _start_watch()
    runs[:] = [_check_run(2, "tests", "failure")]
    assert await baby_sit.evaluate_watch(watch.key) == "dispatched"
    assert dispatch.await_count == 2


async def test_a_check_required_since_the_cache_filled_holds_the_ready_wakeup(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _start_watch()
    monkeypatch.setattr(HumanReviewRequest, "active_for", AsyncMock(return_value=None))
    monkeypatch.setattr(
        github_app, "get_github_app_installation_token", AsyncMock(return_value="t")
    )
    current = {RequiredCheck("tests"), RequiredCheck("e2e")}

    async def for_branch(*_args: object, recent: bool = False, **_kwargs: object):
        return {RequiredCheck("tests")} if recent else current

    monkeypatch.setattr(RequiredCheck, "for_branch", AsyncMock(side_effect=for_branch))
    monkeypatch.setattr(
        PullRequestClient,
        "ci",
        _ci([{"id": 1, "name": "tests", "status": "completed", "conclusion": "success"}]),
    )
    dispatch = AsyncMock(return_value={"run_id": "run-1"})
    monkeypatch.setattr(baby_sit, "dispatch_agent_run", dispatch)

    assert await baby_sit.evaluate_watch("acme/repo#7") == "pending"
    dispatch.assert_not_awaited()

    current = {RequiredCheck("tests")}
    assert await baby_sit.evaluate_watch("acme/repo#7") != "pending"
    dispatch.assert_awaited_once()


async def test_a_rest_reread_still_running_holds_the_ready_wakeup(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _start_watch()
    monkeypatch.setattr(HumanReviewRequest, "active_for", AsyncMock(return_value=None))
    monkeypatch.setattr(
        github_app, "get_github_app_installation_token", AsyncMock(return_value="t")
    )
    pinned = {RequiredCheck("Corridor Review", 1177339)}
    monkeypatch.setattr(RequiredCheck, "for_branch", AsyncMock(return_value=pinned))
    hidden = {**_check_run(1, "Corridor Review", "success"), "app": {"id": None}}
    monkeypatch.setattr(PullRequestClient, "ci", _ci([hidden]))
    rerun = {**_check_run(2, "Corridor Review", None), "app": {"id": 1177339}}
    monkeypatch.setattr(
        RepoClient, "commit_ci_over_rest", AsyncMock(return_value=CommitCI([rerun], []))
    )
    dispatch = AsyncMock(return_value={"run_id": "run-1"})
    monkeypatch.setattr(baby_sit, "dispatch_agent_run", dispatch)

    assert await baby_sit.evaluate_watch("acme/repo#7") == "pending"
    dispatch.assert_not_awaited()


async def test_queue_removal_wakes_a_green_watch_once_and_follows_the_repair(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    watch = await _start_watch()
    watch.head_moved_at = (datetime.now(UTC) - timedelta(days=4)).isoformat()
    watch.ready_head_sha = watch.head_sha
    await baby_sit.WATCHES.save(watch)
    monkeypatch.setattr(
        github_app, "get_github_app_installation_token", AsyncMock(return_value="t")
    )
    monkeypatch.setattr(HumanReviewRequest, "active_for", AsyncMock(return_value=None))
    monkeypatch.setattr(
        RequiredCheck, "for_branch", AsyncMock(return_value={RequiredCheck("tests")})
    )
    dispatch = AsyncMock(return_value={"run_id": "run-1"})
    monkeypatch.setattr(baby_sit, "dispatch_agent_run", dispatch)
    ci = _ci([_check_run(1, "tests", "success")])
    green = ci.return_value
    ci.return_value = replace(green, queued=True)
    monkeypatch.setattr(PullRequestClient, "ci", ci)

    assert await baby_sit.evaluate_watch(watch.key) == "queued"
    with monkeypatch.context() as resting:
        resting.setattr(baby_sit, "PENDING_RECHECK", timedelta(minutes=30))
        assert await baby_sit.evaluate_watch(watch.key) == "resting"
    denied = GraphQLError([{"type": "FORBIDDEN", "message": "denied"}])
    ci.side_effect = denied
    for _ in range(baby_sit.MAX_EVALUATION_ERRORS - 1):
        assert await baby_sit.evaluate_watch(watch.key) == "error"
    ci.side_effect = None
    ci.return_value = replace(green, queued=None)
    assert await baby_sit.evaluate_watch(watch.key) == "queue_unknown"
    ci.side_effect = denied
    assert await baby_sit.evaluate_watch(watch.key) == "error"
    ci.side_effect = None
    for _ in range(baby_sit.MAX_EVALUATION_ERRORS - 2):
        assert await baby_sit.evaluate_watch(watch.key) == "queue_unknown"
    dispatch.assert_not_awaited()
    for _ in range(2):
        assert await baby_sit.evaluate_watch(watch.key) == "queue_unknown"
    dispatch.assert_awaited_once()
    assert "cannot verify its merge queue membership" in dispatch.await_args.args[1]
    dispatch.reset_mock()

    removal = QueueRemoval.model_validate({"id": "RFMQE_1", "createdAt": datetime.now(UTC)})
    ci.return_value = replace(green, queued=False, queue_removal=removal)
    assert await baby_sit.evaluate_watch(watch.key) == "dispatched"
    assert removal.id in dispatch.await_args.args[1]
    assert await baby_sit.evaluate_watch(watch.key) == "watching"
    updated = await baby_sit.WATCHES.get(watch.key)
    assert updated is not None and updated.queue_unknown_reads == 0
    dispatch.assert_awaited_once()

    ci.return_value = replace(ci.return_value, head_sha="head-2")
    await baby_sit.wake_watch(watch.owner, watch.repo, watch.pr_number)
    assert await baby_sit.evaluate_watch(watch.key) == "watching"
    assert removal.id in dispatch.await_args.args[1]
    assert "head-2" in dispatch.await_args.args[1]
    assert dispatch.await_count == 2

    ci.return_value = replace(ci.return_value, queued=True)
    await baby_sit.wake_watch(watch.owner, watch.repo, watch.pr_number)
    assert await baby_sit.evaluate_watch(watch.key) == "queued"
    ci.return_value = replace(ci.return_value, state="closed", merged=True, queued=False)
    assert await baby_sit.evaluate_watch(watch.key) == "stopped"
    assert "merged" in dispatch.await_args.args[1]
    assert await baby_sit.WATCHES.get(watch.key) is None


@pytest.mark.parametrize(
    "checks_at_removal", [[_check_run(1, "tests", None)], [_check_run(2, "lint", "success")]]
)
async def test_dequeue_waiting_on_same_head_gets_ready_wakeup(
    registry_db: None, monkeypatch: pytest.MonkeyPatch, checks_at_removal: list[dict[str, object]]
) -> None:
    watch = await _start_watch()
    watch.ready_head_sha = watch.head_sha
    await baby_sit.WATCHES.save(watch)
    monkeypatch.setattr(
        github_app, "get_github_app_installation_token", AsyncMock(return_value="t")
    )
    monkeypatch.setattr(HumanReviewRequest, "active_for", AsyncMock(return_value=None))
    monkeypatch.setattr(
        RequiredCheck, "for_branch", AsyncMock(return_value={RequiredCheck("tests")})
    )
    dispatch = AsyncMock(return_value={"run_id": "run-1"})
    monkeypatch.setattr(baby_sit, "dispatch_agent_run", dispatch)
    removal = QueueRemoval.model_validate({"id": "RFMQE_1", "createdAt": datetime.now(UTC)})
    ci = _ci(checks_at_removal)
    ci.return_value = replace(ci.return_value, queued=False, queue_removal=removal)
    monkeypatch.setattr(PullRequestClient, "ci", ci)

    assert await baby_sit.evaluate_watch(watch.key) == "dispatched"
    ci.return_value = replace(
        _ci([_check_run(1, "tests", "success")]).return_value, queued=False, queue_removal=removal
    )
    assert await baby_sit.evaluate_watch(watch.key) == "watching"
    assert dispatch.await_count == 2
    assert "has finished CI without a failure" in dispatch.await_args.args[1]
    assert removal.id in dispatch.await_args.args[1]


async def test_auto_fix_conflict_wakes_once_per_head(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    watch = await _start_watch(auto_fix=True)
    dispatched: list[str] = []
    monkeypatch.setattr(
        github_app, "get_github_app_installation_token", AsyncMock(return_value="t")
    )
    monkeypatch.setattr(
        baby_sit,
        "dispatch_agent_run",
        AsyncMock(side_effect=lambda _t, msg, *a, **k: dispatched.append(msg)),
    )
    ci = PullRequestCI(
        state="open",
        merged=False,
        head_sha="head-1",
        head_ref="feature",
        base_ref="main",
        checks=CommitCI(runs=[], statuses=[]),
        conflicting=True,
    )
    monkeypatch.setattr(PullRequestClient, "ci", AsyncMock(return_value=ci))

    assert await baby_sit.evaluate_watch(watch.key) == "dispatched"
    assert len(dispatched) == 1 and "--conflict" in dispatched[0]
    assert await baby_sit.evaluate_watch(watch.key) == "pending" and len(dispatched) == 1

    # Passing checks while still conflicted must not clear conflict state or re-dispatch.
    monkeypatch.setattr(baby_sit, "READY_RECHECK", timedelta(0))
    monkeypatch.setattr(
        RequiredCheck, "for_branch", AsyncMock(return_value={RequiredCheck("tests")})
    )
    passing_ci = replace(
        ci,
        checks=CommitCI(
            runs=[{"id": 1, "name": "tests", "status": "completed", "conclusion": "success"}],
            statuses=[],
        ),
    )
    monkeypatch.setattr(PullRequestClient, "ci", AsyncMock(return_value=passing_ci))
    assert await baby_sit.evaluate_watch(watch.key) == "watching"
    saved = await baby_sit.WATCHES.get(watch.key)
    assert saved is not None and saved.conflicting and saved.fix_pushes == 1
    assert await baby_sit.evaluate_watch(watch.key) == "watching" and len(dispatched) == 1


async def test_auto_fix_comment_webhook_filters_coalesces_tracks_edits_and_caps_loops(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    watch = await _start_watch(auto_fix=True)
    dispatched: list[str] = []
    monkeypatch.setattr(
        baby_sit,
        "dispatch_agent_run",
        AsyncMock(side_effect=lambda _t, msg, *a, **k: dispatched.append(msg)),
    )
    monkeypatch.setattr(baby_sit, "MAX_COMMENT_WAKES", 2)
    base_pr = {
        "repository": {"owner": {"login": "Acme"}, "name": "Repo"},
        "pull_request": {"number": 7, "state": "open", "user": {"login": "pr-author"}},
    }

    def _comment(
        body: str,
        updated_at: str,
        *,
        cid: int = 10,
        author: str = "reviewer",
        action: str = "edited",
        review_id: int | None = None,
    ) -> dict[str, object]:
        comment: dict[str, object] = {
            "id": cid,
            "user": {"login": author, "type": "User"},
            "author_association": "MEMBER",
            "body": body,
            "updated_at": updated_at,
            "path": "app.py",
            "line": 12,
        }
        if review_id is not None:
            comment["pull_request_review_id"] = review_id
        return {**base_pr, "action": action, "comment": comment}

    t1, t2, t3, t4 = ((datetime.now(UTC) + timedelta(minutes=m)).isoformat() for m in (1, 2, 3, 4))
    send = baby_sit.handle_comment_webhook
    rc = "pull_request_review_comment"
    assert await send(_comment("fix", t1, author="pr-author"), rc) == "ignored"
    assert await send(_comment("Bot is reviewing...", t1), rc) == "ignored"
    long_robin_review = {
        **base_pr,
        "action": "submitted",
        "review": {
            "id": 98,
            "user": {"login": "custom-robin-staging[bot]", "type": "Bot"},
            "author_association": "NONE",
            "state": "commented",
            "body": "x" * 4200 + "\n<!-- open-swe-reviewer sha=abc -->",
            "submitted_at": t1,
        },
    }
    assert await send(long_robin_review, "pull_request_review") == "ignored"
    assert await send(_comment("Later", t3, cid=11), rc) == "dispatched"
    assert await send(_comment("Earlier", t2, cid=10), rc) == "dispatched"
    assert await send(_comment("Earlier", t2, cid=10), rc) == "duplicate"
    assert await send(_comment("Third", t4, cid=12), rc) == "capped"
    saved = await baby_sit.WATCHES.get(watch.key)
    assert saved is not None and saved.active

    # Review submission batches inline comments; edits still wake on body change.
    monkeypatch.setattr(baby_sit, "MAX_COMMENT_WAKES", 5)
    monkeypatch.setattr(
        github_app, "get_github_app_installation_token", AsyncMock(return_value="t")
    )
    monkeypatch.setattr(
        PullRequestClient,
        "review_inline_comments",
        AsyncMock(return_value=[{"id": 50, "path": "app.py", "body": "Cleanup nit"}]),
    )

    def _review(body: str, action: str = "submitted") -> dict[str, object]:
        return {
            **base_pr,
            "action": action,
            "review": {
                "id": 99,
                "user": {"login": "reviewer", "type": "User"},
                "author_association": "MEMBER",
                "state": "commented",
                "body": body,
                "submitted_at": t1,
            },
        }

    assert await send(_review("Looks good"), "pull_request_review") == "dispatched"
    assert "> Cleanup nit" in dispatched[-1]
    assert (
        await send(_comment("Cleanup nit", t2, cid=50, action="created", review_id=99), rc)
        == "duplicate"
    )
    assert (
        await send(_comment("Cleanup nit (v2)", t2, cid=50, action="edited", review_id=99), rc)
        == "dispatched"
    )
    assert await send(_review("Null check bug", "edited"), "pull_request_review") == "dispatched"
    assert "Cleanup nit" not in dispatched[-1] and "Null check bug" in dispatched[-1]

    await _start_watch(auto_fix=True, address_comments=False)
    restarted = await _start_watch()
    assert restarted.auto_fix is True and restarted.address_comments is False


async def test_auto_fix_preserves_active_merge_ready_watch(registry_db: None) -> None:
    key = baby_sit.watch_key("Acme", "Repo", 7)
    now = now_iso()
    watch = baby_sit.BabySitWatch(
        key=key,
        active=True,
        merge_ready=baby_sit.MergeReady(
            author_id=1, user_id=uuid7(), base="main", thread_id="recovery-thread"
        ),
        thread_id="recovery-thread",
        owner="acme",
        repo="repo",
        pr_number=7,
        pr_url="https://github.com/Acme/Repo/pull/7",
        head_sha="head-1",
        head_ref="feature",
        installation_id=42,
        run_config={"source": "dashboard"},
        source_context=SourceContext(),
        head_moved_at=now,
        created_at=now,
        updated_at=now,
    )
    await baby_sit.WATCHES.save(watch)

    for tid in ("recovery-thread", "other-thread"):
        with pytest.raises(baby_sit.BabySitError, match="Merge when ready"):
            await baby_sit.start_watch(
                pr_ref=GitHubPrRef("Acme", "Repo", 7, watch.pr_url),
                title="Fix",
                head_sha="head-1",
                head_ref="feature",
                installation_id=42,
                thread_id=tid,
                run_config={"source": "dashboard"},
                source_context=SourceContext(),
                auto_fix=True,
            )

    assert await baby_sit.stop_watch(key, auto_fix_only=True) is False
    saved = await baby_sit.WATCHES.get(key)
    assert saved is not None and saved.active and saved.merge_ready is not None


async def test_a_blocked_run_stops_the_watch_that_would_wake_its_thread(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    watch = await _start_watch()
    notify = AsyncMock(return_value=True)
    monkeypatch.setattr(baby_sit, "post_slack_thread_reply", notify)

    assert await baby_sit.stop_after_refusal("another-thread") == []
    assert await baby_sit.WATCHES.get(watch.key) is not None

    assert await baby_sit.stop_after_refusal(watch.thread_id) == [
        "https://github.com/acme/repo/pull/7"
    ]
    assert await baby_sit.WATCHES.get(watch.key) is None
    notify.assert_awaited_once()
    assert notify.await_args is not None
    assert notify.await_args.args[:2] == ("C1", "1.2")
    assert "model provider blocked" in notify.await_args.args[2]
    assert notify.await_args.kwargs["notice"] == SlackNotice(
        kind="baby_sit_stopped", key=f"acme/repo#7:{watch.created_at}"
    )


def test_baby_sit_dispatch_config_blocks_direct_user_tools() -> None:
    from openswe.run_config import RunConfig
    from openswe.tools.access import direct_user_run

    watch = baby_sit.BabySitWatch(
        key="acme/repo#7",
        thread_id="thread-1",
        owner="acme",
        repo="repo",
        pr_number=7,
        pr_url="https://github.com/acme/repo/pull/7",
        run_config={"source": "dashboard", "github_login": "ada"},
    )
    configurable = watch.dispatch_config()
    assert configurable["watch_key"] == "acme/repo#7"
    assert direct_user_run(RunConfig.parse(configurable)) is False


def test_merge_ready_status_enforces_author_private_same_repo_intent() -> None:
    from openswe.github.pull_request_status import MergeReadyStatus

    def _status(**overrides: object) -> MergeReadyStatus:
        pr: dict[str, object] = {
            "state": "OPEN",
            "isDraft": False,
            "isInMergeQueue": False,
            "mergeStateStatus": "BEHIND",
            "mergeable": "MERGEABLE",
            "reviewDecision": "APPROVED",
            "headRefOid": "head-1",
            "headRefName": "feat",
            "baseRefName": "main",
            "headRepository": {"nameWithOwner": "Acme/Repo"},
            "author": {"databaseId": 1},
            "autoMergeRequest": {"enabledBy": {"databaseId": 1}},
        }
        pr.update(overrides)
        return MergeReadyStatus.model_validate(
            {
                "viewer": {"databaseId": 1},
                "repository": {
                    "isPrivate": overrides.get("isPrivate", True),
                    "viewerPermission": overrides.get("viewerPermission", "WRITE"),
                    "pullRequest": pr,
                },
            }
        )

    assert _status().allows(1, "acme/repo") is True
    assert _status(autoMergeRequest=None, isInMergeQueue=True).allows(1, "acme/repo") is True
    assert _status(autoMergeRequest=None, isInMergeQueue=False).allows(1, "acme/repo") is False
    assert (
        _status(autoMergeRequest={"enabledBy": {"databaseId": 2}}).allows(1, "acme/repo") is False
    )
    assert _status(isDraft=True).allows(1, "acme/repo") is False
    assert _status(isPrivate=False).allows(1, "acme/repo") is False
    assert _status(viewerPermission="READ").allows(1, "acme/repo") is False
    assert _status(headRepository={"nameWithOwner": "fork/repo"}).allows(1, "acme/repo") is False


@pytest.mark.parametrize("merge_state", ["BEHIND", "BLOCKED"])
async def test_merge_ready_updates_clean_branch_without_creating_thread_or_running_agent(
    registry_db: None, monkeypatch: pytest.MonkeyPatch, merge_state: str
) -> None:
    from openswe.dashboard.personal_settings import patch_personal_settings
    from openswe.dashboard.settings import SettingsUpdate, upsert_instance_settings
    from openswe.jobs import kinds, queue
    from openswe.threads import runs
    from openswe.users import User

    monkeypatch.setenv("ALLOWED_GITHUB_USERS", "ada")
    user = await User.sign_in("github", "1", login="ada")
    monkeypatch.setattr(
        github_app, "get_github_app_installation_token", AsyncMock(return_value="t")
    )
    monkeypatch.setattr(
        "openswe.dashboard.profiles.get_valid_access_token", AsyncMock(return_value="u")
    )
    create, dispatch, update_branch = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(runs, "create_dashboard_thread_record", create)
    monkeypatch.setattr(baby_sit, "dispatch_agent_run", dispatch)
    monkeypatch.setattr(PullRequestClient, "update_branch", update_branch)
    pr = {
        "state": "OPEN",
        "headRefOid": "head-1",
        "headRefName": "feat",
        "baseRefName": "main",
        "mergeStateStatus": merge_state,
        "mergeable": "MERGEABLE",
        "reviewDecision": "APPROVED",
        "headRepository": {"nameWithOwner": "Acme/Repo"},
        "author": {"databaseId": 1},
        "isDraft": False,
        "isInMergeQueue": False,
        "autoMergeRequest": {"enabledBy": {"databaseId": 1}},
    }
    monkeypatch.setattr(
        RepoClient,
        "graphql",
        AsyncMock(
            return_value={
                "viewer": {"databaseId": 1},
                "repository": {"isPrivate": True, "viewerPermission": "WRITE", "pullRequest": pr},
            }
        ),
    )
    monkeypatch.setattr(PullRequestClient, "ci", _ci([_check_run(1, "build", "success")]))
    monkeypatch.setattr(RequiredCheck, "for_branch", AsyncMock(return_value={RequiredCheck("new")}))
    payload = {
        "action": "auto_merge_enabled",
        "installation": {"id": 42},
        "sender": {"id": 1, "type": "User"},
        "repository": {"owner": {"login": "Acme"}, "name": "Repo", "private": True},
        "pull_request": {
            "number": 7,
            "draft": False,
            "user": {"id": 1},
            "head": {"repo": {"full_name": "Acme/Repo"}},
        },
    }

    with pytest.raises(ValueError, match="not enabled"):
        await patch_personal_settings("ada", {"baby_sit_on_auto_merge": True})
    assert await baby_sit.handle_pull_request_webhook(payload) == "ignored"

    await upsert_instance_settings(SettingsUpdate(baby_sit_on_auto_merge_enabled=True))
    assert await baby_sit.handle_pull_request_webhook(payload) == "ignored"
    await patch_personal_settings("ada", {"baby_sit_on_auto_merge": True})
    assert await baby_sit.handle_pull_request_webhook(payload) == "scheduled"
    job = await queue.get(f"merge_ready_watch:acme/repo#7:{user.id}")
    assert job is not None

    pr["autoMergeRequest"] = {"enabledBy": {"databaseId": 2}}
    assert await kinds._merge_ready(job) == "ignored"
    update_branch.assert_not_awaited()

    pr["autoMergeRequest"] = {"enabledBy": {"databaseId": 1}}
    monkeypatch.setattr(PullRequestClient, "ci", _ci([]))
    assert await kinds._merge_ready(job) == "watching"
    update_branch.assert_not_awaited()

    monkeypatch.setattr(PullRequestClient, "ci", _ci([_check_run(1, "build", "success")]))
    assert await kinds._merge_ready(job) == "updated"
    update_branch.assert_awaited_once_with("head-1")
    create.assert_not_awaited()
    dispatch.assert_not_awaited()

    # Duplicate enable / re-evaluation on same head does not double-update and sets green_at.
    assert await kinds._merge_ready(job) == "watching"
    watch = await baby_sit.WATCHES.get("acme/repo#7")
    assert watch is not None and watch.merge_ready is not None
    assert watch.merge_ready.refreshes == 1
    assert watch.thread_id == ""
    assert watch.green_at != ""
    update_branch.assert_awaited_once()


async def test_merge_ready_lazily_creates_thread_on_failure_and_handles_retarget_dequeue_and_killswitch(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openswe.dashboard.personal_settings import patch_personal_settings
    from openswe.dashboard.settings import SettingsUpdate, upsert_instance_settings
    from openswe.jobs import kinds, queue
    from openswe.notifications.service import AppNotification
    from openswe.threads import runs
    from openswe.users import User

    monkeypatch.setenv("ALLOWED_GITHUB_USERS", "ada")
    user = await User.sign_in("github", "1", login="ada")
    await upsert_instance_settings(SettingsUpdate(baby_sit_on_auto_merge_enabled=True))
    await patch_personal_settings("ada", {"baby_sit_on_auto_merge": True})
    monkeypatch.setattr(
        github_app, "get_github_app_installation_token", AsyncMock(return_value="t")
    )
    monkeypatch.setattr(
        "openswe.dashboard.profiles.get_valid_access_token", AsyncMock(return_value="u")
    )
    create, dispatch, notify = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(runs, "create_dashboard_thread_record", create)
    monkeypatch.setattr(baby_sit, "dispatch_agent_run", dispatch)
    monkeypatch.setattr(AppNotification, "send", notify)
    pr = {
        "state": "OPEN",
        "headRefOid": "head-1",
        "headRefName": "feat",
        "baseRefName": "main",
        "mergeStateStatus": "BLOCKED",
        "mergeable": "MERGEABLE",
        "reviewDecision": "APPROVED",
        "headRepository": {"nameWithOwner": "Acme/Repo"},
        "author": {"databaseId": 1},
        "isDraft": False,
        "isInMergeQueue": False,
        "autoMergeRequest": {"enabledBy": {"databaseId": 1}},
    }
    monkeypatch.setattr(
        RepoClient,
        "graphql",
        AsyncMock(
            return_value={
                "viewer": {"databaseId": 1},
                "repository": {"isPrivate": True, "viewerPermission": "WRITE", "pullRequest": pr},
            }
        ),
    )
    ci_state = [_check_run(1, "build", "failure")]
    monkeypatch.setattr(
        PullRequestClient,
        "ci",
        AsyncMock(
            side_effect=lambda *a, **kw: PullRequestCI(
                state="open",
                merged=False,
                head_sha=str(pr["headRefOid"]),
                head_ref="feat",
                base_ref=str(pr["baseRefName"]),
                checks=CommitCI(runs=list(ci_state), statuses=[]),
                queued=bool(pr["isInMergeQueue"]),
            )
        ),
    )
    payload = {
        "action": "auto_merge_enabled",
        "installation": {"id": 42},
        "sender": {"id": 1, "type": "User"},
        "repository": {"owner": {"login": "Acme"}, "name": "Repo", "private": True},
        "pull_request": {
            "number": 7,
            "draft": False,
            "user": {"id": 1},
            "head": {"repo": {"full_name": "Acme/Repo"}},
        },
    }
    assert await baby_sit.handle_pull_request_webhook(payload) == "scheduled"
    job = await queue.get(f"merge_ready_watch:acme/repo#7:{user.id}")
    assert job is not None

    # Failing CI lazily opens one private thread, sets watch_key, and does not spend refresh budget.
    assert await kinds._merge_ready(job) == "dispatched"
    create.assert_awaited_once()
    assert create.await_args is not None
    assert create.await_args.kwargs["visibility"] == "private"
    dispatch.assert_awaited_once()
    assert dispatch.await_args is not None
    assert dispatch.await_args.kwargs["on_behalf_of"] == user.id
    assert dispatch.await_args.args[2]["watch_key"] == "acme/repo#7"
    watch = await baby_sit.WATCHES.get("acme/repo#7")
    assert watch is not None and watch.merge_ready is not None
    assert watch.merge_ready.refreshes == 0
    first_thread_id = watch.merge_ready.thread_id
    assert first_thread_id != ""

    # Retargeting base branch replaces the obsolete watch atomically and reuses the author's thread.
    pr["baseRefName"] = "release"
    ci_state[:] = [_check_run(2, "build", "success")]
    pr["mergeStateStatus"] = "CLEAN"
    assert await kinds._merge_ready(job) == "watching"
    retargeted = await baby_sit.WATCHES.get("acme/repo#7")
    assert retargeted is not None and retargeted.merge_ready is not None
    assert retargeted.merge_ready.base == "release"
    assert retargeted.merge_ready.thread_id == first_thread_id
    create.assert_awaited_once()

    # Entering the merge queue stays quiet; eviction notifies the author instead of stopping silently.
    pr["autoMergeRequest"] = None
    pr["isInMergeQueue"] = True
    assert await baby_sit.wake_watch("Acme", "Repo", 7) == "watching"
    assert await baby_sit.evaluate_watch("acme/repo#7") == "queued"
    pr["isInMergeQueue"] = False
    assert await baby_sit.wake_watch("Acme", "Repo", 7) == "watching"
    assert await baby_sit.evaluate_watch("acme/repo#7") == "stopped"
    assert await baby_sit.WATCHES.get("acme/repo#7") is None
    notify.assert_awaited_once()
    assert "merge queue" in notify.await_args.kwargs["body"]

    # Restart, then turning the instance feature flag off acts as an immediate killswitch.
    pr["autoMergeRequest"] = {"enabledBy": {"databaseId": 1}}
    assert await kinds._merge_ready(job) == "watching"
    assert await baby_sit.WATCHES.get("acme/repo#7") is not None
    await upsert_instance_settings(SettingsUpdate(baby_sit_on_auto_merge_enabled=False))
    assert await baby_sit.handle_pull_request_webhook(payload) == "ignored"
    assert await baby_sit.wake_watch("Acme", "Repo", 7) == "watching"
    assert await baby_sit.evaluate_watch("acme/repo#7") == "stopped"
    assert await baby_sit.WATCHES.get("acme/repo#7") is None
