"""Log what a server process holds as it ages: threads, tasks and memory, every minute.

Prod backend servers have used more CPU and memory the longer they run since the
release of 12/17 16:09 UTC. ``ProcessStats.watch`` logs, once a minute, how many
threads and asyncio tasks are alive, grouped by name, and how much CPU each group of
threads used since the last line, so a group that grows or burns more CPU over a
server's life stands out.
"""

import asyncio
import gc
import logging
import re
import sys
import threading
import time
from collections import Counter, defaultdict
from collections.abc import AsyncGenerator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from openswe.config import ENV

logger = logging.getLogger(__name__)

_TOP_GROUPS: Final = 10
# A thread's name differs only by its number between threads started by the same code.
_NUMBERS: Final = re.compile(r"\d+")
_TASKS_DIR: Final = Path("/proc/self/task")
# utime and stime, counted from the field after the parenthesized command name.
_UTIME_FIELD: Final = 11
_STIME_FIELD: Final = 12
_CLOCK_TICKS: Final = 100


def _group(name: str) -> str:
    return _NUMBERS.sub("N", name)


def _thread_cpu_seconds(native_id: int) -> float | None:
    """CPU seconds a thread has used, from Linux's per-thread stat; none elsewhere."""
    try:
        stat = (_TASKS_DIR / str(native_id) / "stat").read_text()
    except OSError:
        return None
    fields = stat.rsplit(")", 1)[-1].split()
    return (int(fields[_UTIME_FIELD]) + int(fields[_STIME_FIELD])) / _CLOCK_TICKS


def _top(counts: Mapping[str, float], digits: int = 0) -> dict[str, float]:
    ranked = sorted(counts.items(), key=lambda item: item[1], reverse=True)[:_TOP_GROUPS]
    return {name: round(value, digits) if digits else value for name, value in ranked}


@dataclass(slots=True)
class ProcessStats:
    """One line per interval; CPU is per thread group since the previous line."""

    _cpu_by_thread: dict[int, float] = field(default_factory=dict)
    _process_cpu: float = field(default_factory=time.process_time)
    _sampled_at: float = field(default_factory=time.monotonic)
    _started_at: float = field(default_factory=time.monotonic)

    def threads(self, threads: Iterable[threading.Thread]) -> dict[str, object]:
        counts: Counter[str] = Counter()
        cpu: defaultdict[str, float] = defaultdict(float)
        seen: dict[int, float] = {}
        for thread in threads:
            group = _group(thread.name)
            counts[group] += 1
            if thread.native_id is None:
                continue
            used = _thread_cpu_seconds(thread.native_id)
            if used is None:
                continue
            seen[thread.native_id] = used
            # A thread started since the last line counts all it has used.
            cpu[group] += used - self._cpu_by_thread.get(thread.native_id, 0.0)
        self._cpu_by_thread = seen
        return {
            "process_threads": sum(counts.values()),
            "process_thread_groups": _top(counts),
            "process_thread_cpu_seconds": _top(cpu, digits=3),
        }

    @staticmethod
    def tasks(tasks: Iterable[asyncio.Task[object]]) -> dict[str, object]:
        counts: Counter[str] = Counter()
        for task in tasks:
            coro = task.get_coro()
            counts[getattr(coro, "__qualname__", type(coro).__qualname__)] += 1
        return {"process_tasks": sum(counts.values()), "process_task_groups": _top(counts)}

    def process(self) -> dict[str, object]:
        now, cpu = time.monotonic(), time.process_time()
        elapsed = max(now - self._sampled_at, 1e-9)
        fields = {
            "process_uptime_seconds": round(now - self._started_at),
            "process_cpu_cores": round((cpu - self._process_cpu) / elapsed, 3),
            "process_allocated_blocks": sys.getallocatedblocks(),
            "process_gc_counts": list(gc.get_count()),
            "process_gc_collections": [stats["collections"] for stats in gc.get_stats()],
        }
        self._sampled_at, self._process_cpu = now, cpu
        return fields

    async def log(self) -> None:
        # Tasks are read on the loop, which owns them; the rest reads files, so off it.
        tasks = self.tasks(asyncio.all_tasks())
        threads = await asyncio.to_thread(self.threads, threading.enumerate())
        logger.info("Process stats", extra={**self.process(), **threads, **tasks})

    @classmethod
    @asynccontextmanager
    async def watch(cls) -> AsyncGenerator[None]:
        """Log the process's stats every ``PROCESS_STATS_INTERVAL_SECONDS``."""
        interval = ENV.PROCESS_STATS_INTERVAL_SECONDS.get_int(60)
        if interval <= 0:
            yield
            return
        stats = cls()

        async def run() -> None:
            while True:
                await asyncio.sleep(interval)
                try:
                    await stats.log()
                except Exception:
                    logger.warning("Logging process stats failed", exc_info=True)

        task = asyncio.create_task(run(), name="process-stats")
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
