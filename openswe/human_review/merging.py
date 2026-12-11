"""Merge a pull request a human review request settled, as the GitHub App and never as admin."""

import logging
from dataclasses import dataclass
from typing import Literal

import httpx2

from openswe.github.http import GitHubAppUnavailable, GitHubClient, GitHubError
from openswe.github.pull_request_status import (
    BackgroundMergePending,
    BackgroundMergeRefused,
    PullRequestClient,
)
from openswe.github.squash_message import SquashSource
from openswe.human_review.requests import HumanReviewRequest

logger = logging.getLogger(__name__)

_MERGE_PERMISSIONS = {"contents": "write", "pull_requests": "write", "workflows": "write"}

MergeStatus = Literal[
    "merged",
    "not_ready",
    "needs_approvals",
    "diff_changed",
    "invalidated",
    "closed",
    "refused",
    "error",
]


@dataclass(frozen=True, slots=True)
class MergeResult:
    status: MergeStatus
    message: str


async def merge_pull_request(
    request: HumanReviewRequest, head_sha: str, allowed_methods: list[str], pull: PullRequestClient
) -> MergeResult:
    """Merge ``head_sha`` with the first method the repository allows; GitHub's answer is final.

    Merges with an App token narrowed to merging this repository when one can be minted,
    else through ``pull``.
    """
    repo = pull.repo
    try:
        async with GitHubClient.as_app(
            repo.owner, repo.name, permissions=_MERGE_PERMISSIONS
        ) as scoped:
            return await _merge(
                request,
                head_sha,
                allowed_methods,
                scoped.repo(repo.owner, repo.name).pull_request(pull.number),
            )
    except GitHubAppUnavailable:
        logger.info(
            "No merge-scoped App token; merging with the repository's",
            extra={"request_id": str(request.id)},
        )
        return await _merge(request, head_sha, allowed_methods, pull)


async def _merge(
    request: HumanReviewRequest, head_sha: str, allowed_methods: list[str], pull: PullRequestClient
) -> MergeResult:
    pr = request.pull_request
    method = (allowed_methods or ["merge"])[0]
    message = None
    try:
        if method == "squash":
            source = await SquashSource.fetch(pull.repo.github.http, pr.owner, pr.repo, pr.number)
            message = source.message() if source is not None else None
        outcome = await pull.merge(sha=head_sha, method=method, commit_message=message)
    except (GitHubError, BackgroundMergeRefused) as refused:
        return MergeResult(
            "refused",
            f"GitHub refused the merge: {refused.message}. Robin never bypasses branch "
            "protection; ask a maintainer if the rules need someone else's approval.",
        )
    except BackgroundMergePending:
        return MergeResult("error", "GitHub is still merging the pull request. Check it on GitHub.")
    except httpx2.HTTPError, ValueError:
        logger.warning(
            "Human review merge could not be confirmed",
            extra={"request_id": str(request.id), "kind": request.kind},
            exc_info=True,
        )
        return MergeResult(
            "error", "Could not confirm the merge. Check it on GitHub before retrying."
        )
    if outcome == "queued":
        return MergeResult("not_ready", f"{pr.url} is already in its merge queue.")
    return MergeResult("merged", f"Merged {pr.url}.")
