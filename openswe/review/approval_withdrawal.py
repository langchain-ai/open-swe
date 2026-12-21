"""Withdrawing Robin approvals that the pull request's head or latest review no longer supports."""

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import ClassVar, Final
from uuid import UUID

from pydantic import BaseModel, PrivateAttr

from openswe.github.http import GitHubClient
from openswe.github.pull_request_status import PullRequestClient
from openswe.jobs import queue
from openswe.jobs.queue import Job

logger = logging.getLogger(__name__)

_RETRY_DELAY: Final = timedelta(minutes=1)


class ApprovalWithdrawal(BaseModel):
    """Dismiss Robin's approvals of anything but the live head; a refusal is retried from the job queue."""

    owner: str
    repo: str
    number: int
    # Keep approvals of the head GitHub reports when this runs; otherwise dismiss them all.
    keep_head: bool = True
    expected_base_sha: str | None = None
    publication_id: UUID | None = None
    publication_head_sha: str | None = None
    # The review this follows: only its login's approvals, and none newer than it, are dismissed.
    review_id: int | None = None
    # What this withdrawal's own read of the reviews said of Robin's change requests, if it read.
    _open_swe_change_requests: bool | None = PrivateAttr(default=None)

    JOB: ClassVar[str] = "review_approval_withdrawal"

    @property
    def found_no_change_requests(self) -> bool:
        """Whether this ran and read every change request on the pull request, none of them Robin's.

        ``False`` also when it did not run, failed first, or could not tell.
        """
        return self._open_swe_change_requests is False

    @property
    def publication_marker(self) -> str:
        return f"<!-- robin-approval-publication:{self.publication_id} -->"

    @staticmethod
    async def cancel_guard(job: Job | None) -> None:
        if job is not None:
            try:
                await queue.cancel(job.id)
            except Exception:
                logger.warning("Could not cancel the publication's approval guard", exc_info=True)

    @classmethod
    async def cancel_rejected_guard(cls, job: Job | None, status: object) -> Job | None:
        if isinstance(status, int) and 400 <= status < 500 and status != 408:
            await cls.cancel_guard(job)
            return None
        return job

    @property
    def reason(self) -> str:
        if self.expected_base_sha is not None:
            return "The pull request changed while Robin was publishing its approval."
        if self.keep_head:
            return "New commits were pushed after Robin approved this pull request."
        return "Robin's latest review of this pull request does not approve it."

    async def run(self, pull: PullRequestClient) -> str | None:
        """Dismiss stale approvals and return the live head if the expected base still matches."""
        if (
            self.expected_base_sha is not None
            and self.review_id is None
            and (self.publication_id is None or not self.publication_head_sha)
        ):
            return None
        # One GraphQL read settles the common case, a pull request Robin has no stale approval on.
        standing = await pull.standing_approvals()
        self._open_swe_change_requests = standing.open_swe_change_requests
        base_matches = self.expected_base_sha is None or standing.base == self.expected_base_sha
        live_head = standing.head if base_matches else None
        keep = live_head if self.keep_head else None
        if not standing.any_besides(keep):
            return live_head
        publication = (
            (self.publication_head_sha, self.publication_marker)
            if self.publication_id is not None and self.publication_head_sha
            else None
        )
        refused = await pull.withdraw_open_swe_approvals(
            reason=self.reason,
            keep_commit=keep,
            scope_to_review_id=self.review_id,
            publication=publication,
        )
        if refused:
            raise RuntimeError(f"GitHub did not dismiss Robin reviews {refused}")
        return live_head

    async def attempt(self, *, token: str | None = None) -> str | None:
        """Run now, as ``token`` or else the App; the live head, or ``None`` once queued to retry."""
        try:
            async with self.pull_request(token) as pull:
                return await self.run(pull)
        except Exception:
            logger.warning(
                "Robin approvals may still stand; retrying their withdrawal",
                extra={"repository": f"{self.owner}/{self.repo}", "pr_number": self.number},
                exc_info=True,
            )
        await self.queue()
        return None

    async def queue(self, *, delay: timedelta = _RETRY_DELAY) -> Job:
        return await queue.schedule(
            self.JOB, self.model_dump(mode="json"), due_at=datetime.now(UTC) + delay
        )

    @classmethod
    async def retry(cls, job: Job) -> None:
        """The queued withdrawal; raising retries it with backoff until the queue gives up and logs it."""
        withdrawal = cls.model_validate(job.payload)
        async with withdrawal.pull_request(None) as pull:
            await withdrawal.run(pull)

    @asynccontextmanager
    async def pull_request(self, token: str | None) -> AsyncGenerator[PullRequestClient]:
        if token is None:
            async with PullRequestClient.as_app(self.owner, self.repo, self.number) as pull:
                yield pull
            return
        async with GitHubClient.connect(token=token) as github:
            yield github.repo(self.owner, self.repo).pull_request(self.number)
