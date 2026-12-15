"""Workflow-file push approval state."""

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

from langgraph_sdk import get_client
from sqlalchemy import text

from openswe.database.postgres import transaction
from openswe.jobs import queue
from openswe.prompts import prompt
from openswe.utils.time import now_iso

WORKFLOW_PUSH_APPROVALS_KEY = "workflow_push_approvals"
WORKFLOW_APPROVAL_PENDING = "pending"
WORKFLOW_APPROVAL_APPROVED = "approved"
WORKFLOW_APPROVAL_REJECTED = "rejected"
_MAX_APPROVAL_RECORDS = 20
_TERMINAL_STATUSES = {WORKFLOW_APPROVAL_APPROVED, WORKFLOW_APPROVAL_REJECTED}
# Run metadata on a run that an approval started to retry blocked pushes. The push guard
# reads approvals as each push is retried, so such a run that hasn't started yet also
# pushes whatever is approved before it starts, and a later approval needs no run of its
# own. A run already working doesn't count: it may have tried the push before the approval.
WORKFLOW_PUSH_RETRY_KEY = "workflow_push_retry"
WORKFLOW_PUSH_FINGERPRINT_KEY = "workflow_push_fingerprint"
WORKER_RETRY_JOB = "worker_push_retry"


def _approvals_from_metadata(metadata: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    raw = metadata.get(WORKFLOW_PUSH_APPROVALS_KEY) if metadata else None
    if not isinstance(raw, dict):
        return {}
    approvals: dict[str, dict[str, Any]] = {}
    for fingerprint, value in raw.items():
        if isinstance(fingerprint, str) and fingerprint and isinstance(value, dict):
            record = dict(value)
            record.setdefault("fingerprint", fingerprint)
            approvals[fingerprint] = record
    return approvals


async def get_workflow_push_approvals(thread_id: str) -> dict[str, dict[str, Any]]:
    client = get_client()
    thread = await client.threads.get(thread_id)
    metadata = thread.get("metadata") if isinstance(thread, dict) else None
    return _approvals_from_metadata(metadata if isinstance(metadata, dict) else None)


async def workflow_push_approved(thread_id: str, fingerprint: str) -> bool:
    approvals = await get_workflow_push_approvals(thread_id)
    return approvals.get(fingerprint, {}).get("status") == WORKFLOW_APPROVAL_APPROVED


async def ensure_workflow_push_pending(
    thread_id: str,
    *,
    fingerprint: str,
    repo: str,
    branch: str,
    base_sha: str,
    head_sha: str,
    files: list[str],
    diff_stats: Mapping[str, Any] | None = None,
    diff_preview: str | None = None,
    diff_preview_truncated: bool = False,
    inherited_from: str | None = None,
    approval_url: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """Store a pending approval unless a terminal record already exists."""
    async with _locked_approvals(thread_id) as approvals:
        existing = approvals.get(fingerprint)
        if existing and existing.get("status") in _TERMINAL_STATUSES:
            return existing, False

        review_fields = {
            "repo": repo,
            "branch": branch,
            "base_sha": base_sha,
            "head_sha": head_sha,
            "files": list(files),
            "diff_stats": _normalize_diff_stats(diff_stats, len(files)),
            "diff_preview": diff_preview or "",
            "diff_preview_truncated": diff_preview_truncated,
            "inherited_from": inherited_from,
            "approval_url": approval_url,
        }
        if existing and existing.get("status") == WORKFLOW_APPROVAL_PENDING:
            record = {
                **existing,
                **review_fields,
                "first_requested_at": existing.get("first_requested_at")
                or existing.get("requested_at"),
                "requested_at": now_iso(),
            }
            approvals[fingerprint] = record
            await _save_approvals(thread_id, approvals)
            return record, False

        record = {
            "fingerprint": fingerprint,
            "status": WORKFLOW_APPROVAL_PENDING,
            **review_fields,
            "requested_at": now_iso(),
            "notified": False,
        }
        approvals[fingerprint] = record
        await _save_approvals(thread_id, approvals)
        return record, True


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return max(0, int(value))
    except TypeError, ValueError:
        return default


def _normalize_diff_stats(value: Mapping[str, Any] | None, file_count: int) -> dict[str, int]:
    if not isinstance(value, Mapping):
        return {"files": file_count, "additions": 0, "deletions": 0}
    return {
        "files": _safe_int(value.get("files"), file_count),
        "additions": _safe_int(value.get("additions")),
        "deletions": _safe_int(value.get("deletions")),
    }


def workflow_push_approval_response(record: Mapping[str, Any]) -> dict[str, Any]:
    files = record.get("files")
    diff_stats = record.get("diff_stats")
    requested_at = record.get("requested_at")
    decided_at = record.get("decided_at")
    decided_by = record.get("decided_by")
    approval_url = record.get("approval_url")
    inherited_from = record.get("inherited_from")
    return {
        "fingerprint": str(record.get("fingerprint") or ""),
        "status": str(record.get("status") or WORKFLOW_APPROVAL_PENDING),
        "coordinatorStatus": record.get("coordinator_status"),
        "repo": str(record.get("repo") or ""),
        "branch": str(record.get("branch") or ""),
        "baseSha": str(record.get("base_sha") or ""),
        "headSha": str(record.get("head_sha") or ""),
        "files": [str(path) for path in files] if isinstance(files, list) else [],
        "diffStats": _normalize_diff_stats(
            diff_stats if isinstance(diff_stats, Mapping) else None,
            len(files) if isinstance(files, list) else 0,
        ),
        "diffPreview": str(record.get("diff_preview") or ""),
        "diffPreviewTruncated": record.get("diff_preview_truncated") is True,
        "inheritedFrom": (
            inherited_from if isinstance(inherited_from, str) and inherited_from else None
        ),
        "approvalUrl": approval_url if isinstance(approval_url, str) and approval_url else None,
        "requestedAt": requested_at if isinstance(requested_at, str) else None,
        "decidedAt": decided_at if isinstance(decided_at, str) else None,
        "decidedBy": decided_by if isinstance(decided_by, str) else None,
    }


def workflow_push_approval_responses(
    approvals: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    ordered = sorted(approvals.values(), key=lambda r: str(r.get("requested_at", "")), reverse=True)
    return [workflow_push_approval_response(record) for record in ordered]


async def mark_workflow_push_notified(thread_id: str, fingerprint: str) -> None:
    async with _locked_approvals(thread_id) as approvals:
        record = approvals.get(fingerprint)
        if not record:
            return
        record["notified"] = True
        record["notified_at"] = now_iso()
        approvals[fingerprint] = record
        await _save_approvals(thread_id, approvals)


async def decide_workflow_push_approval(
    thread_id: str,
    fingerprint: str,
    *,
    approved: bool,
    actor: str,
    queue_worker_retry: bool = False,
) -> tuple[dict[str, object], bool] | None:
    async with _locked_approvals(thread_id) as approvals:
        record = approvals.get(fingerprint)
        if not record:
            return None
        decided = record.get("status") in _TERMINAL_STATUSES
        if queue_worker_retry and (
            (approved and not decided) or record.get("worker_retry_pending") is True
        ):
            # Commit the job before the verdict. Its handler takes this same lock and
            # only delivers a saved approval, even if saving the decision fails.
            await queue.schedule(
                WORKER_RETRY_JOB,
                {"thread_id": thread_id, "fingerprint": fingerprint},
                key=f"{WORKER_RETRY_JOB}:{thread_id}:{fingerprint}",
                replace=False,
            )
            record["worker_retry_pending"] = True
        if decided:
            return record, False
        record["status"] = WORKFLOW_APPROVAL_APPROVED if approved else WORKFLOW_APPROVAL_REJECTED
        record["decided_at"] = now_iso()
        record["decided_by"] = actor
        approvals[fingerprint] = record
        await _save_approvals(thread_id, approvals)
        return record, True


async def deliver_worker_retry(job: queue.Job) -> None:
    from openswe.threads.plan_api import fetch_thread_metadata
    from openswe.threads.runtimes import RUNTIMES
    from openswe.threads.workflow_approval_api import dispatch_followup

    thread_id, fingerprint = job.payload["thread_id"], job.payload["fingerprint"]
    if not isinstance(thread_id, str) or not isinstance(fingerprint, str):
        raise ValueError("Invalid worker push retry job")
    async with _locked_approvals(thread_id) as approvals:
        record = approvals.get(fingerprint)
        if not record or record.get("worker_retry_pending") is not True:
            return
        actor = record["decided_by"]
        if record["status"] != WORKFLOW_APPROVAL_APPROVED or not isinstance(actor, str):
            raise ValueError("Worker push retry requires an approved decision")
        # A prior create may have succeeded even if its response never arrived.
        offset = 0
        mda = await RUNTIMES.mda_runtime_of(thread_id)
        while True:
            runs = await mda.recent_runs(thread_id, limit=50, offset=offset)
            covering = next(
                (
                    run
                    for run in runs
                    if run.metadata.get(WORKFLOW_PUSH_FINGERPRINT_KEY) == fingerprint
                    or (
                        run.status == "pending"
                        and run.metadata.get(WORKFLOW_PUSH_RETRY_KEY) is True
                    )
                ),
                None,
            )
            if covering:
                run_id = covering.run_id
                break
            if len(runs) < 50:
                created = await dispatch_followup(
                    thread_id,
                    await fetch_thread_metadata(thread_id),
                    prompt("runs/workflow-push-approved"),
                    github_login=actor,
                    multitask_strategy="enqueue",
                    fingerprint=fingerprint,
                )
                run_id = created["run_id"]
                break
            offset += len(runs)
        record["worker_retry_run_id"] = run_id
        del record["worker_retry_pending"]
        await _save_approvals(thread_id, approvals)


@asynccontextmanager
async def _locked_approvals(thread_id: str) -> AsyncIterator[dict[str, dict[str, object]]]:
    async with transaction() as conn:
        await conn.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"workflow_push_approvals:{thread_id}"},
        )
        yield await get_workflow_push_approvals(thread_id)


async def _save_approvals(thread_id: str, approvals: dict[str, dict[str, Any]]) -> None:
    ordered = sorted(approvals.values(), key=lambda r: str(r.get("requested_at", "")))
    trimmed = [r for r in ordered[:-_MAX_APPROVAL_RECORDS] if r.get("worker_retry_pending")]
    trimmed.extend(ordered[-_MAX_APPROVAL_RECORDS:])
    await get_client().threads.update(
        thread_id=thread_id,
        metadata={WORKFLOW_PUSH_APPROVALS_KEY: {str(r["fingerprint"]): r for r in trimmed}},
    )
