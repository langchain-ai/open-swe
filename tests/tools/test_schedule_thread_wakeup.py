import asyncio
import importlib
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid7

import pytest

from openswe.dispatch import SERVER_STREAM
from openswe.merge_queue import diagnosis
from openswe.merge_queue.dispatch import ConflictRemoval
from openswe.threads import wake_budget
from openswe.threads.oswe_thread import OsweThreadState
from openswe.users import User, UserIdentity

wakeup_tool = importlib.import_module("openswe.tools.schedule_thread_wakeup")

# Captured before the autouse stub replaces it, for the one test that needs the real wrapper.
_real_purge_best_effort = wakeup_tool._purge_expired_wakeups_best_effort


class _FakeJobs:
    def __init__(self) -> None:
        self.scheduled: list[dict[str, Any]] = []
        self.cancelled: list[dict[str, Any]] = []

    async def schedule(self, kind: str, payload: dict[str, Any], **kwargs: Any) -> Any:
        self.scheduled.append({"kind": kind, "payload": payload, **kwargs})
        return type("Job", (), {"id": f"job-{len(self.scheduled)}"})()

    async def cancel_matching(self, metadata: dict[str, Any]) -> int:
        self.cancelled.append(metadata)
        return 0


@pytest.fixture(autouse=True)
def fake_jobs(monkeypatch: pytest.MonkeyPatch) -> _FakeJobs:
    jobs = _FakeJobs()
    monkeypatch.setattr(wakeup_tool, "queue", jobs)
    return jobs


@pytest.fixture(autouse=True)
def _stub_purge(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the opportunistic purge from touching the network in every test."""

    async def _noop() -> None:
        return None

    async def _active(thread_id: str, fallback: Any) -> Any:
        return fallback

    monkeypatch.setattr(wakeup_tool, "_purge_expired_wakeups_best_effort", _noop)
    monkeypatch.setattr(wakeup_tool, "get_active_slack_thread", _active)
    monkeypatch.setattr(wakeup_tool, "get_client", lambda: _FakeClient([]))


class _FakeCrons:
    def __init__(self, crons: list[dict[str, Any]]) -> None:
        self._crons = list(crons)
        self.created: list[dict[str, Any]] = []
        self.deleted: list[str] = []
        self.search_calls: list[dict[str, Any]] = []

    async def create_for_thread(
        self, thread_id: str, assistant_id: str, **kwargs: Any
    ) -> dict[str, str]:
        cron_id = f"cron-{len(self.created) + 1}"
        self.created.append(
            {"cron_id": cron_id, "thread_id": thread_id, "assistant_id": assistant_id, **kwargs}
        )
        return {"cron_id": cron_id}

    async def search(
        self,
        *,
        metadata: dict[str, Any] | None = None,
        thread_id: str | None = None,
        limit: int = 10,
        offset: int = 0,
        **_: Any,
    ) -> list[dict[str, Any]]:
        self.search_calls.append({"metadata": metadata, "limit": limit, "offset": offset})
        items = [
            c
            for c in self._crons
            if (thread_id is None or c.get("thread_id") == thread_id)
            and (
                not metadata
                or all((c.get("metadata") or {}).get(k) == v for k, v in metadata.items())
            )
        ]
        return items[offset : offset + limit]

    async def delete(self, cron_id: str) -> None:
        self.deleted.append(cron_id)
        self._crons = [c for c in self._crons if c.get("cron_id") != cron_id]


class _FakeThreads:
    def __init__(
        self,
        messages: list[dict[str, Any]] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self.messages = list(messages or [])
        self.metadata = dict(metadata or {})
        self.updates: list[dict[str, Any]] = []

    async def get_state(self, thread_id: str) -> dict[str, Any]:
        return {"values": {"messages": self.messages}}

    async def get(self, thread_id: str) -> dict[str, Any]:
        return {"thread_id": thread_id, "metadata": self.metadata}

    async def update(self, *, thread_id: str, metadata: dict[str, Any]) -> None:
        self.updates.append({"thread_id": thread_id, "metadata": metadata})
        self.metadata.update(metadata)


class _FakeClient:
    def __init__(
        self,
        crons: list[dict[str, Any]],
        *,
        messages: list[dict[str, Any]] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self.crons = _FakeCrons(crons)
        self.threads = _FakeThreads(messages, metadata)


def _wakeup_cron(cron_id: str, end_time: datetime | None) -> dict[str, Any]:
    return {
        "cron_id": cron_id,
        "end_time": end_time.isoformat() if end_time else None,
        "metadata": {"kind": "thread_wakeup"},
    }


def _config(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "configurable": {
            "thread_id": "test-thread-123",
            "source": "slack",
            "repo": {"owner": "langchain-ai", "name": "open-swe"},
            "slack_thread": {"channel_id": "C1", "thread_ts": "1.0"},
            "github_login": "johannes117",
            "user_email": "johannes@example.com",
        }
    }
    base["configurable"].update(overrides)
    return base


async def test_cancel_thread_wakeups_removes_every_timer_only_for_that_thread(
    monkeypatch: pytest.MonkeyPatch, fake_jobs: _FakeJobs
) -> None:
    timers = [
        {**_wakeup_cron(f"worker-{index}", None), "thread_id": "worker"} for index in range(3)
    ]
    unrelated = [
        {**_wakeup_cron("host-timer", None), "thread_id": "host"},
        {"cron_id": "background", "thread_id": "worker", "metadata": {"kind": "background_tasks"}},
    ]
    client = _FakeClient([*timers, *unrelated])
    monkeypatch.setattr(wakeup_tool, "get_client", lambda: client)
    monkeypatch.setattr(wakeup_tool, "_PURGE_PAGE_SIZE", 2)

    await wakeup_tool.cancel_thread_wakeups("worker")

    assert fake_jobs.cancelled == [{"kind": "thread_wakeup", "thread_id": "worker"}]
    assert await client.crons.search() == unrelated


def _human_message_key(*messages: dict[str, str]) -> str:
    return OsweThreadState.model_validate(
        {"values": {"messages": list(messages)}}
    ).latest_human_message_key


def _input_message(message_id: str, *, kind: str, sender: str) -> dict[str, str]:
    return {
        "id": message_id,
        "type": "human",
        "content": (
            f'<input-message sender="{sender}" surface="automation" kind="{kind}">\n'
            f"{message_id}\n</input-message>"
        ),
    }


@pytest.mark.parametrize(
    ("delay_minutes", "wake_at", "error"),
    [
        (0, None, "integer from 1"),
        (43_201, None, "43200"),
        (None, None, "exactly one"),
        (10, "2030-01-01T09:00:00Z", "exactly one"),
        (None, "2030-01-01T09:00:00", "UTC offset"),
        (None, "not a timestamp", "ISO 8601"),
        (None, "2000-01-01T09:00:00Z", "next 30 days"),
        (None, "9999-12-31T23:59:59-06:00", "next 30 days"),
    ],
)
async def test_schedule_thread_wakeup_rejects_invalid_time(
    delay_minutes: int | None, wake_at: str | None, error: str, fake_jobs: _FakeJobs
) -> None:
    result = await wakeup_tool.schedule_thread_wakeup(delay_minutes, wake_at=wake_at)
    assert result["success"] is False
    assert error in result["error"]
    assert not fake_jobs.scheduled


async def test_schedule_thread_wakeup_queues_absolute_time(
    monkeypatch: pytest.MonkeyPatch, fake_jobs: _FakeJobs
) -> None:
    monkeypatch.setattr("openswe.run_config.get_config", _config)
    requested = (datetime.now(UTC) + timedelta(days=7)).replace(second=30, microsecond=0)
    expected = requested.replace(second=0) + timedelta(minutes=1)
    wake_at = (requested - timedelta(hours=6)).replace(tzinfo=None).isoformat() + "-06:00"

    result = await wakeup_tool.schedule_thread_wakeup(wake_at=wake_at)

    assert result["success"] is True
    assert result["scheduled_for"] == expected.isoformat()
    assert fake_jobs.scheduled[0]["due_at"] == expected


async def test_schedule_thread_wakeup_schedules_a_wakeup(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    async def fake_schedule_wakeup(
        *,
        thread_id: str,
        fire_time: datetime,
        prompt: str,
        configurable: dict[str, Any],
    ) -> dict[str, Any]:
        captured.update(
            {
                "thread_id": thread_id,
                "fire_time": fire_time,
                "prompt": prompt,
                "configurable": configurable,
            }
        )
        return {
            "success": True,
            "cron_id": "cron-abc",
            "scheduled_for": fire_time.isoformat(),
            "thread_id": thread_id,
        }

    monkeypatch.setattr("openswe.run_config.get_config", _config)
    monkeypatch.setattr(wakeup_tool, "_schedule_wakeup", fake_schedule_wakeup)

    result = await wakeup_tool.schedule_thread_wakeup(10, prompt="Check CI status")

    assert result["success"] is True
    assert result["cron_id"] == "cron-abc"
    assert result["thread_id"] == "test-thread-123"
    assert captured["thread_id"] == "test-thread-123"
    assert captured["prompt"] == "Check CI status"
    assert captured["configurable"]["thread_id"] == "test-thread-123"
    assert captured["configurable"]["source"] == "slack"
    assert captured["configurable"]["repo"] == {"owner": "langchain-ai", "name": "open-swe"}
    assert captured["configurable"]["slack_thread"] == {"channel_id": "C1", "thread_ts": "1.0"}
    assert captured["configurable"]["github_login"] == "johannes117"

    now = datetime.now(UTC)
    delay = (captured["fire_time"] - now).total_seconds()
    assert delay >= 600
    assert delay < 660
    assert captured["fire_time"].second == 0
    assert captured["fire_time"].microsecond == 0


async def test_new_human_message_resets_wakeup_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    human = _input_message("user-1", kind="human", sender="slack:U1")
    client = _FakeClient([], messages=[human])
    generation = _human_message_key(human)
    client.threads.metadata.update(
        {
            wake_budget.THREAD_WAKEUP_GENERATION_KEY: generation,
            wake_budget.THREAD_WAKEUP_COUNT_KEY: 10,
        }
    )
    client.threads.messages.extend(
        [
            _input_message("wakeup-10", kind="system", sender="system:thread-wakeup"),
            _input_message("user-2", kind="human", sender="slack:U1"),
        ]
    )
    monkeypatch.setattr("openswe.run_config.get_config", _config)
    monkeypatch.setattr(wakeup_tool, "get_client", lambda: client)

    result = await wakeup_tool.schedule_thread_wakeup(5)

    assert result["success"] is True
    assert client.threads.metadata[wake_budget.THREAD_WAKEUP_COUNT_KEY] == 1
    assert client.threads.metadata[wake_budget.THREAD_WAKEUP_GENERATION_KEY] != generation


async def test_system_wakeup_does_not_reset_wakeup_limit(
    monkeypatch: pytest.MonkeyPatch, fake_jobs: _FakeJobs
) -> None:
    human = _input_message("user-1", kind="human", sender="slack:U1")
    client = _FakeClient(
        [],
        messages=[
            human,
            _input_message("wakeup-10", kind="system", sender="system:thread-wakeup"),
        ],
        metadata={
            wake_budget.THREAD_WAKEUP_GENERATION_KEY: (_human_message_key(human)),
            wake_budget.THREAD_WAKEUP_COUNT_KEY: 10,
        },
    )
    monkeypatch.setattr("openswe.run_config.get_config", _config)
    monkeypatch.setattr(wakeup_tool, "get_client", lambda: client)

    result = await wakeup_tool.schedule_thread_wakeup(5)

    assert result["success"] is False
    assert not fake_jobs.scheduled


@pytest.mark.parametrize(
    ("origin", "bound", "used", "delay", "error"),
    [
        ("automation", True, 10, 5, None),
        ("automation", True, 24, 5, None),
        ("automation", True, 25, 5, "at most 25"),
        ("automation", True, 10, 60, "conflict repair deadline"),
        ("automation", False, 10, 5, "at most 10"),
        ("dashboard", True, 10, 5, "at most 10"),
    ],
)
async def test_conflict_repair_wakeup_budget(
    monkeypatch: pytest.MonkeyPatch,
    fake_jobs: _FakeJobs,
    origin: str,
    bound: bool,
    used: int,
    delay: int,
    error: str | None,
) -> None:
    now = datetime.now(UTC)
    repair = diagnosis.ConflictRepair(
        queue_id=uuid7(),
        routing_id=uuid7(),
        operator_id=uuid7(),
        request=ConflictRemoval(
            entry_id="entry",
            number=1,
            head_sha="a" * 40,
            main_sha="b" * 40,
            repository_id=1,
            enqueued_at=now - timedelta(hours=2),
            expires_at=now - timedelta(hours=1, minutes=30),
        ),
        enqueue_event_id="enqueue",
        channel_id="C1",
        recipient_id="U1",
        notice_ts="1.0",
        report_only=True,
    )
    binding = {
        "visibility": "private",
        "owner_user_id": str(repair.operator_id),
        "merge_queue_repair": repair.event_key("outcome"),
    }
    monkeypatch.setattr(
        diagnosis.THREADS, "get", AsyncMock(return_value=SimpleNamespace(metadata=binding))
    )
    job = SimpleNamespace(kind=diagnosis.REPAIR_JOB, payload=repair.model_dump(mode="json"))
    monkeypatch.setattr(diagnosis.jobs, "get", AsyncMock(return_value=job if bound else None))
    human = _input_message("user-1", kind="human", sender="user:operator")
    client = _FakeClient(
        [],
        messages=[human],
        metadata={
            wake_budget.THREAD_WAKEUP_GENERATION_KEY: _human_message_key(human),
            wake_budget.THREAD_WAKEUP_COUNT_KEY: used,
        },
    )
    monkeypatch.setattr(wakeup_tool, "get_client", lambda: client)
    monkeypatch.setattr(
        "openswe.run_config.get_config",
        lambda: _config(thread_id=repair.thread_id, source="dashboard", origin=origin),
    )

    result = await wakeup_tool.schedule_thread_wakeup(delay)

    if error is None:
        assert result["success"] is True
        assert len(fake_jobs.scheduled) == 1
        assert client.threads.metadata[wake_budget.THREAD_WAKEUP_COUNT_KEY] == used + 1
    else:
        assert result["success"] is False
        assert error in result["error"]
        assert not fake_jobs.scheduled
        assert client.threads.metadata[wake_budget.THREAD_WAKEUP_COUNT_KEY] == used


async def test_schedule_does_not_create_cron_when_budget_cannot_be_recorded(
    monkeypatch: pytest.MonkeyPatch, fake_jobs: _FakeJobs
) -> None:
    client = _FakeClient(
        [],
        messages=[_input_message("user-1", kind="human", sender="slack:U1")],
    )

    async def fail_update(*, thread_id: str, metadata: dict[str, Any]) -> None:
        raise RuntimeError("metadata unavailable")

    monkeypatch.setattr(client.threads, "update", fail_update)
    monkeypatch.setattr("openswe.run_config.get_config", _config)
    monkeypatch.setattr(wakeup_tool, "get_client", lambda: client)

    result = await wakeup_tool.schedule_thread_wakeup(5)

    assert result["success"] is False
    assert result["error"] == "Unable to record the thread wakeup limit"
    assert not fake_jobs.scheduled


async def test_parallel_schedules_share_one_wakeup_budget(
    monkeypatch: pytest.MonkeyPatch, fake_jobs: _FakeJobs
) -> None:
    human = _input_message("user-1", kind="human", sender="slack:U1")
    generation = _human_message_key(human)
    client = _FakeClient(
        [],
        messages=[human],
        metadata={
            wake_budget.THREAD_WAKEUP_GENERATION_KEY: generation,
            wake_budget.THREAD_WAKEUP_COUNT_KEY: 9,
        },
    )
    monkeypatch.setattr("openswe.run_config.get_config", _config)
    monkeypatch.setattr(wakeup_tool, "get_client", lambda: client)

    results = await asyncio.gather(
        wakeup_tool.schedule_thread_wakeup(5),
        wakeup_tool.schedule_thread_wakeup(5),
    )

    assert sum(result["success"] is True for result in results) == 1
    assert len(fake_jobs.scheduled) == 1
    assert client.threads.metadata[wake_budget.THREAD_WAKEUP_COUNT_KEY] == 10


async def test_purge_deletes_only_expired_wakeups() -> None:
    now = datetime(2026, 6, 30, 22, 0, tzinfo=UTC)
    client = _FakeClient(
        [
            _wakeup_cron("expired-1", now - timedelta(hours=1)),
            _wakeup_cron("expired-2", now - timedelta(days=1)),
            _wakeup_cron("future-1", now + timedelta(hours=1)),
            _wakeup_cron("no-end", None),
        ]
    )

    deleted = await wakeup_tool.purge_expired_wakeup_crons(client, now=now)

    assert deleted == 2
    assert client.crons.deleted == ["expired-1", "expired-2"]
    # Search is scoped to the thread_wakeup kind so other crons are never seen.
    assert client.crons.search_calls[0]["metadata"] == {"kind": "thread_wakeup"}


@pytest.mark.parametrize("lateness_seconds", [-60, 0, 90, 91, 600])
async def test_queued_wakeups_run_even_when_late(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, lateness_seconds: int
) -> None:
    started: list[dict[str, object]] = []

    class _Runs:
        async def create(
            self, thread_id: str, assistant_id: str, **kwargs: object
        ) -> dict[str, str]:
            started.append({"thread_id": thread_id, "assistant_id": assistant_id, **kwargs})
            return {"run_id": "run-1"}

    monkeypatch.setattr(wakeup_tool, "get_client", lambda: SimpleNamespace(runs=_Runs()))
    monkeypatch.setattr(wakeup_tool, "COMPLETION_WEBHOOK_URL", "https://example.com/complete")
    actor = User(
        id=UUID("00000000-0000-4000-8000-000000000001"),
        identities=[
            UserIdentity(provider="langsmith", external_id="00000000-0000-4000-8000-000000000002")
        ],
    )
    monkeypatch.setattr(User, "for_login", AsyncMock(return_value=actor))
    now = datetime.now(UTC)
    due_at = now - timedelta(seconds=lateness_seconds)
    original_input = wakeup_tool.build_run_input(
        "Check CI status",
        {"sender_id": "system:thread-wakeup", "surface": "automation", "kind": "system"},
    )
    payload = wakeup_tool._json.validate_python(
        {
            "thread_id": "t1",
            "input": original_input,
            "config": {
                "configurable": {
                    "thread_id": "t1",
                    "source": "slack",
                    "github_login": "alice",
                    "invocation_id": "wakeup-invocation",
                    "origin": "github",
                }
            },
            "metadata": {"kind": "thread_wakeup", "thread_id": "t1"},
            "expires_at": (due_at + timedelta(seconds=90)).isoformat(),
        }
    )
    with patch.object(wakeup_tool, "datetime") as clock:
        clock.now.return_value = now
        assert (
            await wakeup_tool.run_thread_wakeup(payload, job_id="job-1", due_at=due_at) == "run-1"
        )

    [run] = started
    assert run["thread_id"] == "t1"
    assert run["assistant_id"] == "agent"
    prepared = wakeup_tool._run_config.validate_python(run["config"])
    assert prepared["configurable"]["invocation_id"] == "wakeup-invocation"
    assert run["metadata"] == prepared["metadata"]
    assert prepared["metadata"].items() >= actor.billing_trace_metadata().items()
    assert prepared["metadata"]["kind"] == "thread_wakeup"
    assert prepared["metadata"]["origin"] == "github"
    assert prepared["configurable"]["source"] == "slack"
    assert run["multitask_strategy"] == "enqueue"
    assert run["webhook"] == "https://example.com/complete"
    # Old-format, in the server's stream settings, so a thread view can join it.
    assert prepared["configurable"]["__event_streaming_v2"] is False
    stream = SERVER_STREAM.run_fields()
    assert {key: run[key] for key in stream} == stream
    run_input = wakeup_tool._run_input.validate_python(run["input"])
    if lateness_seconds > 90:
        assert run_input["messages"][1:] == original_input["messages"]
        note = str(run_input["messages"][0]["content"])
        assert "running late" in note
        assert f"{lateness_seconds / 60:.1f} minutes" in note
        [warning] = caplog.records
        assert warning.levelno == logging.WARNING
        assert warning.thread_id == "t1"
        assert warning.job_id == "job-1"
        assert warning.lateness_seconds == lateness_seconds
    else:
        assert run_input == original_input
        assert caplog.records == []
    assert payload["input"] == original_input


async def test_a_wakeup_keeps_a_person_with_no_github_linked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep user_id and github_linked=False when a LangSmith-only user schedules a wakeup."""
    from openswe.run_config import RunConfig

    captured: dict[str, Any] = {}

    async def fake_schedule_wakeup(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"success": True, "cron_id": "cron-abc", "thread_id": kwargs["thread_id"]}

    config = _config(github_login=None, user_id="user-1", github_linked=False)
    monkeypatch.setattr("openswe.run_config.get_config", lambda: config)
    monkeypatch.setattr(wakeup_tool, "_schedule_wakeup", fake_schedule_wakeup)

    assert (await wakeup_tool.schedule_thread_wakeup(10))["success"] is True

    woken = RunConfig.parse(captured["configurable"])
    assert (woken.user_id, woken.github_linked, woken.github_login) == ("user-1", False, None)
