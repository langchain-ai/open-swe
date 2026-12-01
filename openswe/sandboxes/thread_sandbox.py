"""A thread's sandbox, and deleting it once the thread's work is over.

LangSmith keeps a stopped thread sandbox until Robin deletes it (no ``delete_after_stop``
timer), so whatever ends a thread's work deletes its sandbox through the job queue: deleting
the thread, or closing the pull request a review thread works on (``ReviewSandboxes``).
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import ClassVar, Final

from langsmith.sandbox import ResourceNotFoundError
from sqlalchemy.ext.asyncio import AsyncConnection

from openswe.jobs import queue
from openswe.jobs.queue import Job
from openswe.sandboxes.state import SANDBOX_BACKENDS, SANDBOX_CONNECTIONS
from openswe.sandboxes.tool_access import SANDBOX_PROXY_CONFIG_METADATA_KEY
from openswe.threads.index import ThreadSearch
from openswe.threads.store import THREADS

logger = logging.getLogger(__name__)

# More threads than this bound to one sandbox count as sharing it, without reading them all.
_SHARED_SANDBOX_SCAN: Final = 200
# How long a deletion waits for a run still working in the sandbox before it looks again.
_BUSY_RETRY: Final = timedelta(minutes=15)


@dataclass(frozen=True, slots=True)
class ThreadSandbox:
    """The sandbox ``thread_id`` is bound to."""

    DELETE_JOB: ClassVar[str] = "delete_thread_sandbox"

    thread_id: str
    sandbox_id: str

    @classmethod
    def owned_by(cls, thread_id: str, metadata: Mapping[str, object]) -> ThreadSandbox | None:
        """The sandbox Managed Deep Agents keeps for the thread itself, which ends with it.

        Not a task worker's, which is its coordinator's, nor one an eval attached
        (``sandbox_owner == "external"``), which its harness deletes.
        """
        sandbox_id = metadata.get("sandbox_id")
        if (
            metadata.get("sandbox_owner") != "mda"
            or not isinstance(sandbox_id, str)
            or metadata.get("task_id") is not None
            or metadata.get("sandbox_host_thread_id")
        ):
            return None
        return cls(thread_id, sandbox_id)

    async def shared(self) -> bool:
        """Whether another thread, not a task worker sharing it, is bound to the sandbox."""
        bound = await THREADS.search(
            ThreadSearch(metadata={"sandbox_id": self.sandbox_id}, limit=_SHARED_SANDBOX_SCAN)
        )
        return len(bound) >= _SHARED_SANDBOX_SCAN or any(
            thread.thread_id != self.thread_id and thread.metadata.get("task_id") is None
            for thread in bound
        )

    async def unbind(self) -> None:
        """Unbind the thread from the sandbox, so its next run starts in a fresh one of MDA's."""
        self._forget()
        await THREADS.update(
            thread_id=self.thread_id,
            metadata={"sandbox_id": None, SANDBOX_PROXY_CONFIG_METADATA_KEY: None},
        )

    async def schedule_delete(
        self, *, due_at: datetime | None = None, conn: AsyncConnection | None = None
    ) -> None:
        """Queue the sandbox's deletion; a supplied ``conn`` keeps the job in the caller's
        transaction."""
        await queue.schedule(
            self.DELETE_JOB,
            {"thread_id": self.thread_id, "sandbox_id": self.sandbox_id},
            key=f"{self.DELETE_JOB}:{self.sandbox_id}",
            due_at=due_at,
            conn=conn,
        )

    @classmethod
    async def delete_job(cls, job: Job) -> None:
        """The queued deletion; raising retries it with backoff."""
        thread_id, sandbox_id = job.payload.get("thread_id"), job.payload.get("sandbox_id")
        if not isinstance(thread_id, str) or not isinstance(sandbox_id, str):
            logger.warning("Sandbox deletion job without a sandbox", extra={"job_id": str(job.id)})
            return
        await cls(thread_id, sandbox_id).delete()

    async def delete(self) -> None:
        """Delete the sandbox unless another thread uses it; one already gone is left be.

        A thread that still exists stays bound to it, so like MDA, which never replaces a
        thread's sandbox, it fails closed; a review restarts on a successor thread
        (``succession.succeed``). While a run of the thread still works in the sandbox, the
        deletion waits for it to finish.
        """
        from openswe.sandboxes.providers.langsmith import get_async_sandbox_client

        thread = await THREADS.get(self.thread_id)
        if (
            thread is not None
            and thread.metadata.get("sandbox_id") == self.sandbox_id
            and thread.status == "busy"
        ):
            await self.schedule_delete(due_at=datetime.now(UTC) + _BUSY_RETRY)
            logger.info("Sandbox deletion waits for the thread's run", extra=self._log)
            return
        if await self.shared():
            logger.info("Sandbox kept: another thread uses it", extra=self._log)
            return
        self._forget()
        async with get_async_sandbox_client() as client:
            try:
                await client.delete_sandbox(self.sandbox_id)
            except ResourceNotFoundError:
                logger.info("Thread sandbox was already deleted", extra=self._log)
                return
        logger.info("Deleted thread sandbox", extra=self._log)

    def _forget(self) -> None:
        """Drop this process's connection to the sandbox."""
        SANDBOX_CONNECTIONS.pop(self.sandbox_id, None)
        if (cached := SANDBOX_BACKENDS.get(self.thread_id)) is not None:
            cached.detach()

    @property
    def _log(self) -> dict[str, object]:
        return {"thread_id": self.thread_id, "sandbox_id": self.sandbox_id}
