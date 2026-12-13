"""How long a Slack message takes to reach its run's first output.

Every mark is measured from when the person posted the message, by Slack's own clock
(the run's ``slack_trigger_ts``):

- ``first_generation``: the model opened its first reply, as Managed Deep Agents
  stamped it (``DashboardRunTimeline.output_marks``).
- ``first_reply``: the agent's first reply appeared in the Slack thread, by the Slack
  timestamp of the first message its ``slack_reply`` tool posted, progress or final.
  Slack shows no streamed text, so this is the first text the person sees.

The message rides in its run's token, so each mark is recorded as the run reaches it:
``first_generation`` as MDA reports the run's first reply (``model_result``), and
``first_reply`` as the backend posts it for the ``slack_reply`` operation. A run that
never ends still records what it reached. The run's completion webhook reads both back
from the run's own replies and records any mark no report did. Each goes to an OTLP
latency histogram labelled by source, once per run, as a claim per run and mark has it
(``DashboardRunTimeline.first_report``). Each message that starts a run is counted as it
arrives (``open_swe_slack_thread_sends``), so a monitor can gate on messages rather than
on runs that finished.

Each latency is labelled by what posted the message (``trigger``): a ``person``, an
allowed Slack ``bot``, a ``reaction`` that summoned Robin, or a Robin
``background_event`` handed to the thread's agent, which nobody is waiting on.
The ``first_generation`` latency also carries the model and how it was picked. A
message that queued behind a run still going in its thread is labelled ``queued``: its
run starts only once that one ends, so its wait is how long the thread was busy, not
how long Robin took to start.

When MDA's Slack channel opened a LangSmith trace for the message (``SlackSendTrace``),
the completion webhook also adds a span per stage the run went through and closes the
trace. Two spans there time the whole wait from the message: to the run's start
(``time_to_run_start``), when Trigger Server shows the agent's working status in the
thread (on MDA's ``run.started``), and to the first reply (``time_to_first_reply``).
"""

import asyncio
import json
import logging
from collections.abc import Mapping, Sequence
from datetime import timedelta
from itertools import pairwise
from typing import ClassVar, Final, Self

from runtime_api.provenance import Provenance
from runtime_api.slack import (
    SEND_DOTTED_ORDER_KEY,
    SEND_PROJECT_KEY,
    SEND_TRACE_ID_KEY,
    SlackMessageFactsRequest,
)

from openswe.config import ENV
from openswe.dashboard.ttft import DashboardRunTimeline, DashboardSendTrace, ReplyModel
from openswe.input_messages import RunInput
from openswe.invocation import resolve_invocation_id
from openswe.threads.index import IndexedThread
from openswe.threads.workflow_approval import WORKFLOW_PUSH_RETRY_KEY
from openswe.utils.otlp_metrics import OtlpMetrics

logger = logging.getLogger(__name__)

# The run metadata naming the Slack message that started the run.
TRIGGER_TS_KEY: Final = "slack_trigger_ts"
# The run metadata naming what posted that message (``SlackRunTimeline.trigger_of``).
TRIGGER_KEY: Final = "slack_trigger"
# The run metadata marking a message that queued behind a run still going in its thread.
QUEUED_KEY: Final = "slack_queued_behind_run"
# What posted a message, by its sender, as the latencies' ``trigger`` label.
_SYSTEM_TRIGGERS: Final[dict[str, str]] = {
    "system:background-event": "background_event",
    "system:slack-reaction": "reaction",
}
_BOT_SENDER_PREFIX: Final = "system:slack-bot-"
_TRIGGERS: Final = frozenset({"person", "bot", "system", *_SYSTEM_TRIGGERS.values()})
# The thread metadata naming runs whose every Slack mark was reported before claims kept them.
TIMED_RUNS_KEY: Final = "slack_timed_run_ids"
# The tool the agent answers in its Slack thread with.
REPLY_TOOL: Final = "slack_reply"
# A run created this long after the message it names inherited that metadata.
_MAX_START_DELAY: Final = timedelta(minutes=2)
_METRICS: Final[dict[str, str]] = {
    "first_generation": "open_swe_slack_thread_first_generation",
    "first_reply": "open_swe_slack_thread_first_reply",
}
_SENDS_METRIC: Final = "open_swe_slack_thread_sends"


class SlackSendTrace(DashboardSendTrace):
    """A Slack message's LangSmith trace, from its posting to the end of the run it starts.

    MDA's Slack channel opens it as the message arrives, with a span for each step its
    handler takes (``rt.slack``); the backend's answers to the handler nest under those.
    The run's completion webhook takes it up from the run's metadata, adds the run's
    stages and closes it.
    """

    NAME = "slack.send"
    TRACE_ID_KEY = SEND_TRACE_ID_KEY
    DOTTED_ORDER_KEY = SEND_DOTTED_ORDER_KEY
    _SPAN_KEYS = ("thread_id", "invocation_id")
    # The run is a root of its own that carries its attribution, so the message's root
    # takes none on as it closes; counting both would count the turn twice.
    _CLOSE_KEYS: ClassVar[frozenset[str]] = frozenset()

    @classmethod
    def project_of(cls, metadata: Mapping[str, object]) -> str:
        """The project MDA's deployment opened the trace in, which its own runs trace to."""
        project = metadata.get(SEND_PROJECT_KEY)
        return project if isinstance(project, str) and project else super().project_of(metadata)

    @classmethod
    async def project_for(cls, message: SlackMessageFactsRequest) -> str:
        """The project the message's run will trace into, for its send trace to open in:
        ``""`` for MDA's own, which is also where it goes when that can't be worked out.

        A thread's runs trace where its owner's groups route them. A message that starts a
        thread starts it for its sender, so their groups decide.
        """
        if not ENV.ROBIN_TRACE_PROJECT_GROUPS.is_set():
            return ""
        from openswe.threads.runtimes import MdaRuntime
        from openswe.threads.store import THREADS
        from openswe.users import User

        thread_id = str(message.thread_id)
        try:
            if await THREADS.get(thread_id) is not None:
                _access, project = await MdaRuntime.trace_access(thread_id)
                return project or ""
            sender = await User.for_identity("slack", message.user_id) if message.user_id else None
            return "" if sender is None else await MdaRuntime.user_routed_project(sender) or ""
        except Exception:
            logger.warning(
                "Could not work out a Slack message's trace project; tracing it by default",
                extra={"thread_id": thread_id},
                exc_info=True,
            )
            return ""


class SlackRunTimeline:
    """One Slack message's marks, read from the run it started."""

    # Each span the completion adds to the message's trace, named after the point it ends at.
    # The channel traced what came before the run was created itself, as it ran.
    _STAGES: Final[dict[str, str]] = {
        "first_generation": "first_generation",
        "first_reply": "first_reply",
    }
    # The span from the message to its run's start, when Slack shows the working status.
    RUN_START: ClassVar[str] = "time_to_run_start"
    _settling: ClassVar[set[asyncio.Task[None]]] = set()

    def __init__(
        self,
        posted_at_ms: int,
        *,
        run_id: str,
        started_at_ms: int | None = None,
        created_at_ms: int | None = None,
        trace: SlackSendTrace | None = None,
        reported: bool = True,
        trigger: str = "person",
        queued: bool = False,
    ) -> None:
        self.posted_at_ms = posted_at_ms
        self.trigger = trigger
        self.queued = queued
        # Whether the wait goes to the latency histograms (see ``of_run``).
        self.reported = reported
        self.run_id = run_id
        # Output before the run started is an earlier run's: a message sent while one
        # worked queues a run that starts only once that one ends.
        self._since_ms = max(posted_at_ms, started_at_ms or 0)
        self.started_at_ms = started_at_ms
        self.created_at_ms = created_at_ms
        self.trace = trace
        self.marks: dict[str, int] = {}
        self._model = ReplyModel()

    @staticmethod
    def ts_ms(value: object) -> int | None:
        """A Slack timestamp (``"1731600000.123456"``, epoch seconds) in epoch ms."""
        if not isinstance(value, str) or not value:
            return None
        try:
            return round(float(value) * 1000)
        except ValueError:
            return None

    @classmethod
    def of_message(cls, metadata: Mapping[str, object], *, run_id: str) -> Self | None:
        """The Slack message a run's metadata names, unmarked.

        ``None`` when it names none, or a dashboard send came after it and started the run.
        """
        posted = cls.ts_ms(metadata.get(TRIGGER_TS_KEY))
        if posted is None:
            return None
        sent = DashboardRunTimeline.epoch_ms(metadata.get(DashboardRunTimeline.RECEIVED_AT_KEY))
        if sent is not None and sent > posted:
            return None
        trigger = metadata.get(TRIGGER_KEY)
        return cls(
            posted,
            run_id=run_id,
            trigger=trigger if isinstance(trigger, str) and trigger in _TRIGGERS else "person",
            queued=metadata.get(QUEUED_KEY) is True,
        )

    @staticmethod
    def queues_behind(*, interrupts: bool, thread: IndexedThread | None) -> bool:
        """Whether a message's run waits for a run still going in its thread.

        A message that doesn't interrupt is enqueued, and its run starts only once the
        thread's current one ends; ``thread`` is read before this message's own run marks
        it busy. Only the index's own status counts: a channel's run sets it as it starts
        and the run-complete webhook settles it, while ``latest_run_status`` can still read
        "pending" long after a dashboard or scheduled run ended.
        """
        return not interrupts and thread is not None and thread.status == "busy"

    @staticmethod
    def trigger_of(run_input: RunInput) -> str:
        """What posted the message a Slack run's input ends with, for ``TRIGGER_KEY``."""
        for message in reversed(run_input["messages"]):
            provenance = Provenance.of(message)
            if provenance is None or provenance.kind == "context":
                continue
            if provenance.human:
                return "person"
            if provenance.sender.startswith(_BOT_SENDER_PREFIX):
                return "bot"
            return _SYSTEM_TRIGGERS.get(provenance.sender, "system")
        return "person"

    @classmethod
    def of_run(cls, run: Mapping[str, object]) -> Self | None:
        """The Slack message a finished run names, marked from the run's messages.

        ``None`` when no Slack message started the run (:meth:`of_message`), or the run
        was created so long after it that it inherited the metadata. A run MDA's Slack
        channel handed the message's trace to was started by it, however late.
        """
        metadata = run.get("metadata")
        run_id = run.get("run_id")
        if not isinstance(metadata, Mapping) or not isinstance(run_id, str):
            return None
        message = cls.of_message(metadata, run_id=run_id)
        if message is None:
            return None
        posted = message.posted_at_ms
        thread_id = run.get("thread_id")
        trace = SlackSendTrace.of_run(
            metadata,
            thread_id=thread_id if isinstance(thread_id, str) else None,
            started_at_ms=posted,
        )
        created = DashboardSendTrace.time_of(run.get("created_at"))
        created_at_ms = round(created.timestamp() * 1000) if created is not None else None
        if (
            trace is None
            and created_at_ms is not None
            and created_at_ms - posted > _MAX_START_DELAY.total_seconds() * 1000
        ):
            return None
        started = DashboardSendTrace.time_of(run.get("run_started_at"))
        timeline = cls(
            posted,
            run_id=run_id,
            started_at_ms=round(started.timestamp() * 1000) if started is not None else None,
            created_at_ms=created_at_ms,
            trace=trace,
            trigger=message.trigger,
            queued=message.queued,
            # A push approval's card says at once that Robin will retry the push, so
            # nobody waits on this run's first reply. Its run also queues behind
            # whatever the thread is doing, so counting it would report how long the
            # thread was busy as a slow first reply.
            reported=metadata.get(WORKFLOW_PUSH_RETRY_KEY) is not True,
        )
        values = run.get("values")
        messages = values.get("messages") if isinstance(values, Mapping) else None
        try:
            invocation_id = resolve_invocation_id(metadata)
        except ValueError:
            # Only output from after the run started is then counted as its own.
            logger.warning(
                "Slack run timing found unreadable invocation metadata",
                extra={"run_id": run_id},
                exc_info=True,
            )
            invocation_id = None
        timeline.read(messages if isinstance(messages, list) else [], invocation_id=invocation_id)
        return timeline

    @classmethod
    async def replied(
        cls,
        metadata: Mapping[str, object],
        replies: Sequence[Mapping[str, object]],
        *,
        thread_id: str,
        run_id: str,
        invocation_id: str | None,
        first: bool,
    ) -> None:
        """Record the output the run's ``first`` reply opened for the message its token
        names, as the run reports the reply rather than once it ends."""
        timeline = cls.of_message(metadata, run_id=run_id) if first else None
        if timeline is None:
            return
        timeline.read(replies, invocation_id=invocation_id)
        await timeline.record(thread_id=thread_id)

    @classmethod
    async def posted(
        cls, metadata: Mapping[str, object], content: object, *, thread_id: str, run_id: str
    ) -> None:
        """Record the reply the run's ``slack_reply`` posted for the message its token names,
        as the backend posts it rather than once the run ends."""
        timeline = cls.of_message(metadata, run_id=run_id)
        posted = cls.ts_ms(cls._reply_result(content).get("message_ts"))
        if timeline is None or posted is None or posted < timeline.posted_at_ms:
            return
        timeline.marks["first_reply"] = posted
        await timeline.record(thread_id=thread_id)

    @staticmethod
    def count_message() -> None:
        """Count a Slack message that starts a run as it arrives, whatever its run does next."""
        OtlpMetrics.count(_SENDS_METRIC, attributes={"source": "slack"})

    def read(self, messages: Sequence[object], *, invocation_id: str | None = None) -> None:
        """Mark this run's first output and its first reply in Slack.

        A run's state also holds earlier runs' replies, some posted after the message: a
        message sent while a run worked queues a run that starts once that one ends. The
        run's own replies are those stamped with its invocation, which a run resumed
        after a drain keeps; without one, output from before the run started is not its.
        """
        own = [
            message
            for message in messages
            if isinstance(message, Mapping)
            and DashboardRunTimeline.message_type(message) == "ai"
            and (invocation_id is None or self._invocation_of(message) == invocation_id)
        ]
        since = self.posted_at_ms if invocation_id is not None else self._since_ms
        opening = DashboardRunTimeline.output_marks(own, since_ms=since).get("first_generation")
        if opening is not None:
            at, model = opening
            if "first_generation" not in self.marks or at < self.marks["first_generation"]:
                self.marks["first_generation"] = at
                self._model = model
        calls = {
            call["id"]
            for message in own
            for call in self._tool_calls(message)
            if call.get("name") == REPLY_TOOL and isinstance(call.get("id"), str)
        }
        for message in messages:
            if (
                not isinstance(message, Mapping)
                or DashboardRunTimeline.message_type(message) != "tool"
                or DashboardRunTimeline.message_field(message, "name") != REPLY_TOOL
                or DashboardRunTimeline.message_field(message, "tool_call_id") not in calls
            ):
                continue
            posted = self.ts_ms(
                self._reply_result(DashboardRunTimeline.message_field(message, "content")).get(
                    "message_ts"
                )
            )
            if posted is not None and posted >= since:
                self.marks["first_reply"] = min(self.marks.get("first_reply", posted), posted)

    @staticmethod
    def _invocation_of(reply: Mapping[str, object]) -> object:
        stamps = DashboardRunTimeline.message_field(reply, "response_metadata")
        return stamps.get("open_swe_invocation_id") if isinstance(stamps, Mapping) else None

    @staticmethod
    def _tool_calls(reply: Mapping[str, object]) -> list[Mapping[str, object]]:
        calls = DashboardRunTimeline.message_field(reply, "tool_calls")
        if not isinstance(calls, list):
            return []
        return [call for call in calls if isinstance(call, Mapping)]

    def seconds(self) -> dict[str, float]:
        """Each mark the run reached, in seconds after the message."""
        return {name: (at - self.posted_at_ms) / 1000 for name, at in self.marks.items()}

    @classmethod
    def settle_in_background(cls, run: Mapping[str, object], *, failed: bool) -> None:
        """Settle a finished run's message without holding up the rest of its completion."""
        task = asyncio.create_task(cls.settle(run, failed=failed))
        cls._settling.add(task)
        task.add_done_callback(cls._settling.discard)

    @classmethod
    async def settle(cls, run: Mapping[str, object], *, failed: bool = False) -> None:
        """Time the Slack message a finished run names, and close its trace; it never raises."""
        try:
            timeline = cls.of_run(run)
        except Exception:
            logger.warning("Could not read a Slack message's run timing", exc_info=True)
            return
        thread_id = run.get("thread_id")
        if timeline is None or not isinstance(thread_id, str):
            return
        thread = await DashboardRunTimeline.thread_metadata(thread_id, timeline.run_id)
        # The run's reports may have recorded its marks as it ran, and a completion
        # delivered again recorded them and closed the trace the first time.
        if (
            thread is not None
            and timeline.marks
            and timeline.reported
            and not DashboardRunTimeline.timed_already(thread, timeline.run_id, key=TIMED_RUNS_KEY)
        ):
            await timeline.record(thread_id=thread_id)
        if timeline.trace is not None and not await timeline.trace.ended():
            try:
                timeline.trace.record_stages(
                    [
                        *timeline.stages(),
                        *timeline.run_start_stage(),
                        *timeline.first_reply_stage(),
                    ],
                    run_id=timeline.run_id,
                )
            except Exception:
                logger.warning("Failed to trace a Slack message's stages", exc_info=True)
            await timeline.trace.close(run, failed=failed)

    def run_start_stage(self) -> list[tuple[str, int, int]]:
        """The span from the message to its run's start, once the run started.

        Slack shows the agent's working status as the run starts, so this is how long the
        person waits to see their message was picked up. A message sent while another run
        worked waits for it: its run starts only once that one ends.
        """
        if self.started_at_ms is None:
            return []
        return [(self.RUN_START, self.posted_at_ms, max(self.started_at_ms, self.posted_at_ms))]

    def first_reply_stage(self) -> list[tuple[str, int, int]]:
        """The span from the message to the first reply the person saw, once there was one."""
        first_reply = self.marks.get("first_reply")
        if first_reply is None:
            return []
        return [
            (
                DashboardSendTrace.FIRST_REPLY,
                self.posted_at_ms,
                max(first_reply, self.posted_at_ms),
            )
        ]

    def stages(self) -> list[tuple[str, int, int]]:
        """Each stage the run went through, as ``(span name, began, ended)`` in epoch ms,
        from its creation on; none ends before it starts, whatever a host's clock says."""
        if self.created_at_ms is None:
            return []
        points: list[tuple[str, int]] = [("created", self.created_at_ms)]
        for name in self._STAGES:
            if name in self.marks:
                points.append((name, max(self.marks[name], points[-1][1])))
        return [
            (self._STAGES[name], began, ended) for (_, began), (name, ended) in pairwise(points)
        ]

    def labels(self) -> dict[str, str]:
        """What every latency of this message carries: ``queued`` only on one that waited
        for an earlier run, so a startup latency is everything without it."""
        return {
            "source": "slack",
            "trigger": self.trigger,
            **({"queued": "true"} if self.queued else {}),
        }

    async def record(self, *, thread_id: str) -> None:
        """Record the marks the run reached that no report recorded yet to the histograms
        and the log; never raises."""
        seconds = {
            name: value
            for name, value in self.seconds().items()
            if await DashboardRunTimeline.first_report("slack", self.run_id, name)
        }
        if not seconds:
            return
        for name, value in seconds.items():
            OtlpMetrics.record_latencies(
                {_METRICS[name]: value},
                attributes={
                    **self.labels(),
                    **(self._model.attributes() if name == "first_generation" else {}),
                },
            )
        logger.info(
            "Slack run timing",
            extra={
                "agent_thread_id": thread_id,
                "run_id": self.run_id,
                "slack_trigger": self.trigger,
                **({"slack_queued": True} if self.queued else {}),
                **self._model.attributes(),
                **{f"{name}_ms": round(value * 1000) for name, value in seconds.items()},
            },
        )

    @staticmethod
    def _reply_result(content: object) -> Mapping[str, object]:
        """What a ``slack_reply`` call returned, from its tool message's content."""
        if isinstance(content, list):
            # With images, the result is the first text block.
            content = next(
                (
                    block.get("text")
                    for block in content
                    if isinstance(block, Mapping) and block.get("type") == "text"
                ),
                None,
            )
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except ValueError:
                return {}
        if not isinstance(content, Mapping) or content.get("success") is not True:
            return {}
        return content
