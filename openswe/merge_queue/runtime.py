"""Job handlers are inert until the composition root supplies an isolated controller."""

import asyncio
import logging
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal
from uuid import UUID, uuid7

from pydantic import BaseModel, ConfigDict, Field

from openswe.github.http import RepoClient
from openswe.jobs import queue as jobs
from openswe.jobs.queue import Job, cancel
from openswe.merge_queue.admission import QueuePolicy
from openswe.merge_queue.dispatch import ConflictRemoval, DispatchGateway
from openswe.merge_queue.scheduler import BatchScheduler
from openswe.merge_queue.store import LeaseLost, MergeQueue
from openswe.merge_queue.validation import CandidateValidation

if TYPE_CHECKING:
    from openswe.merge_queue.controller import QueueController

JOB_KIND = "merge_queue_reconcile"
logger = logging.getLogger(__name__)


ConflictSource = Literal["main", "queue"]


class QueueJob(BaseModel):
    model_config = ConfigDict(extra="forbid")
    queue_id: UUID
    routing_id: UUID
    conflict: ConflictRemoval | None = Field(default=None, exclude_if=lambda value: value is None)
    retry_on_busy: bool = Field(default=False, exclude_if=lambda value: not value)

    enqueue_event_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    queue_predecessors: tuple[int, ...] = Field(default=(), exclude_if=lambda value: not value)

    @property
    def validation_wakeup_key(self) -> str:
        return f"merge-queue-validation-wakeup:{self.queue_id}:{self.routing_id}"

    async def retry_soon(self) -> None:
        await jobs.schedule(
            JOB_KIND,
            self.model_copy(update={"retry_on_busy": True}).model_dump(mode="json"),
            key=f"merge-queue-native-retry:{self.queue_id}:{self.routing_id}",
            due_at=datetime.now(UTC) + timedelta(seconds=5),
            replace=False,
        )


class QueueRuntime:
    def __init__(
        self,
        policies: Mapping[UUID, QueuePolicy],
        open_repo: Callable[[MergeQueue], AbstractAsyncContextManager[RepoClient]],
        dispatcher: DispatchGateway,
        *,
        retention_days: int = 90,
    ):
        if not 7 <= retention_days <= 365:
            raise ValueError("Retention must be between 7 and 365 days")
        self.policies, self.open_repo = dict(policies), open_repo
        self.retention_days = retention_days
        self.dispatcher = dispatcher

    async def reconcile(self, payload: QueueJob) -> None:
        policy = self.policies.get(payload.queue_id)
        if policy is None:
            return
        queue = await MergeQueue.load(payload.queue_id, payload.routing_id)
        if queue is None or queue.mode != "custom":
            return
        lease = await queue.claim(uuid7(), timedelta(seconds=60))
        if lease is None:
            return
        try:
            async with AsyncExitStack() as resources:
                scheduler = None
                cancelled = False
                try:
                    async with asyncio.timeout(240):
                        # Expire saved budgets even when GitHub or admission is unavailable.
                        await queue.advance_validation(policy, lease)
                        repo = await resources.enter_async_context(self.open_repo(queue))
                        scheduler = BatchScheduler(queue, repo, policy)
                        await scheduler.reconcile(lease, seconds=180)
                        await queue.renew(lease, timedelta(seconds=60))
                        async with asyncio.timeout(45):
                            await CandidateValidation(
                                queue, repo, policy, self.dispatcher
                            ).reconcile(lease)
                except asyncio.CancelledError:
                    cancelled = True
                    raise
                finally:
                    if scheduler is not None and not cancelled:
                        await scheduler.cleanup(lease, retention_days=self.retention_days)
        finally:
            try:
                async with asyncio.timeout(10):
                    await queue.prune_history(
                        datetime.now(UTC) - timedelta(days=self.retention_days), lease
                    )
            except LeaseLost:
                logger.info("Queue cleanup lost its lease", extra={"queue_id": str(queue.id)})
            except Exception:
                logger.exception("Queue history cleanup failed", extra={"queue_id": str(queue.id)})
            finally:
                try:
                    async with asyncio.timeout(10):
                        await queue.release(lease)
                except LeaseLost:
                    logger.info("Queue lease no longer held", extra={"queue_id": str(queue.id)})


# Only trusted server composition supplies policy and authentication, never job payloads.
RUNTIME: QueueRuntime | QueueController | None = None


async def reconcile_queue(job: Job) -> None:
    if "routing_id" not in job.payload:
        logger.info("Retiring obsolete merge queue job", extra={"job_id": str(job.id)})
        await cancel(job.id)
        return
    payload = QueueJob.model_validate(job.payload)
    if RUNTIME is None:
        from openswe.merge_queue.controller import start_queue

        try:
            await start_queue()
        except ValueError:
            logger.exception("Queue configuration is unavailable")
    runner = RUNTIME
    if runner is not None:
        try:
            await runner.reconcile(payload)
        except TimeoutError:
            if job.cron is not None and not isinstance(runner, QueueRuntime):
                await payload.retry_soon()
            raise
        return
    queue = await MergeQueue.load(payload.queue_id, payload.routing_id)
    if queue is None or queue.mode != "native":
        return
    lease = await queue.claim(uuid7(), timedelta(seconds=60))
    if lease is None:
        return
    try:
        async with asyncio.timeout(10):
            await queue.prune_history(datetime.now(UTC) - timedelta(days=90), lease)
    finally:
        await queue.release(lease)
