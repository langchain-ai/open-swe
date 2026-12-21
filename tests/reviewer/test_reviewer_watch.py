"""Unit tests for the watch-mode webhook handlers."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from pydantic import JsonValue

from openswe.github import webhook as github_webhooks
from openswe.review.approvals import ApprovalPolicy
from openswe.review.assessment_feedback import PublishedAssessment
from openswe.review.publish import ReviewCheckResult, settle_review_check_run
from openswe.thread_ids import mda_successor_thread_id
from openswe.threads import index, succession
from openswe.threads.index import live_thread_id

pytestmark = pytest.mark.usefixtures("no_local_threads", "registry_db")


@pytest.fixture(autouse=True)
def _approval_mode_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(github_webhooks, "approval_mode_for", AsyncMock(return_value="off"))


def _push_payload(
    *,
    ref: str,
    after: str,
    owner: str = "lc",
    name: str = "repo",
    private: bool | None = None,
    repo_id: int | None = None,
) -> dict[str, Any]:
    repository: dict[str, Any] = {"owner": {"login": owner}, "name": name}
    if private is not None:
        repository["private"] = private
    if repo_id is not None:
        repository["id"] = repo_id
    return {
        "ref": ref,
        "after": after,
        "repository": repository,
        "sender": {"login": "alice", "id": 7},
    }


def _pr_close_payload(*, action: str, number: int = 7) -> dict[str, Any]:
    return {
        "action": action,
        "repository": {"owner": {"login": "lc"}, "name": "repo"},
        "pull_request": {"number": number, "head": {"ref": "feat-x"}},
    }

    # If we got here without crashing and with no other patches needed, the
    # function returned early on the deletion check.


@pytest.mark.asyncio
async def test_push_event_skips_when_thread_not_watching() -> None:
    payload = _push_payload(ref="refs/heads/feat-x", after="newsha")
    pr = {
        "number": 7,
        "html_url": "https://github.com/lc/repo/pull/7",
        "title": "T",
        "head": {"sha": "newsha", "ref": "feat-x"},
        "base": {"sha": "basesha", "ref": "main"},
    }
    fake_client = MagicMock()
    fake_client.runs.create = AsyncMock()

    with (
        patch(
            "openswe.webhooks.common.is_repo_auto_review_enabled",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch(
            "openswe.webhooks.common.get_github_app_installation_token",
            new_callable=AsyncMock,
            return_value="t",
        ),
        patch(
            "openswe.webhooks.common.fetch_open_pr_for_branch",
            new_callable=AsyncMock,
            return_value=pr,
        ),
        patch(
            "openswe.webhooks.common.get_thread_metadata_safe",
            new_callable=AsyncMock,
            return_value={"kind": "reviewer", "watch": False},
        ),
        patch("openswe.webhooks.common.get_client", return_value=fake_client),
    ):
        await github_webhooks.process_github_push_event(payload)
    fake_client.runs.create.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "approval_mode,policy,storage_fails,check_fails",
    [
        ("off", None, False, False),
        ("off", None, False, True),
        ("off", None, True, False),
        ("dry_run", None, False, False),
        ("dry_run", "Policy", False, False),
        ("approve", None, False, False),
        ("approve", "Policy", False, False),
    ],
)
async def test_push_event_skips_when_pr_diff_unchanged_since_last_review(
    monkeypatch: pytest.MonkeyPatch,
    approval_mode: str,
    policy: str | None,
    storage_fails: bool,
    check_fails: bool,
) -> None:
    payload = _push_payload(ref="refs/heads/feat-x", after="b" * 40)
    pr = {
        "number": 7,
        "html_url": "https://github.com/lc/repo/pull/7",
        "title": "T",
        "head": {"sha": "b" * 40, "ref": "feat-x"},
        "base": {"sha": "basesha", "ref": "main"},
    }
    fake_client = MagicMock()
    fake_client.runs.create = AsyncMock()
    predecessor = github_webhooks.reviewer_thread_id("lc", "repo", 7)
    successor = mda_successor_thread_id(predecessor)
    await index.create(
        predecessor,
        runtime="local",
        metadata={
            "kind": "reviewer",
            "watch": True,
            "last_reviewed_sha": "a" * 40,
            "last_reviewed_base_sha": "previous-parent",
        },
    )
    monkeypatch.setattr(index, "live_thread_id", live_thread_id)

    async def create(thread_id: str, *, title: str, metadata: dict[str, JsonValue]) -> None:
        await index.create(thread_id, runtime="mda", metadata=metadata)

    async def read_metadata(thread_id: str) -> dict[str, JsonValue]:
        thread = await index.get(thread_id)
        assert thread is not None and thread.runtime == "mda"
        return thread.metadata

    monkeypatch.setattr(succession.THREADS, "create", create)
    monkeypatch.setattr(succession.THREADS.copies, "start", MagicMock())
    assessment = PublishedAssessment(
        review_id=19,
        owner="lc",
        repo="repo",
        pr_number=7,
        head_sha="a" * 40,
        risk_score=3,
        decision="needs_human_review",
        explanation="Needs human judgment.",
    )
    saved_assessments: list[PublishedAssessment] = []

    with (
        patch.object(PublishedAssessment, "latest", AsyncMock(return_value=assessment)),
        patch.object(
            PublishedAssessment, "save", autospec=True, side_effect=saved_assessments.append
        ),
        patch("openswe.github.webhook.Walkthrough.carry_forward", AsyncMock()),
        patch("openswe.github.webhook.approval_mode_for", AsyncMock(return_value=approval_mode)),
        patch(
            "openswe.github.webhook.approval_policy_for_review",
            AsyncMock(return_value=ApprovalPolicy(approvals_md=policy) if policy else None),
        ),
        patch(
            "openswe.github.webhook.PullRequest.link_review",
            AsyncMock(side_effect=RuntimeError("Storage unavailable") if storage_fails else None),
        ) as completion,
        patch(
            "openswe.webhooks.common.is_repo_auto_review_enabled",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch(
            "openswe.webhooks.common.get_github_app_installation_token_with_expiry",
            new_callable=AsyncMock,
            return_value=("t", None),
        ),
        patch(
            "openswe.webhooks.common.fetch_open_pr_for_branch",
            new_callable=AsyncMock,
            return_value=pr,
        ),
        patch(
            "openswe.webhooks.common._fetch_compare_diff",
            new_callable=AsyncMock,
            side_effect=[
                "diff --git a/f b/f\nindex 111..222 100644\n--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+child\n",
                "diff --git a/f b/f\nindex 333..444 100644\n--- a/f\n+++ b/f\n@@ -21 +21 @@\n-old\n+child\n",
            ],
        ),
        patch("openswe.webhooks.common.queue.schedule", new_callable=AsyncMock) as schedule,
        patch("openswe.review.publish.get_thread_metadata", read_metadata),
        patch(
            "openswe.webhooks.common.create_review_check_run",
            new_callable=AsyncMock,
            return_value=42,
        ) as create_check,
        patch(
            "openswe.review.publish.complete_review_check_run",
            new_callable=AsyncMock,
            return_value=not check_fails,
        ) as complete_check,
        patch("openswe.webhooks.common.get_client", return_value=fake_client),
    ):
        if storage_fails:
            with pytest.raises(RuntimeError, match="Storage unavailable"):
                await github_webhooks.process_github_push_event(payload)
            assert (await read_metadata(successor))["last_reviewed_sha"] == "a" * 40
            create_check.assert_not_awaited()
            complete_check.assert_not_awaited()
            return
        await github_webhooks.process_github_push_event(payload)
        schedule.assert_awaited_once()
        assert schedule.await_args is not None
        assert schedule.await_args.args[1]["check_run_id"] == 42
        if check_fails:
            metadata = await read_metadata(successor)
            assert metadata["review_check_run_id"] == 42
            pending = ReviewCheckResult.model_validate(metadata["review_check_pending_result"])
            assert pending.conclusion == "success"
            assert pending.title == "No new changes to review"
            complete_check.return_value = True
            await settle_review_check_run(
                thread_id=successor,
                owner="lc",
                repo="repo",
                token="t",
                **pending.model_dump(),
            )
        metadata = await read_metadata(successor)
        assert metadata["review_check_run_id"] is None
        assert metadata["review_check_pending_result"] is None

    completion.assert_awaited_once_with(
        reviewer_thread_id=successor,
        head_sha="b" * 40,
    )
    fake_client.runs.create.assert_not_called()
    assert metadata["last_reviewed_sha"] == "b" * 40
    assert metadata["last_reviewed_base_sha"] == "basesha"
    assert saved_assessments[0].head_sha == "b" * 40
    assert saved_assessments[0].decision == "needs_human_review"
    assert saved_assessments[0].approved is False
    # Even without a re-review, a settled check lands on the new head so the
    # review stays visible after the head moves.
    create_check.assert_awaited_once()
    assert create_check.await_args is not None
    assert create_check.await_args.kwargs["head_sha"] == "b" * 40
    assert complete_check.await_count == (2 if check_fails else 1)
    assert complete_check.await_args is not None
    assert complete_check.await_args.kwargs["check_run_id"] == 42
    assert complete_check.await_args.kwargs["conclusion"] == "success"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["pr_head", "fork_stale_pr_head", "raced_thread_head", "restored_after_unpublished"]
)
async def test_unchanged_push_guards_stale_deliveries_but_allows_patch_restore(
    case: str,
) -> None:
    payload = _push_payload(ref="refs/heads/feat-x", after="b" * 40, repo_id=123)
    pr = {
        "number": 7,
        "html_url": "https://github.com/lc/repo/pull/7",
        "title": "T",
        "head": {
            "sha": "c" * 40 if case == "pr_head" else "b" * 40,
            "ref": "feat-x",
            "repo": {"id": 456 if case == "fork_stale_pr_head" else 123},
        },
        "base": {"sha": "basesha", "ref": "main"},
    }
    initial = {
        "kind": "reviewer",
        "watch": True,
        "last_reviewed_sha": "a" * 40,
        "head_sha": "a" * 40 if case == "raced_thread_head" else "c" * 40,
    }
    later = {**initial, "head_sha": "c" * 40}
    set_metadata = AsyncMock()
    link_review = AsyncMock()

    with (
        patch.object(PublishedAssessment, "latest", AsyncMock(return_value=None)),
        patch("openswe.github.webhook.PullRequest.link_review", link_review),
        patch("openswe.github.webhook.Walkthrough.carry_forward", AsyncMock()),
        patch("openswe.webhooks.common.enforce_public_repo_org_gate", AsyncMock(return_value=None)),
        patch("openswe.webhooks.common.is_repo_auto_review_enabled", AsyncMock(return_value=True)),
        patch(
            "openswe.webhooks.common.get_github_app_installation_token_with_expiry",
            AsyncMock(return_value=("t", None)),
        ),
        patch("openswe.webhooks.common.fetch_open_pr_for_branch", AsyncMock(return_value=pr)),
        patch(
            "openswe.github.pull_request_status.PullRequestClient.head_sha",
            AsyncMock(return_value="c" * 40),
        ),
        patch(
            "openswe.webhooks.common.get_thread_metadata_safe",
            AsyncMock(side_effect=[initial, later]),
        ),
        patch(
            "openswe.webhooks.common.is_pr_diff_unchanged_since_last_review",
            AsyncMock(return_value=True),
        ),
        patch("openswe.webhooks.common.set_reviewer_thread_metadata", set_metadata),
        patch("openswe.webhooks.common.create_review_check_run", AsyncMock(return_value=None)),
    ):
        if case == "fork_stale_pr_head":
            await github_webhooks.process_github_pr_synchronize({**payload, "pull_request": pr})
        else:
            await github_webhooks.process_github_push_event(payload)

    if case == "restored_after_unpublished":
        link_review.assert_awaited_once()
        set_metadata.assert_awaited_once()
        assert set_metadata.await_args is not None
        assert set_metadata.await_args.kwargs["head_sha"] == "b" * 40
    else:
        link_review.assert_not_awaited()
        set_metadata.assert_not_awaited()


@pytest.mark.asyncio
async def test_unchanged_push_yields_to_newer_push_on_successor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _push_payload(ref="refs/heads/feat-x", after="b" * 40)
    pr = {
        "number": 7,
        "html_url": "https://github.com/lc/repo/pull/7",
        "title": "T",
        "head": {"sha": "b" * 40, "ref": "feat-x"},
        "base": {"sha": "basesha", "ref": "main"},
    }
    predecessor = github_webhooks.reviewer_thread_id("lc", "repo", 7)
    successor = mda_successor_thread_id(predecessor)
    await index.create(
        predecessor,
        runtime="local",
        metadata={"kind": "reviewer", "watch": True, "last_reviewed_sha": "a" * 40},
    )
    monkeypatch.setattr(index, "live_thread_id", live_thread_id)

    async def create(thread_id: str, *, title: str, metadata: dict[str, JsonValue]) -> None:
        await index.create(thread_id, runtime="mda", metadata=metadata)

    monkeypatch.setattr(succession.THREADS, "create", create)
    monkeypatch.setattr(succession.THREADS.copies, "start", MagicMock())

    async def newer_push_starts_re_review(*args: object, **kwargs: object) -> bool:
        # A later push with a changed diff lands while this delivery compares diffs.
        thread_id = await succession.succeed(predecessor, restart_deleted=True)
        await github_webhooks.common.set_reviewer_thread_metadata(
            thread_id, head_sha="c" * 40, extra={"review_check_run_id": 77}
        )
        return True

    link_review = AsyncMock()
    with (
        patch.object(PublishedAssessment, "latest", AsyncMock(return_value=None)),
        patch("openswe.github.webhook.PullRequest.link_review", link_review),
        patch("openswe.github.webhook.Walkthrough.carry_forward", AsyncMock()),
        patch("openswe.webhooks.common.is_repo_auto_review_enabled", AsyncMock(return_value=True)),
        patch(
            "openswe.webhooks.common.get_github_app_installation_token_with_expiry",
            AsyncMock(return_value=("t", None)),
        ),
        patch("openswe.webhooks.common.fetch_open_pr_for_branch", AsyncMock(return_value=pr)),
        patch(
            "openswe.webhooks.common.is_pr_diff_unchanged_since_last_review",
            newer_push_starts_re_review,
        ),
        patch(
            "openswe.webhooks.common.create_review_check_run", AsyncMock(return_value=42)
        ) as create_check,
    ):
        await github_webhooks.process_github_push_event(payload)

    thread = await index.get(successor)
    assert thread is not None
    assert thread.metadata["head_sha"] == "c" * 40
    assert thread.metadata["last_reviewed_sha"] == "a" * 40
    assert thread.metadata["review_check_run_id"] == 77
    link_review.assert_not_awaited()
    create_check.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("fork", [False, True])
@pytest.mark.parametrize("approval_mode,unchanged_diff", [("off", False), ("approve", True)])
async def test_head_update_triggers_re_review_run_when_watching(
    fork: bool,
    unchanged_diff: bool,
    approval_mode: str,
) -> None:
    payload = _push_payload(ref="refs/heads/feat-x", after="b" * 40)
    pr = {
        "number": 7,
        "html_url": "https://github.com/lc/repo/pull/7",
        "title": "T",
        "head": {"sha": "b" * 40, "ref": "feat-x", "repo": {"id": 456 if fork else 123}},
        "base": {"sha": "basesha", "ref": "main"},
    }
    payload["repository"]["id"] = 123
    payload["pull_request"] = pr
    if fork:
        payload.pop("ref")
        payload.pop("after")
    fake_client = MagicMock()
    fake_client.runs.create = AsyncMock()

    assessment = PublishedAssessment(
        review_id=19,
        owner="lc",
        repo="repo",
        pr_number=7,
        head_sha="a" * 40,
        risk_score=1,
        decision="would_approve",
        explanation="Approved documentation changes.",
        approved=True,
    )
    with (
        patch.object(PublishedAssessment, "latest", AsyncMock(return_value=assessment)),
        patch("openswe.github.webhook.approval_mode_for", AsyncMock(return_value=approval_mode)),
        patch(
            "openswe.github.webhook.approval_policy_for_review",
            AsyncMock(return_value=ApprovalPolicy(approvals_md="Policy")),
        ),
        patch("openswe.webhooks.common.enforce_public_repo_org_gate", AsyncMock(return_value=None)),
        patch(
            "openswe.webhooks.common.is_repo_auto_review_enabled",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch(
            "openswe.webhooks.common.get_github_app_installation_token",
            new_callable=AsyncMock,
            return_value="t",
        ),
        patch(
            "openswe.webhooks.common.get_github_app_installation_token_with_expiry",
            new_callable=AsyncMock,
            return_value=("t", None),
        ),
        patch(
            "openswe.webhooks.common.fetch_open_pr_for_branch",
            new_callable=AsyncMock,
            return_value=pr,
        ) as fetch_pr,
        patch(
            "openswe.webhooks.common.get_thread_metadata_safe",
            new_callable=AsyncMock,
            return_value={
                "kind": "reviewer",
                "watch": True,
                "last_reviewed_sha": "a" * 40,
            },
        ),
        patch(
            "openswe.webhooks.common._fetch_compare_diff",
            new_callable=AsyncMock,
            side_effect=["same diff", "same diff"] if unchanged_diff else ["old diff", "new diff"],
        ),
        patch(
            "openswe.webhooks.common.ensure_thread_exists_for_metadata",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch("openswe.webhooks.common.cache_github_token_for_thread"),
        patch(
            "openswe.webhooks.common.set_reviewer_thread_metadata",
            new_callable=AsyncMock,
        ) as set_meta,
        patch(
            "openswe.webhooks.common.create_review_check_run",
            new_callable=AsyncMock,
            return_value=99,
        ) as create_check,
        patch("openswe.webhooks.common.get_client", return_value=fake_client),
    ):
        if not fork:
            await github_webhooks.process_github_push_event(payload)
        await github_webhooks.process_github_pr_synchronize(payload)

    fake_client.runs.create.assert_awaited_once()
    assert fake_client.runs.create.await_args is not None
    args, kwargs = fake_client.runs.create.await_args
    assert args[1] == "reviewer"
    configurable = kwargs["config"]["configurable"]
    assert configurable["re_review"] is True
    assert configurable["last_reviewed_sha"] == "a" * 40
    assert configurable["head_sha"] == "b" * 40
    assert configurable["repo"] == {"owner": "lc", "name": "repo"}
    if fork:
        fetch_pr.assert_not_awaited()
    # The live head is persisted to thread metadata so a re-review queued into
    # an in-flight run can resolve it despite the run's frozen config.
    head_sha_writes = [
        c.kwargs.get("head_sha")
        for c in set_meta.await_args_list
        if c.kwargs.get("head_sha") is not None
    ]
    assert "b" * 40 in head_sha_writes
    # A fresh check run is created on the new head SHA (GitHub only shows
    # checks on the current head), and its id is persisted for settling.
    create_check.assert_awaited_once()
    assert create_check.await_args is not None
    assert create_check.await_args.kwargs["head_sha"] == "b" * 40
    check_id_writes = [
        c.kwargs.get("extra", {}).get("review_check_run_id")
        for c in set_meta.await_args_list
        if "review_check_run_id" in (c.kwargs.get("extra") or {})
    ]
    assert 99 in check_id_writes
    assert not any("last_reviewed_sha" in c.kwargs for c in set_meta.await_args_list)


@pytest.mark.parametrize("gate", ["disabled", "unauthorized", "unwatched", "draft"])
async def test_fork_head_update_preserves_review_gates(
    gate: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload: dict[str, object] = {
        "repository": {"id": 123, "owner": {"login": "lc"}, "name": "repo"},
        "pull_request": {
            "number": 7,
            "draft": gate == "draft",
            "head": {"sha": "newsha", "ref": "feat-x", "repo": {"id": 456}},
            "base": {"sha": "basesha", "ref": "main"},
        },
    }
    common = github_webhooks.common
    monkeypatch.setattr(
        common,
        "enforce_public_repo_org_gate",
        AsyncMock(return_value={"status": "ignored"} if gate == "unauthorized" else None),
    )
    monkeypatch.setattr(
        common, "is_repo_auto_review_enabled", AsyncMock(return_value=gate != "disabled")
    )
    monkeypatch.setattr(common, "reviewer_token_for_repo", AsyncMock(return_value=("token", None)))
    monkeypatch.setattr(
        common,
        "get_thread_metadata_safe",
        AsyncMock(return_value={"kind": "reviewer", "watch": gate != "unwatched"}),
    )
    monkeypatch.setattr(common, "draft_review_enabled_for_author", AsyncMock(return_value=False))
    dispatch = AsyncMock()
    monkeypatch.setattr(common, "dispatch_agent_run", dispatch)

    await github_webhooks.process_github_pr_synchronize(payload)

    dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_push_re_review_targets_pushed_head_and_supersedes_previous_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _push_payload(ref="refs/heads/feat-x", after="newsha")
    # GitHub's PR API can lag a push and still report the previous head.
    pr = {
        "number": 7,
        "html_url": "https://github.com/lc/repo/pull/7",
        "title": "T",
        "head": {"sha": "stalesha", "ref": "feat-x"},
        "base": {"sha": "basesha", "ref": "main"},
    }
    predecessor = github_webhooks.reviewer_thread_id("lc", "repo", 7)
    successor = mda_successor_thread_id(predecessor)
    await index.create(
        predecessor,
        runtime="local",
        metadata={
            "kind": "reviewer",
            "watch": True,
            "last_reviewed_sha": "oldsha",
            "review_check_run_id": 41,
            "superseded_review_check_run_ids": [40],
        },
    )
    monkeypatch.setattr(index, "live_thread_id", live_thread_id)

    async def create(thread_id: str, *, title: str, metadata: dict[str, JsonValue]) -> None:
        await index.create(thread_id, runtime="mda", metadata=metadata)

    monkeypatch.setattr(succession.THREADS, "create", create)
    fake_client = MagicMock()
    fake_client.runs.create = AsyncMock()

    with (
        patch(
            "openswe.webhooks.common.is_repo_auto_review_enabled",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch(
            "openswe.webhooks.common.get_github_app_installation_token_with_expiry",
            new_callable=AsyncMock,
            return_value=("t", None),
        ),
        patch(
            "openswe.webhooks.common.fetch_open_pr_for_branch",
            new_callable=AsyncMock,
            return_value=pr,
        ),
        patch(
            "openswe.webhooks.common._fetch_compare_diff",
            new_callable=AsyncMock,
            side_effect=["old diff", "new diff"],
        ),
        patch(
            "openswe.webhooks.common.ensure_thread_exists_for_metadata",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch("openswe.webhooks.common.cache_github_token_for_thread"),
        patch(
            "openswe.webhooks.common.set_reviewer_thread_metadata",
            new_callable=AsyncMock,
        ) as set_meta,
        patch(
            "openswe.webhooks.common.create_review_check_run",
            new_callable=AsyncMock,
            return_value=99,
        ) as create_check,
        patch(
            "openswe.webhooks.common.complete_review_check_run",
            new_callable=AsyncMock,
            side_effect=lambda **kwargs: kwargs["check_run_id"] != 41,
        ) as complete_check,
        patch("openswe.webhooks.common.get_client", return_value=fake_client),
    ):
        await github_webhooks.process_github_push_event(payload)

    assert fake_client.runs.create.await_args is not None
    assert fake_client.runs.create.await_args.args[0] == successor
    assert await index.current_thread_id(predecessor) == successor
    configurable = fake_client.runs.create.await_args.kwargs["config"]["configurable"]
    assert configurable["head_sha"] == "newsha"
    assert create_check.await_args is not None
    assert create_check.await_args.kwargs["head_sha"] == "newsha"
    closed = {
        c.kwargs["check_run_id"]: c.kwargs["conclusion"] for c in complete_check.await_args_list
    }
    assert closed == {40: "neutral", 41: "neutral"}
    tracked = [
        c.kwargs["extra"]
        for c in set_meta.await_args_list
        if "review_check_run_id" in (c.kwargs.get("extra") or {})
    ]
    assert len(tracked) == 1
    assert tracked[0]["review_check_run_id"] == 99
    # 41's close failed, so it stays queued for the next retry; 40 closed.
    assert tracked[0]["superseded_review_check_run_ids"] == [41]


@pytest.mark.asyncio
@pytest.mark.parametrize("fork", [False, True])
async def test_head_update_idempotent_when_head_already_reviewed(fork: bool) -> None:
    payload = _push_payload(ref="refs/heads/feat-x", after="samesha")
    pr = {
        "number": 7,
        "html_url": "https://github.com/lc/repo/pull/7",
        "title": "T",
        "head": {"sha": "samesha", "ref": "feat-x", "repo": {"id": 456 if fork else 123}},
        "base": {"sha": "basesha", "ref": "main"},
    }
    payload["repository"]["id"] = 123
    payload["pull_request"] = pr
    fake_client = MagicMock()
    fake_client.runs.create = AsyncMock()

    with (
        patch("openswe.webhooks.common.enforce_public_repo_org_gate", AsyncMock(return_value=None)),
        patch(
            "openswe.webhooks.common.is_repo_auto_review_enabled",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch(
            "openswe.webhooks.common.get_github_app_installation_token",
            new_callable=AsyncMock,
            return_value="t",
        ),
        patch(
            "openswe.webhooks.common.fetch_open_pr_for_branch",
            new_callable=AsyncMock,
            return_value=pr,
        ),
        patch(
            "openswe.webhooks.common.get_thread_metadata_safe",
            new_callable=AsyncMock,
            return_value={
                "kind": "reviewer",
                "watch": True,
                "last_reviewed_sha": "samesha",
            },
        ),
        patch("openswe.webhooks.common.get_client", return_value=fake_client),
    ):
        if fork:
            await github_webhooks.process_github_pr_synchronize(payload)
        else:
            await github_webhooks.process_github_push_event(payload)
    fake_client.runs.create.assert_not_called()


@pytest.mark.asyncio
async def test_push_event_rescopes_token_when_pr_metadata_reveals_public() -> None:
    payload = _push_payload(ref="refs/heads/feat-x", after="newsha")
    pr = {
        "number": 7,
        "html_url": "https://github.com/lc/repo/pull/7",
        "title": "T",
        "head": {"sha": "newsha", "ref": "feat-x"},
        "base": {"sha": "basesha", "ref": "main", "repo": {"private": False, "id": 456}},
    }
    fake_client = MagicMock()
    fake_client.runs.create = AsyncMock()
    get_token = AsyncMock(side_effect=[("full-token", "e1"), ("scoped-token", "e2")])
    cache_token = MagicMock()

    with (
        patch(
            "openswe.webhooks.common.is_repo_auto_review_enabled",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch("openswe.webhooks.common.get_github_app_installation_token_with_expiry", get_token),
        patch(
            "openswe.webhooks.common.fetch_open_pr_for_branch",
            new_callable=AsyncMock,
            return_value=pr,
        ),
        patch(
            "openswe.webhooks.common.get_thread_metadata_safe",
            new_callable=AsyncMock,
            return_value={"kind": "reviewer", "watch": True},
        ),
        patch(
            "openswe.webhooks.common.ensure_thread_exists_for_metadata",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch("openswe.webhooks.common.cache_github_token_for_thread", cache_token),
        patch(
            "openswe.webhooks.common.fetch_pr_review_threads",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "openswe.webhooks.common.reconcile_findings_with_review_threads", new_callable=AsyncMock
        ),
        patch("openswe.webhooks.common.set_reviewer_thread_metadata", new_callable=AsyncMock),
        patch("openswe.webhooks.common.get_client", return_value=fake_client),
    ):
        await github_webhooks.process_github_push_event(payload)

    assert get_token.await_args_list == [call(), call(repository_ids=[456])]
    assert fake_client.runs.create.await_args is not None
    _, kwargs = fake_client.runs.create.await_args
    assert kwargs["config"]["configurable"]["repo_private"] is False


@pytest.mark.asyncio
async def test_pr_close_disables_watch() -> None:
    captured: list[Any] = []

    async def fake_set(thread_id: str, **kwargs: Any) -> None:
        captured.append((thread_id, kwargs))

    with (
        patch(
            "openswe.webhooks.common.is_repo_auto_review_enabled",
            new_callable=AsyncMock,
            return_value=False,
        ) as auto_review_enabled,
        patch(
            "openswe.webhooks.common.get_thread_metadata_safe",
            new_callable=AsyncMock,
            return_value={"kind": "reviewer", "watch": True},
        ),
        patch("openswe.webhooks.common.set_reviewer_thread_metadata", side_effect=fake_set),
    ):
        await github_webhooks.process_github_pr_close(_pr_close_payload(action="closed"))
    auto_review_enabled.assert_not_awaited()
    assert captured and captured[0][1]["watch"] is False


@pytest.mark.asyncio
async def test_pr_reopened_re_enables_watch() -> None:
    captured: list[Any] = []

    async def fake_set(thread_id: str, **kwargs: Any) -> None:
        captured.append((thread_id, kwargs))

    with (
        patch(
            "openswe.webhooks.common.get_thread_metadata_safe",
            new_callable=AsyncMock,
            return_value={"kind": "reviewer", "watch": False},
        ),
        patch("openswe.webhooks.common.set_reviewer_thread_metadata", side_effect=fake_set),
    ):
        await github_webhooks.process_github_pr_close(_pr_close_payload(action="reopened"))
    assert captured and captured[0][1]["watch"] is True


_PATCH_HEADER = (
    "diff --git a/jobs.py b/jobs.py\nindex {index} 100644\n--- a/jobs.py\n+++ b/jobs.py\n"
)
_REVIEWED_HUNK = (
    "@@ -10,8 +10,8 @@ class Jobs:\n"
    "     def can_retry(self):\n"
    "         if self.attempts > 3:\n"
    "-            return False\n"
    "+            return True\n"
    "         log(self)\n"
    "         if self.locked:\n"
    "-            return None\n"
    "+            return False\n"
)
_REPATCHED = _PATCH_HEADER.format(index="3333333..4444444")


@pytest.mark.parametrize(
    "base_ref,previous_base,new_diff,unchanged",
    [
        pytest.param(
            "main",
            "main-before-rebase",
            _REPATCHED + _REVIEWED_HUNK.replace("-10,8 +10,8", "-40,8 +40,8"),
            True,
            id="lines-shifted",
        ),
        pytest.param(
            "parent",
            "parent-before-force-push",
            _REPATCHED
            + _REVIEWED_HUNK.replace("-10,8 +10,8", "-40,8 +40,8").replace(
                "can_retry(self):", "can_retry(self) -> bool:"
            ),
            True,
            id="base-changed-non-adjacent-context",
        ),
        pytest.param(
            "main",
            "",
            _REPATCHED + "@@ -40,6 +40,6 @@ class Jobs:\n"
            "     def can_retry(self):\n"
            "         if self.attempts > 3:\n"
            "-            return False\n"
            "+            return True\n"
            "         log(self)\n"
            "         audit(self)\n"
            "@@ -53,4 +53,4 @@ class Jobs:\n"
            "         audit(self)\n"
            "         if self.locked:\n"
            "-            return None\n"
            "+            return False\n",
            True,
            id="base-split-the-hunk",
        ),
        pytest.param(
            "main",
            "main-before-rebase",
            _REPATCHED
            + _REVIEWED_HUNK.replace("can_retry", "can_delete").replace(
                "self.attempts > 3", "self.owner"
            ),
            False,
            id="same-edit-moved-to-another-method",
        ),
        pytest.param(
            "main",
            "main-before-rebase",
            _REPATCHED + _REVIEWED_HUNK.replace("class Jobs:", "class Admin:"),
            False,
            id="same-edit-moved-to-another-class",
        ),
        pytest.param(
            "parent",
            "parent-before-force-push",
            _REPATCHED + _REVIEWED_HUNK.replace("return True", "return self.ok"),
            False,
            id="different-edit",
        ),
    ],
)
async def test_rebased_patch_comparison(
    base_ref: str, previous_base: str, new_diff: str, unchanged: bool
) -> None:
    common = github_webhooks.common
    old_diff = _PATCH_HEADER.format(index="1111111..2222222") + _REVIEWED_HUNK
    with patch.object(
        common, "_fetch_compare_diff", AsyncMock(side_effect=[old_diff, new_diff])
    ) as fetch:
        result = await common.is_pr_diff_unchanged_since_last_review(
            {"owner": "lc", "name": "repo"},
            base_ref=base_ref,
            last_reviewed_base_sha=previous_base,
            base_sha="current-base",
            last_reviewed_sha="old-head",
            head_sha="new-head",
            token="t",
        )
    assert result is unchanged
    assert [c.args[1:3] for c in fetch.await_args_list] == [
        (previous_base or base_ref, "old-head"),
        ("current-base", "new-head"),
    ]


@pytest.mark.parametrize(
    "old_blob,new_blob,unchanged",
    [("a" * 40, "a" * 40, True), ("a" * 40, "b" * 40, False), ("aaaaaaa", "aaaaaaa", False)],
)
async def test_binary_patch_comparison(old_blob: str, new_blob: str, unchanged: bool) -> None:
    diffs = [
        f"diff --git a/image b/image\nindex {'0' * 40}..{blob} 100644\nBinary files a/image and b/image differ\n"
        for blob in (old_blob, new_blob)
    ]
    common = github_webhooks.common
    with patch.object(common, "_fetch_compare_diff", AsyncMock(side_effect=diffs)):
        assert (
            await common.is_pr_diff_unchanged_since_last_review(
                {"owner": "lc", "name": "repo"},
                base_ref="main",
                last_reviewed_sha="old",
                head_sha="new",
                token="t",
            )
            is unchanged
        )


@pytest.mark.asyncio
async def test_push_event_pauses_when_auto_review_spend_cap_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://robin.example.com")
    payload = _push_payload(ref="refs/heads/feat-x", after="newsha")
    pr = {
        "number": 7,
        "html_url": "https://github.com/lc/repo/pull/7",
        "title": "T",
        "head": {"sha": "newsha", "ref": "feat-x"},
        "base": {"sha": "basesha", "ref": "main"},
    }
    fake_client = MagicMock()
    fake_client.runs.create = AsyncMock()
    metadata = {
        "kind": "reviewer",
        "watch": True,
        "auto_review_invocation_ids": ["auto-1", "auto-2"],
        "run_cost_usd:initial-1": 25.0,
        "run_cost_usd:auto-1": 6.25,
        # Wrapped, as costs are stored now; bare numbers above are from older threads.
        "run_cost_usd:auto-2": {"usd": 4.0},
    }
    with (
        patch("openswe.webhooks.common.is_repo_auto_review_enabled", AsyncMock(return_value=True)),
        patch(
            "openswe.webhooks.common.get_github_app_installation_token_with_expiry",
            AsyncMock(return_value=("t", None)),
        ),
        patch("openswe.webhooks.common.fetch_open_pr_for_branch", AsyncMock(return_value=pr)),
        patch(
            "openswe.webhooks.common.get_thread_metadata_safe",
            AsyncMock(return_value=metadata),
        ),
        patch("openswe.review.spend_cap.set_reviewer_thread_metadata", AsyncMock()) as set_meta,
        patch(
            "openswe.review.spend_cap.create_review_check_run", AsyncMock(return_value=777)
        ) as create_check,
        patch(
            "openswe.review.spend_cap.post_status_comment", AsyncMock(return_value=555)
        ) as post_comment,
        patch("openswe.webhooks.common.get_client", return_value=fake_client),
    ):
        await github_webhooks.process_github_push_event(payload)

    fake_client.runs.create.assert_not_called()
    assert set_meta.await_args_list[0].kwargs["watch"] is False
    assert set_meta.await_args_list[0].kwargs["extra"] == {"auto_review_paused": True}
    assert set_meta.await_args_list[1].kwargs["extra"] == {
        "paused_check_run_id": 777,
        "paused_comment_id": 555,
    }
    assert create_check.await_args is not None
    assert create_check.await_args.kwargs["conclusion"] == "action_required"
    assert post_comment.await_args is not None
    body = post_comment.await_args.kwargs["body"]
    assert "$10.25" in body
    assert "https://robin.example.com/reviews/lc/repo/pull/7" in body


@pytest.mark.asyncio
async def test_push_event_ignores_initial_or_manual_spend_and_rolls_settled_costs() -> None:
    payload = _push_payload(ref="refs/heads/feat-x", after="newsha")
    pr = {
        "number": 7,
        "html_url": "https://github.com/lc/repo/pull/7",
        "title": "T",
        "head": {"sha": "newsha", "ref": "feat-x"},
        "base": {"sha": "basesha", "ref": "main"},
    }
    fake_client = MagicMock()
    fake_client.runs.create = AsyncMock(return_value={"run_id": "r1"})
    metadata = {
        "kind": "reviewer",
        "watch": True,
        "auto_review_settled_spend_usd": 1.5,
        "auto_review_invocation_ids": ["priced-auto", "unpriced-auto"],
        "run_cost_usd:manual-or-initial": 25.0,
        "run_cost_usd:priced-auto": 2.25,
    }
    with (
        patch("openswe.webhooks.common.is_repo_auto_review_enabled", AsyncMock(return_value=True)),
        patch(
            "openswe.webhooks.common.get_github_app_installation_token_with_expiry",
            AsyncMock(return_value=("t", None)),
        ),
        patch("openswe.webhooks.common.fetch_open_pr_for_branch", AsyncMock(return_value=pr)),
        patch(
            "openswe.webhooks.common.get_thread_metadata_safe",
            AsyncMock(return_value=metadata),
        ),
        patch(
            "openswe.webhooks.common.ensure_thread_exists_for_metadata",
            AsyncMock(return_value=True),
        ),
        patch("openswe.webhooks.common.fetch_pr_review_threads", AsyncMock(return_value=[])),
        patch("openswe.webhooks.common.reconcile_findings_with_review_threads", AsyncMock()),
        patch("openswe.webhooks.common.set_reviewer_thread_metadata", AsyncMock()) as set_meta,
        patch("openswe.webhooks.common.create_review_check_run", AsyncMock(return_value=None)),
        patch("openswe.webhooks.common.get_client", return_value=fake_client),
    ):
        await github_webhooks.process_github_push_event(payload)

    assert fake_client.runs.create.await_args is not None
    dispatched_id = fake_client.runs.create.await_args.kwargs["config"]["configurable"][
        "invocation_id"
    ]
    tracked_calls = [
        c.kwargs["extra"]
        for c in set_meta.await_args_list
        if "auto_review_invocation_ids" in (c.kwargs.get("extra") or {})
    ]
    assert tracked_calls == [
        {
            "review_base_sha": "basesha",
            "auto_review_settled_spend_usd": 3.75,
            "auto_review_invocation_ids": ["unpriced-auto", dispatched_id],
            "auto_review_paused": False,
        }
    ]


@pytest.mark.asyncio
async def test_manual_review_resets_spend_allowance_and_replaces_paused_check() -> None:
    from openswe.slack.client import GitHubPrRef

    pr_ref = GitHubPrRef(owner="lc", repo="repo", number=7, url="https://github.com/lc/repo/pull/7")
    pr_meta = {
        "draft": False,
        "title": "T",
        "html_url": pr_ref.url,
        "user": {"login": "alice"},
        "base": {"sha": "basesha", "ref": "main", "repo": {"private": True, "id": 1}},
        "head": {"sha": "headsha", "ref": "feat-x"},
    }
    existing = {
        "kind": "reviewer",
        "watch": False,
        "auto_review_paused": True,
        "paused_comment_id": 555,
        "paused_check_run_id": 777,
        "auto_review_settled_spend_usd": 12.5,
        "auto_review_invocation_ids": ["auto-1"],
    }
    with (
        patch("openswe.webhooks.common.is_repo_allowed", return_value=True),
        patch(
            "openswe.webhooks.common.get_github_app_installation_token_with_expiry",
            AsyncMock(return_value=("t", None)),
        ),
        patch("openswe.webhooks.common.fetch_github_pr_metadata", AsyncMock(return_value=pr_meta)),
        patch(
            "openswe.webhooks.common.ensure_thread_exists_for_metadata",
            AsyncMock(return_value=True),
        ),
        patch(
            "openswe.webhooks.common.get_thread_metadata_safe",
            AsyncMock(return_value=existing),
        ),
        patch("openswe.review.spend_cap.delete_status_comment", AsyncMock()) as delete_comment,
        patch(
            "openswe.review.spend_cap.complete_review_check_run", AsyncMock(return_value=True)
        ) as complete_check,
        patch(
            "openswe.webhooks.common.create_review_check_run", AsyncMock(return_value=888)
        ) as create_check,
        patch("openswe.webhooks.common.track_review_check_run", AsyncMock()) as track_check,
        patch("openswe.webhooks.common.set_reviewer_thread_metadata", AsyncMock()) as set_meta,
        patch("openswe.webhooks.common.post_review_started_comment", AsyncMock()),
        patch("openswe.webhooks.common.build_reviewer_configurable", AsyncMock(return_value={})),
        patch(
            "openswe.webhooks.common.dispatch_agent_run", AsyncMock(return_value={"run_id": "r1"})
        ),
        patch("openswe.webhooks.common.store_current_reviewer_run_id", AsyncMock()),
        patch("openswe.github.webhook.ReviewShadow.follow", AsyncMock()),
        patch("openswe.webhooks.common.get_client", return_value=MagicMock()),
    ):
        result = await github_webhooks.trigger_pr_review_from_ref(
            pr_ref, source="dashboard", github_login="alice", allow_draft=True
        )

    assert result["success"] is True
    delete_comment.assert_awaited_once_with(owner="lc", repo="repo", comment_id=555, token="t")
    assert complete_check.await_args is not None
    assert complete_check.await_args.kwargs["check_run_id"] == 777
    assert complete_check.await_args.kwargs["conclusion"] == "neutral"
    create_check.assert_awaited_once()
    track_check.assert_awaited_once()
    assert track_check.await_args.kwargs["check_run_id"] == 888
    assert set_meta.await_args is not None
    assert set_meta.await_args.kwargs["watch"] is True
    assert set_meta.await_args.kwargs["extra"] == {
        "auto_review_settled_spend_usd": 0.0,
        "auto_review_invocation_ids": [],
        "auto_review_paused": False,
        "paused_comment_id": None,
        "paused_check_run_id": None,
    }


@pytest.mark.asyncio
async def test_pr_reopened_keeps_auto_review_paused() -> None:
    set_meta = AsyncMock()
    with (
        patch(
            "openswe.webhooks.common.get_thread_metadata_safe",
            AsyncMock(
                return_value={"kind": "reviewer", "watch": False, "auto_review_paused": True}
            ),
        ),
        patch("openswe.webhooks.common.set_reviewer_thread_metadata", set_meta),
    ):
        await github_webhooks.process_github_pr_close(_pr_close_payload(action="reopened"))
    set_meta.assert_not_awaited()
