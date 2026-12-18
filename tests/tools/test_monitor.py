import asyncio
import importlib
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from deepagents.backends.protocol import ExecuteResponse

from openswe.database import postgres
from openswe.monitors import budget, delivery, sandbox
from openswe.monitors.delivery import ThreadMonitorDelivery
from openswe.monitors.sandbox import (
    MonitorBurst,
    MonitorEnd,
    MonitorEvent,
    PendingMonitor,
    SandboxMonitors,
)
from openswe.sandboxes.scripts import SandboxScript, source
from openswe.sandboxes.tool_access import ToolAccess
from openswe.tasks import schemas
from openswe.webhooks import event_matches
from openswe.webhooks.event_matches import EventMatch


class LocalShell:
    """A sandbox backend that runs commands on this machine."""

    async def aexecute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        proc = await asyncio.create_subprocess_shell(
            command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        output, _ = await asyncio.wait_for(proc.communicate(), timeout)
        return ExecuteResponse(output=output.decode(), exit_code=proc.returncode)


@pytest.fixture
def monitors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SandboxMonitors:
    monkeypatch.setattr(sandbox, "ROOT", str(tmp_path))
    return SandboxMonitors(LocalShell(), "thread-1")


async def _ended(monitors: SandboxMonitors) -> PendingMonitor:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        [monitor] = await monitors.pending()
        if monitor.end is not None:
            return monitor
        await asyncio.sleep(0.2)
    raise AssertionError("monitor did not end")


async def test_filter_picks_events_while_raw_output_keeps_every_line(
    monitors: SandboxMonitors,
) -> None:
    await monitors.start(
        "mon-1",
        command="echo starting; echo 'ERROR one'; echo between; echo 'ERROR two'; exit 3",
        filter="grep ERROR",
        description="errors",
        origin="github",
        timeout=30,
        callback=False,
    )

    ended = await _ended(monitors)

    assert ended.origin == "github"
    assert (ended.status, ended.exit_code, ended.filter_exit_code) == ("failed", 3, 0)
    assert [
        line for event in ended.events_pending for burst in event.bursts for line in burst.lines
    ] == [
        "ERROR one",
        "ERROR two",
    ]
    assert ended.end is not None
    assert ended.end.tail == [(1, "starting"), (2, "ERROR one"), (3, "between"), (4, "ERROR two")]
    output = await monitors.output("mon-1", start_line=2, end_line=3)
    assert output["output"] == "     2\tERROR one\n     3\tbetween"

    await monitors.ack("mon-1", seq=ended.events_pending[-1].seq, end=True)
    [acked] = await monitors.pending()
    assert (acked.events_pending, acked.end) == ([], None)


async def test_timeout_without_events_still_reports_the_raw_tail(
    monitors: SandboxMonitors,
) -> None:
    await monitors.start(
        "mon-2",
        command="echo 'waiting for port 8080'; sleep 30",
        filter="grep Ready",
        description="server ready",
        timeout=1,
        callback=False,
    )

    ended = await _ended(monitors)

    assert ended.status == "timed_out"
    assert ended.events_pending == []
    assert ended.end is not None
    assert ended.end.tail == [(1, "waiting for port 8080")]


async def test_dashboard_stop_preserves_the_monitor_stop_reason(monitors: SandboxMonitors) -> None:
    await monitors.start(
        "mon-3", command="sleep 30", filter="", description="waiting", timeout=30, callback=False
    )

    await monitors.stop("mon-3", reason=delivery.DASHBOARD_STOP_REASON)

    ended = await _ended(monitors)
    assert (ended.status, ended.stop_reason) == ("stopped", delivery.DASHBOARD_STOP_REASON)


async def test_output_arriving_during_the_wait_is_held_into_one_event_until_too_noisy(
    monitors: SandboxMonitors, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fast = (
        source("monitor.py")
        .replace("DEBOUNCE_SECONDS = 2", "DEBOUNCE_SECONDS = 0.3")
        .replace("MAX_HELD_EVENTS = 10", "MAX_HELD_EVENTS = 3")
    )
    monkeypatch.setattr(
        sandbox, "monitor_script", lambda: SandboxScript("monitor.py", str(tmp_path), text=fast)
    )
    await monitors.start(
        "mon-4",
        command="while :; do echo ERROR; sleep 0.05; done",
        filter="",
        description="errors",
        timeout=30,
        callback=False,
    )

    events: list[MonitorEvent] = []
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        [monitor] = await monitors.pending()
        # Until the monitor ends, a read never finds more than one event waiting.
        assert len(monitor.events_pending) <= 1 or monitor.end is not None
        events.extend(monitor.events_pending)
        last = monitor.events_pending[-1].seq if monitor.events_pending else 0
        await monitors.ack("mon-4", seq=last, end=monitor.end is not None)
        if monitor.end is not None:
            break
        await asyncio.sleep(0.1)
    else:
        raise AssertionError("monitor did not end")

    assert (monitor.status, monitor.stop_reason) == (
        "too_noisy",
        "3 of its events in a row arrived while it was waiting between events",
    )
    assert [event.seq for event in events] == [1, 2, 3, 4]
    assert all(event.bursts for event in events)
    bursts = [burst for event in events for burst in event.bursts]
    assert [burst.at_raw_line for burst in bursts] == [
        1,
        *(burst.at_raw_line + len(burst.lines) for burst in bursts[:-1]),
    ]


async def test_output_after_a_quiet_stretch_is_not_held_even_when_acks_come_late(
    monitors: SandboxMonitors, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fast = (
        source("monitor.py")
        .replace("DEBOUNCE_SECONDS = 2", "DEBOUNCE_SECONDS = 0.2")
        .replace("MAX_HELD_EVENTS = 10", "MAX_HELD_EVENTS = 1")
    )
    monkeypatch.setattr(
        sandbox, "monitor_script", lambda: SandboxScript("monitor.py", str(tmp_path), text=fast)
    )
    await monitors.start(
        "mon-5",
        command="sleep 0.3; for i in 1 2 3 4 5 6; do echo ERROR $i; sleep 1; done",
        filter="",
        description="errors",
        timeout=30,
        callback=False,
    )

    events: list[MonitorEvent] = []
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        # Acks come every few seconds, like the polling job's, so events go
        # out well after the output they hold.
        await asyncio.sleep(3)
        [monitor] = await monitors.pending()
        events.extend(monitor.events_pending)
        last = monitor.events_pending[-1].seq if monitor.events_pending else 0
        await monitors.ack("mon-5", seq=last, end=monitor.end is not None)
        if monitor.end is not None:
            break
    else:
        raise AssertionError("monitor did not end")

    assert monitor.status == "completed"
    assert [line for event in events for burst in event.bursts for line in burst.lines] == [
        f"ERROR {i}" for i in range(1, 7)
    ]


async def test_raw_log_rotates_and_keeps_numbering_across_segments(
    monitors: SandboxMonitors, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    small = (
        source("monitor.py")
        .replace("RAW_SEGMENT_BYTES = 10 * 1024 * 1024", "RAW_SEGMENT_BYTES = 64 * 1024")
        .replace("MAX_RAW_BYTES = 50 * 1024 * 1024", "MAX_RAW_BYTES = 256 * 1024")
    )
    monkeypatch.setattr(
        sandbox, "monitor_script", lambda: SandboxScript("monitor.py", str(tmp_path), text=small)
    )
    await monitors.start(
        "mon-3",
        command="seq -f 'line %g of the build log, padded to a realistic width' 20000",
        filter="grep NO_SUCH_LINE",
        description="build log",
        timeout=30,
        callback=False,
    )

    ended = await _ended(monitors)

    segments = sorted((tmp_path / "mon-3").glob("raw-*.log"))
    assert len(segments) > 1
    # A segment closes once a read takes it past its size, so it can overshoot by one read.
    assert sum(segment.stat().st_size for segment in segments) <= (256 + 64 + 64) * 1024
    assert ended.end is not None and ended.end.tail[-1][0] == 20000
    first = int(segments[0].stem.removeprefix("raw-"))
    assert first > 1
    boundary = int(segments[1].stem.removeprefix("raw-"))
    output = await monitors.output("mon-3", start_line=boundary - 1, end_line=boundary)
    assert [int(line.split("\t")[0]) for line in str(output["output"]).splitlines()] == [
        boundary - 1,
        boundary,
    ]
    assert f"line {boundary} of" in str(output["output"])


async def test_sandbox_cannot_deliver_for_a_thread_it_does_not_serve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = {"metadata": {"sandbox_id": "sandbox-b"}}
    client = SimpleNamespace(threads=SimpleNamespace(get=AsyncMock(return_value=other)))
    monkeypatch.setattr(delivery, "langgraph_client", lambda: client)

    with pytest.raises(PermissionError):
        await ThreadMonitorDelivery.load(
            "thread-2", access=ToolAccess(thread_id="thread-1", sandbox_id="sandbox-a")
        )


async def test_a_this_mac_thread_has_no_monitors_to_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    thread = {"metadata": {"sandbox_id": "bridge:abc", "running_monitors": ["mon-1"]}}
    client = SimpleNamespace(threads=SimpleNamespace(get=AsyncMock(return_value=thread)))
    reset = AsyncMock()
    connect = AsyncMock()
    monkeypatch.setattr(delivery, "langgraph_client", lambda: client)
    monkeypatch.setattr(delivery, "update_background_task_state", reset)
    monkeypatch.setattr(delivery, "connect_sandbox", connect)

    assert await delivery.poll_monitors("thread-1") is False

    connect.assert_not_awaited()
    reset.assert_awaited_once_with(
        client, "thread-1", reset=True, key=delivery.RUNNING_MONITORS_KEY
    )


@pytest.mark.usefixtures("registry_db")
async def test_spent_wake_budget_holds_monitor_output_on_every_delivery_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spent = {"monitor_wake_generation": "no-human-message", "monitor_wake_count": 10}
    threads = SimpleNamespace(
        get=AsyncMock(return_value={"status": "idle", "metadata": spent}),
        get_state=AsyncMock(return_value={"values": {"messages": []}}),
    )
    client = SimpleNamespace(threads=threads)
    monkeypatch.setattr(delivery, "langgraph_client", lambda: client)
    monkeypatch.setattr(event_matches, "dispatch_client", lambda: client)
    monkeypatch.setattr(
        event_matches, "create_durable_run", AsyncMock(side_effect=AssertionError("run started"))
    )
    async with postgres.session() as session:
        await EventMatch(
            thread_id="thread-1",
            source="sandbox",
            delivery_id="mon-running:1",
            content="ERROR one",
            run_config={"thread_id": "thread-1"},
        ).record(session)
    stopped: list[str] = []

    class Monitors:
        async def stop(self, monitor_id: str, *, reason: str = "") -> dict[str, object]:
            stopped.append(monitor_id)
            return {}

    running = PendingMonitor(monitor_id="mon-running", status="running")
    ended = PendingMonitor(monitor_id="mon-ended", status="completed")

    # What the completion webhook does once a run ends, then a monitor sync.
    assert await EventMatch.deliver("thread-1", "enqueue") is False
    await ThreadMonitorDelivery("thread-1", {}, Monitors())._wake([running, ended])

    assert stopped == ["mon-running"]
    assert [match.delivery_id for match in await EventMatch.owed("thread-1")] == ["mon-running:1"]


@pytest.mark.usefixtures("registry_db")
async def test_monitor_output_is_owed_once_however_often_it_is_read() -> None:
    event = MonitorEvent(
        seq=1,
        bursts=[
            MonitorBurst(at_raw_line=2, lines=["ERROR one"]),
            MonitorBurst(at_raw_line=9, lines=["ERROR two"]),
        ],
    )
    ended = PendingMonitor(
        monitor_id="mon-1",
        origin="github",
        description="errors",
        status="failed",
        exit_code=1,
        events_pending=[event],
        end=MonitorEnd(tail=[(1, "starting"), (2, "ERROR one")]),
    )
    delivery = ThreadMonitorDelivery("thread-1", {}, SandboxMonitors(LocalShell(), "thread-1"))

    # The callback and the polling job can both read a monitor before either acks it.
    running = PendingMonitor(
        monitor_id="mon-2", origin="dashboard", status="running", events_pending=[event]
    )
    await delivery._record([ended, running])
    await delivery._record([ended, running])

    owed = await EventMatch.owed("thread-1")
    assert [match.delivery_id for match in owed] == ["mon-1:1", "mon-1:end", "mon-2:1"]
    assert "ERROR one" in owed[0].content and "Raw line 9:\n\n```text\nERROR two" in owed[0].content
    assert "the command failed" in owed[1].content
    assert [match.run_config["origin"] for match in owed] == ["github", "github", "dashboard"]


@pytest.mark.usefixtures("registry_db")
async def test_monitor_events_resume_a_shared_thread_as_whoever_started_that_monitor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bob = SimpleNamespace(id=uuid.uuid4(), github_login="bob")
    carol = SimpleNamespace(id=uuid.uuid4(), github_login="carol")
    people = {person.id: person for person in (bob, carol)}
    monkeypatch.setattr(schemas.User, "get", AsyncMock(side_effect=people.get))
    metadata = {
        "visibility": "public",
        "owner_type": "user",
        "owner_login": "alice",
        "source": "slack",
        "monitor_requesters": {"mon-bob": str(bob.id), "mon-carol": str(carol.id)},
    }
    event = MonitorEvent.model_validate({"seq": 1, "at_raw_line": 1, "lines": ["ERROR"]})
    started = [
        PendingMonitor(monitor_id=monitor_id, status="running", events_pending=[event])
        for monitor_id in ("mon-bob", "mon-carol", "mon-unknown")
    ]

    monitors = SandboxMonitors(LocalShell(), "thread-1")
    await ThreadMonitorDelivery("thread-1", metadata, monitors)._record(started)

    logins = {
        match.delivery_id: match.run_config.get("github_login")
        for match in await EventMatch.owed("thread-1")
    }
    # Never the thread's owner: with no one recorded, the run asks for an @mention again.
    assert logins == {"mon-bob:1": "bob", "mon-carol:1": "carol", "mon-unknown:1": None}


@pytest.mark.usefixtures("registry_db")
async def test_dashboard_lists_event_listeners_without_waking_an_idle_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openswe.threads import background_work
    from openswe.webhooks.event_subscriptions import EventSubscription

    await EventSubscription(
        thread_id="thread-1",
        multitask_strategy="enqueue",
        run_config={"thread_id": "thread-1"},
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        event_types=["check_suite.completed"],
        instructions="Recheck CI.",
    ).create()
    metadata = {"sandbox_id": "sandbox-a", "running_background_tasks": [], "running_monitors": []}
    monkeypatch.setattr(
        background_work, "_readable_thread_metadata", AsyncMock(return_value=metadata)
    )
    monkeypatch.setattr(background_work, "_assert_thread_promptable", lambda *_: None)
    monkeypatch.setattr(background_work, "assert_thread_postable", AsyncMock())
    connect = AsyncMock(side_effect=AssertionError("connected to an idle sandbox"))
    monkeypatch.setattr(background_work, "connect_sandbox", connect)

    work = await background_work.get_dashboard_thread_background_work("thread-1", "alice")

    assert (work.commands, work.monitors) == ([], [])
    assert [
        (listener.target, listener.event_types, listener.instructions)
        for listener in work.listeners
    ] == [("Robin events", ["check_suite.completed"], "Recheck CI.")]
    writer = await background_work.ThreadBackgroundWork.for_writer("thread-1", "alice", email=None)
    await writer.stop(work.listeners[0].subscription_id)
    assert await EventSubscription.for_thread("thread-1") == []


async def test_dashboard_shows_no_output_of_another_threads_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    from openswe import background_tasks
    from openswe.threads import background_work

    metadata = {"sandbox_id": "sandbox-a", "running_background_tasks": ["cmd-mine"]}
    monkeypatch.setattr(
        background_work, "_readable_thread_metadata", AsyncMock(return_value=metadata)
    )
    monkeypatch.setattr(background_work, "_assert_thread_promptable", lambda *_: None)
    monkeypatch.setattr(background_work, "assert_thread_postable", AsyncMock())
    monkeypatch.setattr(background_work, "connect_sandbox", AsyncMock(return_value=object()))
    # A sandbox shared by a parent thread holds its commands too.
    monkeypatch.setattr(
        background_tasks,
        "thread_tasks",
        AsyncMock(return_value=[{"task_id": "cmd-mine", "status": "running"}]),
    )

    with pytest.raises(HTTPException) as refused:
        await background_work.get_dashboard_thread_background_output(
            "thread-1", "cmd-theirs", "alice"
        )
    assert refused.value.status_code == 404

    writer = await background_work.ThreadBackgroundWork.for_writer("thread-1", "alice", email=None)
    with pytest.raises(HTTPException) as stop_refused:
        await writer.stop("cmd-theirs")
    assert stop_refused.value.status_code == 404


@pytest.mark.usefixtures("memory_event_claims")
async def test_dashboard_stop_preserves_completed_and_unconfirmed_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    from fastapi import HTTPException

    from openswe import background_tasks
    from openswe.threads import background_work
    from openswe.ui_invalidations.topics import Topic

    background_execute = importlib.import_module("openswe.tools.background_execute")

    metadata = {
        "sandbox_id": "sandbox-a",
        "running_background_tasks": ["cmd-1"],
        "running_monitors": ["mon-1"],
    }
    monkeypatch.setattr(
        background_work, "_readable_thread_metadata", AsyncMock(return_value=metadata)
    )
    monkeypatch.setattr(background_work, "assert_thread_postable", AsyncMock())
    monkeypatch.setattr(background_work, "connect_sandbox", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        background_tasks,
        "thread_tasks",
        AsyncMock(return_value=[{"task_id": "cmd-1", "status": "running"}]),
    )
    settle = AsyncMock()
    invalidate = AsyncMock()
    monkeypatch.setattr(background_work.BackgroundTaskState, "settle", settle)
    monkeypatch.setattr(Topic.THREAD_BACKGROUND_WORK, "invalidate", invalidate)

    writer = await background_work.ThreadBackgroundWork.for_writer("thread-1", "alice", email=None)

    monkeypatch.setattr(
        background_execute,
        "execute",
        AsyncMock(return_value={"status": "stop_requested", "notification": "pending"}),
    )
    with pytest.raises(HTTPException) as pending_cmd:
        await writer.stop("cmd-1")
    assert pending_cmd.value.status_code == 409
    settle.assert_not_awaited()

    monkeypatch.setattr(
        background_execute,
        "execute",
        AsyncMock(return_value={"status": "completed", "notification": "pending"}),
    )
    await writer.stop("cmd-1")
    settle.assert_not_awaited()
    invalidate.assert_awaited_once()

    ack = AsyncMock()
    monkeypatch.setattr(
        background_work.SandboxMonitors,
        "stop",
        AsyncMock(return_value={"status": "running", "events": 2}),
    )
    monkeypatch.setattr(background_work.SandboxMonitors, "ack", ack)
    with pytest.raises(HTTPException) as pending_mon:
        await writer.stop("mon-1")
    assert pending_mon.value.status_code == 409
    ack.assert_not_awaited()
    settle.assert_not_awaited()


class FakeThreads:
    """An Agent Server thread whose metadata and messages live in memory."""

    def __init__(self) -> None:
        self.metadata: dict[str, object] = {}
        self.messages: list[dict[str, object]] = []

    async def get(self, _thread_id: str) -> dict[str, object]:
        return {"status": "idle", "metadata": self.metadata}

    async def get_state(self, _thread_id: str) -> dict[str, object]:
        return {"values": {"messages": self.messages}}

    async def update(self, _thread_id: str, *, metadata: dict[str, object]) -> None:
        self.metadata = {**self.metadata, **metadata}


def _human(text: str) -> dict[str, object]:
    return {
        "id": text,
        "type": "human",
        "content": f'<input-message sender="u" surface="web" kind="human">{text}</input-message>',
    }


@pytest.mark.usefixtures("memory_event_claims")
async def test_each_human_message_opens_one_allowance_of_starts_and_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    threads = FakeThreads()
    threads.messages = [_human("watch the deploy")]
    allowance = budget.ThreadMonitorBudget(SimpleNamespace(threads=threads), "thread-1")
    now = 1_000_000.0
    monkeypatch.setattr(budget.time, "time", lambda: now)

    assert [await allowance.start() for _ in range(budget.MAX_STARTS)][0] == budget.WINDOW_SECONDS
    with pytest.raises(budget.MonitorBudgetSpent):
        await allowance.start()

    threads.messages.append(_human("keep going"))
    now += 1
    assert await allowance.start() == budget.WINDOW_SECONDS
    now += budget.WINDOW_SECONDS
    with pytest.raises(budget.MonitorBudgetSpent):
        await allowance.start()

    threads.messages.append(_human("one more"))
    assert await allowance.take_events(budget.MAX_EVENTS + 5) == budget.MAX_EVENTS
    with pytest.raises(budget.MonitorBudgetSpent):
        await allowance.start()


@pytest.mark.usefixtures("registry_db", "memory_event_claims")
async def test_events_past_the_allowance_stop_the_monitors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    threads = FakeThreads()
    client = SimpleNamespace(threads=threads)
    monkeypatch.setattr(delivery, "langgraph_client", lambda: client)
    monkeypatch.setattr(event_matches, "dispatch_client", lambda: client)
    monkeypatch.setattr(EventMatch, "deliver", AsyncMock(return_value=True))
    noisy = PendingMonitor(
        monitor_id="mon-noisy",
        status="running",
        events_pending=[
            # The single-burst shape runners started by an earlier script still write.
            MonitorEvent.model_validate({"seq": seq, "at_raw_line": seq, "lines": [f"ERROR {seq}"]})
            for seq in range(1, 61)
        ],
    )
    stopped: dict[str, str] = {}
    acked: list[int] = []

    class Monitors:
        async def pending(self) -> list[PendingMonitor]:
            return [noisy]

        async def ack(self, monitor_id: str, *, seq: int, end: bool) -> None:
            acked.append(seq)

        async def stop(self, monitor_id: str, *, reason: str = "") -> dict[str, object]:
            stopped[monitor_id] = reason
            return {}

    await ThreadMonitorDelivery("thread-1", {}, Monitors()).sync()

    owed = await EventMatch.owed("thread-1")
    assert len(owed) == budget.MAX_EVENTS
    assert acked == [60]
    assert stopped == {"mon-noisy": budget.EVENTS_SPENT_REASON}


@pytest.mark.usefixtures("registry_db", "memory_event_claims")
async def test_an_ended_monitor_stays_tracked_until_its_end_notice_is_delivered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    threads = FakeThreads()
    threads.metadata = {"running_monitors": ["mon-done"]}
    client = SimpleNamespace(threads=threads)
    monkeypatch.setattr(delivery, "langgraph_client", lambda: client)
    tracked_at_delivery: list[object] = []

    async def deliver(thread_id: str, strategy: str) -> bool:
        tracked_at_delivery.append(threads.metadata.get("running_monitors"))
        return True

    monkeypatch.setattr(EventMatch, "deliver", deliver)
    ended = PendingMonitor(
        monitor_id="mon-done", status="completed", exit_code=0, end=MonitorEnd(tail=[(1, "done")])
    )

    class Monitors:
        async def pending(self) -> list[PendingMonitor]:
            return [ended]

        async def ack(self, monitor_id: str, *, seq: int, end: bool) -> None:
            return None

    await ThreadMonitorDelivery("thread-1", threads.metadata, Monitors()).sync()

    # A client waiting for the thread to settle never sees it idle before the end run exists.
    assert tracked_at_delivery == [["mon-done"]]
    assert threads.metadata["running_monitors"] == []


@pytest.mark.usefixtures("registry_db", "memory_event_claims")
async def test_an_overlapping_sync_never_restores_a_monitor_another_one_untracked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    threads = FakeThreads()
    threads.metadata = {"running_monitors": ["mon-live"]}
    client = SimpleNamespace(threads=threads)
    monkeypatch.setattr(delivery, "langgraph_client", lambda: client)

    async def deliver(thread_id: str, strategy: str) -> bool:
        # Another sync saw the monitor end, delivered its end notice and untracked it.
        threads.metadata = {"running_monitors": []}
        return True

    monkeypatch.setattr(EventMatch, "deliver", deliver)
    live = PendingMonitor(
        monitor_id="mon-live",
        status="running",
        events_pending=[
            MonitorEvent.model_validate({"seq": 1, "at_raw_line": 1, "lines": ["ERROR"]})
        ],
    )

    class Monitors:
        async def pending(self) -> list[PendingMonitor]:
            return [live]

        async def ack(self, monitor_id: str, *, seq: int, end: bool) -> None:
            return None

    await ThreadMonitorDelivery("thread-1", {"running_monitors": ["mon-live"]}, Monitors()).sync()

    assert threads.metadata["running_monitors"] == []


@pytest.mark.usefixtures("memory_event_claims")
async def test_a_monitor_that_cannot_be_tracked_is_never_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monitor_tool = importlib.import_module("openswe.tools.monitor")
    start = AsyncMock()
    monkeypatch.setattr(monitor_tool, "current_backend", lambda: ("thread-1", object()))
    monkeypatch.setattr(monitor_tool, "langgraph_client", lambda: object())
    monkeypatch.setattr(
        monitor_tool,
        "ThreadMonitorBudget",
        lambda *_: SimpleNamespace(start=AsyncMock(return_value=60)),
    )
    monkeypatch.setattr(
        monitor_tool,
        "update_background_task_state",
        AsyncMock(side_effect=RuntimeError("metadata unavailable")),
    )
    monkeypatch.setattr(monitor_tool, "uses_completion_callback", AsyncMock(return_value=True))
    monkeypatch.setattr(
        monitor_tool.RunConfig, "from_runtime", lambda: SimpleNamespace(origin="dashboard")
    )
    monkeypatch.setattr(SandboxMonitors, "start", start)

    result = await monitor_tool.monitor("start", "sleep 60", description="sleep", timeout=60)

    # An untracked monitor would let `robin run` exit while it still needs the sandbox.
    assert result["success"] is False
    start.assert_not_awaited()


@pytest.mark.usefixtures("memory_event_claims")
async def test_a_concurrent_sync_cannot_untrack_a_starting_monitor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monitor_tool = importlib.import_module("openswe.tools.monitor")
    threads = FakeThreads()
    client = SimpleNamespace(threads=threads)
    monkeypatch.setattr(delivery, "langgraph_client", lambda: client)
    monkeypatch.setattr(monitor_tool, "langgraph_client", lambda: client)
    monkeypatch.setattr(monitor_tool, "current_backend", lambda: ("thread-1", object()))
    monkeypatch.setattr(
        monitor_tool,
        "ThreadMonitorBudget",
        lambda *_: SimpleNamespace(start=AsyncMock(return_value=60)),
    )
    monkeypatch.setattr(monitor_tool, "uses_completion_callback", AsyncMock(return_value=True))
    bob = SimpleNamespace(id=uuid.uuid4())
    monkeypatch.setattr(
        monitor_tool.RunConfig,
        "from_runtime",
        lambda: SimpleNamespace(origin="dashboard", github_requester=AsyncMock(return_value=bob)),
    )

    launching = asyncio.Event()
    release = asyncio.Event()
    sandbox_monitors: list[PendingMonitor] = []

    async def start(self: SandboxMonitors, monitor_id: str, **_: object) -> PendingMonitor:
        launching.set()
        await release.wait()
        started = PendingMonitor(monitor_id=monitor_id, status="running", callback=True)
        sandbox_monitors.append(started)
        return started

    monkeypatch.setattr(SandboxMonitors, "start", start)

    class Monitors:
        async def pending(self) -> list[PendingMonitor]:
            return list(sandbox_monitors)

        async def ack(self, monitor_id: str, *, seq: int, end: bool) -> None:
            return None

    start_task = asyncio.create_task(
        monitor_tool.monitor("start", "sleep 60", description="sleep", timeout=60)
    )
    await launching.wait()
    # A sync reads metadata after registration but before the monitor exists in the sandbox.
    sync_task = asyncio.create_task(
        ThreadMonitorDelivery("thread-1", dict(threads.metadata), Monitors()).sync()
    )
    await asyncio.sleep(0.05)
    release.set()

    result, running = await asyncio.gather(start_task, sync_task)

    assert result["success"] is True
    assert running is True
    assert threads.metadata["running_monitors"] == [result["monitor_id"]]
    assert threads.metadata["monitor_requesters"] == {result["monitor_id"]: str(bob.id)}


async def test_event_match_record_strips_nul_bytes_for_postgres(registry_db: None) -> None:
    match = EventMatch(
        thread_id="thread-nul",
        source="sandbox",
        delivery_id="mon-1:1",
        content="before\x00after\x00",
        run_config={"thread_id": "thread-nul"},
    )
    async with postgres.session() as session:
        assert await match.record(session) is True

    owed = await EventMatch.owed("thread-nul")
    assert [row.content for row in owed] == ["beforeafter"]
