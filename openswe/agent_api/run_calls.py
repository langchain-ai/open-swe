"""The calls an Open SWE run on MDA makes on the backend, each answered from the
run's token and the request alone, on whichever replica it lands.

MDA keeps the model loop, its checkpoints, every tool call, and the middleware around
them; the backend answers the typed API both sides import (``runtime_api``):

- ``prepare`` readies the run's turn: its prompt and model, from what the token
  says starting the run decided (``RunSettings``), without reaching the sandbox MDA keeps.
  It binds the thread to the sandbox MDA opened before it, or leaves that to ``bind_sandbox``
  where MDA opens the sandbox behind the preparation and the run's first model call.
  What the turn's start records (the thread's model and usage) is
  the ``run_started`` report, off the run's path
- the inbox and skills, and the named calls MDA's middleware makes around a model call
  (``model_choice``, ``reply_on_behalf``), to move its Slack conversation (``slack_move``, ``slack_moved``),
  and at the run's end (``run_ended``, or ``model_failed`` when a model call fails it,
  ``step_limit_reached``, ``settle_review_check``, ``finish_scout_plan``)
- the reports of each reply and tool call, which arrive with those notices in ordered
  batches (``reports``) and are recorded once per key
- the work of the run's tools (``operation``, ``check_shell``), and the sandbox MDA
  keeps

None of the run's tool calls is a tool call here: no tools node, no tool-call
middleware. A call made from inside a subagent names the namespace of its ``task``
calls, so its tool calls and replies land under the subagent.
"""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from functools import partial
from typing import Final, cast
from uuid import UUID

from langchain.agents.middleware.types import (
    AgentMiddleware,
    AgentState,
    ModelRequest,
    ModelResponse,
)
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    ToolMessage,
    messages_from_dict,
)
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langgraph.runtime import Runtime
from pydantic import BaseModel, JsonValue, TypeAdapter, ValidationError
from runtime_api.catalog import JOINED_TASK_CONTEXT
from runtime_api.endpoint import Handlers
from runtime_api.loop import (
    BIND_SANDBOX,
    BROWSER,
    FINISH_SCOUT_PLAN,
    GATEWAY_CREDENTIAL,
    INBOX,
    INBOX_RECEIVED,
    MODEL_FAILED,
    MODEL_RESULT,
    MODEL_ROUTE_KEY,
    MODEL_SWITCH_KEY,
    PREPARE,
    REPLY_MODEL_ID_KEY,
    REPLY_ON_BEHALF,
    RUN_ENDED,
    RUN_STARTED,
    SANDBOX_UNREACHABLE,
    SETTLE_REVIEW_CHECK,
    STEP_LIMIT_REACHED,
    TOOL_RESULT,
    TOOL_STARTED,
    BindSandbox,
    BrowserReport,
    Done,
    GatewayCredential,
    Inbox,
    InboxItems,
    InboxRead,
    InboxReceipt,
    ModelFailed,
    ModelResult,
    Prepare,
    Prepared,
    ReplyOnBehalf,
    RunEnded,
    RunStarted,
    SandboxBound,
    SandboxGone,
    ScoutPlanEnd,
    ToolCallReport,
    ToolResultReport,
)
from runtime_api.model_errors import LAST_MODEL_ERROR_KEY, model_failure_kind
from runtime_api.operations import (
    CHECK_SHELL,
    OPERATION,
    OperationResult,
    RunOperation,
    RunRequest,
    ShellCheck,
    ShellVerdict,
)
from runtime_api.provenance import Provenance
from runtime_api.reports import REPORTED, REPORTS, Reports, ReportsTaken
from runtime_api.skills import SKILLS, RunSkills, SkillsRequest
from runtime_api.slack import (
    AUTOMATIC_TURN,
    SLACK_MOVE,
    SLACK_MOVED,
    SlackMoved,
    SlackMovePlan,
    SlackMoveRequest,
    SlackMoveResult,
)
from runtime_api.team_review import (
    TEAM_REVIEW_ASSIGNMENTS,
    TEAM_REVIEW_PUBLICATION,
    TeamReviewAssignments,
    TeamReviewPublication,
)
from runtime_api.tool_search import (
    LATE_TOOLS,
    RESOLVE,
    TOOL_SET,
    TOOL_SPECS,
    KeptTools,
    LateTools,
    ResolvedTool,
    ToolLookup,
    ToolNames,
    ToolSpecs,
)

from openswe.agent_api.caller_trace import traced_under
from openswe.agent_api.connections import SENDER_USER_KEY
from openswe.agent_api.operations import Operation
from openswe.agent_api.report_receipts import (
    Claim,
    Claimed,
    Recorded,
    Recording,
    ReportReceipts,
)
from openswe.agent_api.run_catalog import RunCatalog
from openswe.agent_api.run_kinds import RunKind
from openswe.agent_api.run_sandbox import RunSandbox
from openswe.agent_api.run_state import (
    as_list,
    as_messages,
    call_state,
    decode_state,
    dump_messages,
    jsonable,
    run_hooks,
)
from openswe.agent_api.runs import in_graph_context, run_config
from openswe.agent_api.shell_guards import ShellGuards
from openswe.agent_api.tokens import RemoteRun
from openswe.agent_api.tool_sets import ToolSet, ToolSetNotKeptError
from openswe.agent_cost import LiveRunCost
from openswe.analytics.segment_activity import SegmentActivity
from openswe.dashboard.langsmith_oauth import LangSmithModelAccess
from openswe.dashboard.ttft import DashboardRunTimeline
from openswe.execution import ExecutionProfile
from openswe.mcp.runtime import MCPTools
from openswe.middleware.notify_step_limit import notify_step_limit
from openswe.middleware.plugin_chat import PluginChatTools
from openswe.middleware.record_run_usage import RecordRunUsageMiddleware
from openswe.middleware.settle_review_check import settle_review_check
from openswe.middleware.stale_execution import StaleExecutionReporter
from openswe.middleware.task_coordination import TaskCoordinationMiddleware
from openswe.review.model_access import BlockedReview
from openswe.review_scout.graph import finish_scout_plan
from openswe.run_config import RunConfig
from openswe.sandboxes.browsers import ThreadBrowser
from openswe.sandboxes.errors import SandboxUnreachableError
from openswe.sandboxes.lifecycle import take_stale_boot
from openswe.sandboxes.tool_runtime import ToolSurface
from openswe.schedules.delivery_outcomes import AutomationRunDelivery
from openswe.server import AgentMcpCatalog, code_name, integration_tools
from openswe.slack.blocks import block_payload, section
from openswe.slack.channel_moves import prepare_channel_move, record_channel_move
from openswe.slack.human_first import SlackHumanFirst
from openswe.slack.run_timing import REPLY_TOOL, SlackRunTimeline
from openswe.slack.tools.reply import send_slack_reply
from openswe.threads.attachments import InlineImage, PendingAttachment
from openswe.threads.identity import ThreadIdentity
from openswe.threads.inbox import ThreadInbox
from openswe.threads.interjections import RunInterjections
from openswe.threads.read_state import THREAD_READ_STATES
from openswe.threads.store import THREADS
from openswe.threads.subagents import ThreadSubagents
from openswe.trace_metadata import RunOrigin
from openswe.users.models import User
from openswe.utils.model_usage_metrics import ModelUsageMetrics
from openswe.utils.thread_reads import shared_thread_reads

logger = logging.getLogger(__name__)

_MODEL_OBSERVERS: Final = (RecordRunUsageMiddleware,)
_json_object = TypeAdapter(dict[str, JsonValue])
_json_list = TypeAdapter(list[JsonValue])
# Operations that can make the run's thread a task's coordinator mid-run, after its catalog
# was planned without the task: their answer hands the run the task's context.
_JOINS_TASK: Final = frozenset({"manage_baby_sit"})


class _CarriedEvents(BaseModel):
    event_match_ids: list[UUID] = []


def _carried_events(config: RunnableConfig) -> list[UUID]:
    """The event matches and task messages the run was started with as its input."""
    try:
        return _CarriedEvents.model_validate(config.get("metadata") or {}).event_match_ids
    except ValidationError:
        logger.warning("Ignoring a run's malformed event ids", exc_info=True)
        return []


def _observed_request(state: Mapping[str, object], runtime: Runtime) -> ModelRequest:
    """The call MDA made, as the observers of its response read it."""
    return ModelRequest(
        model=FakeListChatModel(responses=[""]),
        messages=as_list(state.get("messages")),
        state=cast(AgentState, dict(state)),
        runtime=runtime,
        tools=[],
        model_settings={},
    )


def _chain(
    middleware: Sequence[AgentMiddleware],
    terminal: Callable[[ModelRequest], Awaitable[ModelResponse]],
) -> Callable[[ModelRequest], Awaitable[ModelResponse]]:
    """``middleware`` around ``terminal``, the first outermost, as a graph composes them."""
    handler = terminal
    for m in reversed(middleware):
        handler = partial(_wrap, m, handler)
    return handler


async def _wrap(
    middleware: AgentMiddleware,
    handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    request: ModelRequest,
) -> ModelResponse:
    result = await middleware.awrap_model_call(request, handler)
    if isinstance(result, ModelResponse):
        return result
    if isinstance(result, AIMessage):
        return ModelResponse(result=[result])
    # An ExtendedModelResponse carries the response alongside a state command.
    model_response = getattr(result, "model_response", None)
    if isinstance(model_response, ModelResponse):
        return model_response
    raise TypeError(f"{type(middleware).__name__} returned no model response")


class TokenRun:
    """One call of an MDA run, answered from its token and the request alone.

    The run's ``RunKind`` builds what the call needs.
    """

    def __init__(self, kind: RunKind, run: RemoteRun, run_id: str | None) -> None:
        self.kind = kind
        self.run = run
        self.run_id = run_id
        self.config = self._config()
        self._inbox = ThreadInbox(
            run.thread_id,
            background_requester_id=RunConfig.from_config(self.config).background_requester_id,
            requester_id=run.settings.agent.profile_user_id if run.settings.agent else None,
        )
        self.activity = SegmentActivity(run)

    @classmethod
    async def answer(
        cls, kind: RunKind, run: RemoteRun, endpoint: str, raw: JsonValue
    ) -> JsonValue:
        """Answer one call the MDA run makes (``runtime_api``)."""
        raw_id = raw.get("run_id") if isinstance(raw, Mapping) else None
        digest = run.settings.execution
        # A report batch answers each of its reports inside this call, already bound to the profile.
        execution = ExecutionProfile.current() if digest else None
        if digest and (execution is None or execution.digest() != digest):
            execution = await ExecutionProfile.kept(digest)
        with ExecutionProfile.bind(execution):
            call = cls(kind, run, raw_id if isinstance(raw_id, str) else None)
            if endpoint != PREPARE.name:
                return await CALLS.dispatch(endpoint, call, raw)
            async with shared_thread_reads():
                return await CALLS.dispatch(endpoint, call, raw)

    def _config(self, invocation_id: str | None = None) -> RunnableConfig:
        """The run's config, as invocation ``invocation_id`` when given: a report a later run
        on the thread sends belongs to the run that made it."""
        config = run_config(self.run)
        configurable = dict(config.get("configurable") or {})
        if self.run_id:
            # Reports key the run by it; never the tracer's run id.
            configurable["run_id"] = self.run_id
        if invocation_id is not None and configurable.get("invocation_id") != invocation_id:
            # Usage keys an invocation by it; when that one started is not this token's.
            configurable.pop("prepare_run_id", None)
            configurable.pop("invocation_started_at", None)
            configurable["invocation_id"] = invocation_id
        return {**config, "configurable": configurable}

    @property
    def _sandbox(self) -> RunSandbox:
        return RunSandbox(self.config, reviews=self.kind.reviews)

    async def _ready(self, _runtime: Runtime) -> None:
        await self.kind.credentials(self.config)

    async def in_run[T](self, name: str, work: Callable[[], Awaitable[T]]) -> T:
        """``work`` as this run, with its credentials ready in this process."""

        async def run(runtime: Runtime) -> T:
            await self._ready(runtime)
            return await work()

        return await in_graph_context({**self.config, "run_name": name}, run)

    async def skills(self, request: SkillsRequest) -> RunSkills:
        """The skill repositories this run mounts."""

        async def listed() -> RunSkills:
            return await (await self.kind.skills(self.config)).listed()

        return await in_graph_context(
            {**self.config, "run_name": "skills"}, lambda _runtime: listed()
        )

    async def inbox(self, request: InboxRead) -> Inbox:
        if request.spec is None:
            return Inbox()
        await self._inbox.receive(request.received.queued, request.received.events)
        taken = await self._inbox.read(request.spec)
        return Inbox(
            messages=dump_messages(as_messages(taken.messages)),
            items=InboxItems(queued=taken.queued, events=taken.events),
        )

    async def inbox_received(self, request: InboxReceipt) -> Done:
        await self._inbox.receive(request.items.queued, request.items.events)
        return Done()

    async def _reporting[T](
        self,
        name: str,
        record: Callable[[dict[str, object], Runtime], Awaitable[T]],
        *,
        messages: Sequence[BaseMessage] = (),
        **held: object,
    ) -> T:
        """``record`` the report as the run.

        A report carries only what it is about: the ``messages`` it adds and the run
        state (``held``) its recorders read.
        """
        state: dict[str, object] = {**held, "messages": list(messages)}

        async def reported(runtime: Runtime) -> T:
            return await record(state, runtime)

        return await in_graph_context({**self.config, "run_name": name}, reported)

    async def model_result(self, request: ModelResult) -> Done:
        """Let usage see the response MDA's model gave."""
        response = messages_from_dict(request.response)
        self._log_model_switches(response)
        observers = [m for m in self.kind.reporters if isinstance(m, _MODEL_OBSERVERS)]

        async def respond(_request: ModelRequest) -> ModelResponse:
            return ModelResponse(result=response)

        async def observe(state: dict[str, object], runtime: Runtime) -> list[BaseMessage]:
            observed = await _chain(observers, respond)(_observed_request(state, runtime))
            return observed.result

        humans = messages_from_dict(request.humans)
        await self._reporting(
            "model_result",
            observe,
            messages=humans,
            model_route=request.model_route,
        )
        if request.mid_turn and request.run_id and self.kind.assistant_id == "agent":
            RunInterjections(self.run.thread_id, request.run_id).steered(humans)
        # Once recorded: a report that failed is delivered again.
        billed = self.run.metadata.get("billed_robin_user_id")
        await ModelUsageMetrics.record(
            response,
            thread_id=self.run.thread_id,
            billed_robin_user_id=billed if isinstance(billed, str) else None,
            position="subagent"
            if request.namespace
            else "first"
            if request.first_in_thread
            else "followup"
            if request.mid_turn
            else "run_first",
        )
        if not request.namespace:
            # Only the agent's own replies time a send; a subagent's come after them.
            await self._time_send(self._replied(response, first=not request.mid_turn))
        return Done()

    def _log_model_switches(self, response: Sequence[BaseMessage]) -> None:
        """Log each reply whose model differs from the conversation's previous reply's."""
        for reply in response:
            if not isinstance(reply, AIMessage):
                continue
            metadata = reply.response_metadata
            switch = metadata.get(MODEL_SWITCH_KEY)
            if not isinstance(switch, Mapping):
                continue
            usage = reply.usage_metadata or {}
            details = usage.get("input_token_details") or {}
            logger.info(
                "Agent model changed",
                extra={
                    "agent_thread_id": self.run.thread_id,
                    "invocation_id": metadata.get("open_swe_invocation_id"),
                    "reply_id": reply.id,
                    "previous_model": switch.get("previous"),
                    "model_id": metadata.get(REPLY_MODEL_ID_KEY),
                    "switch_reason": switch.get("reason"),
                    "model_route": metadata.get(MODEL_ROUTE_KEY),
                    "input_tokens": usage.get("input_tokens", 0),
                    "cache_read_tokens": details.get("cache_read") or 0,
                },
            )

    async def _replied(self, response: Sequence[BaseMessage], *, first: bool) -> None:
        """Record what the agent's reply reached of the send that started the run."""
        replies = [reply.model_dump() for reply in response if isinstance(reply, AIMessage)]
        if not replies or self.run_id is None:
            return
        await DashboardRunTimeline.replied(
            self.run.metadata,
            replies,
            thread_id=self.run.thread_id,
            run_id=self.run_id,
            first=first,
        )
        await SlackRunTimeline.replied(
            self.run.metadata,
            replies,
            thread_id=self.run.thread_id,
            run_id=self.run_id,
            invocation_id=RunConfig.from_config(self.config).invocation_id,
            first=first,
        )

    async def _time_send(self, timing: Awaitable[None]) -> None:
        """Time the send that started the run as it reaches each mark, without failing the
        call: a report refused is sent again, holding up every report after it."""
        try:
            await timing
        except Exception:
            logger.warning(
                "Could not time the send that started a run",
                extra={"agent_thread_id": self.run.thread_id, "run_id": self.run_id},
                exc_info=True,
            )

    async def prepare(self, request: Prepare) -> Prepared:
        """Ready the run's turn from its token and the conversation.

        Nothing here waits on the sandbox MDA keeps: the run readies the sandbox it opened, and
        writes its proxy config. A run still opening its sandbox (``Prepare.bind_later``)
        reports it afterwards (``bind_sandbox``).
        """
        from openswe.agent_api.client import StartedRun

        cfg = RunConfig.from_config(self.config)
        invocation_id = cfg.invocation_id
        inflight_route = (
            StartedRun.take_inflight_route(invocation_id) if invocation_id is not None else None
        )
        trigger = self.run.metadata.get(AUTOMATIC_TURN)
        if (
            type(trigger) is int
            and (listening := SlackHumanFirst.of_run(cfg)) is not None
            and not await listening.starts(trigger, self.run_id)
        ):
            if inflight_route is not None:
                inflight_route.cancel()
            return Prepared(jump_to="end")
        bind_later = request.in_sandbox and request.bind_later
        preparation = await self.kind.preparation(
            self.config,
            self.run.settings,
            sandbox_id=request.sandbox_id,
            sandbox_pending=bind_later,
            memory_guidance=request.memory_guidance,
        )
        if request.in_sandbox and not bind_later:
            # MDA opened the sandbox before preparing; the thread is bound to it from here on.
            await self._sandbox.bind_or_tell(request.sandbox_id, open_error=request.sandbox_error)
        await self._report_stale_execution()
        if events := _carried_events(self.config):
            # The events this run was started to carry are its input: it holds them now.
            await self._inbox.receive(events=events)
        # Off the event loop: rebuilding a long conversation, or a review's diff line set,
        # takes seconds of CPU that would stall every other request.
        state = await asyncio.to_thread(call_state, request, self.kind.restore)

        async def prepared(runtime: Runtime) -> Prepared:
            result = await run_hooks(preparation, "before_agent", state, runtime)
            if not bind_later:
                await self._sandbox.finish_git_identity()
            return Prepared(
                **result.model_dump(),
                sender=self.kind.sender(self.config, self.run.settings),
            )

        emitted: list[object] = []
        result = await in_graph_context(
            {**self.config, "run_name": "before_agent"}, prepared, events=emitted
        )
        result = result.model_copy(update={"events": [jsonable(e) for e in emitted]})
        if inflight_route is not None and not inflight_route.cancelled():
            try:
                decision = await inflight_route
            except asyncio.CancelledError:
                if not inflight_route.cancelled():
                    raise
                decision = None
            except Exception:
                logger.debug("In-flight route pre-classification failed", exc_info=True)
                decision = None
            if decision is not None and decision.route is not None:
                result = result.model_copy(update=decision.preclassified())
        return await self._asked_ahead(request, result)

    async def team_review_assignments(self, _request: RunRequest) -> TeamReviewAssignments:
        if self.kind.assistant_id != "reviewer":
            return TeamReviewAssignments()
        from openswe.review.team_review import TeamReviewPlanner

        return await TeamReviewPlanner.plan(self.run.thread_id, RunConfig.from_config(self.config))

    async def team_review_publication(self, request: TeamReviewPublication) -> Done:
        if self.kind.assistant_id == "reviewer":
            from openswe.review.team_publication import TeamPublication

            await TeamPublication.enqueue(
                self.run.thread_id, RunConfig.from_config(self.config), request
            )
        return Done()

    async def _asked_ahead(self, request: Prepare, prepared: Prepared) -> Prepared:
        """``prepared``, with the inbox read ``request`` asks for the run's first model call,
        asked once the turn is ready, as the run itself would ask next."""
        if prepared.jump_to is not None or request.inbox is None:
            return prepared
        return prepared.model_copy(update={"inbox": await self.inbox(request.inbox)})

    async def bind_sandbox(self, request: BindSandbox) -> SandboxBound:
        """Bind the thread to the sandbox the run opened behind its preparation, and write the
        files Slack messages queued for it there.

        A thread left with no sandbox to work in is answered, not told: the run goes on
        without one, and tells the person through ``sandbox_unreachable`` once a call needs it.
        """
        try:
            await self._sandbox.bind(request.sandbox_id, open_error=request.sandbox_error)
        except SandboxUnreachableError as exc:
            logger.warning(
                "The run's thread has no sandbox to work in",
                extra={"agent_thread_id": self.run.thread_id},
                exc_info=True,
            )
            return SandboxBound(unreachable=exc.reason or str(exc))
        await self._sandbox.write_slack_files()
        await self._report_stale_execution()
        return SandboxBound()

    async def _report_stale_execution(self) -> None:
        if stale := take_stale_boot(self.run.thread_id):
            await StaleExecutionReporter.report(self.run.thread_id, stale)

    def _as_invocation(self, invocation_id: str | None) -> None:
        """Record as the invocation a report names, which need not be this token's."""
        if invocation_id is not None:
            self.config = self._config(invocation_id)

    async def run_started(self, request: RunStarted) -> Done:
        """Record the run's start: what it runs as."""
        # A later run sends what an earlier one left undelivered, with its own token, whose
        # sender is not the earlier invocation's: the report names that one's.
        carried = request.invocation_id not in (
            None,
            RunConfig.from_config(self.config).invocation_id,
        )
        self._as_invocation(request.invocation_id)

        async def record(_state: dict[str, object], _runtime: Runtime) -> None:
            await self.kind.started(self.config, self.run.settings, request, carried=carried)

        humans = messages_from_dict(request.humans)
        await self._reporting("run_started", record, messages=humans)
        await self.activity.request_started(request, carried=carried)
        if not carried and request.run_id:
            await self._note_asker(humans, request.run_id)
        if not carried and request.run_id and self.kind.assistant_id == "agent":
            config = RunConfig.from_config(self.config)
            RunInterjections(self.run.thread_id, request.run_id).started(humans, config)
            if config.invocation_id:
                await LiveRunCost.start(
                    self.run.thread_id,
                    config.invocation_id,
                    request.run_id,
                    config.invocation_started_at,
                )
        return Done()

    async def _note_asker(self, humans: Sequence[BaseMessage], run_id: str) -> None:
        """Note the person whose dashboard message started the run: its reply is theirs to
        read (``run_ended``). An event, a wake-up or a relayed message is no one's."""
        latest = next(
            (m for m in reversed(humans) if (p := Provenance.of(m)) is None or p.kind != "context"),
            None,
        )
        provenance = Provenance.of(latest) if latest is not None else None
        if provenance is None or not provenance.human or provenance.surface != "web":
            return
        identity = ThreadIdentity.of_sender(provenance.sender)
        person = await identity.user() if identity is not None else None
        if person is not None:
            await THREAD_READ_STATES.asked(self.run.thread_id, person.id, run_id)

    async def tool_started(self, request: ToolCallReport) -> Done:
        if request.name == "task" and not request.namespace:
            await ThreadSubagents(self.run.thread_id).started(
                request.tool_call_id, request.arguments
            )
        return Done()

    async def tool_result(self, request: ToolResultReport) -> Done:
        [result] = messages_from_dict([request.result])
        if not isinstance(result, ToolMessage):
            raise ValueError("A tool result must be a tool message")
        if request.name == "task" and not request.namespace:
            await ThreadSubagents(self.run.thread_id).finished(
                request.tool_call_id, failed=result.status == "error"
            )
        if not request.namespace:
            # The thread's state keeps the images inline; a client reads links to these copies.
            message: JsonValue = {
                "type": "tool",
                "tool_call_id": result.tool_call_id,
                "content": _json_list.validate_python(result.content)
                if isinstance(result.content, list)
                else result.content,
            }
            try:
                await PendingAttachment.store(
                    self.run.thread_id,
                    [
                        image.stored_copy(self.run.thread_id)
                        for image in InlineImage.all_in([message])
                    ],
                )
            except Exception:
                # Only the state read's links are lost; the report itself is recorded.
                logger.warning(
                    "Could not keep a tool result's images",
                    exc_info=True,
                    extra={"thread_id": self.run.thread_id, "tool_call_id": request.tool_call_id},
                )
        await self.activity.tool_executed(request, is_error=result.status == "error")
        return Done()

    async def _listed_now(self, tool: BaseTool, request: RunOperation) -> BaseTool | None:
        """``tool``, or the one of its name as its server lists it now when ``tool`` would
        turn the call's arguments away.

        This replica may have served ``tool`` from a listing older than the one the run was
        shown its parameters from, which a parameter the server has added since is not in.
        """
        if Operation(tool, request).rejection(tool) is None:
            return tool
        try:
            return (await integration_tools(self.config, current=True)).get(request.name)
        except Exception:  # noqa: BLE001
            # The call is turned away as it was going to be.
            logger.warning("Listing MCP tools again for a refused call failed", exc_info=True)
            return tool

    async def operation(self, request: RunOperation) -> OperationResult:
        """Do the work of one of the run's tools: its arguments in, its result out."""
        if not self.run.granted(request.name, request.grant):
            return OperationResult(
                content=f"{request.name} is not one of this run's operations", status="error"
            )
        cfg = RunConfig.from_config(self.config)
        client = PluginChatTools.of_run(cfg, self.run.thread_id)
        offered = (
            next((t for t in client.tools if t.name == request.name), None) if client else None
        )
        turn = self.run.settings.agent
        if offered is None and turn and turn.mcp_pending and request.name.startswith("mcp_"):
            kept = await self._tool_set()
            if kept.resolve(request.name) is None:
                tools = await self._late_mcp(kept)
                offered = next((tool for tool in tools if tool.name == request.name), None)
                if offered is None:
                    return OperationResult(
                        content=f"{request.name} did not run: integration tools are still loading. Retry shortly."
                        if tools.pending
                        else f"{request.name} is no longer available in this run",
                        status="error",
                    )
        tool = offered or await self.kind.tool(self.config, request.name)
        if offered is None and tool is not None and MCPTools.target(tool) is not None:
            tool = await self._listed_now(tool, request)
        # A warm replica may have listed a replacement server under the same name.
        # A cold replica may never have seen the one this run was offered.
        target = self.run.mcp_target(request.grant)
        # Keep the prior dispatch contract for outstanding name-only grants until
        # those tokens expire. New runs must never accept one for a routed tool.
        if (target is not None or self.run.settings.mcp_targets) and MCPTools.target(
            tool
        ) != target:
            return OperationResult(
                content="MCP connection changed; start a new run", status="error"
            )
        result = await Operation(tool, request).run(
            config=self.config,
            state=await asyncio.to_thread(self._operation_state, request),
            guards=ShellGuards(self.kind.shell_guards),
            client=client,
            ready=self._ready,
            notify=not self.kind.reviews,
        )
        if delivery := AutomationRunDelivery.of(cfg, self.run_id):
            await delivery.tool_finished(request.name, result.content)
        if request.name == REPLY_TOOL and self.run_id is not None:
            await self._time_send(
                SlackRunTimeline.posted(
                    self.run.metadata,
                    result.content,
                    thread_id=self.run.thread_id,
                    run_id=self.run_id,
                )
            )
        if request.name not in _JOINS_TASK or result.status == "error":
            return result
        joined = await self._task_context_message()
        if joined is None:
            return result
        return result.model_copy(update={"state": {**result.state, JOINED_TASK_CONTEXT: joined}})

    async def _task_context_message(self) -> str | None:
        """The context of the task the run's thread belongs to now, if it belongs to one."""
        try:
            coordination = await TaskCoordinationMiddleware.for_thread(self.run.thread_id)
        except Exception:
            logger.warning(
                "Could not read the task the thread joined",
                extra={"agent_thread_id": self.run.thread_id},
                exc_info=True,
            )
            return None
        return coordination.context_message()

    def _operation_state(self, request: RunOperation) -> dict[str, object]:
        """The graph state an operation reads, as the call carries it; CPU-bound, so callers
        run it off the event loop."""
        state: dict[str, object] = {
            key: decode_state(value) for key, value in request.state.items()
        }
        if request.messages is not None:
            state["messages"] = messages_from_dict(request.messages)
        self.kind.restore(state)
        return state

    async def _tool_set(self) -> ToolSet:
        if self.run.settings.tools is None:
            raise ToolSetNotKeptError("This run started before the backend kept its tools")
        return await ToolSet.kept(self.run.settings.tools)

    async def tool_specs(self, request: ToolNames) -> ToolSpecs:
        """The specs of the tools the run's catalog names, with the run's grant of each."""
        specs = (await self._tool_set()).specs(request.names)
        return ToolSpecs(
            tools=[
                tool.model_copy(update={"grant": self.run.grant(tool.name, tool.mcp_target)})
                for tool in specs
            ]
        )

    async def tool_set(self, _request: RunRequest) -> KeptTools:
        """Every tool the run may call, as its token names the set, for the run to search
        and resolve itself; the grant of each it calls it still reads from here."""
        kept = await self._tool_set()
        # What the token names it by: digesting a set again would cost what it saves.
        digest = cast(str, self.run.settings.tools)
        return KeptTools(digest=digest, tools=kept.tools, excluded=kept.excluded)

    async def _late_mcp(self, kept: ToolSet) -> MCPTools:
        turn = self.run.settings.agent
        if turn is None or not turn.mcp_pending:
            return MCPTools()
        tools = await AgentMcpCatalog.late(self.config, turn, wait=8)
        reserved = {tool.name for tool in kept.tools} | set(kept.excluded)
        reserved.update(tool.code_name for tool in kept.tools if tool.code_name is not None)
        allowed = set()
        for tool in sorted(tools, key=lambda tool: tool.name):
            names = {tool.name}
            if turn.mcp_from_code and (alias := code_name(tool.name)) is not None:
                names.add(alias)
            if reserved.isdisjoint(names):
                allowed.add(tool.name)
                reserved.update(names)
        return tools.where(lambda tool: tool.name in allowed)

    def _late_set(self, tools: MCPTools) -> ToolSet:
        turn = self.run.settings.agent
        by_name = {tool.name: tool for tool in tools}
        return ToolSet(
            RunCatalog.specs_for(
                by_name,
                ToolSurface.describe(by_name),
                self.config,
                from_code=bool(turn and turn.mcp_from_code),
            )
        )

    async def late_tools(self, _request: RunRequest) -> LateTools:
        """Supplement the immutable catalog if MCP discovery outlasted startup."""
        turn = self.run.settings.agent
        if turn is None or not turn.mcp_pending:
            return LateTools()
        tools = await self._late_mcp(await self._tool_set())
        logger.info(
            "Read deferred MCP catalog",
            extra={
                "run_id": self.run_id,
                "mcp_catalog_late_tools": len(tools),
                "mcp_catalog_pending": tools.pending,
            },
        )
        return LateTools(tools=self._late_set(tools).tools, pending=tools.pending)

    async def resolve_tool(self, request: ToolLookup) -> ResolvedTool:
        """The tool the run calls as ``request.name``, with the run's grant of it."""
        if self.run.settings.tools is None:
            raise ToolSetNotKeptError("This run started before the backend kept its tools")
        # Only the tool is read: the whole set is not worth reading to return one of it.
        tool = await ToolSet.resolved(self.run.settings.tools, request.name)
        turn = self.run.settings.agent
        name = request.name
        mcp_name = name.startswith("mcp_") or (name.startswith("mcp") and name[3:4].isupper())
        if tool is None and turn and turn.mcp_pending and mcp_name:
            tools = await self._late_mcp(await self._tool_set())
            tool = self._late_set(tools).resolve(name)
            if tool is None:
                return ResolvedTool(pending=tools.pending)
        if tool is None:
            return ResolvedTool()
        return ResolvedTool(
            tool=tool.model_copy(update={"grant": self.run.grant(tool.name, tool.mcp_target)})
        )

    async def check_shell(self, request: ShellCheck) -> ShellVerdict:
        """Whether the push and pull request guards let ``request``'s command run as it is."""
        guards = ShellGuards(self.kind.shell_guards)
        return await self.in_run("check_shell", lambda: guards.verdict(request))

    async def sandbox_unreachable(self, request: SandboxGone) -> Done:
        """A tool MDA ran in the sandbox found it gone; the run ends once the person knows."""
        await self._sandbox.tell_gone(sandbox_id=request.sandbox_id, reason=request.reason)
        return Done()

    async def gateway_credential(self, _request: RunRequest) -> GatewayCredential:
        """Who the run's model calls go through the LLM gateway as."""
        credential = await LangSmithModelAccess.for_run(self.config).credential()
        logger.info(
            "Answered a run's gateway credential",
            extra={"gateway_credential": credential.kind, "thread_id": self.run.thread_id},
        )
        return credential

    async def _slack_sign_in_notice(self, text: str, last: object) -> str | None:
        if text != LangSmithModelAccess.SIGN_IN_AGAIN or model_failure_kind(last) != "model_access":
            return None
        cfg = RunConfig.from_config(self.config)
        if cfg.origin != RunOrigin.SLACK or cfg.slack_thread is None:
            return None
        slack_id = cfg.slack_thread.triggering_user_id
        sender = (self.config.get("metadata") or {}).get(SENDER_USER_KEY)
        if not re.fullmatch(r"[UW][A-Z0-9]+", slack_id) or not isinstance(sender, str):
            return None
        if (user_id := User.key_id(f"user:{sender}")) is None:
            return None
        try:
            person = await User.get(user_id)
        except Exception:
            logger.warning(
                "Could not verify the Slack sender for the sign-in notice", exc_info=True
            )
            return None
        if person is None or not any(
            identity.provider == "slack" and identity.external_id == slack_id
            for identity in person.identities
        ):
            return None
        return (
            f"<@{slack_id}>, I couldn't answer because your LangSmith login expired or was revoked. "
            "Please sign in to Robin again, then retry."
        )

    async def reply_on_behalf(self, request: ReplyOnBehalf) -> Done:
        """Post the model's final answer for it, after it ignored the reply tool."""
        state = await asyncio.to_thread(call_state, request, self.kind.restore)

        async def post() -> None:
            messages = as_list(state.get("messages"))
            notice = await self._slack_sign_in_notice(
                request.text, messages[-1] if messages else None
            )
            result = await send_slack_reply(
                notice or request.text,
                "final",
                blocks=block_payload([section(notice)]) if notice else None,
                state=state,
            )
            logger.warning(
                "Posted the model's final message on its behalf after it ignored the reply tool",
                extra={"reply_fallback_result": result},
            )

        await self.in_run("reply_on_behalf", post)
        return Done()

    async def slack_move(self, request: SlackMoveRequest) -> SlackMovePlan:
        """Check a move of the run's own Slack conversation into a new Slack thread."""
        return await self.in_run("slack_move", lambda: prepare_channel_move(request))

    async def slack_moved(self, request: SlackMoved) -> SlackMoveResult:
        """Record where the run's thread went once MDA handed it to the new Slack thread."""
        return await self.in_run("slack_moved", lambda: record_channel_move(request))

    async def run_ended(self, request: RunEnded) -> Done:
        """Record the run's end: its usage, and its last reply as unread for whoever asked."""
        self._as_invocation(request.invocation_id)
        reporters = self.kind.reporters

        async def ended(state: dict[str, object], runtime: Runtime) -> None:
            await run_hooks(reporters, "after_agent", state, runtime)

        replies = messages_from_dict(request.replies)
        await self._reporting("run_ended", ended, messages=replies)
        await self._mark_unread(request.run_id or self.run_id, replies)
        if self.kind.reviews and request.model_failure is not None:
            await BlockedReview.record(
                RunConfig.from_config(self.config), self.run_id, request.model_failure
            )
        if delivery := self._automation_delivery():
            await delivery.ended()
        return Done()

    async def _mark_unread(self, run_id: str | None, replies: Sequence[BaseMessage]) -> None:
        """Leave the run's last reply unread for the person who asked for it from the dashboard."""
        reply_id = replies[-1].id if replies else None
        if (
            run_id
            and reply_id
            and await THREAD_READ_STATES.record_reply(self.run.thread_id, run_id, reply_id)
        ):
            await THREADS.unarchive(self.run.thread_id)

    def _automation_delivery(self) -> AutomationRunDelivery | None:
        return AutomationRunDelivery.of(RunConfig.from_config(self.config), self.run_id)

    async def model_failed(self, request: ModelFailed) -> Done:
        """Leave why a model call failed the run on its thread, for the failure reply."""
        await THREADS.update(
            self.run.thread_id,
            {
                LAST_MODEL_ERROR_KEY: {
                    "run_id": self.run_id,
                    "error_type": request.error_type,
                    "code": request.code,
                }
            },
        )
        return Done()

    async def step_limit_reached(self, request: RunRequest) -> Done:
        await self.in_run("step_limit_reached", notify_step_limit)
        return Done()

    async def settle_review_check(self, _request: RunRequest) -> Done:
        async def blocked() -> str | None:
            # Why the run couldn't call models, when that's a login its person must fix.
            try:
                return (await LangSmithModelAccess.for_run(self.config).credential()).unavailable
            except Exception:
                logger.warning("Could not read why a review run stopped", exc_info=True)
                return None

        await self.in_run("settle_review_check", lambda: settle_review_check(blocked))
        return Done()

    async def finish_scout_plan(self, request: ScoutPlanEnd) -> Done:
        async def finish() -> None:
            await finish_scout_plan(self.run.thread_id, self.config, request.human_input_summary)

        await self.in_run("finish_scout_plan", finish)
        return Done()

    async def browser(self, request: BrowserReport) -> Done:
        await ThreadBrowser(browser=request.browser, opened=request.opened).report(
            self.run.thread_id
        )
        return Done()

    async def reports(self, request: Reports) -> ReportsTaken:
        """Record the run's reports and notices in order, each key once.

        Stops at the first it cannot take now, so none is recorded before one made
        before it: one that failed, or one another delivery is still recording. The
        batch's keys are claimed together, and their replies are kept together.
        """
        receipts = ReportReceipts(self.run.thread_id)
        claims = await receipts.claim(
            item.key for item in request.items if REPORTED[item.endpoint] != "idempotent"
        )
        replies: list[dict[str, JsonValue]] = []
        taken: dict[str, tuple[Claimed, dict[str, JsonValue]]] = {}
        refused: str | None = None
        try:
            for item in request.items:
                claim = claims.get(item.key) if REPORTED[item.endpoint] != "idempotent" else None
                if isinstance(claim, Recording):
                    break
                if isinstance(claim, Recorded):
                    replies.append(claim.reply)
                    continue
                if item.key in taken:
                    replies.append(taken[item.key][1])
                    continue
                try:
                    with traced_under(item.trace):
                        answered = await TokenRun.answer(
                            self.kind, self.run, item.endpoint, item.request.model_dump(mode="json")
                        )
                except Exception as exc:
                    logger.exception(
                        "An MDA report was not recorded",
                        extra={"endpoint": item.endpoint, "report_key": item.key},
                    )
                    refused = f"{type(exc).__name__}: {exc}"
                    break
                reply = _json_object.validate_python(answered)
                if claim is not None:
                    taken[item.key] = (claim, reply)
                replies.append(reply)
        except BaseException:
            # Cancelled: what was recorded keeps its reply, and the rest is given up.
            await asyncio.shield(self._settle(receipts, claims, taken))
            raise
        await self._settle(receipts, claims, taken)
        return ReportsTaken(replies=replies, refused=refused)

    @staticmethod
    async def _settle(
        receipts: ReportReceipts,
        claims: Mapping[str, Claim],
        taken: Mapping[str, tuple[Claimed, dict[str, JsonValue]]],
    ) -> None:
        """Keep the replies of the reports recorded, and give up the keys of the rest."""
        await receipts.keep([(claim, key, reply) for key, (claim, reply) in taken.items()])
        await receipts.release(
            claim
            for key, claim in claims.items()
            if isinstance(claim, Claimed) and key not in taken
        )


# Every call a run makes, answered from its token and request.
CALLS: Final = Handlers[TokenRun]()
CALLS.serve(PREPARE, TokenRun.prepare)
CALLS.serve(BIND_SANDBOX, TokenRun.bind_sandbox)
CALLS.serve(BROWSER, TokenRun.browser)
CALLS.serve(SKILLS, TokenRun.skills)
CALLS.serve(TOOL_SPECS, TokenRun.tool_specs)
CALLS.serve(TEAM_REVIEW_ASSIGNMENTS, TokenRun.team_review_assignments)
CALLS.serve(TEAM_REVIEW_PUBLICATION, TokenRun.team_review_publication)
CALLS.serve(RESOLVE, TokenRun.resolve_tool)
CALLS.serve(TOOL_SET, TokenRun.tool_set)
CALLS.serve(LATE_TOOLS, TokenRun.late_tools)
CALLS.serve(INBOX, TokenRun.inbox)
CALLS.serve(INBOX_RECEIVED, TokenRun.inbox_received)
CALLS.serve(MODEL_RESULT, TokenRun.model_result)
CALLS.serve(TOOL_STARTED, TokenRun.tool_started)
CALLS.serve(TOOL_RESULT, TokenRun.tool_result)
CALLS.serve(GATEWAY_CREDENTIAL, TokenRun.gateway_credential)
CALLS.serve(REPLY_ON_BEHALF, TokenRun.reply_on_behalf)
CALLS.serve(SLACK_MOVE, TokenRun.slack_move)
CALLS.serve(SLACK_MOVED, TokenRun.slack_moved)
CALLS.serve(RUN_STARTED, TokenRun.run_started)
CALLS.serve(RUN_ENDED, TokenRun.run_ended)
CALLS.serve(MODEL_FAILED, TokenRun.model_failed)
CALLS.serve(STEP_LIMIT_REACHED, TokenRun.step_limit_reached)
CALLS.serve(SETTLE_REVIEW_CHECK, TokenRun.settle_review_check)
CALLS.serve(FINISH_SCOUT_PLAN, TokenRun.finish_scout_plan)
CALLS.serve(REPORTS, TokenRun.reports)
CALLS.serve(OPERATION, TokenRun.operation)
CALLS.serve(CHECK_SHELL, TokenRun.check_shell)
CALLS.serve(SANDBOX_UNREACHABLE, TokenRun.sandbox_unreachable)
