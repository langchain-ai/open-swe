"""Open SWE runs on exactly one event loop per process.

Sandbox state is cached per thread in a process-global registry and reused by
later runs. Isolated queue loops hand each worker its own loop, so anything
loop-affine a run leaves in that registry is unusable from the next run's loop
and strands the thread permanently.

The same loop serves every request, so one request running seconds of plain
Python freezes all the others; ``watch_for_stalls`` logs what it was running,
and exports how long the loop took to answer each of its pings as the
``open_swe_event_loop_lag`` histogram.
A garbage collection holds the loop the same way, whatever the loop was running
when it began; ``GcPauses.watch`` logs each long one, and ``GcPauses.freeze_startup_objects``
keeps everything startup made out of every later collection;
``GcPauses.space_out_full_collections`` makes the full ones that remain rarer, and
``GC_REFREEZE_AFTER_FULL_COLLECTION`` keeps what each of those finds alive out of the next.
"""

import asyncio
import gc
import logging
import math
import os
import sys
import threading
import time
import traceback
from collections.abc import Generator, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Final

from openswe.config import ENV
from openswe.utils.otlp_metrics import OtlpMetrics

logger = logging.getLogger(__name__)

ISOLATED_LOOPS_ENV = "BG_JOB_ISOLATED_LOOPS"

# Short enough that a stall just past the threshold is still caught.
_PING_INTERVAL_SECONDS: Final = 0.1
_UNRECOVERED_REPORT_FACTOR: Final = 10
_LOG_RECORD_FIELDS: Final = frozenset(vars(logging.makeLogRecord({})))
_LAG_METRIC: Final = "open_swe_event_loop_lag"
_FULL_COLLECTION: Final = 2


def pin_single_event_loop() -> None:
    """Force the queue to run every job on the server's loop.

    Raises if the setting cannot be forced: running with isolated loops is worse
    than not booting, because it fails later as a permanently unusable thread.
    """
    requested = ENV.BG_JOB_ISOLATED_LOOPS.get_bool()
    # Covers the server reading its config after us; importing it here instead
    # would drag in a module that demands DATABASE_URI just to be loaded.
    os.environ[ISOLATED_LOOPS_ENV] = "false"

    langgraph_config = sys.modules.get("langgraph_api.config")
    if langgraph_config is None:
        return

    if not hasattr(langgraph_config, ISOLATED_LOOPS_ENV):
        msg = (
            f"langgraph_api.config has no {ISOLATED_LOOPS_ENV}. The queue's loop model "
            "changed, so Robin can no longer guarantee one event loop per process."
        )
        raise RuntimeError(msg)

    setattr(langgraph_config, ISOLATED_LOOPS_ENV, False)
    if getattr(langgraph_config, ISOLATED_LOOPS_ENV):
        msg = f"Could not force {ISOLATED_LOOPS_ENV} off"
        raise RuntimeError(msg)

    if requested:
        logger.warning(
            "%s was set; forcing it off. Open SWE requires one event loop per process.",
            ISOLATED_LOOPS_ENV,
        )


@dataclass(frozen=True, slots=True)
class _Stall:
    """What the loop was running when it first went quiet for too long."""

    stack: str
    task: str | None
    serving: Mapping[str, str | int]

    def log(self, seconds: float, *, recovered: bool) -> None:
        logger.warning(
            "Event loop stalled",
            extra={
                "stall_ms": round(seconds * 1000),
                "stall_recovered": recovered,
                "loop_stack": self.stack,
                "loop_task": self.task,
                **self.serving,
            },
        )


class StallWatchdog:
    """Pings the loop from a thread of its own and logs each stall when it ends.

    A stall that outlasts ten thresholds is also logged while it is still going on.

    Construct it on the loop's thread: that is the thread whose stack it samples.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop, threshold_seconds: float) -> None:
        self._loop = loop
        self._loop_thread = threading.get_ident()
        self._threshold = threshold_seconds
        self._logging_context = _logging_context_var()
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._watch, name="event-loop-watchdog", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stopped.set()
        self._thread.join()

    def _watch(self) -> None:
        while not self._stopped.wait(_PING_INTERVAL_SECONDS):
            answered = threading.Event()
            sent = time.monotonic()
            try:
                self._loop.call_soon_threadsafe(answered.set)
            except RuntimeError:
                logger.debug("Event loop closed; stall watchdog exiting", exc_info=True)
                return
            if answered.wait(self._threshold):
                self._record_lag(time.monotonic() - sent)
                continue
            # A ping left waiting by `stop()` itself is shutdown, not a stall.
            if self._stopped.is_set():
                continue
            # Sampled while the loop is still stuck, so the stack shows what holds it.
            stall = self._sample()
            reported = False
            while not answered.wait(self._threshold):
                if self._stopped.is_set():
                    return
                stalled = time.monotonic() - sent
                # The pod may be restarted before a stall this long ends, if it ever does.
                if not reported and stalled >= self._threshold * _UNRECOVERED_REPORT_FACTOR:
                    stall.log(stalled, recovered=False)
                    reported = True
            stalled = time.monotonic() - sent
            self._record_lag(stalled)
            stall.log(stalled, recovered=True)

    @staticmethod
    def _record_lag(seconds: float) -> None:
        """How long a ping waited for the loop, every ping and not only stalls, as a histogram."""
        OtlpMetrics.record_latencies({_LAG_METRIC: seconds}, attributes={})

    def _sample(self) -> _Stall:
        frame = sys._current_frames().get(self._loop_thread)  # noqa: SLF001
        stack = "".join(traceback.format_stack(frame)) if frame is not None else ""
        task = asyncio.current_task(self._loop)
        if task is None:
            return _Stall(stack=stack, task=None, serving={})
        coro = task.get_coro()
        name = (
            task.get_name()
            if coro is None
            else f"{task.get_name()} {getattr(coro, '__qualname__', type(coro).__qualname__)}"
        )
        serving: Mapping[str, object] | None = None
        if self._logging_context is not None:
            serving = task.get_context().get(self._logging_context)
        return _Stall(stack=stack, task=name, serving=_loggable(serving or {}))


def _logging_context_var() -> ContextVar[dict[str, object] | None] | None:
    """The server's per-request logging fields (request, thread, run, endpoint), if it runs here."""
    try:
        from langgraph_api.logging import worker_config
    except ImportError:
        logger.debug("No server logging context to attribute stalls to", exc_info=True)
        return None
    return worker_config


def _loggable(fields: Mapping[str, object]) -> dict[str, str | int]:
    return {
        key: value
        for key, value in fields.items()
        if isinstance(value, str | int) and key not in _LOG_RECORD_FIELDS
    }


@contextmanager
def watch_for_stalls() -> Iterator[None]:
    """Log every stretch the running loop goes unresponsive past ``EVENT_LOOP_STALL_MS``."""
    threshold_ms = ENV.EVENT_LOOP_STALL_MS.get_int(500)
    if threshold_ms <= 0:
        yield
        return
    watchdog = StallWatchdog(asyncio.get_running_loop(), threshold_ms / 1000)
    watchdog.start()
    try:
        yield
    finally:
        watchdog.stop()


class GcPauses:
    """Times each collection from ``gc.callbacks``; the start and stop of one come in pairs.

    With ``refreeze``, whatever a full collection leaves alive joins startup's objects in
    the permanent generation as that collection ends. A full collection then walks what
    was made since the one before it, not everything made since startup, so its pause
    stops growing with the process's age. A cycle that dies after it was frozen is
    never freed.
    """

    def __init__(self, threshold_seconds: float, *, refreeze: bool = False) -> None:
        self._threshold = threshold_seconds
        self._refreeze = refreeze
        self._started: float | None = None

    def __call__(self, phase: str, info: dict[str, int]) -> None:
        if phase == "start":
            self._started = time.perf_counter()
            return
        started, self._started = self._started, None
        if started is None:
            return
        paused = time.perf_counter() - started
        refroze = self._refreeze and info.get("generation") == _FULL_COLLECTION
        if refroze:
            # Only after a full collection is everything still tracked known to be
            # reachable. The collector reads its lists no more once it calls back.
            gc.freeze()
        if paused < self._threshold:
            return
        logger.warning(
            "Garbage collection paused the process",
            extra={
                "gc_pause_ms": round(paused * 1000),
                "gc_generation": info.get("generation"),
                "gc_collected": info.get("collected"),
                "gc_uncollectable": info.get("uncollectable"),
                "gc_frozen_objects": gc.get_freeze_count(),
                "gc_refroze": refroze,
            },
        )

    @classmethod
    @contextmanager
    def watch(cls) -> Generator[None]:
        """Log every garbage collection that lasts past ``GC_PAUSE_LOG_MS``.

        Under ``GC_REFREEZE_AFTER_FULL_COLLECTION``, also freeze what each full one leaves.
        """
        threshold_ms = ENV.GC_PAUSE_LOG_MS.get_int(200)
        refreeze = ENV.GC_REFREEZE_AFTER_FULL_COLLECTION.get_bool()
        if threshold_ms <= 0 and not refreeze:
            yield
            return
        callback = cls(threshold_ms / 1000 if threshold_ms > 0 else math.inf, refreeze=refreeze)
        gc.callbacks.append(callback)
        try:
            yield
        finally:
            gc.callbacks.remove(callback)

    @staticmethod
    def freeze_startup_objects() -> None:
        """Move everything startup made into the permanent generation.

        Modules, tool definitions and warmed caches live as long as the process, yet a
        full collection walks every one of them each time it runs, holding the loop for
        as long as that takes. Frozen objects are never collected or walked again.
        """
        # Collect first, so startup's garbage is freed rather than frozen with the rest.
        gc.collect()
        gc.freeze()
        logger.info("Froze startup objects", extra={"gc_frozen_objects": gc.get_freeze_count()})

    @staticmethod
    def space_out_full_collections() -> None:
        """Run a full collection after ``GC_FULL_COLLECTION_EVERY`` middle ones, not Python's 10.

        A full collection walks every live object to free a few thousand: its cost is the
        size of the heap, not the garbage it finds. Running them a tenth as often cuts the
        time the loop spends held by them about tenfold; cycles wait longer to be freed.
        """
        every = ENV.GC_FULL_COLLECTION_EVERY.get_int(100)
        if every <= 0:
            return
        young, middle, _ = gc.get_threshold()
        gc.set_threshold(young, middle, every)
        logger.info(
            "Spaced out full garbage collections", extra={"gc_thresholds": [young, middle, every]}
        )
