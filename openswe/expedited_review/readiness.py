"""When a pull request revision is ready to merge on its expedited approvals.

Ready means: open, not a draft, no merge conflict, no check still running, no
required check failing or yet to report, no unresolved review thread, and no
standing request for changes.

A failing check that GitHub does not require does not block the merge.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Self

from pydantic import BaseModel

from openswe.github.ci import CommitChecks, RequiredCheck
from openswe.github.http import or_none
from openswe.github.pull_request_status import Mergeability, PullRequestClient
from openswe.github.pull_requests import PullRequestPayload


@dataclass(slots=True)
class PullRequestSnapshot:
    """Everything readiness looks at, fetched once."""

    state: str
    merged: bool
    draft: bool
    head_sha: str
    title: str
    author: str
    mergeable: bool | None
    mergeable_state: str
    check_state: str
    unresolved_threads: int
    failing_checks: list[str] = field(default_factory=list)
    failing_required_checks: list[str] = field(default_factory=list)
    unreported_required_checks: list[str] = field(default_factory=list)
    changes_requested_by: list[str] = field(default_factory=list)
    # Each non-author reviewer's latest APPROVED, CHANGES_REQUESTED or DISMISSED state.
    review_states: dict[str, str] = field(default_factory=dict)
    allowed_merge_methods: list[str] = field(default_factory=list)
    approved_review_ids: frozenset[int] = frozenset()
    # The latest time any check or status on the head finished.
    checks_finished_at: datetime | None = None
    in_merge_queue: bool | None = None

    @property
    def green(self) -> bool:
        """Open, not a draft, conflict-free, and every check passed with none still to report."""
        return (
            self.state == "open"
            and not self.merged
            and not self.draft
            and self.mergeable is not False
            and self.mergeable_state != "dirty"
            and self.check_state == "success"
            and not self.unreported_required_checks
        )


class _ReviewState(BaseModel):
    id: int | None = None
    state: str = ""


class _CheckTimes(BaseModel):
    completed_at: datetime | None = None
    updated_at: datetime | None = None


def _checks_finished_at(
    check_runs: list[dict[str, Any]], statuses: list[dict[str, Any]]
) -> datetime | None:
    stamps = [_CheckTimes.model_validate(run).completed_at for run in check_runs]
    stamps += [_CheckTimes.model_validate(status).updated_at for status in statuses]
    return max((stamp for stamp in stamps if stamp is not None), default=None)


@dataclass(frozen=True, slots=True)
class Readiness:
    snapshot: PullRequestSnapshot
    blockers: list[str]

    @property
    def ready(self) -> bool:
        return not self.blockers

    @classmethod
    async def assess(cls, pull: PullRequestClient, *, fresh: bool = False) -> Self | None:
        """Fetch the PR and everything that gates a vote; ``None`` when GitHub was unavailable.

        ``fresh`` reads CI from GitHub rather than reuse another poller's read from moments
        ago; merging passes it."""
        pr = await or_none(pull.pull())
        if pr is None:
            return None
        head = pr.get("head")
        head_sha = head.get("sha") if isinstance(head, Mapping) else None
        if not isinstance(head_sha, str) or not head_sha:
            return None
        user = pr.get("user")
        author = user.get("login") if isinstance(user, Mapping) else None

        checks = await CommitChecks.read(pull.repo, head_sha, fresh=fresh)
        if checks is None:
            return None
        base_ref = PullRequestPayload.model_validate(pr).base_ref
        required = await RequiredCheck.for_branch(
            pull.repo, base_ref, require_mappable_rules=True, recent=True
        )
        if required is None:
            return None
        checks = await checks.with_required_apps(pull.repo, head_sha, required, fresh=fresh)
        threads = await pull.unresolved_threads()
        reviews = await or_none(pull.reviews())
        mergeability = await pull.mergeability()
        if threads is None or reviews is None:
            return None
        mergeable, mergeable_state = _resolve_mergeability(pr, mergeability)

        author_login = author if isinstance(author, str) else ""
        review_states = _latest_reviews_by_user(reviews, author_login)
        snapshot = PullRequestSnapshot(
            state=str(pr.get("state") or ""),
            merged=bool(pr.get("merged")) or isinstance(pr.get("merged_at"), str),
            draft=bool(pr.get("draft")),
            head_sha=head_sha,
            title=str(pr.get("title") or ""),
            author=author_login,
            mergeable=mergeable,
            mergeable_state=mergeable_state,
            check_state=checks.state,
            unresolved_threads=len(threads),
            failing_checks=sorted({failure.name for failure in checks.failures}),
            failing_required_checks=_failing_required(checks, required),
            unreported_required_checks=checks.unreported(required),
            changes_requested_by=sorted(
                login for login, state in review_states.items() if state == "CHANGES_REQUESTED"
            ),
            review_states=review_states,
            allowed_merge_methods=_merge_methods(pr),
            approved_review_ids=frozenset(
                parsed.id
                for parsed in map(_ReviewState.model_validate, reviews)
                if parsed.state == "APPROVED" and parsed.id is not None
            ),
            checks_finished_at=_checks_finished_at(checks.runs, checks.statuses),
            in_merge_queue=mergeability.in_merge_queue if mergeability is not None else None,
        )
        if _only_required_checks_block(snapshot):
            # Nothing re-settles a request just because the cached rules expire, so a check
            # dropped from the branch since they were cached must not be its last word.
            required = await RequiredCheck.for_branch(
                pull.repo, base_ref, require_mappable_rules=True
            )
            if required is None:
                return None
            checks = await checks.with_required_apps(pull.repo, head_sha, required, fresh=fresh)
            snapshot.check_state = checks.state
            snapshot.failing_checks = sorted({failure.name for failure in checks.failures})
            snapshot.checks_finished_at = _checks_finished_at(checks.runs, checks.statuses)
            snapshot.failing_required_checks = _failing_required(checks, required)
            snapshot.unreported_required_checks = checks.unreported(required)
        return cls(snapshot=snapshot, blockers=readiness_blockers(snapshot))


def _failing_required(checks: CommitChecks, required: set[RequiredCheck]) -> list[str]:
    return sorted(
        {
            check.name
            for check in required
            if checks.for_required(check).state in {"failure", "blocked"}
        }
    )


def _only_required_checks_block(snapshot: PullRequestSnapshot) -> bool:
    """Whether the branch's required checks are all that keep this revision from ready."""
    if not (snapshot.failing_required_checks or snapshot.unreported_required_checks):
        return False
    return not readiness_blockers(
        replace(snapshot, failing_required_checks=[], unreported_required_checks=[])
    )


def _failed_check_blocker(snapshot: PullRequestSnapshot) -> str:
    noun = "check" if len(snapshot.failing_required_checks) == 1 else "checks"
    return f"failing {noun}: {', '.join(snapshot.failing_required_checks)}"


def readiness_blockers(snapshot: PullRequestSnapshot) -> list[str]:
    blockers: list[str] = []
    if snapshot.merged:
        blockers.append("the pull request is already merged")
    elif snapshot.state != "open":
        blockers.append("the pull request is closed")
    if snapshot.draft:
        blockers.append("the pull request is a draft")
    if snapshot.mergeable is False or snapshot.mergeable_state == "dirty":
        blockers.append("the pull request has merge conflicts")
    elif snapshot.mergeable is None:
        blockers.append("GitHub is still computing mergeability")
    if snapshot.check_state == "pending":
        blockers.append("checks are still running")
    elif snapshot.check_state in {"failure", "blocked"} and snapshot.failing_required_checks:
        blockers.append(_failed_check_blocker(snapshot))
    if snapshot.unreported_required_checks:
        names = ", ".join(snapshot.unreported_required_checks)
        blockers.append(f"required checks have not reported yet: {names}")
    if snapshot.unresolved_threads:
        noun = "thread" if snapshot.unresolved_threads == 1 else "threads"
        blockers.append(f"{snapshot.unresolved_threads} unresolved review {noun}")
    if snapshot.changes_requested_by:
        blockers.append(f"changes requested by {', '.join(snapshot.changes_requested_by)}")
    return blockers


def _latest_reviews_by_user(reviews: list[dict[str, Any]], author: str) -> dict[str, str]:
    latest: dict[str, str] = {}
    for review in reviews:
        user = review.get("user")
        login = user.get("login") if isinstance(user, Mapping) else None
        state = review.get("state")
        if not isinstance(login, str) or not isinstance(state, str):
            continue
        if login.lower() == author.lower() or state in {"COMMENTED", "PENDING"}:
            continue
        latest[login] = state
    return latest


async def review_authors(pull: PullRequestClient) -> set[str] | None:
    """Lowercased logins of everyone who submitted a review, comment-only ones included."""
    reviews = await or_none(pull.reviews())
    if reviews is None:
        return None
    authors: set[str] = set()
    for review in reviews:
        user = review.get("user")
        login = user.get("login") if isinstance(user, Mapping) else None
        if isinstance(login, str) and review.get("state") != "PENDING":
            authors.add(login.lower())
    return authors


async def latest_review_states(pull: PullRequestClient, author: str) -> dict[str, str] | None:
    """Each non-author reviewer's latest ``APPROVED``/``CHANGES_REQUESTED``/``DISMISSED`` state."""
    reviews = await or_none(pull.reviews())
    if reviews is None:
        return None
    return _latest_reviews_by_user(reviews, author)


def _resolve_mergeability(
    pr: Mapping[str, Any], live: Mergeability | None
) -> tuple[bool | None, str]:
    """GraphQL's verdict where it has one, falling back to what REST returned."""
    rest = pr.get("mergeable")
    rest_mergeable = rest if isinstance(rest, bool) else None
    rest_state = str(pr.get("mergeable_state") or "")
    if live is None or live.mergeable is None:
        return rest_mergeable, rest_state
    return live.mergeable, live.merge_state or rest_state


def _merge_methods(pr: Mapping[str, Any]) -> list[str]:
    base = pr.get("base")
    base_repo = base.get("repo") if isinstance(base, Mapping) else None
    if not isinstance(base_repo, Mapping):
        return []
    methods = [
        method
        for method, flag in (
            ("squash", "allow_squash_merge"),
            ("merge", "allow_merge_commit"),
            ("rebase", "allow_rebase_merge"),
        )
        if base_repo.get(flag) is not False
    ]
    return methods
