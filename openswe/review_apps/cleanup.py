"""What reviews saved to apps for a pull request, deleted once it closes.

Kept apart from ``apps``, which reaches the agent's sandboxes, so the web app's GitHub
channel can run it without importing the agent stack.
"""

import logging
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import UUID

import httpx2

from openswe.github.comments import derive_pr_state
from openswe.github.http import GitHubAppUnavailable, GitHubClient
from openswe.github.pull_requests import PullRequestEvent
from openswe.github.repo_names import normalize_repo_full_name
from openswe.plugins.records import DocumentScope, PluginApps, PluginDocuments
from openswe.utils.preview import skip_on_preview

logger = logging.getLogger(__name__)

SWEEP_JOB: Final = "review_app_closed_sweep"
SWEEP_SCHEDULE: Final = "41 7 * * *"
_SWEEP_MIN_AGE: Final = timedelta(days=1)


class ReviewAppData:
    """What reviews wrote to apps' storage for pull requests."""

    @staticmethod
    async def delete_for_pull_request(
        repository: str, number: int, *, writes: dict[UUID, frozenset[str]] | None = None
    ) -> int:
        """Delete unattended review-app documents under ``pulls/<number>/`` for ``repository``."""
        scope = DocumentScope(repository=normalize_repo_full_name(repository).lower())
        prefix = f"pulls/{number}/"
        deleted = 0
        cache = writes if writes is not None else {}
        for app, collection in await PluginDocuments.collections_under(scope, prefix):
            if app not in cache:
                cache[app] = await PluginApps.review_writes(app)
            if collection in cache[app] or collection in PluginDocuments.REVIEW_RECORDS:
                deleted += await PluginDocuments(app).delete_unattended_under(
                    collection, scope, prefix
                )
        if deleted:
            logger.info(
                "Review app data of a closed pull request deleted",
                extra={"repository": scope.repository, "pr_number": number, "count": deleted},
            )
        return deleted

    @staticmethod
    async def delete_on_close(payload: object) -> int:
        """When a pull request closes, deletes what reviews saved to apps for it, with the
        documents' files, and returns how many documents went.

        That is each document under the pull request's ``pulls/<number>/`` in a collection
        a review step of any of the app's releases writes, that no person created or changed:
        what the app's people keep there, or wrote before the collection became the review's,
        stays.
        """
        event = PullRequestEvent.parse(payload)
        identity = event.identity if event is not None else None
        if identity is None:
            return 0
        owner, repo, number = identity
        return await ReviewAppData.delete_for_pull_request(f"{owner}/{repo}", number)

    @staticmethod
    async def sweep_closed() -> int:
        """Daily backstop: delete unattended review-app documents for pull requests confirmed closed on GitHub."""
        if skip_on_preview(SWEEP_JOB):
            return 0
        candidates = await PluginDocuments.unattended_pull_requests_before(
            datetime.now(UTC) - _SWEEP_MIN_AGE
        )
        if not candidates:
            return 0
        writes: dict[UUID, frozenset[str]] = {}
        by_repo: dict[str, list[int]] = defaultdict(list)
        for repository, number in candidates:
            owner, _, repo = repository.partition("/")
            if owner and repo:
                by_repo[repository].append(number)
        deleted = 0
        for repository, numbers in by_repo.items():
            owner, _, repo = repository.partition("/")
            try:
                async with GitHubClient.as_app(owner, repo) as github:
                    pulls = await github.repo(owner, repo).pull_states(numbers)
            except GitHubAppUnavailable:
                # Resolving the installation logs its own failures. A repository the App
                # was removed from keeps its data: a failed lookup looks the same, so
                # deleting on it could drop captures of open pull requests.
                logger.info(
                    "Skipped review app closed sweep for a repository without the GitHub App",
                    extra={"repo_full_name": repository, "pull_requests": len(numbers)},
                )
                continue
            except httpx2.HTTPError, ValueError:
                logger.warning(
                    "Could not read pull request states for review app closed sweep",
                    extra={"repo_full_name": repository},
                    exc_info=True,
                )
                continue
            for number, pull in pulls.items():
                state = derive_pr_state(
                    state=pull.state.lower(), merged=pull.merged, draft=pull.draft
                )
                if state in ("closed", "merged"):
                    deleted += await ReviewAppData.delete_for_pull_request(
                        repository, number, writes=writes
                    )
        logger.info(
            "Swept review app data of closed pull requests",
            extra={"checked": len(candidates), "deleted": deleted},
        )
        return deleted
