import asyncio
from copy import deepcopy
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from openswe.threads import plan_api, workflow_approval, workflow_approval_api
from openswe.threads.runtimes import MdaRun, MdaRuntime


@pytest.mark.parametrize("second_approved", [True, False])
async def test_concurrent_decisions_have_one_winner(
    registry_db: None, monkeypatch: pytest.MonkeyPatch, second_approved: bool
) -> None:
    stored = {"fp": {"status": "pending", "fingerprint": "fp"}}

    async def read(thread_id: str) -> dict[str, dict[str, str]]:
        snapshot = deepcopy(stored)
        await asyncio.sleep(0.01)
        return snapshot

    async def save(thread_id: str, approvals: dict[str, dict[str, str]]) -> None:
        stored.update(deepcopy(approvals))

    monkeypatch.setattr(workflow_approval, "get_workflow_push_approvals", read)
    monkeypatch.setattr(workflow_approval, "_save_approvals", AsyncMock(side_effect=save))
    results = await asyncio.gather(
        workflow_approval.decide_workflow_push_approval(
            "thread", "fp", approved=True, actor="alice"
        ),
        workflow_approval.decide_workflow_push_approval(
            "thread", "fp", approved=second_approved, actor="bob"
        ),
    )

    assert sorted(result[1] for result in results if result is not None) == [False, True]
    assert results[0][0] == results[1][0] == stored["fp"]


async def test_worker_retry_recovers_a_failed_dispatch_and_a_lost_response(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored = {"fp": {"status": "pending", "fingerprint": "fp"}}
    runs: list[MdaRun] = []

    async def dispatch(*args: object, fingerprint: str, **kwargs: object) -> None:
        runs.append(
            MdaRun(
                run_id="r1",
                status="success",
                created_at=datetime.now(UTC),
                metadata={workflow_approval.WORKFLOW_PUSH_FINGERPRINT_KEY: fingerprint},
            )
        )
        raise TimeoutError("response lost")

    monkeypatch.setattr(
        workflow_approval,
        "get_workflow_push_approvals",
        AsyncMock(side_effect=lambda _: deepcopy(stored)),
    )
    monkeypatch.setattr(
        workflow_approval,
        "_save_approvals",
        AsyncMock(side_effect=lambda _, records: stored.update(deepcopy(records))),
    )
    monkeypatch.setenv("MDA_RUNTIME_URL", "https://mda.test")
    monkeypatch.setenv("REMOTE_RUNTIME_TOKEN_SECRET", "test-signing-key-0123456789abcdef")
    monkeypatch.setattr(MdaRuntime, "recent_runs", AsyncMock(return_value=runs))
    monkeypatch.setattr(plan_api, "fetch_thread_metadata", AsyncMock(return_value={}))
    create = AsyncMock(side_effect=ConnectionError("runtime unavailable"))
    monkeypatch.setattr(workflow_approval_api, "dispatch_followup", create)

    async def approve() -> bool:
        result = await workflow_approval.decide_workflow_push_approval(
            "worker", "fp", approved=True, actor="owner", queue_worker_retry=True
        )
        assert result is not None
        return result[1]

    assert await approve()
    job = await workflow_approval.queue.get("worker_push_retry:worker:fp")
    assert job is not None
    with pytest.raises(ConnectionError):
        await workflow_approval.deliver_worker_retry(job)
    assert await workflow_approval.queue.cancel(job.id)
    assert not await approve()
    job = await workflow_approval.queue.get("worker_push_retry:worker:fp")
    assert job is not None
    create.side_effect = dispatch
    with pytest.raises(TimeoutError):
        await workflow_approval.deliver_worker_retry(job)
    await workflow_approval.deliver_worker_retry(job)
    assert stored["fp"]["worker_retry_run_id"] == "r1"
    assert create.await_count == 2


async def test_repeated_pending_request_becomes_latest(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored = {"fp": {"status": "pending", "requested_at": "2026-11-08T14:00:00Z", "notified": True}}
    monkeypatch.setattr(
        workflow_approval, "get_workflow_push_approvals", AsyncMock(return_value=deepcopy(stored))
    )
    monkeypatch.setattr(workflow_approval, "_save_approvals", AsyncMock())
    monkeypatch.setattr(workflow_approval, "now_iso", lambda: "2026-11-08T16:00:00Z")
    record, created = await workflow_approval.ensure_workflow_push_pending(
        "thread",
        fingerprint="fp",
        repo="repo",
        branch="branch",
        base_sha="base",
        head_sha="head",
        files=[],
    )
    assert record["requested_at"] == "2026-11-08T16:00:00Z"
    assert record["first_requested_at"] == "2026-11-08T14:00:00Z"
    assert record["status"] == "pending"
    assert created is False
