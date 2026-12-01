"""Reviews and walkthroughs the model gateway blocked, run again once it lets them through.

A run whose model calls the gateway refuses (a spending limit reached, the model's
access withdrawn) or that a provider outage outlasts ends on the runtime's own answer
rather than an error, so it completes. The run's end records it on its thread
(``review_blocked_on_model_access``), and its completion reports it as the failure it
is and queues the same pull request head to run again, later each time it is blocked,
until a run gets through or the pull request moves on.
"""

import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import ClassVar, Final, Literal, Self

from pydantic import BaseModel, JsonValue, ValidationError

from openswe.github.app import get_github_app_installation_token
from openswe.github.pull_request_status import PullRequestClient
from openswe.jobs import queue
from openswe.jobs.queue import Job
from openswe.review.findings import REVIEWER_THREAD_KIND
from openswe.review.run_failure import ReviewRunFailure
from openswe.run_config import RunConfig
from openswe.threads.store import THREADS

logger = logging.getLogger(__name__)

ModelFailure = Literal["model_access", "outage"]
_RETRIED_FAILURES: Final[frozenset[str]] = frozenset({"model_access", "outage"})
_REVIEW_KINDS: Final[frozenset[str]] = frozenset({REVIEWER_THREAD_KIND, "review-scout"})
_NOT_THE_REVIEW: Final[frozenset[str]] = frozenset({"finding_reply", "preview_ready"})
_FIRST_RETRY: Final = timedelta(minutes=15)
_LONGEST_RETRY: Final = timedelta(hours=6)


class BlockedReview(BaseModel):
    """A reviewer or scout run on one pull request head that no model call got through for."""

    JOB: ClassVar[str] = "review_model_access_retry"
    METADATA_KEY: ClassVar[str] = "review_blocked_on_model_access"

    thread_id: str
    run_id: str
    run_kind: Literal["reviewer", "review-scout"]
    failure: ModelFailure
    owner: str
    repo: str
    pr_number: int
    head_sha: str
    base_sha: str = ""
    pr_title: str = ""
    # Whom the run called models as, so its retry is charged to the same person.
    github_login: str = ""
    github_user_id: int | None = None
    source: str = "github"
    # How many runs on this head were blocked before this one.
    attempt: int = 0
    # Set once this run's retry started: the record no longer asks for one.
    retried: bool = False

    @classmethod
    async def record(cls, cfg: RunConfig, run_id: str | None, failure: str | None) -> None:
        """Remember a review run that ended blocked, for its completion to report and retry."""
        if (
            failure not in _RETRIED_FAILURES
            or not run_id
            or cfg.thread_id is None
            or cfg.repo is None
            or cfg.pr_number is None
            or not cfg.head_sha
            # A finding reply or a preview's app review is not the review itself, which is
            # all a retry can run again.
            or cfg.finding_reply_id
            or cfg.reviewer_event in _NOT_THE_REVIEW
        ):
            return
        thread = await THREADS.get(cfg.thread_id)
        metadata = thread.metadata if thread is not None else {}
        kind = metadata.get("kind")
        if kind not in _REVIEW_KINDS:
            return
        if kind == REVIEWER_THREAD_KIND and metadata.get("last_reviewed_run_id") == run_id:
            # Blocked after publishing: this run already reviewed its head.
            return
        earlier = cls._parse(cfg.thread_id, metadata)
        user_id = cfg.github_user_id
        blocked = cls(
            thread_id=cfg.thread_id,
            run_id=run_id,
            run_kind="review-scout" if kind == "review-scout" else "reviewer",
            failure="outage" if failure == "outage" else "model_access",
            owner=cfg.repo.owner,
            repo=cfg.repo.name,
            pr_number=cfg.pr_number,
            head_sha=cfg.head_sha,
            base_sha=cfg.base_sha or "",
            pr_title=cfg.pr_title or "",
            github_login=cfg.github_login or "",
            github_user_id=int(user_id) if user_id and user_id.isdigit() else None,
            source=cfg.source or "github",
            attempt=cls._attempt(earlier, run_id, cfg.head_sha),
        )
        await THREADS.update(cfg.thread_id, {cls.METADATA_KEY: blocked.model_dump(mode="json")})
        logger.warning("Review run blocked on model access", extra=blocked.log_extra)

    @staticmethod
    def _attempt(earlier: BlockedReview | None, run_id: str, head_sha: str) -> int:
        """How many blocked runs on ``head_sha`` came before ``run_id``'s."""
        if earlier is None or earlier.head_sha != head_sha:
            return 0
        # The run's end reported again records the same run, not one more.
        return earlier.attempt if earlier.run_id == run_id else earlier.attempt + 1

    @classmethod
    async def ended(cls, thread_id: str, run_id: str | None) -> Self | None:
        """The blocked record of the run that just completed, if it ended blocked."""
        if not run_id:
            return None
        try:
            thread = await THREADS.get(thread_id)
        except Exception:
            # The run settles as completed: its retry is lost, not the rest of its completion.
            logger.exception(
                "Could not read whether a review run was blocked on model access",
                extra={"thread_id": thread_id, "run_id": run_id},
            )
            return None
        if thread is None:
            return None
        blocked = cls._parse(thread_id, thread.metadata)
        return blocked if blocked is not None and blocked.run_id == run_id else None

    @classmethod
    def _parse(cls, thread_id: str, metadata: Mapping[str, object]) -> Self | None:
        raw = metadata.get(cls.METADATA_KEY)
        if not isinstance(raw, Mapping):
            return None
        try:
            return cls.model_validate(raw)
        except ValidationError:
            logger.warning(
                "Unreadable blocked review record", exc_info=True, extra={"thread_id": thread_id}
            )
            return None

    @property
    def code(self) -> str:
        return "model_access" if self.failure == "model_access" else "provider_unavailable"

    @property
    def reason(self) -> str:
        if self.failure == "model_access":
            return (
                "the model gateway refused its model calls, because a spending limit was "
                "reached or the model is not available"
            )
        return "the model provider kept returning errors"

    @property
    def log_extra(self) -> dict[str, object]:
        return {
            "review_model_access": {
                "run_kind": self.run_kind,
                "failure": self.failure,
                "attempt": self.attempt,
                "pr_repo_full_name": f"{self.owner}/{self.repo}",
                "pr_number": self.pr_number,
                "head_sha": self.head_sha,
                "thread_id": self.thread_id,
                "run_id": self.run_id,
            }
        }

    async def fail(self) -> dict[str, str]:
        """Report the blocked run as the failure it is, and queue the same head to run again."""
        thread = await THREADS.get(self.thread_id)
        failure = ReviewRunFailure.of(
            thread_id=self.thread_id,
            run_id=self.run_id,
            status="model_access" if self.failure == "model_access" else "model_outage",
            error=None,
            code=self.code,
            reason=self.reason,
            metadata=thread.metadata if thread is not None else {},
            retrying=True,
        )
        if failure is not None:
            failure.log()
            await failure.report()
        await self.schedule()
        return {"status": "ok", "reason": "review blocked on model access"}

    @property
    def _key(self) -> str:
        return f"{self.JOB}:{self.thread_id}"

    @property
    def retry_due(self) -> datetime:
        delay = min(_FIRST_RETRY * 2 ** min(self.attempt, 10), _LONGEST_RETRY)
        return datetime.now(UTC) + delay

    async def schedule(self) -> None:
        """Queue this head's next run; one queued for the thread already is replaced."""
        payload: dict[str, JsonValue] = self.model_dump(mode="json")
        await queue.schedule(self.JOB, payload, due_at=self.retry_due, key=self._key)
        logger.info("Queued a blocked review to run again", extra=self.log_extra)

    @classmethod
    async def retry(cls, job: Job) -> None:
        """The queued retry of a blocked head."""
        await cls.model_validate(job.payload).run_again()

    async def run_again(self) -> None:
        """Run the blocked head again, unless the thread or its pull request has moved on.

        A failure to start it raises, so the queue retries with backoff.
        """
        thread = await THREADS.get(self.thread_id)
        metadata = thread.metadata if thread is not None else {}
        current = self._parse(self.thread_id, metadata)
        if current is None or current.run_id != self.run_id:
            logger.info("Blocked review was superseded", extra=self.log_extra)
            return
        owner = metadata.get("current_reviewer_run_id")
        if self.run_kind == REVIEWER_THREAD_KIND and owner not in {None, self.run_id}:
            # A newer review run on the thread owns its check and status comment.
            await self._forget("newer run")
            return
        async with PullRequestClient.as_app(self.owner, self.repo, self.pr_number) as pull:
            raw = await pull.pull()
        head = raw.get("head")
        head_sha = head.get("sha") if isinstance(head, dict) else None
        if raw.get("state") != "open" or head_sha != self.head_sha:
            await self._forget("head moved")
            return
        # Marked first: the run started below may be blocked again before this returns, and
        # its own record must not be overwritten.
        retried = self.model_copy(update={"retried": True})
        await THREADS.update(self.thread_id, {self.METADATA_KEY: retried.model_dump(mode="json")})
        slack = metadata.get("slack_thread")
        await self._start(slack if isinstance(slack, Mapping) else {})
        logger.info("Ran a blocked review again", extra=self.log_extra)

    async def _forget(self, why: str) -> None:
        await THREADS.update(self.thread_id, {self.METADATA_KEY: None})
        logger.info(
            "Dropped a blocked review's retry", extra={**self.log_extra, "dropped_because": why}
        )

    async def _start(self, slack: Mapping[str, object]) -> None:
        if self.run_kind == "review-scout":
            from openswe.review_scout.launch import ReviewScoutTarget

            await ReviewScoutTarget(
                owner=self.owner,
                repo=self.repo,
                pr_number=self.pr_number,
                pr_title=self.pr_title,
                base_sha=self.base_sha,
                head_sha=self.head_sha,
            ).start()
            return
        from openswe.github.webhook import trigger_pr_review_from_ref
        from openswe.slack.client import GitHubPrRef

        await self._track_check()
        channel_id, thread_ts = slack.get("channel_id"), slack.get("thread_ts")
        result = await trigger_pr_review_from_ref(
            GitHubPrRef(
                owner=self.owner,
                repo=self.repo,
                number=self.pr_number,
                url=f"https://github.com/{self.owner}/{self.repo}/pull/{self.pr_number}",
            ),
            source=self.source,
            github_login=self.github_login,
            github_user_id=self.github_user_id,
            # Where the review was asked for still hears when it lands.
            slack_channel_id=channel_id if isinstance(channel_id, str) else "",
            slack_thread_ts=thread_ts if isinstance(thread_ts, str) else "",
            allow_draft=True,
        )
        if not result.get("success"):
            raise RuntimeError(f"Could not start the blocked review again: {result.get('error')}")

    async def _track_check(self) -> None:
        """Give the retry its own in-progress check, which publishing settles: the blocked
        run's check was closed as neutral."""
        from openswe.webhooks.common import (
            create_review_check_run,
            dashboard_thread_url,
            track_review_check_run,
        )

        token = await get_github_app_installation_token()
        if not token:
            logger.warning(
                "No GitHub token to track the retried review's check", extra=self.log_extra
            )
            return
        check_run_id = await create_review_check_run(
            owner=self.owner,
            repo=self.repo,
            head_sha=self.head_sha,
            token=token,
            details_url=dashboard_thread_url(self.thread_id),
        )
        if check_run_id is not None:
            await track_review_check_run(
                self.thread_id,
                owner=self.owner,
                repo=self.repo,
                token=token,
                check_run_id=check_run_id,
            )
