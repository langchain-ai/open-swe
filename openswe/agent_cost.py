"""Deferred LangSmith cost enrichment for agent usage records."""

import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, NotRequired

from langgraph_sdk.client import LangGraphClient
from langsmith import RateLimitError
from langsmith.utils import LangSmithRateLimitError
from pydantic import TypeAdapter, ValidationError
from typing_extensions import TypedDict

from openswe.analytics.usage import (
    agent_invocation_needs_cost_refresh,
    mark_agent_invocation_cost_refresh_scheduled,
    record_agent_invocation_completion,
    record_agent_invocation_cost,
)
from openswe.invocation import resolve_invocation_id
from openswe.jobs import queue
from openswe.threads.store import THREADS
from openswe.utils.langsmith import (
    LangSmithCostUnavailable,
    get_langsmith_thread_cost,
    read_langsmith_live_calls,
)
from openswe.utils.run_usage import summarize_run_usage
from openswe.utils.thread_ops import langgraph_client

logger = logging.getLogger(__name__)

_RETRY_DELAYS_SECONDS = (15, 30, 60, 120, 240)
# One key per run: metadata updates merge top-level keys, so concurrent refreshes never race.
RUN_COST_KEY_PREFIX = "run_cost_usd:"
# What a run has cost so far while it runs, as LangSmith priced its calls; replaced in the
# dashboard by ``run_cost_usd`` once the run ends and LangSmith prices it whole.
RUN_COST_ESTIMATE_KEY_PREFIX = "run_cost_estimate_usd:"
LIVE_RUN_COST_JOB = "agent_cost_live"
# How often a live run's cost is read: often for its first ten minutes, then less, for
# six hours at most.
_LIVE_POLL_SECONDS = 20
_LIVE_SLOW_POLL_SECONDS = 60
_LIVE_FAST_POLLS = 10 * 60 // _LIVE_POLL_SECONDS
_LIVE_POLLS = _LIVE_FAST_POLLS + (6 * 60 * 60 - 10 * 60) // _LIVE_SLOW_POLL_SECONDS
# The longest a rate-limited run's cost read waits before trying again.
_LIVE_THROTTLED_POLL_SECONDS = 300
# How long after a call ends LangSmith has surely priced it.
_LIVE_SETTLE = timedelta(minutes=5)


class AgentCostRefresh(TypedDict, closed=True):
    task: Literal["agent_cost"]
    thread_id: str
    invocation_id: str
    prepare_run_id: str
    invocation_started_at: NotRequired[str]
    trace_project: NotRequired[str]
    run_id: str
    attempt: int


def _value(state: Mapping[str, Any], key: str) -> str | None:
    value = state.get(key)
    return value if isinstance(value, str) and value else None


def _payload(state: Mapping[str, Any], attempt: int) -> AgentCostRefresh | None:
    thread_id = _value(state, "thread_id")
    try:
        invocation_id = resolve_invocation_id(state)
    except ValueError:
        return None
    legacy_run_id = _value(state, "run_id")
    if invocation_id is not None and legacy_run_id is not None and invocation_id != legacy_run_id:
        return None
    invocation_id = invocation_id or legacy_run_id
    if thread_id is None or invocation_id is None:
        return None
    payload: AgentCostRefresh = {
        "task": "agent_cost",
        "thread_id": thread_id,
        "invocation_id": invocation_id,
        "prepare_run_id": invocation_id,
        "run_id": invocation_id,
        "attempt": attempt,
    }
    if started_at := _value(state, "invocation_started_at"):
        payload["invocation_started_at"] = started_at
    if project := _value(state, "trace_project"):
        payload["trace_project"] = project
    return payload


async def schedule_agent_cost_refresh(state: Mapping[str, Any], *, attempt: int = 0) -> bool:
    """Schedule one stateless, delayed cost refresh attempt."""
    if attempt < 0 or attempt >= len(_RETRY_DELAYS_SECONDS):
        return False
    payload = _payload(state, attempt)
    if payload is None:
        logger.warning(
            "Could not schedule agent cost refresh without a thread and run",
            extra={"usage_attempt": attempt},
        )
        return False
    try:
        await queue.schedule(
            "agent_cost",
            payload,
            due_at=datetime.now(UTC) + timedelta(seconds=_RETRY_DELAYS_SECONDS[attempt]),
            metadata={"kind": "agent_cost_refresh", "run_id": payload["invocation_id"]},
        )
    except Exception:  # noqa: BLE001
        logger.warning(
            "Could not schedule agent cost refresh",
            extra={"usage_run_id": payload["invocation_id"], "usage_attempt": attempt},
            exc_info=True,
        )
        return False
    return True


async def _store_run_cost(payload: AgentCostRefresh, cost: float, client: LangGraphClient) -> None:
    """Record the run's cost on its thread's metadata for the dashboard."""
    try:
        await client.threads.update(
            payload["thread_id"],
            metadata={f"{RUN_COST_KEY_PREFIX}{payload['invocation_id']}": cost},
        )
    except Exception:  # noqa: BLE001
        logger.warning(
            "Could not store run cost on thread",
            extra={"usage_run_id": payload["invocation_id"]},
            exc_info=True,
        )


async def run_agent_cost_refresh(
    state: Mapping[str, Any], *, client: LangGraphClient | None = None
) -> dict[str, Any]:
    """Store one run's cost or enqueue the next bounded attempt."""
    client = client or langgraph_client()
    raw_attempt = state.get("attempt")
    attempt = (
        raw_attempt if isinstance(raw_attempt, int) and not isinstance(raw_attempt, bool) else -1
    )
    payload = _payload(state, attempt)
    if payload is None or attempt < 0 or attempt >= len(_RETRY_DELAYS_SECONDS):
        return {"status": "unavailable", "reason": "invalid payload"}

    try:
        cost_kwargs: dict[str, Any] = {"run_only": True}
        if started_at := payload.get("invocation_started_at"):
            cost_kwargs["lookup_start"] = started_at
        if project := payload.get("trace_project"):
            cost_kwargs["project_name"] = project
        snapshot = await get_langsmith_thread_cost(
            payload["thread_id"], payload["invocation_id"], **cost_kwargs
        )
    except LangSmithCostUnavailable as exc:
        logger.info(
            "Agent cost refresh unavailable",
            extra={
                "usage_run_id": payload["invocation_id"],
                "usage_attempt": attempt,
                "usage_reason": str(exc),
            },
        )
        return {"status": "unavailable", "reason": str(exc)}
    except Exception:  # noqa: BLE001
        logger.warning(
            "Agent cost refresh attempt failed",
            extra={"usage_run_id": payload["invocation_id"], "usage_attempt": attempt},
            exc_info=True,
        )
        snapshot = None
    if snapshot is not None:
        try:
            await record_agent_invocation_cost(
                invocation_id=payload["invocation_id"], cost_usd=snapshot.total_cost
            )
        except Exception:  # noqa: BLE001
            logger.warning(
                "Could not persist agent run cost",
                extra={"usage_run_id": payload["invocation_id"], "usage_attempt": attempt},
                exc_info=True,
            )
            snapshot = None
        else:
            await _store_run_cost(payload, snapshot.total_cost, client)
            return {"status": "updated"}

    next_attempt = attempt + 1
    if next_attempt >= len(_RETRY_DELAYS_SECONDS):
        logger.info(
            "Agent cost refresh exhausted",
            extra={"usage_run_id": payload["invocation_id"], "usage_attempt": attempt},
        )
        return {"status": "exhausted", "reason": "LangSmith cost unavailable"}
    scheduled = await schedule_agent_cost_refresh(state, attempt=next_attempt)
    return {
        "status": "retry_scheduled" if scheduled else "unavailable",
        "reason": "LangSmith cost unavailable",
        "attempt": next_attempt,
    }


async def finalize_agent_invocation_usage(
    *,
    invocation_id: str,
    thread_id: str,
    invocation_started_at: str | None = None,
    trace_project: str | None = None,
    state: dict[str, Any] | None,
    status: str = "success",
    failure_code: str | None = None,
) -> None:
    """Persist terminal invocation usage and schedule deferred cost enrichment."""
    try:
        recorded = await record_agent_invocation_completion(
            invocation_id=invocation_id,
            thread_id=thread_id,
            status=status,
            failure_code=failure_code,
            usage=summarize_run_usage(state, invocation_id=invocation_id),
        )
        if not recorded and not await agent_invocation_needs_cost_refresh(
            invocation_id=invocation_id
        ):
            return
        scheduled = await schedule_agent_cost_refresh(
            {
                "thread_id": thread_id,
                "invocation_id": invocation_id,
                **({"trace_project": trace_project} if trace_project else {}),
                **(
                    {"invocation_started_at": invocation_started_at}
                    if invocation_started_at
                    else {}
                ),
            }
        )
        if scheduled:
            await mark_agent_invocation_cost_refresh_scheduled(invocation_id=invocation_id)
    except Exception:  # noqa: BLE001
        logger.warning(
            "Failed to record completed agent invocation usage",
            extra={"usage_invocation_id": invocation_id, "usage_thread_id": thread_id},
            exc_info=True,
        )


class LiveRunCostPoll(TypedDict, closed=True):
    task: Literal["agent_cost_live"]
    thread_id: str
    invocation_id: str
    run_id: str
    invocation_started_at: NotRequired[str]
    poll: int
    # The run's traces in LangSmith, once found.
    traces: NotRequired[list[str]]
    # What the run's calls that ended by ``settled_until`` cost, which polls don't read again.
    settled_usd: NotRequired[float]
    settled_until: NotRequired[str]
    # The cost last stored, so an unchanged one isn't written again.
    reported_usd: NotRequired[float]
    # Reads LangSmith rate-limited in a row, which space the next one out.
    throttled: NotRequired[int]


class LiveRunCost:
    """Keeps a running agent run's cost current in its thread's metadata.

    LangSmith prices each model call as its trace lands, but the run's own cost is read
    only once the run ends (``run_agent_cost_refresh``). While the run is its thread's
    latest and still live, as the runtime reports it, this reads what LangSmith priced
    of it so far, for the dashboard to show until the final cost replaces it. Each poll
    reads only the calls that ended in the last few minutes: those that ended before
    are carried as one settled total, since LangSmith takes seconds to price a call.
    """

    @staticmethod
    async def start(
        thread_id: str, invocation_id: str, run_id: str, invocation_started_at: str | None
    ) -> None:
        payload: LiveRunCostPoll = {
            "task": "agent_cost_live",
            "thread_id": thread_id,
            "invocation_id": invocation_id,
            "run_id": run_id,
            "poll": 0,
        }
        if invocation_started_at:
            payload["invocation_started_at"] = invocation_started_at
        await LiveRunCost._schedule(payload)

    @staticmethod
    async def _schedule(payload: LiveRunCostPoll) -> None:
        seconds = (
            _LIVE_POLL_SECONDS if payload["poll"] < _LIVE_FAST_POLLS else _LIVE_SLOW_POLL_SECONDS
        )
        if throttled := payload.get("throttled", 0):
            seconds = min(seconds * 2**throttled, _LIVE_THROTTLED_POLL_SECONDS)
        try:
            await queue.schedule(
                LIVE_RUN_COST_JOB,
                _LIVE_POLL.dump_python(payload, mode="json"),
                due_at=datetime.now(UTC) + timedelta(seconds=seconds),
                metadata={"kind": "agent_cost_live", "run_id": payload["invocation_id"]},
            )
        except Exception:  # noqa: BLE001
            logger.warning(
                "Could not schedule a live run cost read",
                extra={"usage_run_id": payload["invocation_id"]},
                exc_info=True,
            )

    @staticmethod
    async def poll(state: Mapping[str, Any]) -> dict[str, Any]:
        """Store what LangSmith priced of the run so far, and read again soon while it runs."""
        try:
            payload = _LIVE_POLL.validate_python(state)
        except ValidationError:
            return {"status": "invalid payload"}
        indexed = await THREADS.get(payload["thread_id"])
        thread = await THREADS.with_latest_run(indexed) if indexed is not None else None
        if (
            thread is None
            or thread.metadata.get("latest_run_id") != payload["run_id"]
            or not thread.latest_run_live
        ):
            return {"status": "ended"}
        settled_until = payload.get("settled_until")
        try:
            read = await read_langsmith_live_calls(
                payload["thread_id"],
                payload["invocation_id"],
                lookup_start=payload.get("invocation_started_at"),
                traces=payload.get("traces", []),
                ended_after=datetime.fromisoformat(settled_until) if settled_until else None,
            )
        except RateLimitError, LangSmithRateLimitError:
            # The poll schedules its own later read: the queue's retries end after a few,
            # and the run's estimate would stop until it ended.
            logger.info(
                "LangSmith rate-limited a live run cost read",
                extra={"usage_run_id": payload["invocation_id"]},
            )
            if payload["poll"] + 1 >= _LIVE_POLLS:
                return {"status": "stopped", "cost": None}
            throttled = payload.get("throttled", 0) + 1
            await LiveRunCost._schedule(
                {**payload, "poll": payload["poll"] + 1, "throttled": throttled}
            )
            return {"status": "throttled", "cost": None}
        payload["throttled"] = 0
        cost = None
        if read is not None:
            settled = payload.get("settled_usd", 0.0)
            cost = settled + sum(call_cost for _, call_cost in read.calls)
            if cost != payload.get("reported_usd"):
                await THREADS.update(
                    payload["thread_id"],
                    {f"{RUN_COST_ESTIMATE_KEY_PREFIX}{payload['invocation_id']}": cost},
                )
            # A call LangSmith prices takes seconds to land; one ended this long ago has.
            cutoff = datetime.now(UTC) - _LIVE_SETTLE
            payload["traces"] = read.traces
            payload["settled_usd"] = settled + sum(
                call_cost for ended, call_cost in read.calls if ended <= cutoff
            )
            payload["settled_until"] = cutoff.isoformat()
            payload["reported_usd"] = cost
        if payload["poll"] + 1 >= _LIVE_POLLS:
            return {"status": "stopped", "cost": cost}
        await LiveRunCost._schedule({**payload, "poll": payload["poll"] + 1})
        return {"status": "polling", "cost": cost}


_LIVE_POLL = TypeAdapter(LiveRunCostPoll)
