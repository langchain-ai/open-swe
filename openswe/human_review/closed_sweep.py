"""Daily backstop: close review requests whose pull request GitHub already merged or closed.

A request closes when the PR's ``closed`` webhook settles it. When that settle could not
read GitHub it gave up, and nothing names a merged PR again, so its card stayed open,
kept its reviewer picks and, if Robin's copy of the PR still said open, could be
assigned. This sweep reads the state of every PR with a day-old open request in batched
GraphQL queries and settles the ones GitHub reports done through the webhook's own path.
"""

import logging
from collections import defaultdict
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from typing import Final

import httpx2

from openswe.github.comments import PrState, derive_pr_state
from openswe.github.http import GitHubAppUnavailable, GitHubClient
from openswe.human_review.lifecycle import close_for_pull_request
from openswe.human_review.requests import HumanReviewRequest
from openswe.human_review.settling import SETTLED_KINDS
from openswe.jobs.queue import Job
from openswe.utils.preview import skip_on_preview

logger = logging.getLogger(__name__)

JOB: Final = "human_review_closed_sweep"
SCHEDULE: Final = "23 7 * * *"
# Younger requests are still in the hands of their webhooks and retries.
_MIN_AGE: Final = timedelta(days=1)


async def sweep(_job: Job) -> None:
    """Every candidate is read each run: a cap would leave long-open PRs at its front."""
    if skip_on_preview("human_review_closed_sweep"):
        return
    pull_requests = await HumanReviewRequest.open_pull_requests_before(
        datetime.now(UTC) - _MIN_AGE, kinds=SETTLED_KINDS
    )
    by_repo: dict[tuple[str, str], list[int]] = defaultdict(list)
    for owner, repo, number in pull_requests:
        by_repo[owner, repo].append(number)
    closed = unreadable = 0
    for (owner, repo), numbers in by_repo.items():
        states = await _read_states(owner, repo, numbers)
        if states is None:
            unreadable += len(numbers)
            continue
        for number, state in states.items():
            if state in {"merged", "closed"} and await close_for_pull_request(
                owner, repo, number, repair_state=True
            ):
                closed += 1
    logger.info(
        "Swept review requests of closed pull requests",
        extra={
            "checked": len(pull_requests) - unreadable,
            "closed": closed,
            "unreadable": unreadable,
            "repositories": len(by_repo),
        },
    )


async def _read_states(
    owner: str, repo: str, numbers: Collection[int]
) -> dict[int, PrState] | None:
    """Each PR's state on GitHub, leaving out any GitHub could not find; ``None`` when unreadable."""
    try:
        async with GitHubClient.as_app(owner, repo) as github:
            pulls = await github.repo(owner, repo).pull_states(numbers)
    except GitHubAppUnavailable:
        return None
    except httpx2.HTTPError, ValueError:
        logger.warning(
            "Could not read pull request states for the closed review sweep",
            extra={"repo_full_name": f"{owner}/{repo}"},
            exc_info=True,
        )
        return None
    return {
        number: derive_pr_state(state=pull.state.lower(), merged=pull.merged, draft=pull.draft)
        for number, pull in pulls.items()
    }
