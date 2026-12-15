import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import JsonValue
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from openswe.slack import routed_work
from openswe.slack.routed_work import Handoff, RoutedWork
from openswe.tasks.store import SidebarTaskMembership
from openswe.threads.runtimes import MdaRun, RunStatus
from openswe.threads.store import THREADS
from openswe.webhooks.event_matches import EventMatch
from openswe.webhooks.event_subscriptions import EventSubscription

pytestmark = pytest.mark.usefixtures("registry_db")


@pytest.mark.parametrize(
    ("running", "unreadable", "waiting"),
    [
        (set(), set(), False),
        ({"worker-2"}, set(), True),
        ({"worker-2"}, {"worker-3"}, True),
    ],
)
async def test_delegated_work_reads_every_worker_run_at_once(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    running: set[str],
    unreadable: set[str],
    waiting: bool,
) -> None:
    workers = {
        thread_id: SidebarTaskMembership(thread_id, "task", "worker", "coordinator")
        for thread_id in ("worker-1", "worker-2", "worker-3")
    }
    all_reading = asyncio.Barrier(len(workers))

    async def memberships(
        thread_ids: list[str], *, workers_of: bool = False, session: AsyncSession | None = None
    ) -> dict[str, SidebarTaskMembership]:
        return workers if workers_of and thread_ids == ["coordinator"] else {}

    async def indexed(thread_id: str) -> SimpleNamespace:
        return SimpleNamespace(thread_id=thread_id, runtime="mda", metadata={})

    async def latest_run(thread_id: str) -> SimpleNamespace:
        await all_reading.wait()
        if thread_id in unreadable:
            raise RuntimeError("MDA is unavailable")
        return SimpleNamespace(run_id=f"{thread_id}-run", active=thread_id in running)

    monkeypatch.setattr(routed_work, "sidebar_memberships", memberships)
    monkeypatch.setattr(routed_work.THREADS, "get", indexed)
    monkeypatch.setattr(
        type(routed_work.RUNTIMES),
        "runs_on",
        lambda _self, _runtime, _metadata: SimpleNamespace(latest_run=latest_run),
    )

    async with asyncio.timeout(2):
        assert await RoutedWork("coordinator").delegated_active(prune=False) is waiting
    assert ("Could not check a delegated worker" in caplog.text) == bool(unreadable)


@pytest.mark.parametrize("queued", [False, True])
async def test_the_sidebar_sees_a_worker_waiting_on_a_queued_message(
    monkeypatch: pytest.MonkeyPatch, queued: bool
) -> None:
    from openswe.message_queue import QueuedMessage
    from openswe.threads import index

    coordinator, worker = str(uuid4()), str(uuid4())
    for thread_id in (coordinator, worker):
        await index.create(thread_id, runtime="mda", metadata={})
    if queued:
        await QueuedMessage.put(worker, "Also update the changelog")
    workers = {worker: SidebarTaskMembership(worker, "task", "worker", coordinator)}

    async def memberships(
        thread_ids: list[str], *, workers_of: bool = False, session: AsyncSession | None = None
    ) -> dict[str, SidebarTaskMembership]:
        return workers if workers_of and coordinator in thread_ids else {}

    async def latest_run(thread_id: str) -> SimpleNamespace:
        return SimpleNamespace(run_id=f"{thread_id}-run", active=False)

    monkeypatch.setattr(routed_work, "sidebar_memberships", memberships)
    monkeypatch.setattr(
        type(routed_work.RUNTIMES),
        "runs_on",
        lambda _self, _runtime, _metadata: SimpleNamespace(latest_run=latest_run),
    )

    assert await RoutedWork.delegated_active_for([coordinator]) == {coordinator: queued}


_ORIGIN = "0193a6f0-0000-7000-8000-000000000001"
_DESTINATION = "0193a6f0-0000-7000-8000-000000000002"
_ANSWER = "Fixed the flaky test in <https://github.com/acme/widgets/pull/7>"


class _Runs:
    """The destination's runs as MDA reports them."""

    def __init__(self) -> None:
        self.runs: dict[str, MdaRun] = {}
        self.checkpoints: dict[str, dict[str, object]] = {}

    def set(
        self,
        run_id: str,
        status: RunStatus,
        *,
        created: int = 0,
        at: int = 0,
        cancel_reason: str = "",
    ) -> None:
        start = datetime(2026, 12, 6, tzinfo=UTC)
        self.runs[run_id] = MdaRun(
            run_id=run_id,
            status=status,
            created_at=start + timedelta(seconds=created),
            updated_at=start + timedelta(seconds=max(at, created)),
            cancel_reason=cancel_reason or None,
        )

    def take(self, run_id: str, *, at: int) -> None:
        queued = self.runs[run_id]
        self.set(
            run_id,
            "interrupted",
            created=int((queued.created_at - datetime(2026, 12, 6, tzinfo=UTC)).total_seconds()),
            at=at,
            cancel_reason="taken: input absorbed for steering",
        )

    async def run(self, thread_id: str, run_id: str) -> MdaRun | None:
        return self.runs.get(run_id)

    async def run_checkpoint(self, thread_id: str, run_id: str) -> dict[str, object]:
        return self.checkpoints.get(run_id, {})

    async def recent_runs(self, thread_id: str, *, limit: int = 10) -> list[MdaRun]:
        return sorted(self.runs.values(), key=lambda run: run.created_at, reverse=True)[:limit]


@pytest.fixture
async def handoff(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """An origin thread and the destination it routes work to, and what wakes the origin."""
    from openswe.tasks import service
    from openswe.threads import index

    await index.create(
        _ORIGIN,
        runtime="mda",
        metadata={"source": "slack", "visibility": "public", "owner_login": "alice"},
    )
    await index.create(
        _DESTINATION,
        runtime="mda",
        metadata={
            "source": "dashboard",
            "visibility": "public",
            "owner_login": "bob",
            "title": "Deflake the login test",
            "pull_requests": [{"url": "https://github.com/acme/widgets/pull/7"}],
        },
    )
    runs = _Runs()
    woken = AsyncMock()
    monkeypatch.setattr(
        routed_work,
        "RUNTIMES",
        SimpleNamespace(
            mda_runtime_for=lambda _metadata: runs, mda_runtime_of=AsyncMock(return_value=runs)
        ),
    )
    monkeypatch.setattr(RoutedWork, "sync_slack_status", AsyncMock())
    monkeypatch.setattr(EventSubscription, "deliver_to", woken)

    async def recipient_config(thread_id: str) -> dict[str, JsonValue]:
        return {"thread_id": thread_id}

    monkeypatch.setattr(service, "recipient_config", recipient_config)
    return SimpleNamespace(runs=runs, woken=woken)


def _payload(status: str) -> dict[str, object]:
    if status == "success":
        return {"values": {"messages": [{"type": "ai", "content": _ANSWER}]}}
    if status == "error":
        return {"error": {"error": "RuntimeError", "message": "sandbox lost"}}
    return {}


async def _reports() -> list[str]:
    return [match.content for match in await EventMatch.owed(_ORIGIN)]


async def _owed() -> list[Handoff]:
    thread = await THREADS.get(_DESTINATION)
    assert thread is not None
    return Handoff.owed_by(thread.metadata)


@pytest.mark.parametrize(
    ("status", "outcome", "detail"),
    [
        ("success", "succeeded", "Fixed the flaky test"),
        ("error", "failed", "RuntimeError: sandbox lost"),
        ("interrupted", "was cancelled before it finished", "status interrupted"),
    ],
)
async def test_handed_off_work_reports_back_once_when_its_run_ends(
    handoff: SimpleNamespace, status: RunStatus, outcome: str, detail: str
) -> None:
    handoff.runs.set("run-1", "running")
    await RoutedWork(_ORIGIN).hand_off(_DESTINATION, "run-1")

    # A later run on the destination is not the one the message went to.
    await RoutedWork(_DESTINATION).report_back("run-0", "success", _payload("success"))
    assert await _reports() == []

    handoff.runs.set("run-1", status)
    for _ in range(2):  # the completion webhook is delivered again
        await RoutedWork(_DESTINATION).report_back("run-1", status, _payload(status))

    (report,) = await _reports()
    assert outcome in report
    assert detail in report
    assert "https://github.com/acme/widgets/pull/7" in report
    assert _DESTINATION in report
    handoff.woken.assert_awaited_once_with(_ORIGIN, "enqueue")
    assert await _owed() == []


async def test_a_run_that_ended_before_its_handoff_was_saved_still_reports(
    handoff: SimpleNamespace,
) -> None:
    handoff.runs.set("run-1", "error")

    await RoutedWork(_ORIGIN).hand_off(_DESTINATION, "run-1")

    (report,) = await _reports()
    assert "failed" in report


async def test_a_queued_run_a_live_run_took_reports_nothing(
    handoff: SimpleNamespace,
) -> None:
    handoff.runs.set("live", "running")
    handoff.runs.set("queued", "pending", created=1)
    await RoutedWork(_ORIGIN).hand_off(_DESTINATION, "queued")

    # The live run took the queued run's message, so the queued run ran nothing.
    handoff.runs.take("queued", at=5)
    await RoutedWork(_DESTINATION).report_back("queued", "interrupted", {})

    assert await _reports() == []
    handoff.woken.assert_not_awaited()


@pytest.mark.parametrize("expects_result", [False, True])
async def test_reverse_delegation_reports_but_a_reply_does_not(
    handoff: SimpleNamespace, expects_result: bool
) -> None:
    handoff.runs.set("run-b", "running")
    await RoutedWork(_ORIGIN).hand_off(_DESTINATION, "run-b")

    handoff.runs.set("run-a", "running", created=5)
    await RoutedWork(_DESTINATION).hand_off(_ORIGIN, "run-a" if expects_result else None)
    handoff.runs.set("run-a", "success", created=5, at=10)
    await RoutedWork(_ORIGIN).report_back("run-a", "success", _payload("success"))

    reports = await EventMatch.owed(_DESTINATION)
    if expects_result:
        (report,) = reports
        assert "succeeded" in report.content
        assert "Fixed the flaky test" in report.content
    else:
        assert reports == []


@pytest.mark.parametrize(
    ("origin_visibility", "origin_owner", "shared"),
    [("public", "bob", False), ("private", "alice", False), ("private", "bob", True)],
)
async def test_a_private_thread_reports_its_work_only_to_its_owners_private_thread(
    handoff: SimpleNamespace, origin_visibility: str, origin_owner: str, shared: bool
) -> None:
    from openswe.database import transaction
    from openswe.threads import index

    users = {"alice": uuid4(), "bob": uuid4()}
    async with transaction() as conn:
        for user_id in users.values():
            await conn.execute(text("INSERT INTO users (id) VALUES (:id)"), {"id": user_id})
    await index.update(
        _DESTINATION,
        {"visibility": "private", "owner_type": "user", "owner_user_id": str(users["bob"])},
    )
    # The origin's stored login names the destination's owner, but its pinned owner, the
    # person it is woken as, decides.
    await index.update(
        _ORIGIN,
        {
            "visibility": origin_visibility,
            "owner_type": "user",
            "owner_login": "bob",
            "owner_user_id": str(users[origin_owner]),
        },
    )
    handoff.runs.set("run-1", "running")
    await RoutedWork(_ORIGIN).hand_off(_DESTINATION, "run-1")

    handoff.runs.set("run-1", "success")
    await RoutedWork(_DESTINATION).report_back("run-1", "success", _payload("success"))

    (report,) = await _reports()
    assert "succeeded" in report
    assert _DESTINATION in report
    for detail in ("Fixed the flaky test", "Deflake the login test", "pull/7"):
        assert (detail in report) is shared


async def test_work_handed_off_by_a_deleted_thread_is_dropped(
    handoff: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openswe.threads import index, store

    monkeypatch.setattr(
        type(store.RUNTIMES),
        "local",
        property(lambda _self: SimpleNamespace(indexed=AsyncMock(return_value=None))),
    )

    handoff.runs.set("run-1", "running")
    await RoutedWork(_ORIGIN).hand_off(_DESTINATION, "run-1")
    await index.delete(_ORIGIN)

    handoff.runs.set("run-1", "success")
    await RoutedWork(_DESTINATION).report_back("run-1", "success", _payload("success"))

    assert await _reports() == []
    handoff.woken.assert_not_awaited()
    assert await _owed() == []
