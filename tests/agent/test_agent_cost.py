import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from langsmith import RateLimitError

from openswe import agent_cost
from openswe.threads import index
from openswe.threads.index import IndexedThread
from openswe.utils.langsmith import LangSmithLiveCalls


def _state(attempt: int) -> dict[str, Any]:
    return {"task": "agent_cost", "thread_id": "thread-1", "run_id": "run-1", "attempt": attempt}


@pytest.mark.asyncio
async def test_refresh_gives_up_when_cost_never_appears(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(agent_cost, "get_langsmith_thread_cost", AsyncMock(return_value=None))

    with caplog.at_level(logging.INFO, logger=agent_cost.__name__):
        result = await agent_cost.run_agent_cost_refresh(_state(4))

    assert result == {"status": "exhausted", "reason": "LangSmith cost unavailable"}
    assert "Agent cost refresh exhausted" in caplog.text


@pytest.mark.asyncio
async def test_live_cost_follows_the_runtimes_latest_run_and_reads_only_new_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)
    # The index still names the run before the queued follow-up; the runtime knows better.
    runtime = {"latest_run_id": "run-b", "latest_run_status": "running"}

    class Thread:
        def __init__(self, metadata: dict[str, Any]) -> None:
            self.metadata = metadata

        @property
        def latest_run_live(self) -> bool:
            return self.metadata["latest_run_status"] == "running"

    async def get(_thread_id: str) -> Thread:
        return Thread({"latest_run_id": "run-a", "latest_run_status": "running"})

    async def with_latest_run(_thread: Thread) -> Thread:
        return Thread(dict(runtime))

    updates: list[dict[str, Any]] = []
    scheduled: list[dict[str, Any]] = []
    reads: list[dict[str, Any]] = []
    calls = [(now - timedelta(minutes=10), 1.0), (now - timedelta(seconds=5), 0.25)]

    async def update(_thread_id: str, values: dict[str, Any]) -> None:
        updates.append(values)

    async def schedule(_kind: str, payload: dict[str, Any], **_kwargs: Any) -> None:
        scheduled.append(payload)

    async def read(*_args: Any, **kwargs: Any) -> LangSmithLiveCalls:
        reads.append(kwargs)
        after = kwargs["ended_after"]
        return LangSmithLiveCalls(
            traces=["trace-1"], calls=[c for c in calls if after is None or c[0] > after]
        )

    monkeypatch.setattr(agent_cost.THREADS, "get", get)
    monkeypatch.setattr(agent_cost.THREADS, "with_latest_run", with_latest_run)
    monkeypatch.setattr(agent_cost.THREADS, "update", update)
    monkeypatch.setattr(agent_cost.queue, "schedule", schedule)
    monkeypatch.setattr(agent_cost, "read_langsmith_live_calls", read)
    state = {
        "task": "agent_cost_live",
        "thread_id": "thread-1",
        "invocation_id": "inv-b",
        "run_id": "run-b",
        "poll": 0,
    }

    assert (await agent_cost.LiveRunCost.poll(state))["status"] == "polling"
    assert updates == [{"run_cost_estimate_usd:inv-b": {"usd": 1.25}}]
    second = scheduled[-1]
    assert second["settled_usd"] == 1.0
    assert second["traces"] == ["trace-1"]

    calls.append((now, 0.5))
    assert (await agent_cost.LiveRunCost.poll(second))["cost"] == pytest.approx(1.75)
    assert reads[-1]["traces"] == ["trace-1"]
    assert reads[-1]["ended_after"] is not None
    assert updates[-1] == {"run_cost_estimate_usd:inv-b": {"usd": pytest.approx(1.75)}}

    runtime["latest_run_status"] = "success"
    assert await agent_cost.LiveRunCost.poll(scheduled[-1]) == {"status": "ended"}
    assert len(scheduled) == 2


@pytest.mark.asyncio
async def test_live_cost_keeps_polling_through_sustained_rate_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Thread:
        metadata = {"latest_run_id": "run-1", "latest_run_status": "running"}
        latest_run_live = True

    async def get(_thread_id: str) -> Thread:
        return Thread()

    async def with_latest_run(thread: Thread) -> Thread:
        return thread

    updates: list[dict[str, Any]] = []
    scheduled: list[tuple[dict[str, Any], datetime]] = []
    throttled_reads = 6

    async def update(_thread_id: str, values: dict[str, Any]) -> None:
        updates.append(values)

    async def schedule(_kind: str, payload: dict[str, Any], **kwargs: Any) -> None:
        scheduled.append((payload, kwargs["due_at"]))

    async def read(*_args: Any, **_kwargs: Any) -> LangSmithLiveCalls:
        nonlocal throttled_reads
        if throttled_reads:
            throttled_reads -= 1
            request = httpx.Request("POST", "https://api.smith.langchain.com/api/v2/runs/query")
            raise RateLimitError(
                "rate limited", response=httpx.Response(429, request=request), body=None
            )
        return LangSmithLiveCalls(traces=["trace-1"], calls=[(datetime.now(UTC), 0.5)])

    monkeypatch.setattr(agent_cost.THREADS, "get", get)
    monkeypatch.setattr(agent_cost.THREADS, "with_latest_run", with_latest_run)
    monkeypatch.setattr(agent_cost.THREADS, "update", update)
    monkeypatch.setattr(agent_cost.queue, "schedule", schedule)
    monkeypatch.setattr(agent_cost, "read_langsmith_live_calls", read)
    state: dict[str, Any] = {
        "task": "agent_cost_live",
        "thread_id": "thread-1",
        "invocation_id": "inv-1",
        "run_id": "run-1",
        "poll": 0,
    }

    for _ in range(6):
        result = await agent_cost.LiveRunCost.poll(state)
        assert result["status"] == "throttled"
        state, due = scheduled[-1]
    assert state["throttled"] == 6
    assert due - datetime.now(UTC) > timedelta(seconds=250)

    assert (await agent_cost.LiveRunCost.poll(state))["status"] == "polling"
    assert updates == [{"run_cost_estimate_usd:inv-1": {"usd": 0.5}}]
    assert scheduled[-1][0]["throttled"] == 0


def test_read_run_cost_accepts_wrapped_and_bare_costs() -> None:
    assert agent_cost.read_run_cost({"usd": 1.5}) == 1.5
    assert agent_cost.read_run_cost(2) == 2.0
    assert agent_cost.read_run_cost(True) is None
    assert agent_cost.read_run_cost({"usd": "1.5"}) is None
    assert agent_cost.read_run_cost(None) is None


@pytest.mark.usefixtures("registry_db")
async def test_store_run_cost_wraps_older_costs_without_replacing_live_estimate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    thread_id = "thread-1"
    estimate_key = "run_cost_estimate_usd:live"
    newer_estimate = {"usd": 0.8}
    await index.create(
        thread_id,
        runtime="mda",
        metadata={
            "run_cost_usd:old": 0.5,
            "run_cost_estimate_usd:old": 0.3,
            estimate_key: 0.4,
            "origin": "slack",
        },
    )
    monkeypatch.setattr(agent_cost.THREADS.copies, "start", Mock())
    get_thread = agent_cost.THREADS.get

    async def get_with_live_poll(thread_id: str, *, fresh: bool = False) -> IndexedThread | None:
        snapshot = await get_thread(thread_id, fresh=fresh)
        if snapshot is not None and snapshot.metadata[estimate_key] == 0.4:
            await agent_cost.THREADS.update(thread_id, {estimate_key: newer_estimate})
        return snapshot

    monkeypatch.setattr(agent_cost.THREADS, "get", get_with_live_poll)
    payload = agent_cost._payload({"thread_id": thread_id, "run_id": "inv-new"}, 0)
    assert payload is not None

    await agent_cost._store_run_cost(payload, 1.25)

    thread = await index.get(thread_id)
    assert thread is not None
    assert thread.metadata["run_cost_usd:old"] == {"usd": 0.5}
    assert thread.metadata["run_cost_estimate_usd:old"] == {"usd": 0.3}
    assert thread.metadata[estimate_key] == newer_estimate
    assert thread.metadata["run_cost_usd:inv-new"] == {"usd": 1.25}
    assert thread.metadata["origin"] == "slack"


@pytest.mark.asyncio
async def test_store_run_cost_still_writes_when_thread_read_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        agent_cost.THREADS, "get", AsyncMock(side_effect=RuntimeError("unavailable"))
    )
    update = AsyncMock()
    monkeypatch.setattr(agent_cost.THREADS, "update", update)
    payload = agent_cost._payload({"thread_id": "thread-1", "run_id": "inv-new"}, 0)
    assert payload is not None

    await agent_cost._store_run_cost(payload, 1.25)

    update.assert_awaited_once_with("thread-1", {"run_cost_usd:inv-new": {"usd": 1.25}})
