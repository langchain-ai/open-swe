"""GitHub CI read helpers for auto-fixing failing checks on agent PRs.

These read third-party CI results (GitHub Actions check runs, the legacy
combined commit status) so the auto-fix flow can detect failures and dedupe
per commit.

All calls are best-effort: they require the GitHub App's ``Checks: Read``
permission, and a missing permission or transient error must never break
webhook handling.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, timedelta
from typing import Any, Literal, Self

import httpx2
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from openswe.github.checks import APPROVAL_CHECK_RUN_NAME, REVIEW_CHECK_RUN_NAME
from openswe.github.http import CommitCI, ReadResult, RepoClient, read_result
from openswe.utils.time import parse_iso

logger = logging.getLogger(__name__)

# A branch's required checks change only when someone edits its protection or rulesets.
_REQUIRED_CHECKS_KEPT_FOR = timedelta(minutes=5)

# Check-run conclusions that did not pass and are worth waking the agent for.
# A concurrency group can cancel a pull request's run and nothing reruns it; the agent
# tells that apart from a person's cancel.
FAILING_CONCLUSIONS: frozenset[str] = frozenset(
    ["failure", "timed_out", "action_required", "cancelled"]
)

# Check runs Open SWE itself produces; never treat them as fixable CI.
OPEN_SWE_CHECK_NAMES: frozenset[str] = frozenset(
    [
        REVIEW_CHECK_RUN_NAME,
        APPROVAL_CHECK_RUN_NAME,
        "Open SWE Review",
        "Robin Auto-fix",
        "Open SWE Auto-fix",
    ]
)


@dataclass(frozen=True, slots=True)
class CheckFailure:
    """One failing check run or commit status on a commit."""

    name: str
    conclusion: str
    url: str
    run_id: int | None
    # When a commit status was posted. A provider rerunning one posts again under the same
    # context, so a repeat failure is a new occurrence even if no poll saw it pending.
    posted_at: str = ""

    @property
    def occurrence(self) -> str:
        if self.run_id is not None:
            return f"run:{self.run_id}"
        return f"status:{self.name}:{self.posted_at}" if self.posted_at else self.status_context

    @property
    def status_context(self) -> str:
        """The key a commit status had before its post time was part of it."""
        return f"status:{self.name}"


def _posted_at(status: dict[str, Any]) -> str:
    """When ``status`` was posted, in one form whether GraphQL (``+00:00``) or REST (``Z``) read it."""
    raw = status.get("updated_at") or status.get("created_at") or ""
    posted = parse_iso(raw)
    return posted.astimezone(UTC).isoformat() if posted else raw


@dataclass(frozen=True, slots=True)
class CommitChecks:
    """Third-party CI on one commit: its latest check runs and its latest commit statuses."""

    runs: list[dict[str, Any]]
    statuses: list[dict[str, Any]]

    @classmethod
    async def read(cls, repo: RepoClient, sha: str, *, fresh: bool = False) -> Self | None:
        """``None`` when GitHub could not answer for either (Checks: Read missing?).

        ``fresh`` skips CI another poller read moments ago (``RepoClient.commit_ci``)."""
        return (await cls.read_result(repo, sha, fresh=fresh)).value

    @classmethod
    async def read_result(
        cls, repo: RepoClient, sha: str, *, fresh: bool = False
    ) -> ReadResult[Self]:
        """Read both CI sources without losing retryable failure information."""
        result = await read_result(repo.commit_ci(sha, fresh=fresh))
        if result.value is None:
            logger.warning(
                "Commit checks unavailable", extra={"repo_full_name": repo.full_name, "sha": sha}
            )
            return ReadResult(None, result.status)
        return ReadResult(cls.of(result.value), "ok")

    @classmethod
    def of(cls, ci: CommitCI) -> Self:
        """``ci`` without the checks Robin itself reports."""
        return cls(
            runs=[run for run in ci.runs if run.get("name") not in OPEN_SWE_CHECK_NAMES],
            statuses=ci.statuses,
        )

    @property
    def failures(self) -> list[CheckFailure]:
        runs = [
            CheckFailure(
                name=run.get("name") or "check",
                conclusion=run.get("conclusion") or "failure",
                url=run.get("details_url") or run.get("html_url") or "",
                run_id=run.get("id"),
            )
            for run in self.runs
            if run.get("status") == "completed" and run.get("conclusion") in FAILING_CONCLUSIONS
        ]
        statuses = [
            CheckFailure(
                name=status.get("context") or "status",
                conclusion=status.get("state") or "failure",
                url=status.get("target_url") or "",
                run_id=None,
                posted_at=_posted_at(status),
            )
            for status in self.statuses
            if status.get("state") in {"failure", "error"}
        ]
        return [*runs, *statuses]

    def for_required(self, check: RequiredCheck) -> CommitChecks:
        return CommitChecks(
            runs=[run for run in self.runs if check.reported_by([run], [])],
            statuses=[status for status in self.statuses if check.reported_by([], [status])],
        )

    @property
    def state(self) -> Literal["pending", "success", "blocked", "failure"]:
        if self.failures:
            return "failure"
        if self.has_pending or not (self.runs or self.statuses):
            return "pending"
        if any(
            run.get("conclusion") not in {"success", "neutral", "skipped"} for run in self.runs
        ) or any(status.get("state") != "success" for status in self.statuses):
            return "blocked"
        return "success"

    @property
    def has_pending(self) -> bool:
        return any(run.get("status") != "completed" for run in self.runs) or any(
            status.get("state") == "pending" for status in self.statuses
        )

    def unreported(self, required: set[RequiredCheck]) -> list[str]:
        return unreported_required_checks(required, self.runs, self.statuses)

    def hide_required_apps(self, required: set[RequiredCheck]) -> bool:
        """Whether a run named for an app-pinned required check names no app: GitHub hid
        it from GraphQL, and only REST says whether it is the pinned one."""
        hidden = {
            run.get("name")
            for run in self.runs
            if not isinstance(app := run.get("app"), dict) or app.get("id") is None
        }
        return any(check.app_id is not None and check.name in hidden for check in required)

    async def with_required_apps(
        self, repo: RepoClient, sha: str, required: set[RequiredCheck], *, fresh: bool = False
    ) -> CommitChecks:
        """These checks, reread over REST when they ``hide_required_apps``; ``fresh`` is
        as for ``RepoClient.commit_ci_over_rest``."""
        if not self.hide_required_apps(required):
            return self
        result = await read_result(repo.commit_ci_over_rest(sha, fresh=fresh))
        return self if result.value is None else CommitChecks.of(result.value)


# Every required (name, app_id) pair, and the rule types that can't map to check names.
type _RequiredChecksRead = tuple[list[tuple[str, int | None]], list[str]]


@dataclass(frozen=True, slots=True)
class _KeptRequiredChecks:
    """A branch's required checks in the shared cache, visible only to the credential that read them."""

    repo: RepoClient
    branch: str

    @property
    def key(self) -> str:
        return ":".join(
            (
                "openswe:required-checks:v1",
                self.repo.github.credential,
                self.repo.full_name.lower(),
                self.branch,
            )
        )

    async def read(self) -> _RequiredChecksRead | None:
        """The kept answer, or None when there is none or the cache can't be read."""
        from langgraph_api.cache import cache_get

        try:
            kept: object = await cache_get(self.key)
        except Exception:
            logger.warning("Required checks cache read failed", exc_info=True)
            return None
        if kept is None:
            return None
        try:
            parsed = _KeptRequiredChecksValue.model_validate(kept)
        except ValidationError:
            return None
        return parsed.checks, parsed.unsupported

    async def keep(self, read: _RequiredChecksRead) -> None:
        """Keep ``read``; a cache failure only means the next read asks GitHub again."""
        from langgraph_api.cache import cache_set

        checks, unsupported = read
        try:
            await cache_set(
                self.key,
                {"checks": [list(check) for check in checks], "unsupported": unsupported},
                _REQUIRED_CHECKS_KEPT_FOR,
            )
        except Exception:
            logger.warning("Required checks cache write failed", exc_info=True)


class _KeptRequiredChecksValue(BaseModel):
    checks: list[tuple[str, int | None]]
    unsupported: list[str]


@dataclass(frozen=True, slots=True)
class RequiredCheck:
    """A check a branch requires; ``app_id`` pins the GitHub App that must report it."""

    name: str
    app_id: int | None = None

    @classmethod
    async def for_branch(
        cls,
        repo: RepoClient,
        branch: str,
        *,
        include_review_checks: bool = False,
        require_mappable_rules: bool = False,
        recent: bool = False,
    ) -> set[Self] | None:
        """Required status checks; optionally reject rules that cannot map to check names.

        ``recent`` accepts an answer up to five minutes old from the cache every replica
        shares, for callers that poll and can wait out a protection or ruleset edit.
        """
        kept = _KeptRequiredChecks(repo, branch)
        read = await kept.read() if recent else None
        if read is None:
            read = await cls._read(repo, branch)
            if read is None:
                return None
            await kept.keep(read)
        checks, unsupported = read
        if require_mappable_rules and unsupported:
            logger.warning(
                "Required checks include unsupported rules",
                extra={
                    "repo_full_name": repo.full_name,
                    "branch": branch,
                    "rule_types": unsupported,
                },
            )
            return None
        return {
            cls(name, app_id)
            for name, app_id in checks
            if include_review_checks or name not in OPEN_SWE_CHECK_NAMES
        }

    @staticmethod
    async def _read(repo: RepoClient, branch: str) -> _RequiredChecksRead | None:
        try:
            protection = _Branch.model_validate(await repo.branch(branch)).protection
            rules = _BRANCH_RULES.validate_python(await repo.branch_rules(branch))
        except httpx2.HTTPError, ValueError, ValidationError:
            logger.warning(
                "Failed to read required checks",
                extra={"repo_full_name": repo.full_name, "branch": branch},
                exc_info=True,
            )
            return None
        unsupported = sorted({rule.type for rule in rules} & {"workflows", "code_scanning"})
        required: set[tuple[str, int | None]] = set()
        classic = protection.required_status_checks if protection else None
        if classic is not None:
            required.update((context, None) for context in classic.contexts)
            required.update((check.context, _any_app(check.app_id)) for check in classic.checks)
        for rule in rules:
            if rule.type == "required_status_checks" and rule.parameters is not None:
                required.update(
                    (check.context, _any_app(check.integration_id))
                    for check in rule.parameters.required_status_checks
                )
        return sorted(required, key=lambda check: (check[0], check[1] or 0)), unsupported

    def reported_by(self, check_runs: list[dict[str, Any]], statuses: list[dict[str, Any]]) -> bool:
        for run in check_runs:
            if run.get("name") != self.name:
                continue
            app = run.get("app")
            if self.app_id is None or (isinstance(app, dict) and app.get("id") == self.app_id):
                return True
        return self.app_id is None and any(
            status.get("context") == self.name for status in statuses
        )


class _ProtectionCheck(BaseModel):
    model_config = ConfigDict(extra="ignore")

    context: str
    app_id: int | None = None


class _RulesetCheck(BaseModel):
    model_config = ConfigDict(extra="ignore")

    context: str
    integration_id: int | None = None


class _RequiredStatusChecks(BaseModel):
    model_config = ConfigDict(extra="ignore")

    contexts: list[str] = Field(default_factory=list)
    checks: list[_ProtectionCheck] = Field(default_factory=list)


class _BranchProtection(BaseModel):
    model_config = ConfigDict(extra="ignore")

    required_status_checks: _RequiredStatusChecks | None = None


class _Branch(BaseModel):
    model_config = ConfigDict(extra="ignore")

    protection: _BranchProtection | None = None


class _RuleParameters(BaseModel):
    model_config = ConfigDict(extra="ignore")

    required_status_checks: list[_RulesetCheck] = Field(default_factory=list)


class _BranchRule(BaseModel):
    model_config = ConfigDict(extra="ignore")

    type: str
    parameters: _RuleParameters | None = None


_BRANCH_RULES = TypeAdapter(list[_BranchRule])


def _any_app(app_id: int | None) -> int | None:
    """GitHub stores "any app" as a missing id or -1."""
    return app_id if app_id is not None and app_id > 0 else None


def unreported_required_checks(
    required: set[RequiredCheck], check_runs: list[dict[str, Any]], statuses: list[dict[str, Any]]
) -> list[str]:
    """Required check names with no matching check run or commit status on the head yet."""
    return sorted({check.name for check in required if not check.reported_by(check_runs, statuses)})


def branch_from_check_payload(payload: dict[str, Any], event_type: str) -> str:
    """Extract the head branch name from a CI webhook payload."""
    if event_type == "check_run":
        suite = (payload.get("check_run") or {}).get("check_suite") or {}
        return suite.get("head_branch") or ""
    if event_type == "check_suite":
        return (payload.get("check_suite") or {}).get("head_branch") or ""
    if event_type == "workflow_run":
        return (payload.get("workflow_run") or {}).get("head_branch") or ""
    if event_type == "status":
        branches = payload.get("branches")
        if isinstance(branches, list) and branches and isinstance(branches[0], dict):
            return branches[0].get("name") or ""
    return ""


def head_sha_from_check_payload(payload: dict[str, Any], event_type: str) -> str:
    """Extract the head commit SHA from a CI webhook payload."""
    if event_type == "check_run":
        return (payload.get("check_run") or {}).get("head_sha") or ""
    if event_type == "check_suite":
        return (payload.get("check_suite") or {}).get("head_sha") or ""
    if event_type == "workflow_run":
        return (payload.get("workflow_run") or {}).get("head_sha") or ""
    if event_type == "status":
        return payload.get("sha") or ""
    return ""


def is_completed_ci_payload(payload: dict[str, Any], event_type: str) -> bool:
    """Return whether a CI webhook payload reports a finished check, whatever its outcome."""
    if event_type in {"check_run", "check_suite", "workflow_run"}:
        return (payload.get(event_type) or {}).get("status") == "completed"
    if event_type == "status":
        return payload.get("state") in {"success", "failure", "error"}
    return False
