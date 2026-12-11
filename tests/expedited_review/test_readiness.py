from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from openswe.expedited_review.readiness import (
    PullRequestSnapshot,
    Readiness,
    _latest_reviews_by_user,
    _resolve_mergeability,
    readiness_blockers,
)
from openswe.github.ci import RequiredCheck
from openswe.github.http import CommitCI, GitHubClient, RepoClient
from openswe.github.pull_request_status import Mergeability, PullRequestClient


def _snapshot(**overrides: object) -> PullRequestSnapshot:
    base = PullRequestSnapshot(
        state="open",
        merged=False,
        draft=False,
        head_sha="abc123",
        title="Fix typo",
        author="ada",
        mergeable=True,
        mergeable_state="blocked",
        check_state="success",
        unresolved_threads=0,
    )
    for name, value in overrides.items():
        setattr(base, name, value)
    return base


def test_branch_protection_waiting_on_approvals_is_not_a_blocker() -> None:
    assert readiness_blockers(_snapshot(mergeable_state="blocked")) == []


def test_a_required_check_that_has_not_reported_blocks_even_when_the_rest_is_green() -> None:
    blockers = readiness_blockers(_snapshot(unreported_required_checks=["e2e"]))

    assert blockers == ["required checks have not reported yet: e2e"]


def test_a_failing_check_github_does_not_require_does_not_block() -> None:
    advisory = _snapshot(
        check_state="failure",
        mergeable_state="unstable",
    )

    assert readiness_blockers(advisory) == []
    assert Readiness(advisory, readiness_blockers(advisory)).ready


def test_a_failing_required_check_blocks_and_names_itself() -> None:
    blockers = readiness_blockers(
        _snapshot(check_state="failure", failing_required_checks=["unit tests", "lint"])
    )

    assert blockers == ["failing checks: unit tests, lint"]


def test_checks_still_running_block_even_when_nothing_is_required() -> None:
    blockers = readiness_blockers(_snapshot(check_state="pending", mergeable_state="unstable"))

    assert any("still running" in blocker for blocker in blockers)


def test_every_gate_reports_independently() -> None:
    blockers = readiness_blockers(
        _snapshot(
            draft=True,
            check_state="pending",
            unresolved_threads=2,
            changes_requested_by=["grace"],
        )
    )

    assert len(blockers) == 4
    assert any("draft" in b for b in blockers)
    assert any("still running" in b for b in blockers)
    assert any("2 unresolved review threads" in b for b in blockers)
    assert any("grace" in b for b in blockers)


@pytest.mark.parametrize("status_time", [None, "2026-11-18T10:30:00Z"])
@pytest.mark.parametrize(
    ("required", "blockers"),
    [
        ({RequiredCheck("unit")}, []),
        ({RequiredCheck("advisory")}, ["failing check: advisory"]),
    ],
)
async def test_assess_classifies_required_failures_on_a_pr_waiting_for_approval(
    required: set[RequiredCheck], blockers: list[str], status_time: str | None
) -> None:
    with (
        patch.object(
            PullRequestClient,
            "pull",
            AsyncMock(
                return_value={
                    "state": "open",
                    "head": {"sha": "newsha"},
                    "base": {"ref": "main"},
                    "user": {"login": "ada"},
                    "mergeable": True,
                    "mergeable_state": "blocked",
                }
            ),
        ),
        patch.object(
            RepoClient,
            "graphql",
            AsyncMock(
                return_value={
                    "repository": {
                        "object": {
                            "oid": "newsha",
                            "status": {
                                "contexts": [
                                    {
                                        "context": "deploy",
                                        "state": "SUCCESS",
                                        "createdAt": status_time,
                                    }
                                ]
                            },
                            "checkSuites": {
                                "pageInfo": {"hasNextPage": False},
                                "nodes": [
                                    {
                                        "databaseId": 1,
                                        "app": {"databaseId": 15368, "slug": "github-actions"},
                                        "checkRuns": {
                                            "pageInfo": {"hasNextPage": False},
                                            "nodes": [
                                                {
                                                    "databaseId": 1,
                                                    "name": "unit",
                                                    "status": "COMPLETED",
                                                    "conclusion": "SUCCESS",
                                                    "completedAt": "2026-11-18T10:25:00Z",
                                                },
                                                {
                                                    "databaseId": 2,
                                                    "name": "advisory",
                                                    "status": "COMPLETED",
                                                    "conclusion": "FAILURE",
                                                },
                                            ],
                                        },
                                    }
                                ],
                            },
                        }
                    }
                }
            ),
        ),
        patch.object(RequiredCheck, "for_branch", AsyncMock(return_value=required)),
        patch.object(PullRequestClient, "unresolved_threads", AsyncMock(return_value=[])),
        patch.object(PullRequestClient, "reviews", AsyncMock(return_value=[])),
        patch.object(PullRequestClient, "mergeability", AsyncMock(return_value=None)),
    ):
        result = await Readiness.assess(
            GitHubClient(MagicMock()).repo("lc", "repo").pull_request(7)
        )

    assert result is not None
    assert result.blockers == blockers
    assert result.snapshot.in_merge_queue is None
    assert result.ready == (not blockers)
    assert result.snapshot.checks_finished_at == (
        datetime.fromisoformat(status_time)
        if status_time
        else datetime(2026, 11, 18, 10, 25, tzinfo=UTC)
    )


@pytest.mark.parametrize("live_approval_id", [None, 123])
@pytest.mark.parametrize("review_name", ["Robin Review", "Open SWE Review"])
async def test_assess_readiness_does_not_wait_on_an_open_swe_review(
    live_approval_id: int | None,
    review_name: str,
) -> None:
    live_reviews = (
        [{"id": live_approval_id, "state": "APPROVED", "user": {"login": "grace"}}]
        if live_approval_id is not None
        else []
    )
    with (
        patch.object(
            PullRequestClient,
            "pull",
            AsyncMock(
                return_value={
                    "state": "open",
                    "head": {"sha": "newsha"},
                    "base": {"ref": "main"},
                    "user": {"login": "ada"},
                    "mergeable": True,
                    "mergeable_state": "clean",
                }
            ),
        ),
        patch.object(
            RepoClient,
            "commit_ci",
            AsyncMock(
                return_value=CommitCI(
                    runs=[
                        {"name": review_name, "status": "in_progress"},
                        {"name": "unit", "status": "completed", "conclusion": "success"},
                    ],
                    statuses=[],
                )
            ),
        ),
        patch.object(RequiredCheck, "for_branch", AsyncMock(return_value=set())),
        patch.object(PullRequestClient, "unresolved_threads", AsyncMock(return_value=[])),
        patch.object(PullRequestClient, "reviews", AsyncMock(return_value=live_reviews)),
        patch.object(PullRequestClient, "mergeability", AsyncMock(return_value=None)),
    ):
        result = await Readiness.assess(
            GitHubClient(MagicMock()).repo("lc", "repo").pull_request(7)
        )

    assert result is not None
    assert result.snapshot.check_state == "success"
    assert result.ready
    assert result.snapshot.approved_review_ids == (
        frozenset({live_approval_id}) if live_approval_id is not None else frozenset()
    )
    assert result.snapshot.review_states == (
        {"grace": "APPROVED"} if live_approval_id is not None else {}
    )


def test_mergeability_still_computing_is_not_ready() -> None:
    computing = _snapshot(mergeable=None, mergeable_state="unknown")

    assert not Readiness(computing, readiness_blockers(computing)).ready


def test_later_approval_clears_a_request_for_changes_but_a_comment_does_not() -> None:
    def review(login: str, state: str) -> dict[str, object]:
        return {"user": {"login": login}, "state": state}

    cleared = _latest_reviews_by_user(
        [review("grace", "CHANGES_REQUESTED"), review("grace", "APPROVED")], author="ada"
    )
    standing = _latest_reviews_by_user(
        [review("grace", "CHANGES_REQUESTED"), review("grace", "COMMENTED")], author="ada"
    )
    own = _latest_reviews_by_user([review("ada", "CHANGES_REQUESTED")], author="ada")

    assert cleared == {"grace": "APPROVED"}
    assert standing == {"grace": "CHANGES_REQUESTED"}
    assert own == {}


def test_graphql_answers_mergeability_that_rest_left_null() -> None:
    stale_rest = {"mergeable": None, "mergeable_state": "unknown"}

    assert _resolve_mergeability(
        stale_rest, Mergeability(mergeable=True, merge_state="blocked")
    ) == (
        True,
        "blocked",
    )
    assert readiness_blockers(_snapshot(mergeable=True, mergeable_state="blocked")) == []


def test_rest_still_decides_when_graphql_is_unavailable_or_unsure() -> None:
    rest = {"mergeable": False, "mergeable_state": "dirty"}
    unsure = Mergeability(mergeable=None, merge_state="unknown")

    assert _resolve_mergeability(rest, None) == (False, "dirty")
    assert _resolve_mergeability(rest, unsure) == (False, "dirty")


@pytest.mark.parametrize(
    ("unit_status", "fresh_reads"),
    [("completed", 1), ("in_progress", 0)],
)
async def test_assess_rereads_cached_required_checks_before_they_alone_block(
    unit_status: str, fresh_reads: int
) -> None:
    async def for_branch(*_args: object, recent: bool = False, **_kwargs: object):
        # The cache still lists a check the branch has since stopped requiring.
        return {RequiredCheck("legacy-ci")} if recent else set()

    required = AsyncMock(side_effect=for_branch)
    with (
        patch.object(
            PullRequestClient,
            "pull",
            AsyncMock(
                return_value={
                    "state": "open",
                    "head": {"sha": "newsha"},
                    "base": {"ref": "main"},
                    "user": {"login": "ada"},
                    "mergeable": True,
                    "mergeable_state": "clean",
                }
            ),
        ),
        patch.object(
            RepoClient,
            "commit_ci",
            AsyncMock(
                return_value=CommitCI(
                    runs=[{"name": "unit", "status": unit_status, "conclusion": "success"}],
                    statuses=[],
                )
            ),
        ),
        patch.object(RequiredCheck, "for_branch", required),
        patch.object(PullRequestClient, "unresolved_threads", AsyncMock(return_value=[])),
        patch.object(PullRequestClient, "reviews", AsyncMock(return_value=[])),
        patch.object(PullRequestClient, "mergeability", AsyncMock(return_value=None)),
    ):
        result = await Readiness.assess(
            GitHubClient(MagicMock()).repo("lc", "repo").pull_request(7)
        )

    assert result is not None
    fresh = [call for call in required.await_args_list if not call.kwargs.get("recent")]
    assert len(fresh) == fresh_reads
    if fresh_reads:
        assert result.ready
    else:
        assert "checks are still running" in result.blockers


async def test_assess_takes_check_state_from_the_rest_reread_of_current_rules() -> None:
    async def for_branch(*_args: object, recent: bool = False, **_kwargs: object):
        return {RequiredCheck("legacy-ci")} if recent else {RequiredCheck("Corridor Review", 1)}

    hidden = {"name": "Corridor Review", "status": "completed", "conclusion": "success"}
    rerun = {"name": "Corridor Review", "status": "in_progress", "app": {"id": 1}}
    with (
        patch.object(
            PullRequestClient,
            "pull",
            AsyncMock(
                return_value={
                    "state": "open",
                    "head": {"sha": "newsha"},
                    "base": {"ref": "main"},
                    "user": {"login": "ada"},
                    "mergeable": True,
                    "mergeable_state": "clean",
                }
            ),
        ),
        patch.object(RepoClient, "commit_ci", AsyncMock(return_value=CommitCI([hidden], []))),
        patch.object(
            RepoClient, "commit_ci_over_rest", AsyncMock(return_value=CommitCI([rerun], []))
        ),
        patch.object(RequiredCheck, "for_branch", AsyncMock(side_effect=for_branch)),
        patch.object(PullRequestClient, "unresolved_threads", AsyncMock(return_value=[])),
        patch.object(PullRequestClient, "reviews", AsyncMock(return_value=[])),
        patch.object(PullRequestClient, "mergeability", AsyncMock(return_value=None)),
    ):
        result = await Readiness.assess(
            GitHubClient(MagicMock()).repo("lc", "repo").pull_request(7)
        )

    assert result is not None
    assert result.blockers == ["checks are still running"]
