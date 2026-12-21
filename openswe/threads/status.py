"""Keep the thread index's run status in step with each thread's runtime.

Starting a run marks its thread busy. What the run left behind (idle, an
interrupt waiting on a person, an error) is the runtime's to say, so the
run-complete webhook asks it, and a reconcile job asks again for any thread
still marked busy long after a webhook should have come. A run that froze while
still reporting itself running is failed by ``openswe.threads.stalls``.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Final

from pydantic import JsonValue

from openswe.dispatch import COMPLETION_WEBHOOK_URL, channel_of
from openswe.threads import index
from openswe.threads.index import ThreadStatus
from openswe.threads.runtimes import RUNTIMES
from openswe.trace_metadata import (
    LATEST_RUN_TRACE_PROJECT_KEY,
    LATEST_RUN_TRACE_PROJECT_RUN_ID_KEY,
    TRACE_PROJECT_KEY,
)

logger = logging.getLogger(__name__)

STALE_BUSY: Final = timedelta(minutes=1)
# Past this, a channel's thread MDA still doesn't have never got its run: the channel
# gave up on the backend's answer or failed to start it.
UNSTARTED_CHANNEL_RUN: Final = timedelta(minutes=10)
RECONCILE_JOB: Final = "thread_status_reconcile"
RECONCILE_SCHEDULE: Final = "* * * * *"


async def refresh_thread_status(
    thread_id: str,
    *,
    unstarted_is_idle: bool = False,
    run_id: str | None = None,
    run_status: str | None = None,
    trace_project: str | None = None,
) -> ThreadStatus | None:
    """The thread's status as its runtime reports it, written to the index.

    ``unstarted_is_idle``: a channel's thread MDA doesn't have is idle, its run never
    having started.
    """
    thread = await index.get(thread_id)
    if thread is None or thread.runtime != "mda":
        return None
    runtime = RUNTIMES.runs_on(thread.runtime, thread.metadata)
    if channel_of(thread.metadata) is not None:
        # Read as Studio, as every MDA read is. A channel's thread MDA doesn't show
        # the backend says nothing about its run, which must not read as idle.
        found = await runtime.indexed(thread_id)
        status = found.status if found else ("idle" if unstarted_is_idle else None)
    else:
        status = await runtime.status(thread_id)
    if status is not None:
        metadata_update: dict[str, JsonValue] = {}
        expected_run_id: str | None = None
        raw_stored_run_id = thread.metadata.get("latest_run_id")
        prior_run_id = raw_stored_run_id if isinstance(raw_stored_run_id, str) else None
        if status != "busy":
            needs_settle = thread.status == "busy" or thread.latest_run_live
            callback_matches_latest = (
                needs_settle
                and run_id is not None
                and run_status is not None
                and (prior_run_id == run_id or prior_run_id is None)
            )
            if callback_matches_latest and run_id is not None and run_status is not None:
                expected_run_id = run_id
                metadata_update["latest_run_id"] = run_id
                metadata_update["latest_run_status"] = run_status
                if trace_project is not None:
                    metadata_update[LATEST_RUN_TRACE_PROJECT_KEY] = trace_project
                    metadata_update[LATEST_RUN_TRACE_PROJECT_RUN_ID_KEY] = run_id
            elif needs_settle and hasattr(runtime, "latest_run"):
                try:
                    latest = await runtime.latest_run(thread_id)
                except Exception:
                    logger.debug(
                        "Could not read settled run metadata",
                        extra={"thread_id": thread_id},
                        exc_info=True,
                    )
                    latest = None
                if latest is not None:
                    expected_run_id = latest.run_id
                    metadata_update["latest_run_id"] = latest.run_id
                    metadata_update["latest_run_started_at_ms"] = int(
                        latest.created_at.timestamp() * 1000
                    )
                    metadata_update["latest_run_status"] = latest.status
                    raw_project = latest.metadata.get(TRACE_PROJECT_KEY)
                    metadata_update[LATEST_RUN_TRACE_PROJECT_KEY] = (
                        raw_project if isinstance(raw_project, str) else ""
                    )
                    metadata_update[LATEST_RUN_TRACE_PROJECT_RUN_ID_KEY] = latest.run_id
            elif run_id is not None:
                expected_run_id = run_id
        await index.set_status(
            thread_id,
            status,
            metadata=metadata_update or None,
            expected_run_id=expected_run_id,
            prior_run_id=prior_run_id,
        )
    if status != thread.status:
        logger.info(
            "Thread status refreshed",
            extra={
                "thread_id": thread_id,
                "thread_runtime": thread.runtime,
                "status_before": thread.status,
                "status_after": status,
                "status_age_s": round((datetime.now(UTC) - thread.updated_at).total_seconds(), 1),
            },
        )
    return status


async def thread_run_error(thread_id: str) -> str | None:
    """Why the thread's latest run failed, as its runtime recorded it; the index keeps no state."""
    thread = await index.get(thread_id)
    if thread is None or thread.runtime != "mda":
        return None
    return await RUNTIMES.runs_on(thread.runtime, thread.metadata).run_error(thread_id)


async def reconcile_busy_threads() -> int:
    """Ask the runtime about threads busy for longer than any webhook should take."""
    settled = 0
    now = datetime.now(UTC)
    unstarted = {thread.thread_id for thread in await index.busy_since(now - UNSTARTED_CHANNEL_RUN)}
    for thread in await index.busy_since(now - STALE_BUSY):
        try:
            status = await refresh_thread_status(
                thread.thread_id, unstarted_is_idle=thread.thread_id in unstarted
            )
        except Exception:
            logger.warning(
                "Could not refresh a busy thread's status",
                extra={"thread_id": thread.thread_id},
                exc_info=True,
            )
            continue
        if status is not None and status != "busy":
            settled += 1
            # The run-complete webhook settles a thread as its run ends; one only this job
            # settles had no webhook, or one that failed.
            logger.info(
                "Reconcile settled a busy thread no run-complete webhook settled",
                extra={
                    "thread_id": thread.thread_id,
                    "status_after": status,
                    "busy_for_s": round((now - thread.updated_at).total_seconds(), 1),
                    "completion_webhook": COMPLETION_WEBHOOK_URL is not None,
                },
            )
    return settled
