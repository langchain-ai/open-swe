"""Recovery operations authorized by the current run's bound queue thread."""

from uuid import UUID

from pydantic import JsonValue

from openswe.audit_logs.tools import audit_tool
from openswe.merge_queue.diagnosis import QueueRecovery
from openswe.merge_queue.recovery import (
    RecoveryMember,
    RecoveryProposal,
    RecoveryQuarantine,
    ValidationCancellation,
    WatchdogEscalation,
)


async def merge_queue_recovery_status() -> dict[str, JsonValue]:
    """Read recovery details as the operator, or a summary from its Slack conversation."""
    service = await QueueRecovery.current()
    return await service.status()


@audit_tool()
async def merge_queue_cancel_validation(request: ValidationCancellation) -> dict[str, JsonValue]:
    """Request cancellation of the bound running validation without changing its queue gate."""
    service = await QueueRecovery.current()
    return await service.cancel_validation(request)


@audit_tool()
async def merge_queue_dequeue(member: RecoveryMember, evidence: str) -> dict[str, JsonValue]:
    """Queue removal of any exact live entry identified as a blocker by the scheduled watchdog."""
    service = await QueueRecovery.current()
    return await service.dequeue_watchdog(member, evidence)


@audit_tool()
async def merge_queue_escalate_watchdog(request: WatchdogEscalation) -> dict[str, JsonValue]:
    """Ask the queue operator to investigate a persistent blocker; does not mutate GitHub."""
    service = await QueueRecovery.current()
    return await service.escalate_watchdog(request)


@audit_tool()
async def merge_queue_recover(proposal: RecoveryProposal) -> dict[str, JsonValue]:
    """Submit one bounded recovery proposal for the current failed candidate."""
    service = await QueueRecovery.current()
    return await service.act(proposal)


@audit_tool()
async def merge_queue_quarantine_test(request: RecoveryQuarantine) -> dict[str, JsonValue]:
    """Quarantine one high-confidence pre-existing flake in production Homebase for the bound queue."""
    service = await QueueRecovery.current()
    return await service.quarantine(request)


@audit_tool()
async def merge_queue_resume(pause_id: UUID, reason: str) -> dict[str, JsonValue]:
    """Resume only this thread's current outage pause, after observing recovery."""
    service = await QueueRecovery.current()
    return await service.resume(pause_id, reason)


@audit_tool()
async def merge_queue_follow_up(minutes: int) -> dict[str, JsonValue]:
    """Schedule this investigation's next durable follow-up in 1–60 minutes."""
    service = await QueueRecovery.current()
    return await service.follow_up(minutes)


@audit_tool()
async def merge_queue_notify(event_id: str) -> dict[str, JsonValue]:
    """Deliver one confirmed recovery outcome to this thread's Slack conversation."""
    service = await QueueRecovery.current()
    return await service.notify(event_id)
