"""Where a starting run's time goes while its tool set is built and kept.

``start_run.catalog.tool_set`` describes every tool, builds its spec, hashes the set
and keeps it, and part of that holds the event loop. Its span alone cannot say which
part is slow, whether the per-tool caches hit, or whether the time is this thread's own
work or a wait (a garbage collection, another thread holding the interpreter), so each
is measured here and tagged on that span. Counts, sizes and durations only: never a
tool's name or schema, nor who the run is for.
"""

import gc
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from time import perf_counter, thread_time
from typing import Literal

# How the set was kept: already known to this process, marked as still in use, found
# kept and recently marked, or sent to the database.
Kept = Literal["known", "marked", "found", "inserted"]


@dataclass(slots=True)
class ToolSetBuild:
    """One run start's measurements of building and keeping its tool set."""

    seconds: dict[str, float] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    kept: Kept = "known"

    def took(self, step: str, seconds: float) -> None:
        self.seconds[step] = self.seconds.get(step, 0.0) + seconds

    def counted(self, what: str, count: int) -> None:
        self.counts[what] = self.counts.get(what, 0) + count

    @contextmanager
    def step(self, name: str) -> Generator[None]:
        start = perf_counter()
        try:
            yield
        finally:
            self.took(name, perf_counter() - start)

    @contextmanager
    def blocking(self) -> Generator[None]:
        """Measure a block that never awaits, so all of its time holds the event loop.

        Wall time well past the thread's own CPU time is time spent waiting for the
        interpreter; the collection counts are the process's, whichever thread ran them.
        """
        collections = [generation["collections"] for generation in gc.get_stats()]
        cpu, start = thread_time(), perf_counter()
        try:
            yield
        finally:
            self.took("blocking", perf_counter() - start)
            self.took("blocking_cpu", thread_time() - cpu)
            for generation, stats in enumerate(gc.get_stats()):
                self.counted(f"gc_gen{generation}", stats["collections"] - collections[generation])

    def tags(self) -> dict[str, float | int | str]:
        """The measurements as span tags: steps in milliseconds, then the counts."""
        return {
            **{
                f"tool_set.{step}_ms": round(taken * 1000, 3)
                for step, taken in self.seconds.items()
            },
            **{f"tool_set.{what}": count for what, count in self.counts.items()},
            "tool_set.kept": self.kept,
        }
