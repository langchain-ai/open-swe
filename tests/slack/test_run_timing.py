import json
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from runtime_api.loop import (
    FIRST_OUTPUT_AT_KEY,
    FIRST_TEXT_AT_KEY,
    MODEL_SELECTION_KEY,
    REPLY_MODEL_ID_KEY,
)

from openswe.dashboard import ttft
from openswe.input_messages import RunMessage, human_input, system_input
from openswe.slack import run_timing
from openswe.slack.run_timing import SlackRunTimeline
from openswe.threads.index import IndexedThread, ThreadStatus
from openswe.utils.otlp_metrics import OtlpMetrics
from tests.support.models import TestModels

POSTED_TS = "1767225600.123456"  # 2026-01-01T00:00:00.123456Z
POSTED_MS = 1_767_225_600_123


def _reply(
    content: str,
    *,
    output_at: int,
    invocation: str = "inv-1",
    calls: tuple[str, ...] = (),
    **model_stamps: str,
) -> dict[str, object]:
    """One of the agent's replies, as MDA stamps it, calling ``slack_reply`` once per id."""
    return {
        "type": "ai",
        "content": content,
        "tool_calls": [{"name": "slack_reply", "args": {}, "id": call} for call in calls],
        "response_metadata": {
            FIRST_OUTPUT_AT_KEY: output_at,
            FIRST_TEXT_AT_KEY: output_at,
            "open_swe_invocation_id": invocation,
            **model_stamps,
        },
    }


def _posted(call: str, message_ts: str | None, *, images: bool = False) -> dict[str, object]:
    """``slack_reply``'s tool message: posted at ``message_ts``, or failed without one."""
    result = (
        {"success": True, "message_ts": message_ts}
        if message_ts
        else {"success": False, "error": "Message cannot be empty"}
    )
    content: object = json.dumps(result)
    if images:
        content = [{"type": "text", "text": content}, {"type": "image", "url": "x"}]
    return {"type": "tool", "name": "slack_reply", "tool_call_id": call, "content": content}


def _finished_run(
    messages: list[dict[str, object]],
    *,
    created_at: str = "2026-01-01T00:00:01+00:00",
    started_at: str = "2026-01-01T00:00:01+00:00",
    **metadata: object,
) -> dict[str, object]:
    return {
        "run_id": "run-1",
        "thread_id": "thread-1",
        "created_at": created_at,
        "run_started_at": started_at,
        "metadata": {"slack_trigger_ts": POSTED_TS, "invocation_id": "inv-1", **metadata},
        "values": {"messages": messages},
    }


def test_slack_ts_is_read_in_epoch_ms() -> None:
    assert SlackRunTimeline.ts_ms(POSTED_TS) == POSTED_MS
    assert SlackRunTimeline.ts_ms("") is None
    assert SlackRunTimeline.ts_ms("x") is None


def test_timeline_marks_first_output_and_the_first_reply_posted_in_slack() -> None:
    timeline = SlackRunTimeline(POSTED_MS, run_id="run-1")

    timeline.read(
        [
            # An earlier run's reply and post.
            _reply("Earlier", output_at=POSTED_MS - 60_000, invocation="inv-0", calls=("c0",)),
            _posted("c0", "1767225500.000000"),
            {"type": "human", "content": "<@U1> fix login"},
            # A post that failed shows nothing.
            _reply("", output_at=POSTED_MS + 4_000, calls=("c1",)),
            _posted("c1", None),
            _reply("", output_at=POSTED_MS + 6_000, calls=("c2",)),
            _posted("c2", "1767225607.623456", images=True),
            _reply("Done", output_at=POSTED_MS + 20_000, calls=("c3",)),
            _posted("c3", "1767225621.123456"),
            # Another tool's post is not a reply in the thread.
            {
                "type": "tool",
                "name": "slack_post_message",
                "tool_call_id": "c4",
                "content": json.dumps({"success": True, "message_ts": "1767225601.0"}),
            },
        ],
        invocation_id="inv-1",
    )

    assert timeline.seconds() == {"first_generation": 4.0, "first_reply": 7.5}


def test_replies_in_langchains_constructor_form_are_read() -> None:
    timeline = SlackRunTimeline(POSTED_MS, run_id="run-1")
    reply = _reply("", output_at=POSTED_MS + 2_000, calls=("c1",))
    posted = _posted("c1", "1767225603.123456")

    timeline.read(
        [
            {
                "lc": 1,
                "type": "constructor",
                "id": ["langchain", "schema", "messages", kind],
                "kwargs": body,
            }
            for kind, body in (("AIMessage", reply), ("ToolMessage", posted))
        ],
        invocation_id="inv-1",
    )

    assert timeline.seconds() == {"first_generation": 2.0, "first_reply": 3.0}


class _Recorded:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.latencies: list[tuple[dict[str, float], dict[str, str]]] = []

        def record(seconds: dict[str, float], *, attributes: dict[str, str]) -> None:
            self.latencies.append((dict(seconds), dict(attributes)))

        self.thread: dict[str, object] = {"sandbox_id": "sbx-1"}
        # The marks whose report is claimed, as ``event_claims`` keeps them.
        claimed: set[tuple[str, str, str]] = set()

        async def metadata(*_: object) -> dict[str, object]:
            return self.thread

        async def first_report(source: str, run_id: str, mark: str) -> bool:
            first = (source, run_id, mark) not in claimed
            claimed.add((source, run_id, mark))
            return first

        monkeypatch.setattr(OtlpMetrics, "record_latencies", staticmethod(record))
        monkeypatch.setattr(ttft.DashboardRunTimeline, "thread_metadata", staticmethod(metadata))
        monkeypatch.setattr(ttft.DashboardRunTimeline, "first_report", staticmethod(first_report))


async def test_run_completion_times_the_slack_message_it_started(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    recorded = _Recorded(monkeypatch)
    run = _finished_run(
        [
            _reply(
                "",
                output_at=POSTED_MS + 3_000,
                calls=("c1",),
                **{
                    REPLY_MODEL_ID_KEY: TestModels.DEFAULT,
                    MODEL_SELECTION_KEY: "explicit",
                },
            ),
            _posted("c1", "1767225605.123456"),
        ]
    )

    with caplog.at_level(logging.INFO, logger=run_timing.__name__):
        await SlackRunTimeline.settle(run)

    assert recorded.latencies == [
        (
            {"open_swe_slack_thread_first_generation": 3.0},
            {
                "source": "slack",
                "trigger": "person",
                "model": TestModels.DEFAULT.partition(":")[2],
                "model_selection": "explicit",
            },
        ),
        ({"open_swe_slack_thread_first_reply": 5.0}, {"source": "slack", "trigger": "person"}),
    ]
    (timing,) = [r for r in caplog.records if r.getMessage() == "Slack run timing"]
    assert (timing.first_generation_ms, timing.first_reply_ms) == (3_000, 5_000)  # type: ignore[attr-defined]
    assert (timing.model, timing.model_selection) == (
        TestModels.DEFAULT.partition(":")[2],
        "explicit",
    )  # type: ignore[attr-defined]


async def test_a_message_is_timed_as_its_run_replies_and_posts_and_only_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _Recorded(monkeypatch)
    # What the run's token carries of the message.
    token = {"slack_trigger_ts": POSTED_TS}
    opened = _reply("", output_at=POSTED_MS + 3_000, calls=("c1",))
    first, second = "1767225605.123456", "1767225621.123456"

    await SlackRunTimeline.replied(
        token, [opened], thread_id="thread-1", run_id="run-1", invocation_id="inv-1", first=True
    )
    for message_ts in (first, second):
        await SlackRunTimeline.posted(
            token,
            json.dumps({"success": True, "message_ts": message_ts}),
            thread_id="thread-1",
            run_id="run-1",
        )

    slack = {"source": "slack", "trigger": "person"}
    assert recorded.latencies == [
        (
            {"open_swe_slack_thread_first_generation": 3.0},
            {**slack, "model": "unknown", "model_selection": "unknown"},
        ),
        ({"open_swe_slack_thread_first_reply": 5.0}, slack),
    ]

    # The run's completion records nothing again.
    await SlackRunTimeline.settle(_finished_run([opened, _posted("c1", first)]))
    assert len(recorded.latencies) == 2


async def test_a_queued_messages_reports_label_its_latencies_as_the_run_goes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _Recorded(monkeypatch)
    # What a queued message's run token carries.
    token = {"slack_trigger_ts": POSTED_TS, "slack_queued_behind_run": True}

    await SlackRunTimeline.replied(
        token,
        [_reply("", output_at=POSTED_MS + 95_000)],
        thread_id="thread-1",
        run_id="run-1",
        invocation_id="inv-1",
        first=True,
    )
    await SlackRunTimeline.posted(
        token,
        json.dumps({"success": True, "message_ts": "1767225700.123456"}),
        thread_id="thread-1",
        run_id="run-1",
    )

    assert [labels.get("queued") for _, labels in recorded.latencies] == ["true", "true"]


async def test_a_completion_delivered_again_times_the_message_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _Recorded(monkeypatch)
    recorded.thread["slack_timed_run_ids"] = ["run-1"]

    await SlackRunTimeline.settle(
        _finished_run(
            [
                _reply("", output_at=POSTED_MS + 3_000, calls=("c1",)),
                _posted("c1", "1767225605.123456"),
            ]
        )
    )

    assert recorded.latencies == []


@pytest.mark.parametrize(
    "run",
    [
        # No Slack message started it.
        {"run_id": "run-1", "thread_id": "thread-1", "metadata": {}, "values": {}},
        # A later run that inherited the message's metadata.
        _finished_run(
            [_reply("Hi", output_at=POSTED_MS + 600_000)], created_at="2026-01-01T00:10:00+00:00"
        ),
        # A dashboard send after the Slack message started it: the dashboard times it.
        _finished_run(
            [_reply("Hi", output_at=POSTED_MS + 61_000)],
            created_at="2026-01-01T00:01:00+00:00",
            dashboard_ttft_started_at_ms=POSTED_MS + 59_000,
        ),
    ],
)
async def test_runs_no_slack_message_just_started_are_not_timed(
    monkeypatch: pytest.MonkeyPatch, run: dict[str, object]
) -> None:
    recorded = _Recorded(monkeypatch)

    await SlackRunTimeline.settle(run)

    assert recorded.latencies == []


async def test_a_push_approvals_retry_is_not_timed_as_a_first_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The approval card answered the click at once; the retry queued behind the thread's
    # work for two minutes, which is no first reply anyone waited for.
    recorded = _Recorded(monkeypatch)

    await SlackRunTimeline.settle(
        _finished_run(
            [
                _reply("", output_at=POSTED_MS + 150_000, calls=("c1",)),
                _posted("c1", "1767225752.123456"),
            ],
            workflow_push_retry=True,
        )
    )

    assert recorded.latencies == []


@pytest.mark.parametrize(
    ("message", "trigger"),
    [
        (
            human_input("Fix it", {"sender_id": "slack:U1", "surface": "slack", "kind": "human"}),
            "person",
        ),
        (
            system_input(
                "Pick a reviewer",
                {"sender_id": "system:background-event", "surface": "slack", "kind": "system"},
            ),
            "background_event",
        ),
        (
            system_input(
                "Alert", {"sender_id": "system:slack-bot-B1", "surface": "slack", "kind": "system"}
            ),
            "bot",
        ),
    ],
)
async def test_a_message_is_labelled_by_what_posted_it(
    monkeypatch: pytest.MonkeyPatch, message: RunMessage, trigger: str
) -> None:
    # A background event handed to the thread's agent is timed like a message, but
    # nobody waits on it, so a monitor of people's waits can leave it out.
    recorded = _Recorded(monkeypatch)

    await SlackRunTimeline.settle(
        _finished_run(
            [_reply("", output_at=POSTED_MS + 3_000)],
            slack_trigger=SlackRunTimeline.trigger_of({"messages": [message]}),
        )
    )

    assert recorded.latencies == [
        (
            {"open_swe_slack_thread_first_generation": 3.0},
            {
                "source": "slack",
                "trigger": trigger,
                "model": "unknown",
                "model_selection": "unknown",
            },
        )
    ]


# B is posted at 0s while the run for an earlier message A (invocation inv-0) still
# works: that run replies at 30s, then B's run, queued at once, starts at 35s and
# replies at 50s.
_QUEUED_BEHIND_A = [
    _reply("Still on A", output_at=POSTED_MS + 29_000, invocation="inv-0", calls=("a1",)),
    _posted("a1", "1767225630.123456"),
    {"type": "human", "content": "<@U1> and B?"},
    _reply("On B", output_at=POSTED_MS + 45_000, calls=("b1",)),
    _posted("b1", "1767225650.123456"),
]


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        # Without the run's invocation, output from before the run started is not its.
        {"invocation_id": None},
    ],
)
async def test_a_queued_message_is_timed_from_its_own_run_not_the_one_it_waited_for(
    monkeypatch: pytest.MonkeyPatch, metadata: dict[str, object]
) -> None:
    recorded = _Recorded(monkeypatch)
    run = _finished_run(
        _QUEUED_BEHIND_A,
        created_at="2026-01-01T00:00:00.500+00:00",
        started_at="2026-01-01T00:00:35.123+00:00",
    )
    run_metadata = run["metadata"]
    assert isinstance(run_metadata, dict)
    for key, value in metadata.items():
        if value is None:
            run_metadata.pop(key)

    await SlackRunTimeline.settle(run)

    assert {
        name: value for samples, _ in recorded.latencies for name, value in samples.items()
    } == {
        "open_swe_slack_thread_first_generation": 45.0,
        "open_swe_slack_thread_first_reply": 50.0,
    }


async def test_a_queued_messages_latencies_are_labelled_queued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _Recorded(monkeypatch)
    run = _finished_run(
        _QUEUED_BEHIND_A,
        created_at="2026-01-01T00:00:00.500+00:00",
        started_at="2026-01-01T00:00:35.123+00:00",
        slack_queued_behind_run=True,
    )

    await SlackRunTimeline.settle(run)

    assert len(recorded.latencies) == 2
    assert all(labels.get("queued") == "true" for _, labels in recorded.latencies)


def test_only_a_message_enqueued_while_its_thread_works_queues_behind_a_run() -> None:
    now = datetime.now(UTC)

    def thread(status: ThreadStatus, **metadata: str) -> IndexedThread:
        return IndexedThread(
            thread_id="thread-1",
            runtime="mda",
            metadata=dict(metadata),
            status=status,
            created_at=now,
            updated_at=now,
        )

    assert SlackRunTimeline.queues_behind(interrupts=False, thread=thread("busy"))
    # A dashboard or scheduled run leaves "pending" behind after it ends; only the
    # index's own status says the thread is still working.
    assert not SlackRunTimeline.queues_behind(
        interrupts=False, thread=thread("idle", latest_run_status="pending")
    )
    assert not SlackRunTimeline.queues_behind(interrupts=True, thread=thread("busy"))
    assert not SlackRunTimeline.queues_behind(interrupts=False, thread=thread("idle"))
    assert not SlackRunTimeline.queues_behind(interrupts=False, thread=None)


async def test_a_run_resumed_after_a_drain_keeps_its_earlier_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # It replied at 5s and 8s, drained at 20s, and its resumed attempt started at 25s.
    recorded = _Recorded(monkeypatch)
    run = _finished_run(
        [
            _reply("", output_at=POSTED_MS + 5_000, calls=("c1",)),
            _posted("c1", "1767225608.123456"),
            _reply("Done", output_at=POSTED_MS + 39_000, calls=("c2",)),
            _posted("c2", "1767225640.123456"),
        ],
        started_at="2026-01-01T00:00:25.123+00:00",
    )

    await SlackRunTimeline.settle(run)

    assert {
        name: value for samples, _ in recorded.latencies for name, value in samples.items()
    } == {
        "open_swe_slack_thread_first_generation": 5.0,
        "open_swe_slack_thread_first_reply": 8.0,
    }


async def test_slack_latencies_go_to_their_own_histograms(monkeypatch: pytest.MonkeyPatch) -> None:
    from langgraph_api import metrics_otlp

    monkeypatch.setattr(ttft.DashboardRunTimeline, "first_report", AsyncMock(return_value=True))

    recorded: list[tuple[str, float, dict[str, str]]] = []

    class Reporter:
        def record_latency(
            self, metric: object, seconds: float, *, attributes: dict[str, str]
        ) -> None:
            recorded.append((metric.name, seconds, attributes))  # type: ignore[attr-defined]

    monkeypatch.setattr(metrics_otlp, "get_otlp_metrics_reporter", Reporter)
    timeline = SlackRunTimeline(POSTED_MS, run_id="run-1")
    timeline.marks = {"first_reply": POSTED_MS + 2_500}

    await timeline.record(thread_id="thread-1")

    assert recorded == [
        ("lg_api_open_swe_slack_thread_first_reply", 2.5, {"source": "slack", "trigger": "person"})
    ]


def test_dashboard_marks_keep_the_earliest_across_reads() -> None:
    timeline = ttft.DashboardRunTimeline(POSTED_MS, run_id="run-1")

    timeline.read([_reply("Hi", output_at=POSTED_MS + 2_000)])
    timeline.read([_reply("Later", output_at=POSTED_MS + 5_000)])

    assert timeline.seconds() == {"first_generation": 2.0, "ttft": 2.0}


async def test_unreadable_invocation_metadata_is_reported_and_falls_back_to_the_start(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    recorded = _Recorded(monkeypatch)
    run = _finished_run(
        _QUEUED_BEHIND_A,
        created_at="2026-01-01T00:00:00.500+00:00",
        started_at="2026-01-01T00:00:35.123+00:00",
        prepare_run_id="inv-other",
    )

    with caplog.at_level(logging.WARNING, logger=run_timing.__name__):
        await SlackRunTimeline.settle(run)

    assert any(
        r.getMessage() == "Slack run timing found unreadable invocation metadata"
        for r in caplog.records
    )
    assert {
        name: value for samples, _ in recorded.latencies for name, value in samples.items()
    } == {
        "open_swe_slack_thread_first_generation": 45.0,
        "open_swe_slack_thread_first_reply": 50.0,
    }


async def test_a_slack_run_that_inherited_a_dashboard_sends_metadata_is_timed_as_slack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A dashboard send 30s before the message left its metadata on this run, and the
    # dashboard timing reported this run already under its own record.
    recorded = _Recorded(monkeypatch)
    recorded.thread["timed_run_ids"] = ["run-1"]
    run = _finished_run(
        [
            _reply("", output_at=POSTED_MS + 3_000, calls=("c1",)),
            _posted("c1", "1767225605.123456"),
        ],
        dashboard_ttft_started_at_ms=POSTED_MS - 30_000,
    )

    assert ttft.DashboardRunTimeline.of_run(run) is None
    await SlackRunTimeline.settle(run)

    assert {
        name: value for samples, _ in recorded.latencies for name, value in samples.items()
    } == {
        "open_swe_slack_thread_first_generation": 3.0,
        "open_swe_slack_thread_first_reply": 5.0,
    }


class _LangSmith:
    """LangSmith as the completion reaches the message's trace: stages posted, root closed."""

    def __init__(self) -> None:
        self.runs: list[dict[str, object]] = []
        self.updates: list[tuple[str, dict[str, object]]] = []

    def create_run(self, **run: object) -> None:
        self.runs.append(run)

    def update_run(self, run_id: str, **fields: object) -> None:
        self.updates.append((run_id, fields))


async def test_run_completion_adds_the_runs_stages_to_the_messages_trace_and_closes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Recorded(monkeypatch)
    client = _LangSmith()
    monkeypatch.setenv("LANGSMITH_API_KEY", "deployment-key")
    monkeypatch.setattr(ttft, "tracing_is_enabled", lambda: True)
    monkeypatch.setattr(ttft, "sync_langsmith_client", lambda *_: client)
    # LangSmith holds the root, still open.
    retrieve = AsyncMock(return_value=SimpleNamespace(end_time=None))
    monkeypatch.setattr(
        ttft,
        "async_langsmith_client",
        lambda *_: SimpleNamespace(runs=SimpleNamespace(retrieve=retrieve)),
    )
    monkeypatch.setattr(ttft, "resolve_project_id_by_name", AsyncMock(return_value="project-id"))
    trace_id = "0194a9b2-0000-7000-8000-000000000002"
    run = _finished_run(
        [
            _reply("", output_at=POSTED_MS + 183_000, calls=("c1",)),
            _posted("c1", "1767225785.123456"),
        ],
        slack_send_trace_id=trace_id,
        slack_send_dotted_order=f"20260101T000000123456Z{trace_id}",
        slack_send_project="open-swe-mda-preview-production",
        billing_bucket="user",
        kind="agent",
        # Created three minutes after the message: one the channel handed its trace to
        # is the message's run however late.
        created_at="2026-01-01T00:03:01+00:00",
        started_at="2026-01-01T00:03:01+00:00",
    )
    run["run_ended_at"] = "2026-01-01T00:03:30+00:00"

    await SlackRunTimeline.settle(run, failed=False)

    # The channel traced everything before the run was created as it ran; the completion
    # adds the run's own stages, from its creation at 00:03:01.
    assert [(span["name"], span["outputs"]) for span in client.runs] == [
        ("first_generation", {"elapsed_ms": 2_123}),
        ("first_reply", {"elapsed_ms": 2_000}),
        # Until the run started and Slack showed the working status, its late start included.
        ("time_to_run_start", {"elapsed_ms": 180_877}),
        # The person's whole wait, from posting the message, the run's late start included.
        ("time_to_first_reply", {"elapsed_ms": 185_000}),
    ]
    assert all(str(span["trace_id"]) == trace_id for span in client.runs)
    # In the project MDA opened the trace in, not the one this backend traces runs in.
    assert {span["session_name"] for span in client.runs} == {"open-swe-mda-preview-production"}
    assert all(
        span["extra"]["metadata"]  # type: ignore[index]
        == {
            "thread_id": "thread-1",
            "invocation_id": "inv-1",
            "agent_run_id": "run-1",
        }
        for span in client.runs
    )
    ((closed, fields),) = client.updates
    assert closed == trace_id
    assert fields["end_time"] == ttft.DashboardSendTrace.at(POSTED_MS - 123 + 210_000)
    assert fields["error"] is None
    assert fields["session_name"] == "open-swe-mda-preview-production"
    # The run is its own attributed root, so the message's root takes none of it on.
    assert fields["extra"] is None
    retrieve.assert_awaited_once()


async def test_a_closed_trace_is_not_closed_again(monkeypatch: pytest.MonkeyPatch) -> None:
    _Recorded(monkeypatch)
    client = _LangSmith()
    monkeypatch.setenv("LANGSMITH_API_KEY", "deployment-key")
    monkeypatch.setattr(ttft, "tracing_is_enabled", lambda: True)
    monkeypatch.setattr(ttft, "sync_langsmith_client", lambda *_: client)
    ended = SimpleNamespace(end_time="2026-01-01T00:00:30+00:00")
    monkeypatch.setattr(
        ttft,
        "async_langsmith_client",
        lambda *_: SimpleNamespace(runs=SimpleNamespace(retrieve=AsyncMock(return_value=ended))),
    )
    monkeypatch.setattr(ttft, "resolve_project_id_by_name", AsyncMock(return_value="project-id"))
    trace_id = "0194a9b2-0000-7000-8000-000000000002"

    await SlackRunTimeline.settle(
        _finished_run(
            [_reply("", output_at=POSTED_MS + 3_000)],
            slack_send_trace_id=trace_id,
            slack_send_dotted_order=f"20260101T000000123456Z{trace_id}",
        ),
        failed=False,
    )

    assert client.runs == []
    assert client.updates == []


def test_a_run_that_never_started_has_no_run_start_span() -> None:
    timeline = SlackRunTimeline(POSTED_MS, run_id="run-1")

    assert timeline.run_start_stage() == []


def test_a_run_start_before_the_message_by_slacks_clock_is_not_negative() -> None:
    timeline = SlackRunTimeline(POSTED_MS, run_id="run-1", started_at_ms=POSTED_MS - 500)

    assert timeline.run_start_stage() == [("time_to_run_start", POSTED_MS, POSTED_MS)]
