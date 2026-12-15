from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from langsmith import RateLimitError
from langsmith.utils import LangSmithError

from openswe import session_cost
from openswe.slack.records import SlackRun
from openswe.utils import langsmith as ls_utils


class _LangSmithThreads:
    def __init__(self, stats: Any) -> None:
        self._stats = stats
        self.calls: list[dict[str, Any]] = []

    async def stats(self, thread_id: str, **kwargs: Any) -> Any:
        self.calls.append({"thread_id": thread_id, **kwargs})
        return self._stats


class _LangSmithRuns:
    def __init__(
        self,
        roots: list[Any] | dict[str, list[Any]],
        nested: list[Any] | None = None,
        trace_roots: list[SimpleNamespace] | None = None,
    ) -> None:
        self._roots = roots
        self._nested = nested or []
        self._trace_roots = trace_roots or []
        self.calls: list[dict[str, Any]] = []

    async def query(self, **kwargs: Any):
        self.calls.append(kwargs)
        if not kwargs.get("is_root"):
            for run in self._nested:
                yield run
            return
        if kwargs["filter"].startswith("eq(trace_id,"):
            for root in self._trace_roots:
                yield root
            return
        field = "invocation_id" if '"invocation_id"' in kwargs["filter"] else "prepare_run_id"
        roots = self._roots.get(field, []) if isinstance(self._roots, dict) else self._roots
        for root in roots:
            yield root


class _LangSmithClient:
    def __init__(
        self,
        roots: list[Any] | dict[str, list[Any]],
        stats: Any,
        nested: list[Any] | None = None,
        trace_roots: list[SimpleNamespace] | None = None,
    ) -> None:
        self.runs = _LangSmithRuns(roots, nested, trace_roots)
        self.threads = _LangSmithThreads(stats)
        self.project = SimpleNamespace(start_time=datetime(2025, 1, 1, tzinfo=UTC))

    async def read_project(self, **kwargs: Any) -> Any:
        return self.project


async def test_live_langsmith_cost_propagates_rate_limits_for_job_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = httpx.Response(
        429, request=httpx.Request("POST", "https://api.smith.langchain.com/api/v2/runs/query")
    )
    client = _LangSmithClient([], None)
    monkeypatch.setattr(
        client.runs,
        "query",
        Mock(side_effect=RateLimitError("rate limited", response=response, body=None)),
    )
    monkeypatch.setattr(ls_utils, "_build_langsmith_client", lambda: client)
    monkeypatch.setattr(
        ls_utils, "resolve_project_id_by_name", AsyncMock(return_value="project-id")
    )

    with pytest.raises(RateLimitError):
        await ls_utils.read_langsmith_live_calls(
            "thread-1", "invocation-1", lookup_start="2026-08-18T21:59:00+00:00"
        )


async def test_langsmith_cost_requires_correlated_fresh_aggregate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root_end = datetime(2026, 8, 18, 22, 0, tzinfo=UTC)
    client = _LangSmithClient(
        [SimpleNamespace(id="trace-1", end_time=root_end)],
        SimpleNamespace(total_cost=1.234, last_end_time=root_end + timedelta(seconds=1)),
    )
    monkeypatch.setattr(ls_utils, "_build_langsmith_client", lambda: client)
    monkeypatch.setattr(
        ls_utils, "resolve_project_id_by_name", AsyncMock(return_value="project-id")
    )

    result = await ls_utils.get_langsmith_thread_cost("thread-1", "prepare-1")

    assert result is not None
    assert result.total_cost == 1.234
    assert len(client.runs.calls) == 1
    assert '"invocation_id"' in client.runs.calls[0]["filter"]
    assert client.runs.calls[0]["project_ids"] == ["project-id"]
    assert client.runs.calls[0]["selects"] == ["ID", "END_TIME"]
    assert client.runs.calls[0]["min_start_time"] == client.project.start_time
    assert client.threads.calls == [
        {
            "thread_id": "thread-1",
            "session_id": "project-id",
            "selects": ["TOTAL_COST", "LAST_END_TIME"],
        }
    ]


async def test_langsmith_cost_finds_a_send_root_that_starts_before_its_invocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A dashboard send's root starts at the click, before the invocation is stamped.
    root_end = datetime(2026, 8, 18, 22, 0, tzinfo=UTC)
    client = _LangSmithClient(
        [SimpleNamespace(id="trace-1", end_time=root_end)],
        SimpleNamespace(total_cost=1.0, last_end_time=root_end),
    )
    monkeypatch.setattr(ls_utils, "_build_langsmith_client", lambda: client)
    monkeypatch.setattr(
        ls_utils, "resolve_project_id_by_name", AsyncMock(return_value="project-id")
    )

    await ls_utils.get_langsmith_thread_cost(
        "thread-1", "invocation-1", lookup_start="2026-08-18T21:59:00.500000+00:00"
    )

    assert client.runs.calls[0]["min_start_time"] < datetime(2026, 8, 18, 21, 58, tzinfo=UTC)


async def test_cost_lookup_combines_legacy_metadata_matches(monkeypatch):
    root_end = datetime(2026, 8, 18, 22, 0, tzinfo=UTC)
    earlier = SimpleNamespace(id="trace-1", end_time=root_end)
    later = SimpleNamespace(id="trace-2", end_time=root_end + timedelta(seconds=1))
    client = _LangSmithClient(
        {"prepare_run_id": [earlier, later]},
        SimpleNamespace(total_cost=0.5, last_end_time=later.end_time),
    )
    monkeypatch.setattr(ls_utils, "_build_langsmith_client", lambda: client)
    monkeypatch.setattr(
        ls_utils, "resolve_project_id_by_name", AsyncMock(return_value="project-id")
    )
    result = await ls_utils.get_langsmith_thread_cost("thread-1", "prepare-1", run_only=True)
    assert result is not None
    assert result.total_cost == 0.5
    assert result.target_end_time == later.end_time
    assert len(client.runs.calls) == 2
    assert client.threads.calls[0]["filter"] == (
        'or(eq(trace_id, "trace-1"), eq(trace_id, "trace-2"))'
    )


async def test_langsmith_cost_waits_for_thread_stats_freshness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root_end = datetime(2026, 8, 18, 22, 0, tzinfo=UTC)
    client = _LangSmithClient(
        [SimpleNamespace(id="trace-1", end_time=root_end)],
        SimpleNamespace(total_cost=2.0, last_end_time=root_end - timedelta(seconds=1)),
    )
    monkeypatch.setattr(ls_utils, "_build_langsmith_client", lambda: client)
    monkeypatch.setattr(
        ls_utils, "resolve_project_id_by_name", AsyncMock(return_value="project-id")
    )

    assert await ls_utils.get_langsmith_thread_cost("thread-1", "prepare-1") is None


@pytest.mark.parametrize(
    ("root_thread", "stats_cost", "expected_cost"),
    [
        pytest.param("coordinator-1", 0.42, 0.42, id="nested-worker"),
        pytest.param("thread-1", 0.42, None, id="unfinished-own-root"),
        pytest.param(None, 0.42, None, id="root-not-ingested"),
        pytest.param("coordinator-1", None, None, id="nested-cost-not-available"),
    ],
)
async def test_cost_lookup_without_a_completed_tagged_root(
    monkeypatch: pytest.MonkeyPatch,
    root_thread: str | None,
    stats_cost: float | None,
    expected_cost: float | None,
) -> None:
    run_end = datetime(2026, 8, 18, 22, 0, tzinfo=UTC)
    client = _LangSmithClient(
        [],
        SimpleNamespace(total_cost=stats_cost, last_end_time=None),
        nested=[
            SimpleNamespace(trace_id="trace-1", end_time=run_end),
            SimpleNamespace(trace_id="trace-1", end_time=run_end - timedelta(seconds=5)),
        ],
        trace_roots=[SimpleNamespace(id="trace-1", thread_id=root_thread)] if root_thread else [],
    )
    monkeypatch.setattr(ls_utils, "_build_langsmith_client", lambda: client)
    monkeypatch.setattr(
        ls_utils, "resolve_project_id_by_name", AsyncMock(return_value="project-id")
    )

    result = await ls_utils.get_langsmith_thread_cost("thread-1", "invocation-1", run_only=True)

    if expected_cost is None:
        assert result is None
    else:
        assert result == ls_utils.LangSmithThreadCost(expected_cost, run_end, run_end)
        assert client.threads.calls[0]["thread_id"] == "thread-1"
        assert client.threads.calls[0]["filter"] == 'eq(trace_id, "trace-1")'


async def test_cost_lookup_records_zero_for_a_run_without_model_calls(monkeypatch):
    root_end = datetime(2026, 8, 18, 22, 0, tzinfo=UTC)
    client = _LangSmithClient(
        [SimpleNamespace(id="trace-1", end_time=root_end)],
        SimpleNamespace(total_cost=None, last_end_time=root_end),
    )
    monkeypatch.setattr(ls_utils, "_build_langsmith_client", lambda: client)
    monkeypatch.setattr(
        ls_utils, "resolve_project_id_by_name", AsyncMock(return_value="project-id")
    )

    result = await ls_utils.get_langsmith_thread_cost("thread-1", "invocation-1", run_only=True)

    assert result is not None
    assert result.total_cost == 0.0


@pytest.mark.parametrize("status", [400, 401, 403, 408, 429, 500])
async def test_cost_lookup_distinguishes_rejected_requests_from_retryable_failures(
    monkeypatch, status
):
    root_end = datetime(2026, 8, 18, 22, 0, tzinfo=UTC)
    client = _LangSmithClient([SimpleNamespace(id="trace-1", end_time=root_end)], None)
    cause = httpx.HTTPStatusError(
        "HTTP request failed",
        request=httpx.Request("GET", "https://example.test"),
        response=httpx.Response(status),
    )
    error = LangSmithError("SDK wrapped HTTP failure")
    error.__cause__ = cause
    client.threads.stats = AsyncMock(side_effect=error)
    monkeypatch.setattr(ls_utils, "_build_langsmith_client", lambda: client)
    monkeypatch.setattr(
        ls_utils, "resolve_project_id_by_name", AsyncMock(return_value="project-id")
    )

    if status in {400, 401, 403}:
        with pytest.raises(ls_utils.LangSmithCostUnavailable, match=f"HTTP {status}"):
            await ls_utils.get_langsmith_thread_cost("thread-1", "prepare-1")
    else:
        assert await ls_utils.get_langsmith_thread_cost("thread-1", "prepare-1") is None


@pytest.mark.parametrize("run_cost", [3.25, None])
async def test_refresh_updates_exact_mapped_slack_message_in_place(
    monkeypatch: pytest.MonkeyPatch,
    run_cost: float | None,
) -> None:
    mapping = SlackRun(channel_id="C1", run_id="run-1", thread_ts="1.0", message_ts="1.1")
    monkeypatch.setattr(
        session_cost, "lookup_slack_run_message_mapping", AsyncMock(return_value=mapping)
    )
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": "Done"}},
        {"type": "actions", "elements": [{"type": "button", "action_id": "approve"}]},
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": "<https://app/agents/t1|Open in Robin> • model-a • calculating cost...",
                }
            ],
        },
    ]

    async def get_cost(
        thread_id: str,
        invocation_id: str,
        *,
        run_only: bool = False,
        lookup_start: str | None = None,
    ) -> SimpleNamespace | None:
        if run_only:
            return SimpleNamespace(total_cost=run_cost) if run_cost is not None else None
        return SimpleNamespace(total_cost=12.50)

    monkeypatch.setattr(session_cost, "get_langsmith_thread_cost", get_cost)
    monkeypatch.setattr(
        session_cost,
        "fetch_slack_thread_message_by_ts",
        AsyncMock(
            return_value={
                "text": "Done <https://app/agents/t1|Open in Robin> • model-a • calculating cost...",
                "blocks": blocks,
            }
        ),
    )
    update = AsyncMock(return_value=None)
    monkeypatch.setattr(session_cost, "update_slack_message", update)

    status, reason = await session_cost._refresh_once(_state(0))

    if run_cost is None:
        assert status == "pending"
        update.assert_not_awaited()
        return
    assert (status, reason) == ("updated", "Slack footer updated")
    update.assert_awaited_once()
    args = update.await_args
    assert args is not None
    assert args.args[:2] == ("C1", "1.1")
    assert args.args[2].endswith("model-a • $3.25 ($12.50)")
    assert args.kwargs["blocks"][-1]["elements"][0]["text"].endswith("$3.25 ($12.50)")
    assert "main-agent tokens" not in args.args[2]
    assert args.kwargs["blocks"][1] == blocks[1]


class _Runs:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []

    async def create(self, thread_id: str | None, assistant_id: str, **kwargs: Any) -> None:
        self.created.append({"thread_id": thread_id, "assistant_id": assistant_id, **kwargs})


class _Client:
    def __init__(self) -> None:
        self.runs = _Runs()


def _state(attempt: int) -> dict[str, Any]:
    return {
        "task": "session_cost",
        "agent_thread_id": "thread-1",
        "run_id": "run-1",
        "prepare_run_id": "prepare-1",
        "channel_id": "C1",
        "thread_ts": "1.0",
        "attempt": attempt,
    }


async def test_refresh_stops_after_final_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    client: Any = _Client()
    monkeypatch.setattr(
        session_cost,
        "_refresh_once",
        AsyncMock(return_value=("pending", "LangSmith not ready")),
    )

    result = await session_cost.run_session_cost_refresh(_state(4), client=client)

    assert result == {"status": "exhausted", "reason": "LangSmith not ready"}
    assert client.runs.created == []
