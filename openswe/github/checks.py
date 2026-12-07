"""GitHub Checks API helpers for the reviewer's PR check run.

A check run named ``Robin Review`` is created on the PR head SHA when an
auto-review is dispatched, so the PR's checks section shows the review as
in-progress. ``publish_review`` (or the after-agent fallback) completes it.

All calls are best-effort: check runs require the GitHub App's
``Checks: Read & write`` permission, and a missing permission must never
break review dispatch or publish.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Final, Literal

import httpx2

from openswe.github.http import (
    GITHUB_API_BASE,
    github_client,
    github_headers,  # re-exported for backward compatibility
    github_request,
)

__all__ = ["github_headers"]

logger = logging.getLogger(__name__)

REVIEW_CHECK_RUN_NAME = "Robin Review"
# Robin's merge gate: required by a repository's rulesets, failing while Robin holds a PR back.
APPROVAL_CHECK_RUN_NAME = "Robin Approves"
REVIEW_CHECK_TIMEOUT_JOB: Final = "review_check_timeout"
# A review still open this long is hung; settle it so it never blocks the PR.
REVIEW_CHECK_TIMEOUT: Final = timedelta(hours=1)

_GITHUB_API_BASE = GITHUB_API_BASE

CheckConclusion = Literal["success", "neutral", "failure", "action_required"]


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


async def create_review_check_run(
    *,
    owner: str,
    repo: str,
    head_sha: str,
    token: str,
    details_url: str | None = None,
    conclusion: CheckConclusion | None = None,
    title: str = "Review in progress",
    summary: str = "Robin is reviewing this pull request…",
) -> int | None:
    """Create a ``Robin Review`` check run on ``head_sha``.

    Starts in-progress unless ``conclusion`` is given, in which case the check
    is created already completed. Returns the check run id, or ``None`` on any
    failure (most commonly the App lacking the Checks permission).
    """
    now = _utc_now_iso()
    payload: dict[str, object] = {
        "name": REVIEW_CHECK_RUN_NAME,
        "head_sha": head_sha,
        "status": "completed" if conclusion is not None else "in_progress",
        "started_at": now,
        "output": {"title": title, "summary": summary},
    }
    if conclusion is not None:
        payload["conclusion"] = conclusion
        payload["completed_at"] = now
    if details_url:
        payload["details_url"] = details_url
    url = f"{_GITHUB_API_BASE}/repos/{owner}/{repo}/check-runs"
    try:
        async with github_client(token=token) as client:
            response = await github_request(client, "POST", url, json=payload)
            response.raise_for_status()
    except httpx2.HTTPError:
        logger.exception(
            "Failed to create review check run for %s/%s@%s "
            "(does the GitHub App have Checks: Read & write?)",
            owner,
            repo,
            head_sha,
        )
        return None
    data = response.json()
    check_run_id = data.get("id") if isinstance(data, dict) else None
    return check_run_id if isinstance(check_run_id, int) else None


async def complete_review_check_run(
    *,
    owner: str,
    repo: str,
    check_run_id: int,
    token: str,
    conclusion: CheckConclusion,
    title: str,
    summary: str,
) -> bool:
    """Mark a review check run as completed. Returns True on success."""
    url = f"{_GITHUB_API_BASE}/repos/{owner}/{repo}/check-runs/{check_run_id}"
    payload = {
        "status": "completed",
        "conclusion": conclusion,
        "completed_at": _utc_now_iso(),
        "output": {"title": title, "summary": summary},
    }
    try:
        async with github_client(token=token) as client:
            response = await github_request(client, "PATCH", url, json=payload)
            response.raise_for_status()
    except httpx2.HTTPError:
        logger.exception(
            "Failed to complete review check run %s on %s/%s", check_run_id, owner, repo
        )
        return False
    return True


def review_check_conclusion(surfaced_count: int) -> tuple[CheckConclusion, str, str]:
    """Map a publish result to (conclusion, title, summary).

    Always ``success`` so the check is informational and non-blocking, and so
    GitHub groups it under "successful checks" rather than a confusing
    "neutral check". The finding count is surfaced in the title; the findings
    themselves are posted as PR comments.
    """
    if surfaced_count > 0:
        issue_word = "issue" if surfaced_count == 1 else "issues"
        return (
            "success",
            f"Found {surfaced_count} potential {issue_word}",
            f"Robin surfaced {surfaced_count} potential {issue_word} on this pull request.",
        )
    return (
        "success",
        "No issues found",
        "Robin reviewed this pull request and found no issues.",
    )
