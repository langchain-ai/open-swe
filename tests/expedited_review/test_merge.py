"""PostgreSQL regressions for merging on recorded expedited review approvals."""

from typing import Any
from unittest.mock import AsyncMock

import httpx2
import pytest

from openswe.expedited_review import merge
from openswe.expedited_review.eligibility import ChangedFile, diff_fingerprint
from openswe.expedited_review.readiness import PullRequestSnapshot, Readiness
from openswe.github import http as github_http
from openswe.github import squash_message
from openswe.github.pull_request_status import PullRequestClient
from openswe.human_review import lifecycle, settling
from openswe.human_review.lifecycle import ReviewCard
from openswe.human_review.requests import HumanReviewParticipant, HumanReviewRequest
from openswe.users import User
from tests.expedited_review.conftest import OpenApproval

_SOURCE = ChangedFile(filename="src/app.py", additions=1, patch="+fixed")
_TEST = ChangedFile(filename="tests/test_app.py", additions=1, patch="+assert fixed")


def _readiness(head_sha: str = "abc123", blockers: list[str] | None = None) -> Readiness:
    snapshot = PullRequestSnapshot(
        state="open",
        merged=False,
        draft=False,
        head_sha=head_sha,
        title="Fix typo",
        author="ada",
        mergeable=True,
        mergeable_state="clean",
        check_state="success",
        unresolved_threads=0,
        allowed_merge_methods=["squash"],
    )
    return Readiness(snapshot, blockers or [])


class _GitHub:
    """GitHub as merge sees it: submitted reviews stay approved until ``dismiss_as_stale``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.reviews: list[tuple[str, str]] = []
        self.approved: set[int] = set()
        self.dismissed: list[str] = []
        self.dismiss_status = 200
        self.pull: dict[str, Any] = {"state": "open", "merged": False}
        self.merges: list[dict[str, Any]] = []
        self.merge_status = 200
        self.files = [_SOURCE, _TEST]
        self.readiness = _readiness()
        monkeypatch.setattr(Readiness, "assess", self._assess)
        monkeypatch.setattr(ChangedFile, "of_pull", self._files)
        self.current_head: str | None = None
        monkeypatch.setattr(PullRequestClient, "pull", self._pull)
        monkeypatch.setattr(merge, "submit_approval", self._review)
        monkeypatch.setattr(github_http, "github_request", self._request)
        monkeypatch.setattr(squash_message, "github_request", self._request)
        monkeypatch.setattr(ReviewCard, "refresh", AsyncMock())
        monkeypatch.setattr(lifecycle, "add_slack_reaction", AsyncMock(return_value=True))
        self.comments: list[str] = []
        self.comment_status = 201
        self.threads: list[dict[str, Any]] = []
        monkeypatch.setattr(PullRequestClient, "unresolved_threads", self._threads)

    async def _threads(self, *_: object) -> list[dict[str, Any]]:
        return self.threads

    def dismiss_as_stale(self) -> None:
        self.approved.clear()

    async def _assess(self, _: PullRequestClient, *, fresh: bool = False) -> Readiness:
        self.readiness.snapshot.approved_review_ids = frozenset(self.approved)
        return self.readiness

    async def _files(self, *_: object, **__: object) -> list[ChangedFile]:
        return self.files

    async def _pull(self, *_: object) -> dict[str, Any]:
        head = self.current_head or self.readiness.snapshot.head_sha
        return {**self.pull, "head": {"sha": head}}

    async def _review(
        self, approval: HumanReviewRequest, vote: HumanReviewParticipant, head_sha: str
    ) -> str | None:
        self.reviews.append((vote.github_login, head_sha))
        vote.github_review_id = 100 + len(self.reviews)
        vote.github_review_sha = head_sha
        self.approved.add(vote.github_review_id)
        return None

    async def _request(
        self, client: object, method: str, url: str, **kwargs: Any
    ) -> httpx2.Response:
        if method == "GET":
            return httpx2.Response(404, json={}, request=httpx2.Request(method, url))
        if url.endswith("/comments"):
            self.comments.append(kwargs["json"]["body"])
            return httpx2.Response(
                self.comment_status, json={"id": 1}, request=httpx2.Request(method, url)
            )
        if url.endswith("/dismissals"):
            self.dismissed.append(url.rsplit("/", 2)[-2])
            return httpx2.Response(
                self.dismiss_status, json={}, request=httpx2.Request(method, url)
            )
        self.merges.append(kwargs["json"])
        return httpx2.Response(
            self.merge_status,
            json={"message": "Required status check is expected"},
            request=httpx2.Request(method, url),
        )


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch, github_app: AsyncMock) -> _GitHub:
    return _GitHub(monkeypatch)


async def _reload(approval: HumanReviewRequest) -> HumanReviewRequest:
    stored = await HumanReviewRequest.get(approval.id)
    assert stored is not None
    return stored


async def _approve(approval: HumanReviewRequest, *slack_ids: str) -> HumanReviewRequest:
    async with HumanReviewRequest.locked(approval.id) as (_, row):
        assert row is not None
        for slack_id in slack_ids:
            user = await User.for_person({"id": f"slack:{slack_id}"})
            assert user is not None
            row.participants.append(HumanReviewParticipant(user_id=user.id, decision="approve"))
    return await _reload(approval)


async def _approved(open_approval: OpenApproval, *slack_ids: str) -> HumanReviewRequest:
    approval = await open_approval(fingerprint=diff_fingerprint([_SOURCE, _TEST]))
    return await _approve(approval, *slack_ids)


async def _reviewed(approval: HumanReviewRequest, github: _GitHub) -> HumanReviewRequest:
    """Submit every vote's review as the click would have."""
    async with HumanReviewRequest.locked(approval.id) as (_, row):
        assert row is not None
        for vote in row.approvals:
            await github._review(row, vote, row.head_sha)
    return await _reload(approval)


async def test_merge_submits_a_missing_review_and_merges_pinned_to_the_head(
    github: _GitHub, open_approval: OpenApproval, github_app: AsyncMock
) -> None:
    approval = await _approved(open_approval, "U_GRACE")

    result = await merge.merge_approved(approval)

    stored = await HumanReviewRequest.get(approval.id)
    assert stored is not None
    assert result.status == "merged"
    assert stored.state == "merged"
    assert github.reviews == [("grace", "abc123")]
    assert github.merges == [{"sha": "abc123", "merge_method": "squash"}]
    github_app.assert_awaited_with(
        installation_id=42,
        repositories=["repo"],
        permissions={"contents": "write", "pull_requests": "write", "workflows": "write"},
        raise_errors=True,
    )
    grace = next(vote for vote in stored.participants if vote.github_login == "grace")
    assert (grace.github_review_id, grace.github_review_sha) == (101, "abc123")
    assert github.dismissed == []


async def test_a_standing_review_from_the_click_is_not_submitted_again(
    github: _GitHub, open_approval: OpenApproval
) -> None:
    approval = await _reviewed(await _approved(open_approval, "U_GRACE", "U_LINUS"), github)
    github.files = [_SOURCE, ChangedFile(filename="tests/test_app.py", patch="+assert other")]
    github.readiness = _readiness("def456")

    result = await merge.merge_approved(approval)

    assert result.status == "merged"
    assert github.reviews == [("grace", "abc123"), ("linus", "abc123")]
    assert github.merges == [{"sha": "def456", "merge_method": "squash"}]


async def test_a_click_review_on_this_head_the_snapshot_missed_is_not_submitted_again(
    github: _GitHub, open_approval: OpenApproval
) -> None:
    approval = await _reviewed(await _approved(open_approval, "U_GRACE"), github)
    github.approved.clear()

    result = await merge.merge_approved(approval)

    assert result.status == "merged"
    assert github.reviews == [("grace", "abc123")]


async def test_a_review_github_dismissed_as_stale_is_submitted_on_the_new_head(
    github: _GitHub, open_approval: OpenApproval
) -> None:
    approval = await _reviewed(await _approved(open_approval, "U_GRACE"), github)
    github.files = [_SOURCE, ChangedFile(filename="tests/test_app.py", patch="+assert other")]
    github.readiness = _readiness("def456")
    github.dismiss_as_stale()

    result = await merge.merge_approved(approval)

    assert result.status == "merged"
    assert github.reviews == [("grace", "abc123"), ("grace", "def456")]


async def test_a_review_thread_opened_after_the_readiness_check_blocks_the_merge(
    github: _GitHub, open_approval: OpenApproval
) -> None:
    approval = await _reviewed(await _approved(open_approval, "U_GRACE"), github)
    github.threads = [{"id": "T1"}]

    result = await merge.merge_approved(approval)

    assert result.status == "not_ready"
    assert github.merges == []


async def test_a_draft_waiting_for_its_author_does_not_merge(
    github: _GitHub, open_approval: OpenApproval
) -> None:
    approval = await open_approval(
        fingerprint=diff_fingerprint([_SOURCE, _TEST]), awaiting_ready=True
    )

    result = await merge.merge_approved(approval)

    assert result.status == "needs_approvals"
    assert github.reviews == [] and github.merges == []


async def test_a_commit_touching_only_unshown_tests_keeps_the_votes(
    github: _GitHub, open_approval: OpenApproval
) -> None:
    approval = await _approved(open_approval, "U_GRACE", "U_LINUS")
    github.files = [_SOURCE, ChangedFile(filename="tests/test_app.py", patch="+assert other")]
    github.readiness = _readiness("def456")

    result = await merge.merge_approved(approval)

    assert result.status == "merged"
    assert github.reviews == [("grace", "def456"), ("linus", "def456")]
    assert github.merges == [{"sha": "def456", "merge_method": "squash"}]


async def test_a_commit_changing_the_shown_diff_holds_the_merge_without_dismissing(
    github: _GitHub, open_approval: OpenApproval
) -> None:
    approval = await _reviewed(await _approved(open_approval, "U_GRACE", "U_LINUS"), github)
    github.files = [ChangedFile(filename="src/app.py", patch="+different"), _TEST]
    github.readiness = _readiness("def456")

    result = await merge.merge_approved(approval)

    stored = await _reload(approval)
    assert result.status == "diff_changed"
    assert stored.state == "open"
    assert github.dismissed == [] and github.merges == []


async def test_keeping_the_approval_across_a_diff_change_merges_and_explains_it(
    github: _GitHub, open_approval: OpenApproval
) -> None:
    approval = await _reviewed(await _approved(open_approval, "U_GRACE"), github)
    github.files = [ChangedFile(filename="src/app.py", additions=1, patch="+renamed"), _TEST]
    github.readiness = _readiness("def456")

    result = await merge.merge_approved(approval, "renamed a local variable for lint")

    assert result.status == "merged"
    assert github.dismissed == []
    assert github.merges == [{"sha": "def456", "merge_method": "squash"}]
    assert len(github.comments) == 1 and "renamed a local variable" in github.comments[0]


async def test_a_diff_grown_past_the_limit_discards_the_votes_and_their_reviews(
    github: _GitHub, open_approval: OpenApproval
) -> None:
    approval = await _reviewed(await _approved(open_approval, "U_GRACE", "U_LINUS"), github)
    github.files = [
        ChangedFile(filename="src/app.py", additions=40, patch="+" * 40),
        _TEST,
    ]
    github.readiness = _readiness("def456")

    result = await merge.merge_approved(approval)

    stored = await _reload(approval)
    assert result.status == "invalidated"
    assert stored.state == "superseded"
    assert sorted(github.dismissed) == ["101", "102"]
    assert github.merges == [] and github.comments == []


async def test_an_unposted_explanation_keeps_the_approval_on_the_old_diff(
    github: _GitHub, open_approval: OpenApproval
) -> None:
    approval = await _reviewed(await _approved(open_approval, "U_GRACE"), github)
    github.files = [ChangedFile(filename="src/app.py", additions=1, patch="+renamed"), _TEST]
    github.readiness = _readiness("def456")
    github.comment_status = 403

    result = await merge.merge_approved(approval, "renamed a local variable for lint")

    stored = await _reload(approval)
    assert result.status == "error"
    assert stored.diff_fingerprint == approval.diff_fingerprint
    assert github.merges == []


async def test_nothing_reaches_github_without_an_approval_or_while_blocked(
    github: _GitHub, open_approval: OpenApproval
) -> None:
    approval = await _approved(open_approval)
    short = await merge.merge_approved(approval)

    github.readiness = _readiness(blockers=["checks are still running"])
    blocked = await merge.merge_approved(await _approve(approval, "U_GRACE"))

    stored = await _reload(approval)
    assert short.status == "needs_approvals"
    assert blocked.status == "not_ready" and "checks are still running" in blocked.message
    assert stored.state == "open"
    assert github.reviews == [] and github.merges == []


async def test_a_refused_merge_keeps_the_card_open_and_does_not_resubmit_reviews(
    github: _GitHub, open_approval: OpenApproval
) -> None:
    approval = await _approved(open_approval, "U_GRACE", "U_LINUS")
    github.merge_status = 405

    refused = await merge.merge_approved(approval)
    github.merge_status = 200
    retried = await merge.merge_approved(await _reload(approval))

    assert refused.status == "refused" and "Required status check" in refused.message
    assert retried.status == "merged"
    assert github.reviews == [("grace", "abc123"), ("linus", "abc123")]
    assert len(github.merges) == 2


async def test_an_authors_own_vote_is_not_an_approval(
    github: _GitHub, open_approval: OpenApproval
) -> None:
    approval = await _approved(open_approval, "U_ADA")

    result = await merge.merge_approved(approval)

    assert result.status == "needs_approvals"
    assert github.reviews == [] and github.merges == []


async def test_a_card_closed_before_the_lock_is_taken_writes_nothing(
    github: _GitHub, open_approval: OpenApproval
) -> None:
    approval = await _approved(open_approval, "U_GRACE")
    async with HumanReviewRequest.locked(approval.id) as (_, row):
        assert row is not None
        row.state = "cancelled"

    result = await merge.merge_approved(approval)

    assert result.status == "closed"
    assert github.reviews == [] and github.merges == []


async def test_a_head_that_moves_after_the_checks_writes_nothing(
    github: _GitHub, open_approval: OpenApproval
) -> None:
    approval = await _approved(open_approval, "U_GRACE")
    github.current_head = "def456"

    result = await merge.merge_approved(approval)

    assert result.status == "not_ready"
    assert (await _reload(approval)).state == "open"
    assert github.reviews == [] and github.merges == []


@pytest.mark.parametrize("thread_ts", ["2.0", "1.0", ""])
async def test_external_merge_only_reacts_to_a_separate_thread_root(
    github: _GitHub,
    open_approval: OpenApproval,
    monkeypatch: pytest.MonkeyPatch,
    thread_ts: str,
) -> None:
    approval = await _reviewed(await _approved(open_approval, "U_GRACE"), github)
    async with HumanReviewRequest.locked(approval.id) as (_, row):
        assert row is not None
        row.slack_thread_ts = thread_ts
    reactions = AsyncMock(return_value=True)
    posts = AsyncMock()
    wakes = AsyncMock()
    monkeypatch.setattr(lifecycle, "add_slack_reaction", reactions)
    monkeypatch.setattr(lifecycle, "post_slack_thread_reply_with_ts", posts)
    monkeypatch.setattr(lifecycle, "dispatch_agent_run", wakes)
    github.pull = {"state": "closed", "merged": True}

    await lifecycle.close_for_pull_request("lc", "repo", 7)
    await lifecycle.close_for_pull_request("lc", "repo", 7)

    assert (await _reload(approval)).state == "merged"
    if thread_ts and thread_ts != approval.slack_message_ts:
        reactions.assert_awaited_once_with("C1", thread_ts, "merged")
    else:
        reactions.assert_not_awaited()
    posts.assert_not_awaited()
    wakes.assert_not_awaited()
    assert github.dismissed == [] and github.merges == []


async def test_a_pr_closed_unmerged_closes_the_card_and_dismisses_its_reviews(
    github: _GitHub, open_approval: OpenApproval
) -> None:
    approval = await _reviewed(await _approved(open_approval, "U_GRACE"), github)
    github.pull = {"state": "closed", "merged": False}

    await lifecycle.close_for_pull_request("lc", "repo", 7)

    stored = await _reload(approval)
    assert stored.state == "cancelled"
    assert github.dismissed == ["101"]
    assert stored.participants[0].github_review_id is None


async def test_a_late_close_webhook_leaves_a_reopened_pr_card_open(
    github: _GitHub, open_approval: OpenApproval
) -> None:
    approval = await _reviewed(await _approved(open_approval, "U_GRACE"), github)

    await lifecycle.close_for_pull_request("lc", "repo", 7)

    assert (await _reload(approval)).state == "open"
    assert github.dismissed == []


async def test_a_dismissal_github_refused_is_retried_when_a_card_next_closes(
    github: _GitHub, open_approval: OpenApproval
) -> None:
    approval = await _reviewed(await _approved(open_approval, "U_GRACE"), github)
    github.dismiss_status = 500

    await ReviewCard(approval).retire("cancelled", "dismissed by <@U_LINUS>")
    refused = await _reload(approval)
    github.dismiss_status = 200
    await ReviewCard(refused).withdraw_reviews()

    assert refused.participants[0].github_review_id == 101
    assert github.dismissed == ["101", "101"]
    assert (await _reload(approval)).participants[0].github_review_id is None


async def _unreadable(*_: object) -> dict[str, Any]:
    raise httpx2.ConnectError("GitHub is down")


async def test_a_close_that_cannot_read_github_retries_with_backoff(
    github: _GitHub, open_approval: OpenApproval, monkeypatch: pytest.MonkeyPatch
) -> None:
    approval = await _reviewed(await _approved(open_approval, "U_GRACE"), github)
    monkeypatch.setattr(PullRequestClient, "pull", _unreadable)
    queued = AsyncMock()
    monkeypatch.setattr(settling.queue, "coalesce", queued)

    await lifecycle.close_for_pull_request("lc", "repo", 7, retries=2)

    assert (await _reload(approval)).state == "open"
    queued.assert_awaited_once()
    assert queued.await_args is not None
    kind, payload = queued.await_args.args
    assert kind == settling.CLOSE_JOB
    assert payload == {"owner": "lc", "repo": "repo", "number": 7, "retries": 3}


async def test_a_retried_close_settles_the_card_once_github_answers(
    github: _GitHub, open_approval: OpenApproval, monkeypatch: pytest.MonkeyPatch
) -> None:
    approval = await _reviewed(await _approved(open_approval, "U_GRACE"), github)
    queued = AsyncMock()
    monkeypatch.setattr(settling.queue, "coalesce", queued)
    github.pull = {"state": "closed", "merged": True}

    await lifecycle.close_for_pull_request("lc", "repo", 7, retries=3)
    # A retry that lands after the card already closed changes nothing.
    await lifecycle.close_for_pull_request("lc", "repo", 7, retries=4)

    assert (await _reload(approval)).state == "merged"
    queued.assert_not_awaited()


async def test_a_close_stops_retrying_at_the_limit(
    github: _GitHub,
    open_approval: OpenApproval,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _reviewed(await _approved(open_approval, "U_GRACE"), github)
    monkeypatch.setattr(PullRequestClient, "pull", _unreadable)
    queued = AsyncMock()
    monkeypatch.setattr(settling.queue, "coalesce", queued)

    await lifecycle.close_for_pull_request("lc", "repo", 7, retries=settling._MAX_CLOSE_RETRIES)

    queued.assert_not_awaited()
    assert "Gave up settling the review card of a closed pull request" in caplog.text
