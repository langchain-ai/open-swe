"""The process's threads, tasks and memory are logged once a minute, grouped by name."""

import asyncio
import logging
import threading

import pytest

from openswe.utils import process_stats
from openswe.utils.process_stats import ProcessStats


def test_threads_are_grouped_by_name_without_their_numbers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    used = {101: 2.0, 102: 3.0, 103: 0.5}
    monkeypatch.setattr(process_stats, "_thread_cpu_seconds", used.get)
    threads = [
        threading.Thread(name="Thread-1 (tracing_control_thread_func)"),
        threading.Thread(name="Thread-27 (tracing_control_thread_func)"),
        threading.Thread(name="event-loop-watchdog"),
    ]
    for thread, native_id in zip(threads, used, strict=True):
        monkeypatch.setattr(thread, "_native_id", native_id)
    stats = ProcessStats()

    first = stats.threads(threads)
    used[101] += 1.5
    second = stats.threads(threads)

    assert first["process_threads"] == 3
    assert first["process_thread_groups"] == {
        "Thread-N (tracing_control_thread_func)": 2,
        "event-loop-watchdog": 1,
    }
    # The first line counts what each thread used before it; later ones only the interval.
    assert first["process_thread_cpu_seconds"]["Thread-N (tracing_control_thread_func)"] == 5.0
    assert second["process_thread_cpu_seconds"] == {
        "Thread-N (tracing_control_thread_func)": 1.5,
        "event-loop-watchdog": 0.0,
    }


async def test_tasks_are_grouped_by_coroutine() -> None:
    async def waits() -> None:
        await asyncio.sleep(10)

    waiting = [asyncio.create_task(waits()) for _ in range(3)]
    try:
        fields = ProcessStats.tasks(asyncio.all_tasks())
    finally:
        for task in waiting:
            task.cancel()
        await asyncio.gather(*waiting, return_exceptions=True)

    groups = fields["process_task_groups"]
    assert isinstance(groups, dict)
    assert groups["test_tasks_are_grouped_by_coroutine.<locals>.waits"] == 3


async def test_a_line_is_logged_each_interval(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("PROCESS_STATS_INTERVAL_SECONDS", "1")
    caplog.set_level(logging.INFO, logger="openswe.utils.process_stats")

    async with ProcessStats.watch():
        await asyncio.sleep(1.2)

    (line,) = [r for r in caplog.records if r.message == "Process stats"]
    assert line.process_threads >= 1
    assert line.process_tasks >= 1
    assert line.process_allocated_blocks > 0
    assert not any(t.get_name() == "process-stats" for t in asyncio.all_tasks())


async def test_logging_is_off_at_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROCESS_STATS_INTERVAL_SECONDS", "0")

    async with ProcessStats.watch():
        assert not any(t.get_name() == "process-stats" for t in asyncio.all_tasks())
