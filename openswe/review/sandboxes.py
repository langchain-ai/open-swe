"""A pull request's review sandboxes, deleted once it closes.

Each pull request keeps one reviewer, review scout and shadow reviewer thread, reused on
every push. Only their sandboxes go: the threads stay, with their findings and history, still
bound to the deleted sandboxes. A reopened pull request's next review restarts on a successor
thread with a fresh sandbox (``succession.succeed``).
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import ClassVar, Final

from pydantic import BaseModel

from openswe.github.http import GitHubError
from openswe.github.pull_request_status import PullRequestClient
from openswe.github.pull_requests import PullRequestEvent, PullRequestPayload
from openswe.jobs import queue
from openswe.jobs.queue import Job
from openswe.thread_ids import review_scout_thread_id, review_shadow_thread_id, reviewer_thread_id
from openswe.threads import index
from openswe.threads.store import THREADS

logger = logging.getLogger(__name__)

# How long a closed pull request keeps its review sandboxes: closing and reopening it again
# soon, as people do to rerun its checks, keeps them.
CLOSED_GRACE: Final = timedelta(hours=1)


class ReviewSandboxes(BaseModel):
    """The sandboxes of one pull request's review threads."""

    JOB: ClassVar[str] = "delete_review_sandboxes"

    owner: str
    repo: str
    number: int

    @classmethod
    async def on_close(cls, payload: object) -> None:
        """A pull request closed, merged or not: delete its review sandboxes once the grace
        passes. It reopened: keep them."""
        event = PullRequestEvent.parse(payload)
        identity = event.identity if event is not None else None
        if event is None or identity is None:
            return
        owner, repo, number = identity
        sandboxes = cls(owner=owner, repo=repo, number=number)
        if event.action == "closed":
            await queue.schedule(
                cls.JOB,
                sandboxes.model_dump(mode="json"),
                due_at=datetime.now(UTC) + CLOSED_GRACE,
                key=sandboxes.key,
            )
        elif event.action == "reopened":
            await queue.cancel_key(sandboxes.key)

    @classmethod
    async def run(cls, job: Job) -> None:
        """The queued deletion; raising retries it with backoff."""
        await cls.model_validate(job.payload).delete(
            last_try=job.attempts + 1 >= queue.MAX_ATTEMPTS
        )

    @property
    def key(self) -> str:
        return f"{self.JOB}:{self.owner}/{self.repo}#{self.number}".lower()

    @property
    def _log(self) -> dict[str, object]:
        return {"pr_repo_full_name": f"{self.owner}/{self.repo}", "pr_number": self.number}

    async def delete(self, *, last_try: bool = False) -> None:
        """Queue each review thread's sandbox for deletion, unless the pull request is open
        again: deliveries aren't ordered, so its ``closed`` may have been handled after the
        ``reopened`` that cancels this job.

        A sandbox nothing deletes lives forever, while a review whose sandbox went restarts on a
        fresh one; so when GitHub can't say whether the pull request reopened, the sandboxes go
        on the ``last_try`` rather than leak.
        """
        from openswe.sandboxes.thread_sandbox import ThreadSandbox

        try:
            reopened = await self._reopened()
        except Exception:
            if not last_try:
                raise
            logger.warning(
                "Deleting review sandboxes though GitHub can't say whether the pull request "
                "reopened",
                extra=self._log,
                exc_info=True,
            )
            reopened = False
        if reopened:
            logger.info("Review sandboxes kept: the pull request is open again", extra=self._log)
            return
        for base in (
            reviewer_thread_id(self.owner, self.repo, self.number),
            review_scout_thread_id(self.owner, self.repo, self.number),
            review_shadow_thread_id(self.owner, self.repo, self.number),
        ):
            thread = await THREADS.get(await index.current_thread_id(base))
            if thread is None:
                continue
            sandbox = ThreadSandbox.owned_by(thread.thread_id, thread.metadata)
            if sandbox is None:
                continue
            await sandbox.schedule_delete()
            logger.info(
                "Deleting a closed pull request's review sandbox",
                extra={
                    **self._log,
                    "thread_id": thread.thread_id,
                    "sandbox_id": sandbox.sandbox_id,
                },
            )

    async def _reopened(self) -> bool:
        """Whether GitHub says the pull request is open again.

        Raises while GitHub may yet answer: a rate limit, a server or network error, or no
        installation token, which a failed installation lookup also yields. Once GitHub
        itself answers that the pull request is out of reach (the repository gone or hidden),
        no review can run there again, so it hasn't reopened.
        """
        try:
            async with PullRequestClient.as_app(self.owner, self.repo, self.number) as pull:
                return PullRequestPayload.model_validate(await pull.pull()).state != "closed"
        except GitHubError as exc:
            status = exc.response.status_code
            if exc.rate_limited or status not in {403, 404, 410}:
                raise
            logger.info("Pull request out of the App's reach", extra=self._log, exc_info=True)
            return False
