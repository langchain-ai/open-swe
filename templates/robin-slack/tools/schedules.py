"""Schedules that follow up later in a thread or repeat a task, owned by the person who asked."""

from datetime import UTC, datetime, timedelta

from langchain.tools import tool
from managed_deepagents import (
    ManagedDeepAgentRuntime,
    ScheduleNotFoundError,
    ScheduleOwner,
    ScheduleRecord,
)


def _owner(runtime: ManagedDeepAgentRuntime) -> ScheduleOwner:
    """The person in this run, or the agent when there is none."""
    info = runtime.server_info
    principal = info.principal if info else None
    if principal is not None and principal.kind == "person":
        return {"type": "user"}
    return {"type": "agent"}


def _line(schedule: ScheduleRecord) -> str:
    when = schedule.get("cron") or schedule.get("at")
    paused = " (paused)" if schedule.get("paused") else ""
    return f"{schedule['id']} {when}{paused}: {schedule.get('prompt', '')}"


@tool
async def schedule(
    task: str,
    runtime: ManagedDeepAgentRuntime,
    in_minutes: int | None = None,
    cron: str | None = None,
    tz: str = "UTC",
) -> str:
    """Run a task later, once or on repeat. Give exactly one of in_minutes or cron.

    task: what to do when it runs, written to stand on its own.
    in_minutes: run once, this many minutes from now, in this thread.
    cron: run on repeat (5-field cron, at most hourly); each run posts in this thread.
    tz: the person's IANA timezone for cron, such as America/Los_Angeles.
    """
    if (in_minutes is None) == (cron is None):
        return "Give exactly one of in_minutes or cron."
    if in_minutes is not None:
        item = await runtime.schedules.create(
            owner=_owner(runtime),
            at=datetime.now(UTC) + timedelta(minutes=in_minutes),
            new_thread=False,
            prompt=task,
        )
    else:
        item = await runtime.schedules.create(
            owner=_owner(runtime), cron=cron, timezone=tz, new_thread=False, prompt=task
        )
    return f"Scheduled {item['id']}."


@tool
async def list_schedules(runtime: ManagedDeepAgentRuntime) -> str:
    """List this person's schedules."""
    items = (await runtime.schedules.list(owner=_owner(runtime), limit=100))["items"]
    return "\n".join(_line(item) for item in items) or "No schedules."


@tool
async def cancel_schedule(schedule_id: str, runtime: ManagedDeepAgentRuntime) -> str:
    """Cancel one of this person's schedules."""
    try:
        await runtime.schedules.delete(schedule_id, owner=_owner(runtime))
    except ScheduleNotFoundError:
        return f"No schedule {schedule_id} of yours."
    return f"Cancelled {schedule_id}."
