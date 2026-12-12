"""A request that holds the event loop is logged, naming what held it."""

import asyncio
import logging
import time
from collections.abc import Mapping

import pytest
from langgraph_api.logging import set_logging_context

from openswe.utils.event_loop import watch_for_stalls
from openswe.utils.otlp_metrics import OtlpMetrics


def _hog_the_loop() -> None:
    time.sleep(1.2)


async def _serve_request() -> None:
    set_logging_context({"thread_id": "thread-1", "endpoint": "walkthrough"})
    _hog_the_loop()


async def test_a_long_stall_logs_before_and_after_it_ends(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("EVENT_LOOP_STALL_MS", "100")
    lags: list[float] = []

    def record_latencies(seconds: Mapping[str, float], *, attributes: Mapping[str, str]) -> None:
        lags.append(seconds["open_swe_event_loop_lag"])

    monkeypatch.setattr(OtlpMetrics, "record_latencies", record_latencies)
    caplog.set_level(logging.WARNING, logger="openswe.utils.event_loop")

    with watch_for_stalls():
        await asyncio.sleep(0.2)
        await asyncio.create_task(_serve_request())
        await asyncio.sleep(0.3)

    ongoing, ended = [r for r in caplog.records if r.message == "Event loop stalled"]
    assert (ongoing.stall_recovered, ended.stall_recovered) == (False, True)
    assert 1000 <= ongoing.stall_ms < ended.stall_ms
    for stall in (ongoing, ended):
        assert "_hog_the_loop" in stall.loop_stack
        assert stall.thread_id == "thread-1"
        assert stall.endpoint == "walkthrough"
    # Every ping's wait is exported, the quick ones as well as the stall.
    assert any(lag < 0.1 for lag in lags)
    assert any(lag >= ended.stall_ms / 1000 * 0.9 for lag in lags)
