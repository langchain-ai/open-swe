"""What a machine principal may read back about the threads it started.

A key and a workflow are not people: they have no viewed state, no pinned list
and no participants, and the dashboard's per-user reads are all built around
those. So they get one flat view of a thread and one flat list, scoped by the
principal id stamped on the threads they started.
"""

from fastapi import HTTPException

from openswe.threads.index import IndexedThread, ThreadSearch
from openswe.threads.principals import STARTED_BY_ID, Principal
from openswe.threads.store import THREADS
from openswe.threads.summary import run_status_to_agent_status
from openswe.utils.dashboard_links import dashboard_thread_url
from openswe.utils.json_types import JsonObject

MAX_MACHINE_PAGE = 100


def _view(thread: IndexedThread) -> JsonObject:
    stored = thread.metadata.get("latest_run_status")
    title = thread.metadata.get("title")
    return {
        "thread_id": thread.thread_id,
        "status": run_status_to_agent_status(
            thread.status, stored if isinstance(stored, str) else None
        ),
        "title": title if isinstance(title, str) else None,
        "url": dashboard_thread_url(thread.thread_id),
    }


async def machine_thread(thread_id: str, principal: Principal) -> JsonObject:
    """One thread this principal started, or 404."""
    thread = await THREADS.get(thread_id)
    if thread is None or thread.runtime != "mda":
        raise HTTPException(404, "thread not found")
    principal.assert_can_read(thread.metadata)
    if thread.status != "busy":
        thread = await THREADS.with_latest_run(thread)
    return _view(thread)


async def machine_threads(principal: Principal, *, limit: int = 25) -> list[JsonObject]:
    """The threads this principal started, newest first."""
    threads = await THREADS.search(
        ThreadSearch(
            runtime="mda",
            metadata={STARTED_BY_ID: principal.started_by_id},
            limit=min(max(limit, 1), MAX_MACHINE_PAGE),
        )
    )
    return [_view(thread) for thread in threads]
