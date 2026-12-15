import asyncio
import logging
from collections.abc import Collection, Mapping, Sequence
from typing import Self

from pydantic import BaseModel, ConfigDict, ValidationError

from openswe.database import postgres
from openswe.message_queue import QueuedMessage
from openswe.prompts import prompt
from openswe.tasks.messages import TaskMessage
from openswe.tasks.schemas import RunPayload, StateSnapshot, ThreadMetadata
from openswe.tasks.store import SidebarTaskMembership, TaskMembership, sidebar_memberships
from openswe.threads.index import IndexedThread
from openswe.threads.runtimes import RUNTIMES, MdaRun
from openswe.threads.store import THREADS
from openswe.threads.summary import thread_is_private, thread_is_readable
from openswe.trace_metadata import RunOrigin
from openswe.utils.background_task_state import RUNNING_BACKGROUND_TASKS_KEY
from openswe.utils.dashboard_links import dashboard_thread_url
from openswe.utils.thread_pr_state import agent_thread_pr_state_lock

logger = logging.getLogger(__name__)

DESTINATIONS_KEY = "routed_work_destinations"
ORIGINS_KEY = "routed_work_origins"
ANSWERED_RUN_KEY = "routed_work_answered_run"
HANDOFFS_KEY = "routed_work_handoffs"
_WORKER_READS = 8
# Messages a destination still owes a report on; the oldest give way, as a message whose
# run never reports (one withdrawn before it started) would otherwise stay forever.
_MAX_HANDOFFS = 20
_MAX_REPORTED_CHARS = 4_000
_MAX_REPORTED_PULL_REQUESTS = 10
_OUTCOMES = {
    "success": "succeeded",
    "error": "failed",
    "timeout": "timed out",
    "interrupted": "was cancelled before it finished",
}
_WAITING = "stopped to wait for a person's input"


class Handoff(BaseModel):
    """A request owed a report by the run that handles it."""

    model_config = ConfigDict(frozen=True)

    origin: str
    run_id: str

    @classmethod
    def owed_by(cls, metadata: Mapping[str, object]) -> list[Self]:
        raw = metadata.get(HANDOFFS_KEY)
        owed: list[Self] = []
        for item in raw if isinstance(raw, list) else []:
            try:
                owed.append(cls.model_validate(item))
            except ValidationError:
                logger.warning("Dropped an unreadable routed work handoff")
        return owed


class KnownWork:
    """What one batch read already knows about some threads' routed work.

    A covered thread's record, unconsumed messages and workers come from here instead of a
    read per thread; any other thread is read on demand.
    """

    def __init__(
        self,
        threads: Mapping[str, IndexedThread],
        *,
        pending: Collection[str],
        queued: Collection[str],
        workers: Mapping[str, Sequence[SidebarTaskMembership]],
    ) -> None:
        self.threads = threads
        self.pending = set(pending)
        self.queued = set(queued)
        self.workers = workers

    @classmethod
    async def read(
        cls,
        thread_ids: Sequence[str],
        *,
        preloaded_threads: Mapping[str, IndexedThread] | None = None,
        pending_of: Sequence[str] = (),
    ) -> Self:
        """The records, messages and workers of ``thread_ids``, with their workers' messages.

        ``pending_of`` names more threads whose unconsumed messages to read in the same
        transaction.
        """
        unique = list(dict.fromkeys(thread_ids))
        threads: dict[str, IndexedThread] = (
            {tid: preloaded_threads[tid] for tid in unique if tid in preloaded_threads}
            if preloaded_threads
            else {}
        )
        missing = [tid for tid in unique if tid not in threads]
        if missing:
            threads.update(await THREADS.get_many(missing))
        covered = list(threads)
        if not covered and not pending_of:
            return cls(threads, pending=(), queued=(), workers={})
        async with postgres.session() as session:
            found = await sidebar_memberships(covered, workers_of=True, session=session)
            pending = await TaskMessage.pending_threads(
                list(dict.fromkeys([*pending_of, *covered, *found])), session=session
            )
            queued = await QueuedMessage.queued_threads(covered, session=session)
        workers: dict[str, list[SidebarTaskMembership]] = {thread_id: [] for thread_id in covered}
        for worker in found.values():
            workers[worker.coordinator_thread_id].append(worker)
        return cls(threads, pending=pending, queued=queued, workers=workers)

    def covers(self, thread_id: str) -> bool:
        return thread_id in self.threads


class RoutedWork:
    def __init__(self, thread_id: str) -> None:
        self.thread_id = thread_id

    @staticmethod
    def _thread_ids(value: object) -> list[str]:
        return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []

    async def merge(
        self,
        key: str,
        *,
        add: Sequence[str] = (),
        remove: Sequence[str] = (),
    ) -> None:
        async with agent_thread_pr_state_lock(self.thread_id):
            thread = await THREADS.get(self.thread_id)
            if thread is None:
                logger.warning("Routed thread is missing", extra={"thread_id": self.thread_id})
                return
            current = set(self._thread_ids(thread.metadata.get(key)))
            updated = sorted((current | set(add)) - set(remove))
            if updated != sorted(current):
                await THREADS.update(self.thread_id, metadata={key: list(updated)})

    async def track(self, destination: str) -> None:
        if self.thread_id == destination:
            return
        await RoutedWork(destination).merge(ORIGINS_KEY, add=[self.thread_id])
        await self.merge(DESTINATIONS_KEY, add=[destination])

    async def hand_off(self, destination: str, run_id: str | None) -> None:
        """Track work this thread sent ``destination``: the run handling it reports back here."""
        if self.thread_id == destination:
            return
        await self.track(destination)
        if run_id:
            await RoutedWork(destination).owe(Handoff(origin=self.thread_id, run_id=run_id))
        await self.sync_slack_status()

    async def owe(self, handoff: Handoff) -> None:
        async with agent_thread_pr_state_lock(self.thread_id):
            thread = await THREADS.get(self.thread_id)
            if thread is None:
                logger.warning("Routed thread is missing", extra={"thread_id": self.thread_id})
                return
            owed = [item for item in Handoff.owed_by(thread.metadata) if item != handoff]
            owed = [*owed, handoff][-_MAX_HANDOFFS:]
            await THREADS.update(
                self.thread_id, metadata={HANDOFFS_KEY: [item.model_dump() for item in owed]}
            )
        # A run that ended before its handoff was saved never reports on its own.
        try:
            run = await RUNTIMES.mda_runtime_for(thread.metadata).run(
                self.thread_id, handoff.run_id
            )
        except Exception:
            logger.warning(
                "Could not check whether a routed run already ended",
                extra={"destination_thread_id": self.thread_id, "run_id": handoff.run_id},
                exc_info=True,
            )
            return
        if run is not None and not run.active:
            await self.report_back(run.run_id, run.status, {})

    async def report_back(self, run_id: str, status: str, payload: Mapping[str, object]) -> None:
        """Tell each thread that sent work this ended run handled how it ended."""
        try:
            thread = await THREADS.get(self.thread_id)
            owed = Handoff.owed_by(thread.metadata) if thread is not None else []
            if thread is None or not owed:
                return
            ended = _EndedRun(self.thread_id, run_id, status)
            if await ended.taken():
                return
            handled = [handoff for handoff in owed if handoff.run_id == run_id]
            if not handled:
                return
            report = await HandoffReport.of(thread, ended, payload)
            reported: list[Handoff] = []
            for handoff in handled:
                try:
                    await report.deliver(handoff.origin)
                except Exception:
                    # Still owed: a repeated completion webhook reports it again.
                    logger.exception(
                        "Could not report routed work to its origin",
                        extra={
                            "origin_thread_id": handoff.origin,
                            "destination_thread_id": self.thread_id,
                            "run_id": run_id,
                        },
                    )
                else:
                    reported.append(handoff)
            await self.settle(reported)
        except Exception:
            logger.exception(
                "Could not report routed work back",
                extra={"destination_thread_id": self.thread_id, "run_id": run_id},
            )

    async def settle(self, handoffs: Collection[Handoff]) -> None:
        if not handoffs:
            return
        async with agent_thread_pr_state_lock(self.thread_id):
            thread = await THREADS.get(self.thread_id)
            if thread is None:
                return
            owed = Handoff.owed_by(thread.metadata)
            remaining = [item for item in owed if item not in handoffs]
            if len(remaining) != len(owed):
                await THREADS.update(
                    self.thread_id,
                    metadata={HANDOFFS_KEY: [item.model_dump() for item in remaining]},
                )

    async def answered(self, run_id: str) -> None:
        try:
            await THREADS.update(self.thread_id, metadata={ANSWERED_RUN_KEY: run_id})
        except Exception:
            logger.exception(
                "Could not record routed work answer",
                extra={"thread_id": self.thread_id, "run_id": run_id},
            )

    async def active(self, known: KnownWork | None = None) -> bool:
        if known is not None and known.covers(self.thread_id):
            return await self._active(known.threads[self.thread_id], known)
        thread = await THREADS.get(self.thread_id)
        if thread is None:
            return False
        return await self._active(thread, None)

    async def _active(self, thread: IndexedThread, known: KnownWork | None) -> bool:
        if known is not None and (
            self.thread_id in known.pending or self.thread_id in known.queued
        ):
            return True
        metadata = thread.metadata
        latest_status = metadata.get("latest_run_status")
        settled = (
            known is not None
            and getattr(thread, "status", None) not in (None, "busy")
            and isinstance(latest_status, str)
            and latest_status not in {"pending", "running"}
        )
        if settled and metadata.get(RUNNING_BACKGROUND_TASKS_KEY):
            latest_run_id = metadata.get("latest_run_id")
            if isinstance(latest_run_id, str):
                if metadata.get(ANSWERED_RUN_KEY) != latest_run_id:
                    return True
            else:
                settled = False
        if not settled:
            run = await RUNTIMES.runs_on(thread.runtime, thread.metadata).latest_run(self.thread_id)
            if run is not None and run.active:
                return True
            answered = run is not None and metadata.get(ANSWERED_RUN_KEY) == run.run_id
            if metadata.get(RUNNING_BACKGROUND_TASKS_KEY) and not answered:
                return True
        if known is not None:
            return False
        async with postgres.session() as session:
            if await TaskMessage.pending_threads([self.thread_id], session=session):
                return True
            return bool(await QueuedMessage.for_thread(self.thread_id, session=session))

    @classmethod
    async def delegated_active_for(
        cls,
        thread_ids: Sequence[str],
        *,
        metadata_by_id: Mapping[str, Mapping[str, object]] | None = None,
        children: Mapping[str, SidebarTaskMembership] | None = None,
        preloaded_threads: Mapping[str, IndexedThread] | None = None,
    ) -> dict[str, bool]:
        """Batch the sidebar's initial local reads before traversing live routed work."""
        if not thread_ids:
            return {}
        if children is None:
            children = await sidebar_memberships(thread_ids, workers_of=True)
        by_parent: dict[str, list[SidebarTaskMembership]] = {}
        for child in children.values():
            by_parent.setdefault(child.coordinator_thread_id, []).append(child)
        known = await KnownWork.read(
            [
                child.thread_id
                for child in children.values()
                if not child.cancelled and not child.launch_error
            ],
            preloaded_threads=preloaded_threads,
            pending_of=[*thread_ids, *children],
        )
        pending = known.pending
        reads = asyncio.Semaphore(_WORKER_READS)
        active: dict[str, bool] = {}
        for offset in range(0, len(thread_ids), 8):
            batch = thread_ids[offset : offset + 8]
            results = await asyncio.gather(
                *(
                    cls(thread_id).delegated_active(
                        prune=False,
                        metadata=metadata_by_id.get(thread_id)
                        if metadata_by_id is not None
                        else None,
                        workers=by_parent.get(thread_id, []),
                        pending=pending,
                        reads=reads,
                        known=known,
                    )
                    for thread_id in batch
                ),
                return_exceptions=True,
            )
            for thread_id, result in zip(batch, results, strict=True):
                if isinstance(result, Exception):
                    logger.error(
                        "Could not read delegated work status",
                        exc_info=result,
                        extra={"thread_id": thread_id},
                    )
                    active[thread_id] = False
                elif isinstance(result, BaseException):
                    raise result
                else:
                    active[thread_id] = result
        return active

    async def delegated_active(
        self,
        *,
        visited: frozenset[str] = frozenset(),
        prune: bool = True,
        metadata: Mapping[str, object] | None = None,
        workers: Sequence[SidebarTaskMembership] | None = None,
        pending: Collection[str] | None = None,
        reads: asyncio.Semaphore | None = None,
        known: KnownWork | None = None,
    ) -> bool:
        """Whether work this thread handed off is still going.

        ``reads`` bounds how many of its workers are checked at once. A caller
        checking several threads passes one, so the bound covers them all.
        """
        if self.thread_id in visited:
            return False
        visited = visited | {self.thread_id}
        if known is not None and known.covers(self.thread_id):
            workers = known.workers[self.thread_id]
            pending = known.pending if pending is None else {*pending, *known.pending}
            metadata = known.threads[self.thread_id].metadata if metadata is None else metadata
        if workers is None or pending is None:
            async with postgres.session() as session:
                if pending is None:
                    pending = await TaskMessage.pending_threads([self.thread_id], session=session)
                if self.thread_id in pending:
                    return True
                if workers is None:
                    found = await sidebar_memberships(
                        [self.thread_id], workers_of=True, session=session
                    )
                    workers = list(found.values())
                pending = set(pending) | await TaskMessage.pending_threads(
                    [worker.thread_id for worker in workers], session=session
                )
        if self.thread_id in pending:
            return True
        worker_ids = [
            worker.thread_id
            for worker in workers
            if not worker.cancelled and not worker.launch_error
        ]
        if any(worker_id in pending for worker_id in worker_ids):
            return True
        reads = reads or asyncio.Semaphore(_WORKER_READS)
        checks = await asyncio.gather(
            *(
                RoutedWork(worker).busy(reads, visited=visited, prune=prune, known=known)
                for worker in worker_ids
            ),
            return_exceptions=True,
        )
        errors = [
            (worker, check)
            for worker, check in zip(worker_ids, checks, strict=True)
            if isinstance(check, BaseException)
        ]
        if any(check is True for check in checks):
            for worker, error in errors:
                logger.warning(
                    "Could not check a delegated worker",
                    exc_info=error,
                    extra={"thread_id": self.thread_id, "worker_thread_id": worker},
                )
            return True
        if errors:
            raise errors[0][1]
        return await self.routed_active(visited=visited, prune=prune, metadata=metadata)

    async def busy(
        self,
        reads: asyncio.Semaphore,
        *,
        visited: frozenset[str],
        prune: bool,
        known: KnownWork | None = None,
    ) -> bool:
        # Its own workers get a bound of their own: under ``reads`` they would
        # wait for permits this check holds.
        async with reads:
            return await self.active(known) or await self.delegated_active(
                visited=visited, prune=prune, known=known
            )

    async def routed_active(
        self,
        *,
        visited: frozenset[str] = frozenset(),
        prune: bool = True,
        metadata: Mapping[str, object] | None = None,
    ) -> bool:
        if metadata is None:
            thread = await THREADS.get(self.thread_id)
            if thread is None:
                return False
            metadata = thread.metadata
        active = False
        for destination in self._thread_ids(metadata.get(DESTINATIONS_KEY)):
            work = RoutedWork(destination)
            busy = await work.active() or await work.delegated_active(
                visited=visited | {self.thread_id}, prune=prune
            )
            if busy:
                active = True
            elif prune:
                await self.merge(DESTINATIONS_KEY, remove=[destination])
                await work.merge(ORIGINS_KEY, remove=[self.thread_id])
        return active

    async def sync_slack_status(self) -> None:
        from openswe.slack.thinking import settle_slack_thread_status
        from openswe.source_context import SourceContext

        thread_id = self.thread_id
        context = await TaskMembership.context_for_thread(thread_id)
        if context is not None and context.membership.role == "worker":
            thread_id = context.task.require_coordinator()
        thread = await THREADS.get(thread_id)
        if thread is None:
            return
        slack_thread = SourceContext.from_metadata(thread.metadata).slack_thread
        if slack_thread is not None and slack_thread.location:
            await settle_slack_thread_status(*slack_thread.location)

    async def settle_origins(self) -> None:
        try:
            thread = await THREADS.get(self.thread_id)
            if thread is None:
                return
            for origin in self._thread_ids(thread.metadata.get(ORIGINS_KEY)):
                work = RoutedWork(origin)
                await work.routed_active()
                await work.sync_slack_status()
        except Exception:
            logger.exception(
                "Could not settle routed Slack progress",
                extra={"destination_thread_id": self.thread_id},
            )


class _EndedRun:
    """A destination thread's run that just ended, read from MDA at most once."""

    def __init__(self, thread_id: str, run_id: str, status: str) -> None:
        self.thread_id = thread_id
        self.run_id = run_id
        self.status = status
        self._read = False
        self._run: MdaRun | None = None

    async def run(self) -> MdaRun | None:
        if not self._read:
            mda = await RUNTIMES.mda_runtime_of(self.thread_id)
            self._run = await mda.run(self.thread_id, self.run_id)
            self._read = True
        return self._run

    async def taken(self) -> bool:
        """Whether a live run took this queued one's message (MDA's steering): it ran nothing."""
        if self.status != "interrupted":
            return False
        run = await self.run()
        return run is not None and run.taken


class HandoffReport:
    """How a destination's run ended, as each thread that sent it work learns it."""

    def __init__(
        self,
        destination: IndexedThread,
        ended: _EndedRun,
        outcome: str,
        result: str,
        cause: RunOrigin,
    ) -> None:
        self.destination = destination
        self.ended = ended
        self.outcome = outcome
        self.result = result
        self.cause = cause

    @classmethod
    async def of(
        cls, destination: IndexedThread, ended: _EndedRun, payload: Mapping[str, object]
    ) -> Self:
        thread_id, run_id = destination.thread_id, ended.run_id
        outcome = _OUTCOMES.get(ended.status, f"ended with status {ended.status}")
        result = ""
        try:
            parsed = RunPayload.parse(payload)
            if ended.status == "success":
                result = parsed.values.answer(_MAX_REPORTED_CHARS) if parsed.values else ""
                checkpoint = StateSnapshot.model_validate(
                    await RUNTIMES.mda_runtime_for(destination.metadata).run_checkpoint(
                        thread_id, run_id
                    )
                )
                if checkpoint.waiting:
                    outcome = _WAITING
                result = (
                    result
                    or checkpoint.values.answer(_MAX_REPORTED_CHARS)
                    or (
                        "The invocation completed without a final answer. Inspect the thread for details."
                    )
                )
            else:
                result = parsed.failure(ended.status, _MAX_REPORTED_CHARS)
        except Exception:
            logger.exception(
                "Could not read a routed run's final reply",
                extra={"destination_thread_id": thread_id, "run_id": run_id},
            )
            result = result or "Its final reply could not be read. Inspect the thread for details."
        return cls(destination, ended, outcome, result, RunPayload.origin(payload))

    @property
    def pull_requests(self) -> list[str]:
        metadata = self.destination.metadata
        records = metadata.get("pull_requests")
        urls = [
            url
            for record in (records if isinstance(records, list) else [])
            if isinstance(record, dict) and isinstance(url := record.get("url"), str) and url
        ]
        legacy = metadata.get("pr_url")
        if not urls and isinstance(legacy, str) and legacy:
            urls.append(legacy)
        return list(dict.fromkeys(urls))[-_MAX_REPORTED_PULL_REQUESTS:]

    async def visible_from(self, origin: Mapping[str, object]) -> bool:
        """Whether the origin may see this thread's work, as ``manage_thread`` would let it.

        Only what the origin's owner may read, and a private thread only from that owner's
        own private conversation. Owners are the pinned users the origin is woken as
        (``recipient_config``), never the logins the metadata stores beside them.
        """
        origin_metadata = ThreadMetadata.model_validate(origin)
        owner = await origin_metadata.owner_if_any()
        destination = self.destination.metadata
        if thread_is_private(destination):
            if owner is None or not thread_is_private(origin):
                return False
            destination_owner = await ThreadMetadata.model_validate(destination).owner_if_any()
            return destination_owner is not None and destination_owner.id == owner.id
        try:
            login = origin_metadata.owner_subject(owner) if owner is not None else None
        except PermissionError:
            return False
        return thread_is_readable(destination, login)

    async def content(self, origin: Mapping[str, object]) -> str:
        shared = await self.visible_from(origin)
        title = self.destination.metadata.get("title")
        return prompt(
            "threads/handoff-finished",
            thread_id=self.destination.thread_id,
            thread_url=dashboard_thread_url(self.destination.thread_id),
            run_id=self.ended.run_id,
            outcome=self.outcome,
            title=title if shared and isinstance(title, str) else "",
            pull_requests=self.pull_requests if shared else [],
            result=self.result if shared else None,
        )

    async def deliver(self, origin: str) -> None:
        """Wake ``origin`` with this report, at most once however often it is delivered."""
        from fastapi import HTTPException
        from langgraph_sdk.errors import NotFoundError

        from openswe.tasks.service import recipient_config
        from openswe.webhooks.event_matches import EventMatch
        from openswe.webhooks.event_subscriptions import EventSubscription

        extra = {
            "origin_thread_id": origin,
            "destination_thread_id": self.destination.thread_id,
            "run_id": self.ended.run_id,
        }
        thread = await THREADS.get(origin)
        if thread is None:
            logger.info("Routed work origin is gone", extra=extra)
            return
        try:
            config = await recipient_config(origin)
        except HTTPException, NotFoundError, PermissionError:
            logger.info("Routed work origin can no longer be woken", extra=extra, exc_info=True)
            return
        config["origin"] = self.cause.value
        match = EventMatch(
            thread_id=origin,
            source="handoff",
            delivery_id=f"handoff:{self.destination.thread_id}:{self.ended.run_id}",
            content=await self.content(thread.metadata),
            run_config=config,
        )
        async with postgres.session() as session:
            recorded = await match.record(session)
        if recorded:
            await EventSubscription.deliver_to(origin, "enqueue")
