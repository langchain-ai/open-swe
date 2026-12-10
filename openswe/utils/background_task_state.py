"""Thread metadata for running sandbox commands and monitors."""

from collections.abc import Mapping, Sequence
from typing import Final, Literal
from uuid import UUID

from langgraph_sdk.client import LangGraphClient
from pydantic import JsonValue

from openswe.utils.json_types import thread_metadata
from openswe.utils.thread_pr_state import agent_thread_pr_state_lock

RUNNING_BACKGROUND_TASKS_KEY = "running_background_tasks"
RUNNING_MONITORS_KEY = "running_monitors"

type RunningWorkKey = Literal["running_background_tasks", "running_monitors"]

# Who started each command or monitor (``users.id``), so the run its result starts can act
# as them. Only the backend writes thread metadata, unlike the sandbox's own task records.
REQUESTERS_KEYS: Final[Mapping[RunningWorkKey, str]] = {
    RUNNING_BACKGROUND_TASKS_KEY: "background_task_requesters",
    RUNNING_MONITORS_KEY: "monitor_requesters",
}


async def update_background_task_state(
    client: LangGraphClient,
    thread_id: str,
    *,
    running: Sequence[str] = (),
    finished: Sequence[str] = (),
    settled: Sequence[str] = (),
    requested_by: UUID | None = None,
    reset: bool = False,
    key: RunningWorkKey = RUNNING_BACKGROUND_TASKS_KEY,
) -> dict[str, object]:
    """Merge transitions into ``key`` under the lock and return the resulting metadata.

    ``requested_by`` is recorded as who started each ``running`` item. ``settled`` items
    are finished and will deliver nothing more, so who started them is forgotten too; a
    ``finished`` item keeps it until then, since its result may still be on its way.
    """
    from openswe.ui_invalidations.topics import Topic

    async with agent_thread_pr_state_lock(thread_id):
        metadata = thread_metadata(await client.threads.get(thread_id))
        update, current = BackgroundTaskState.diff(
            metadata,
            key=key,
            running=running,
            finished=finished,
            settled=settled,
            requested_by=requested_by,
            reset=reset,
        )
        if update:
            await client.threads.update(thread_id, metadata=update)
        if key in update:
            await Topic.THREAD_BACKGROUND_WORK.invalidate(key=thread_id)
        return {**metadata, **update, key: current}


class BackgroundTaskState:
    """Tracks running sandbox commands and monitors in a thread's metadata."""

    @staticmethod
    def diff(
        metadata: Mapping[str, object],
        *,
        key: RunningWorkKey,
        running: Sequence[str] = (),
        finished: Sequence[str] = (),
        settled: Sequence[str] = (),
        requested_by: UUID | None = None,
        reset: bool = False,
    ) -> tuple[dict[str, JsonValue], list[str]]:
        requesters_key = REQUESTERS_KEYS[key]
        previous = metadata.get(key)
        active = (
            {item for item in previous if isinstance(item, str)}
            if isinstance(previous, list)
            else set()
        )
        active = set() if reset else (active | set(running)) - set(finished) - set(settled)
        current = sorted(active)
        previous_requesters = metadata.get(requesters_key)
        requesters: dict[str, JsonValue] = (
            {
                work_id: user_id
                for work_id, user_id in previous_requesters.items()
                if isinstance(work_id, str) and isinstance(user_id, str)
            }
            if isinstance(previous_requesters, dict) and not reset
            else {}
        )
        if requested_by is not None:
            requesters |= dict.fromkeys(running, str(requested_by))
        for work_id in settled:
            requesters.pop(work_id, None)
        update: dict[str, JsonValue] = {}
        if previous != current and not (previous is None and not current):
            update[key] = list(current)
        if requesters != (previous_requesters or {}):
            update[requesters_key] = requesters
        return update, current

    @classmethod
    async def settle(
        cls,
        thread_id: str,
        work_id: str,
        *,
        key: RunningWorkKey = RUNNING_BACKGROUND_TASKS_KEY,
    ) -> dict[str, object]:
        """Remove a stopped command or monitor from ``thread_id``'s metadata and refresh clients."""
        from openswe.threads.store import THREADS
        from openswe.ui_invalidations.topics import Topic

        async with agent_thread_pr_state_lock(thread_id):
            thread = await THREADS.get(thread_id)
            metadata: dict[str, object] = dict(thread.metadata) if thread is not None else {}
            update, current = cls.diff(metadata, key=key, settled=[work_id])
            if update:
                await THREADS.update(thread_id, update)
            await Topic.THREAD_BACKGROUND_WORK.invalidate(key=thread_id)
            return {**metadata, **update, key: current}
