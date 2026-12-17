"""Recovery operations authorized by the current run's bound queue thread."""

from typing import Annotated
from uuid import UUID

from pydantic import Field, JsonValue, StringConstraints

from openswe.audit_logs.tools import audit_tool
from openswe.jobs import queue as jobs
from openswe.merge_queue.advisory import AdvisoryTriage
from openswe.merge_queue.configuration import QueueConfiguration
from openswe.merge_queue.diagnosis import REPAIR_JOB, ConflictRepair, QueueRecovery, RepairStage
from openswe.merge_queue.recovery import (
    QuarantineFailedRun,
    QuarantineTestIdentity,
    RecoveryMember,
    RecoveryProposal,
    RecoveryQuarantine,
    ValidationCancellation,
    WatchdogEscalation,
)
from openswe.merge_queue.store import MergeQueue
from openswe.run_config import RunConfig
from openswe.threads.store import THREADS
from openswe.trace_metadata import RunOrigin


@audit_tool()
async def merge_queue_repair_progress(
    stage: RepairStage, predecessor: Annotated[int, Field(gt=0)] | None = None
) -> dict[str, JsonValue]:
    """Report a verified conflict recovery milestone to the original Slack dequeue thread."""
    cfg = RunConfig.from_runtime()
    if not cfg.thread_id or cfg.origin != RunOrigin.AUTOMATION or cfg.source != "dashboard":
        raise PermissionError("Only an automated conflict repair can report progress")
    thread = await THREADS.get(cfg.thread_id)
    key = thread.metadata.get("merge_queue_repair") if thread is not None else None
    if not isinstance(key, str) or not key.startswith(f"{REPAIR_JOB}:{cfg.thread_id}:"):
        raise PermissionError("This thread has no conflict recovery binding")
    job = await jobs.get(key)
    if job is None or job.kind != REPAIR_JOB:
        raise PermissionError("This conflict recovery is no longer active")
    work = ConflictRepair.model_validate(job.payload)
    if (
        key != work.event_key("outcome")
        or thread is None
        or (
            thread.metadata.get("owner_user_id") != str(work.operator_id)
            or thread.metadata.get("visibility") != "private"
        )
    ):
        raise PermissionError("The conflict recovery binding changed")
    config = await QueueConfiguration.load(work.routing_id)
    queue = await MergeQueue.load(work.queue_id, work.routing_id)
    if config is None or config.mode != "native" or queue is None or queue.mode != "native":
        raise PermissionError("This queue no longer supports automatic conflict repair")
    await QueueRecovery(config, queue).repair_progress(cfg, work, stage, predecessor)
    return {"ok": True}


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


async def merge_queue_advisory_status() -> dict[str, JsonValue]:
    """Read the exact failed advisory run, tested candidate and historical batch members."""
    return await (await AdvisoryTriage.current()).status()


@audit_tool()
async def merge_queue_advisory_report(
    cause: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)],
    next_step: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)
    ],
) -> dict[str, JsonValue]:
    """Update this advisory run's Slack alert with its diagnosis and next step."""
    return await (await AdvisoryTriage.current()).report(cause, next_step)


@audit_tool()
async def merge_queue_advisory_quarantine(
    failed_run: QuarantineFailedRun,
    reason: Annotated[str, Field(min_length=1, max_length=2000)],
    test_identity_id: UUID | None = None,
    test: QuarantineTestIdentity | None = None,
) -> dict[str, JsonValue]:
    """Quarantine one proven bad test by its existing production Homebase identity."""
    return await (await AdvisoryTriage.current()).quarantine(
        failed_run, reason, test_identity_id, test
    )


@audit_tool()
async def merge_queue_advisory_notify(
    fix_number: Annotated[int, Field(gt=0, strict=True)],
    reason: Annotated[str, Field(min_length=1, max_length=1000)],
    culprit_number: Annotated[int, Field(gt=0, strict=True)] | None = None,
    existing_fix: bool = False,
) -> dict[str, JsonValue]:
    """Tag the author of a linked existing fix, or for a new fix the culprit author or latest editor.

    This is an informational Slack cc, even for drafts. Put only the diagnosis in reason.
    Pass existing_fix=True only for a verified existing fix, and omit culprit_number.
    """
    return await (await AdvisoryTriage.current()).notify(
        culprit_number, fix_number, reason, existing_fix=existing_fix
    )
