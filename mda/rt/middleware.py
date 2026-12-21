"""The run's middleware around Open SWE's model loop.

Preparation is the backend's: it readies the run and writes the graph state the
loop reads, which rides in ``open_swe_state`` and goes back with every call. Around
each model call ``RunLoop`` (``rt.loop``) does what the catalog's rules say, and the
transcript and usage hear of each reply. A run whose catalog names no rules hands
each phase to the backend instead. The turn's git evidence (``rt.git_evidence``)
starts once the run is prepared and is reconciled into the turn's trace after
the run ends.

Before each model call the run also takes its thread's inbox: what was sent to
the thread while the run worked, such as a person's follow-up or a task report.

Subagents run here too. Their replies and the tools this runtime runs itself,
such as ``task``, go to the backend as well, so its transcript records them
under the subagent, as an in-process run does. Those reports go alongside the
calls; each phase and reply waits for the ones made before it.

A task worker can run here as an async subagent of its coordinator: launched with
``start_async_task``, it is an Open SWE worker thread with its own run token.
"""

import asyncio
import dataclasses
import json
import logging
from collections.abc import (
    Awaitable,
    Callable,
    Collection,
    Coroutine,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from functools import partial
from typing import Annotated, Final, NotRequired, cast
from uuid import UUID

import httpx
from deepagents.backends.protocol import BackendProtocol
from deepagents.middleware import async_subagents
from langchain.agents.middleware.types import (
    AgentMiddleware,
    AgentState,
    ExtendedModelResponse,
    ModelRequest,
    ModelResponse,
    OmitFromOutput,
    hook_config,
)
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    ToolCall,
    ToolMessage,
    messages_from_dict,
    messages_to_dict,
)
from langchain_core.outputs import LLMResult
from langchain_core.tools import BaseTool
from langgraph.config import get_config, get_stream_writer
from langgraph.errors import GraphBubbleUp
from langgraph.graph.message import add_messages
from langgraph.prebuilt.tool_node import ToolCallRequest, ToolRuntime
from langgraph.runtime import Runtime
from langgraph.types import Command
from langgraph_sdk.errors import APIConnectionError, APIStatusError
from langsmith import trace
from managed_deepagents import ManagedRuntime
from memory import INTERNAL_CHANNEL_PROVIDER
from pydantic import BaseModel, JsonValue, TypeAdapter
from runtime_api.catalog import (
    JOINED_TASK_CONTEXT,
    ROUTES,
    Catalog,
    InboxSpec,
    ModelSpec,
    kept_route,
)
from runtime_api.endpoint import call
from runtime_api.loop import (
    INBOX,
    MODEL_EXPERIMENT_KEY,
    MODEL_FAILED,
    MODEL_FALLBACK_KEY,
    MODEL_ROUTE_KEPT_KEY,
    MODEL_ROUTE_KEY,
    MODEL_SELECTION_KEY,
    MODEL_SWITCH_KEY,
    PREPARE,
    REPLY_MODEL_EFFORT_KEY,
    REPLY_MODEL_ID_KEY,
    RUN_ATTEMPT_KEY,
    RUN_STARTED,
    RUN_STARTED_AT_KEY,
    Inbox,
    InboxRead,
    InboxReceipt,
    ModelCall,
    ModelFailed,
    ModelFallback,
    ModelResult,
    ModelSwitch,
    ModelSwitchReason,
    PhaseResult,
    Prepare,
    Prepared,
    RunStarted,
)
from runtime_api.model_errors import classify_exception, is_model_failure_reply
from runtime_api.models import FABLE_MODEL_IDS, FallbackModels, chosen_model
from runtime_api.route_questions import TaskRoute
from runtime_api.workers import LAUNCH_WORKER, WORKER_LAUNCHED, Launch, Launched, LaunchReply

from rt.backend import (
    BackendCallError,
    ListedSpecs,
    OpenSweBackend,
    RunContext,
    RunLocal,
    human_messages,
    namespace,
    prepare_call,
    reporting,
    since_last_reply,
    subagent_of,
)
from rt.context_window import RoutedContextOverflowError, routing_from
from rt.first_output import FirstOutput
from rt.gateway import RUN_GATEWAY, model_route
from rt.git_evidence import turn_git
from rt.input_messages import dynamic_context_hash, dynamic_context_hashes_from_messages
from rt.loop import RunLoop, visible_messages
from rt.managed_sandbox import OpenedSandbox
from rt.model_calls import OutputLimitContinuationMiddleware, call_with_fallback
from rt.models import build_model
from rt.offload import RequestedOffload
from rt.outbox import OUTBOX_KEY, carry
from rt.routing import Route
from rt.sandbox_binding import SandboxBinding
from rt.sandbox_setup import sandbox_setup
from rt.team_review import TeamReview
from rt.tools import STATE_KEY, run_id, tool_report

logger = logging.getLogger(__name__)

_json = TypeAdapter(JsonValue)
_json_object = TypeAdapter(dict[str, JsonValue])
_json_dicts = TypeAdapter(list[dict[str, JsonValue]])
_json_content = TypeAdapter(str | list[JsonValue])

_SHADOW_REVIEW_GRACE_SECONDS: Final = 5

DISPLAY_DESCRIPTION: Final = "display_description"
LAUNCH_WORKER_TOOL: Final = "start_async_task"
# deepagents' tools for the tasks it tracks; Open SWE's task tools track its workers.
_TRACKED_BY_OPEN_SWE: Final = frozenset(
    {"check_async_task", "update_async_task", "cancel_async_task", "list_async_tasks"}
)
WORKER_GRANT_KEY: Final = "__worker_grant"
# The catalog a run's graph is built from, planned by the backend as the run starts.
CATALOG_KEY: Final = "__catalog"
# The launch arguments Robin consumes before calling deepagents.
_WORKER_PROPERTIES: Final[Mapping[str, JsonValue]] = {
    "user_requested": {
        "type": "boolean",
        "description": (
            "True only if a person explicitly asked Robin to delegate this work to a subagent. "
            "It shows the worker in the sidebar. Omit it for delegation Robin chose on its own."
        ),
    },
    "model_id": {
        "type": "string",
        "description": (
            "The model the worker runs on, as a Robin model id (`provider:model`). "
            "Omit it for the model workers get by default, normally this thread's; an "
            "unavailable id is refused with the ids that are available."
        ),
    },
    "effort": {
        "type": "string",
        "description": (
            "The reasoning effort of the worker's model. Omit it for this thread's effort "
            "when the worker keeps this thread's model, otherwise the model's default; an "
            "effort the model does not support is refused with the ones it does."
        ),
    },
}
# Only an explicit pending label can be filled on a later turn, never a legacy checkpoint.
_PENDING_TASK: Final = "pending"
# Waits before launching again a worker MDA failed to start for a reason that may pass.
_LAUNCH_RETRY_SECONDS: Final = (4.0, 12.0)
# How long an inbox read started as a step's tools finished stands for the inbox at the
# next model call; anything queued after it reaches the call after that one.
_INBOX_AHEAD_SECONDS: Final = 0.5


def _merge(
    left: dict[str, JsonValue] | None, right: dict[str, JsonValue] | None
) -> dict[str, JsonValue]:
    return {**(left or {}), **(right or {})}


def _has_image(request: ModelRequest) -> bool:
    return any(
        block.get("type") == "image"
        for message in request.messages
        for block in message.content_blocks
    )


class RunState(AgentState):
    open_swe_state: NotRequired[Annotated[dict[str, JsonValue], OmitFromOutput, _merge]]
    open_swe_outbox: NotRequired[Annotated[dict[str, JsonValue], OmitFromOutput, carry]]
    open_swe_call: NotRequired[Annotated[dict[str, JsonValue], OmitFromOutput]]
    open_swe_prepared_for: NotRequired[Annotated[str, OmitFromOutput]]
    # The thread the state was prepared on: a Slack branch starts with its source's.
    open_swe_thread: NotRequired[Annotated[str, OmitFromOutput]]
    # Trace only; never consulted by routing.
    open_swe_thread_task_type: NotRequired[Annotated[str | None, OmitFromOutput]]
    # What the latest turn with git work named (``rt.git_evidence.GIT_KEY``).
    open_swe_git: NotRequired[Annotated[dict[str, JsonValue], OmitFromOutput]]


class _RunConfigurable(BaseModel):
    thread_id: str


def _run_attempt() -> int | None:
    """The attempt of the run this call is in, when not its first: Agent Server counts it
    in the run's config metadata and starts a drained run again as its next attempt."""
    try:
        attempt = get_config().get("metadata", {}).get("run_attempt")
    except RuntimeError:
        # Outside a run's graph there is no attempt to tell.
        return None
    return (
        attempt
        if isinstance(attempt, int) and not isinstance(attempt, bool) and attempt > 1
        else None
    )


def _held(update: Mapping[str, object] | None) -> Mapping[str, object]:
    held = (update or {}).get(STATE_KEY)
    return held if isinstance(held, Mapping) else {}


def _apply(reply: PhaseResult) -> dict[str, object]:
    for event in reply.events:
        get_stream_writer()(event)
    update: dict[str, object] = {}
    if reply.update:
        update[STATE_KEY] = dict(reply.update)
    if reply.messages:
        update["messages"] = messages_from_dict(reply.messages)
    if reply.jump_to:
        update["jump_to"] = reply.jump_to
    return update


class OfferedTools:
    """Tools as the model is offered them, with arguments of Robin's own in their schema.

    Each tool's copy is made once per run, so every model call offers the same object
    and a tool call can tell the copy from the tool it runs.
    """

    def __init__(self, backend: OpenSweBackend) -> None:
        self._backend = backend
        self._offered = RunLocal[dict[tuple[int, str], tuple[BaseTool, BaseTool]]](dict)

    def extended(
        self,
        tool: BaseTool,
        properties: Mapping[str, JsonValue],
        *,
        required: Sequence[str] = (),
        first: bool = False,
    ) -> BaseTool:
        """``tool`` taking ``properties`` too, before its own if ``first``; itself if it already does."""
        key = (id(tool), json.dumps([properties, required, first], sort_keys=True))
        cache = self._offered.get(self._backend.run)
        cached = cache.get(key)
        if cached is not None and cached[0] is tool:
            return cached[1]
        schema = tool.tool_call_schema
        parameters = (
            schema
            if isinstance(schema, dict)
            else schema.model_json_schema()
            if issubclass(schema, BaseModel)
            else schema.schema()
        )
        found = parameters.get("properties")
        own = found if isinstance(found, dict) else {}
        if properties.keys() <= own.keys():
            cache[key] = (tool, tool)
            return tool
        own_required = parameters.get("required")
        offered = tool.model_copy(
            update={
                "args_schema": {
                    **parameters,
                    "type": "object",
                    "properties": {**properties, **own} if first else {**own, **properties},
                    "required": [
                        *required,
                        *(own_required if isinstance(own_required, list) else []),
                    ],
                }
            }
        )
        cache[key] = (tool, offered)
        return offered


class DescribedToolsMiddleware(AgentMiddleware):
    """Have the model label its calls of the named tools, for the dashboard to show.

    Each named tool the model is offered takes a required ``display_description``,
    first so the model writes it before the rest. The tool call keeps it, so the
    transcript records it, and the tool runs without it. Place it inside code mode,
    which binds the request's tools to ``eval`` before this rewrites them.
    """

    def __init__(self, backend: OpenSweBackend) -> None:
        self._backend = backend
        self._tools = OfferedTools(backend)

    @property
    def _described(self) -> Mapping[str, str]:
        return self._backend.run.catalog.described

    def _offered_as(self, tool: BaseTool) -> BaseTool:
        label = {"type": "string", "description": self._described[tool.name]}
        return self._tools.extended(
            tool, {DISPLAY_DESCRIPTION: label}, required=[DISPLAY_DESCRIPTION], first=True
        )

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        tools = [
            self._offered_as(tool)
            if isinstance(tool, BaseTool) and tool.name in self._described
            else tool
            for tool in request.tools
        ]
        return await handler(request.override(tools=tools))

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        tool_call = request.tool_call
        if (
            tool_call["name"] not in self._described
            or DISPLAY_DESCRIPTION not in tool_call["args"]
            or (request.tool is not None and self._offered_as(request.tool) is request.tool)
        ):
            return await handler(request)
        args = {k: v for k, v in tool_call["args"].items() if k != DISPLAY_DESCRIPTION}
        return await handler(request.override(tool_call={**tool_call, "args": args}))


class _Answered:
    """Whether the run's model has answered yet, which makes a later follow-up a steer."""

    def __init__(self) -> None:
        self.yet = False


_ANSWERED: Final = RunLocal(_Answered)
# Set while the fallback model is attempting a planned call, so the inner reply report
# can stamp the reply it answers with.
_ON_FALLBACK: Final[ContextVar[ModelFallback | None]] = ContextVar("on_fallback", default=None)
_REPLY_MODEL: Final[ContextVar[ModelSpec | None]] = ContextVar("reply_model", default=None)


class _PreparedInbox:
    """The inbox read the run's preparation answered with, for its first model call alone."""

    def __init__(self) -> None:
        self._read: Inbox | None = None

    def keep(self, read: Inbox | None) -> None:
        self._read = read

    def take(self) -> Inbox | None:
        read, self._read = self._read, None
        return read


class _InboxAhead:
    """The inbox read started as a step's last tool call finished, so the next model call
    need not wait for it."""

    def __init__(self) -> None:
        # The step's tool calls still running; the read starts when none is.
        self.calling = 0
        self._read: asyncio.Task[Inbox] | None = None
        self._started = 0.0

    def start(self, read: Coroutine[object, object, Inbox]) -> None:
        self.drop()
        self._read = asyncio.create_task(read)
        # A read no model call takes is not waited for; its failure is not an error.
        self._read.add_done_callback(_ignore_failure)
        self._started = asyncio.get_running_loop().time()

    def drop(self) -> None:
        if self._read is not None:
            self._read.cancel()
            self._read = None

    def take(self) -> asyncio.Task[Inbox] | None:
        """The read, unless it started too long ago to stand for the inbox now."""
        read, self._read = self._read, None
        if read is not None and (
            asyncio.get_running_loop().time() - self._started > _INBOX_AHEAD_SECONDS
        ):
            read.cancel()
            return None
        return read


def _ignore_failure(task: asyncio.Task[Inbox]) -> None:
    if not task.cancelled():
        task.exception()


PreModelStep = Callable[[AgentState, Runtime], Awaitable[dict[str, object] | None]]


async def report_model_failure(backend: OpenSweBackend, exc: BaseException, code: str) -> None:
    """Tell the backend why a model call failed the run, before the run fails.

    The run never reaches its end-of-run report, and the completion webhook sees only
    the exception's class name; the failure reply reads the code recorded here.
    """
    try:
        failed = ModelFailed(run_id=run_id(), code=code, error_type=type(exc).__name__)
        backend.outbox.notify(MODEL_FAILED, failed)
        await backend.outbox.drain()
    except Exception:
        # The run fails with the model's error either way, not with this one.
        logger.exception("Could not report why the model call failed the run")


def _current_run_id() -> str | None:
    # A callback's own ``run_id`` argument shadows the helper's name.
    try:
        return run_id()
    except RuntimeError:
        return None


class SummaryFailures(AsyncCallbackHandler):
    """Reports a conversation summary's failed model call, which fails the run.

    deepagents summarizes with the graph's own model, outside the run's model calls, so
    a provider blocking the summary would otherwise reach the person as an unexplained
    error: the completion webhook carries the exception's class name, never its message.
    """

    def __init__(self, backend: OpenSweBackend | None = None) -> None:
        self._backend = backend
        self._summaries: set[UUID] = set()
        # The run, code and error last reported: a summary's retries fail alike, and
        # their attempts share callback run ids, so those cannot tell them apart.
        self._reported: tuple[str, str, str] | None = None

    async def on_chat_model_start(
        self,
        serialized: dict[str, object],  # noqa: ARG002
        messages: list[list[BaseMessage]],  # noqa: ARG002
        *,
        run_id: UUID,
        metadata: dict[str, object] | None = None,
        **kwargs: object,  # noqa: ARG002
    ) -> None:
        if (metadata or {}).get("lc_source") == "summarization":
            self._summaries.add(run_id)

    async def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: object) -> None:  # noqa: ARG002
        self._summaries.discard(run_id)

    async def on_llm_error(
        self,
        error: BaseException,
        *,
        run_id: UUID,
        **kwargs: object,  # noqa: ARG002
    ) -> None:
        if run_id not in self._summaries:
            return
        self._summaries.discard(run_id)
        # The summarizer retries an over-long summary with less of the conversation.
        if isinstance(error, ContextOverflowError):
            return
        code = classify_exception(error)
        if code is None:
            return
        try:
            backend = self._backend if self._backend is not None else OpenSweBackend()
            reported = (_current_run_id() or "", code, type(error).__name__)
        except BackendCallError:
            logger.warning("Could not report why a conversation summary failed", exc_info=True)
            return
        if reported == self._reported:
            return
        self._reported = reported
        logger.warning("A conversation summary's model call failed", exc_info=error)
        await report_model_failure(backend, error, code)


def with_summary_failures(model: BaseChatModel) -> BaseChatModel:
    """``model``, reporting why a conversation summary it writes fails the run."""
    callbacks = model.callbacks
    if callbacks is not None and not isinstance(callbacks, list):
        # A callback manager, which this model never has: leave it as built.
        return model
    return model.model_copy(update={"callbacks": [*(callbacks or []), SummaryFailures()]})


class BackendRunMiddleware(AgentMiddleware[RunState]):
    """Prepare the run on the backend, read its inbox, and run its loop around each model call."""

    state_schema = RunState

    def __init__(
        self,
        backend: OpenSweBackend,
        open_sandbox: Callable[[Runtime], Awaitable[OpenedSandbox]] | None = None,
        boot_sandbox: Callable[[Runtime], Awaitable[OpenedSandbox]] | None = None,
        read_ahead: Sequence[Callable[[], None]] = (),
        pre_model: Sequence[PreModelStep] = (),
    ) -> None:
        self._backend = backend
        self._run_loop = RunLoop(backend)
        # Reports the answers this layer writes for calls it could not make, which never
        # pass through the inner ``ReportRepliesMiddleware``.
        self._replies = ReportRepliesMiddleware(backend)
        # Each run's own model, built from its catalog.
        self._models = RunLocal(self._build_model)
        # Asks for the thread's sandbox before preparing, so the backend binds the thread to it,
        # or behind preparing where the catalog lets the run report it afterwards, and waits
        # for it to boot behind the run's other work, its first model call included.
        self._open_sandbox = open_sandbox
        self._boot_sandbox = boot_sandbox
        # What later hooks read from the backend, started while the run prepares.
        self._read_ahead = read_ahead
        # Lightweight pre-model steps folded into this node to avoid extra graph supersteps.
        self._pre_model = pre_model
        self._prepared_inbox = RunLocal(_PreparedInbox)
        self._inbox_ahead = RunLocal(_InboxAhead)
        self._team_reviews = RunLocal(dict[str, asyncio.Task[None]])

    @property
    def _inbox(self) -> InboxSpec | None:
        """How the catalog says to read the thread's inbox; None reads nothing."""
        return self._backend.run.catalog.inbox

    @property
    def _loop(self) -> RunLoop:
        """What happens around each model call."""
        return self._run_loop

    def _invocation(self) -> str:
        if (invocation_id := self._backend.invocation_id) is not None:
            return invocation_id
        return _RunConfigurable.model_validate(get_config().get("configurable", {})).thread_id

    def _own_model(self) -> BaseChatModel | None:
        run = self._backend.run
        models = run.catalog.models
        if models is None:
            return None
        return self._models.get(run)

    def _build_model(self) -> BaseChatModel:
        models = self._backend.run.catalog.models
        if models is None:
            raise BackendCallError("The run has no model configuration")
        return build_model(models.model)

    def _trace_metadata(self) -> dict[str, JsonValue]:
        """The person the run works for and the thread's repo."""
        return {**self._backend.run.catalog.trace_metadata}

    def _carrying(
        self, state: Mapping[str, object], update: dict[str, object] | None
    ) -> dict[str, object] | None:
        """``update``, with what the run's state carries of the outbox from here."""
        carried = self._backend.outbox.carried(
            {
                **state,
                "messages": add_messages(
                    [*cast("list[BaseMessage]", state.get("messages", []))],
                    [*cast("list[BaseMessage]", update["messages"])],
                ),
            }
            if update is not None and "messages" in update
            else state
        )
        return update if carried is None else {**(update or {}), OUTBOX_KEY: carried}

    @hook_config(can_jump_to=["end"])
    async def abefore_agent(self, state: RunState, runtime: Runtime) -> dict[str, object] | None:
        turn_git(self._backend.run).carry(state)
        update, opened = await self._before_agent(state, runtime)
        if update is not None and update.get("jump_to") == "end":
            return self._carrying(state, update)
        held = {**state.get(STATE_KEY, {}), **_held(update)}
        run = self._backend.run
        external = run.sandbox.external
        # A sandbox MDA could not open is not asked for again here: the run's first tool
        # call opens it, or says why it cannot.
        files = getattr(runtime, "backend", None) if opened else None
        boot = self._boot_sandbox
        sandbox_setup(run).start(
            files,
            run.git_identity,
            None if boot is None else partial(boot, runtime),
            skip_setup=external,
            refresh=run.sandbox.refresh_checkouts,
            record=run.trace.update,
        )
        if not external:
            turn_git(run).start(
                files, held.get("work_dir"), partial(sandbox_setup(run).done, retry=False)
            )
        return self._carrying(state, update)

    @property
    def _binds_later(self) -> bool:
        """Whether the run prepares while its sandbox is opened, and reports it afterwards."""
        return self._backend.run.sandbox.bind_after_prepare and self._open_sandbox is not None

    @staticmethod
    def _thread_id() -> str | None:
        thread_id = get_config().get("configurable", {}).get("thread_id")
        return thread_id if isinstance(thread_id, str) and thread_id else None

    def _starts_thread(self, state: RunState) -> bool:
        """Whether this is the first run on its thread.

        A Slack branch starts with its source thread's state, which names the source as
        the thread it was prepared on. State prepared before threads were named names
        none, and was prepared at all only if its thread had run.
        """
        prepared_on = state.get("open_swe_thread")
        if prepared_on is None:
            return "open_swe_prepared_for" not in state
        return prepared_on != self._thread_id()

    async def _before_agent(
        self, state: RunState, runtime: Runtime
    ) -> tuple[dict[str, object] | None, bool]:
        """The update preparing the run makes, and whether the sandbox is open, as far as
        this run tried."""
        trace = self._backend.run.trace
        trace.start()
        trace.update(self._trace_metadata())
        starts_thread = self._starts_thread(state)
        task_type = None if starts_thread else state.get("open_swe_thread_task_type")
        if starts_thread:
            # Charts count threads by their first run, since they can count runs but not
            # the distinct threads they belong to.
            trace.update({"thread_start": True})
        elif task_type and task_type != _PENDING_TASK:
            trace.update({"thread_task_type": task_type})
        trace.tag(self._backend.run.catalog.trace_tags)
        # A run whose catalog names no sandbox ends here, on its trace, before it does anything.
        if self._backend.awaiting_adoption:
            # A worker never acts on its grant: it has no identity until it adopts one.
            await self._ensure_adopted(state)
            trace.update(self._trace_metadata())
        binds_later = self._binds_later
        for read in self._read_ahead:
            read()
        # What an earlier run left unsent goes out before anything this one does.
        self._backend.outbox.adopt(state)
        invocation = self._invocation()
        if state.get("open_swe_prepared_for") == invocation:
            await self._load_tool_specs()
            return None, True
        # Asking for the sandbox takes a round trip; reading the tool specs needs none of
        # it, nor does preparing need them, and classifying the thread's route neither,
        # which goes on while it prepares.
        opening = asyncio.create_task(self._opened(runtime))
        loading = asyncio.create_task(self._load_tool_specs())
        with self._labeled():
            classifying = self._loop.classify_ahead(state)
        binding = SandboxBinding.of(self._backend.run)
        if binds_later:
            # Neither preparing nor the first model call needs the sandbox: the backend hears
            # of it once it is open, and the run's first tool call waits for that.
            binding.start(self._backend, run_id(), opening)
        try:
            opened = OpenedSandbox() if binds_later else await self._proxied(runtime, await opening)
            pre = self._backend.run.catalog.prepared
            receipts = self._backend.outbox.receiving()
            memory_guidance = self._memory_guidance(runtime)
            pre_prepared = (
                self._from_pre_prepared(
                    Prepared.model_validate(pre),
                    state,
                    has_unsent_receipts=bool(receipts.queued or receipts.events),
                    memory_guidance=memory_guidance,
                )
                if binds_later and pre is not None
                else None
            )
            if pre_prepared is not None:
                prepared = pre_prepared
            else:
                # Not behind the outbox: what an earlier run left unsent changes nothing here.
                prepared = await call(
                    self._backend,
                    PREPARE,
                    prepare_call(
                        Prepare,
                        run_id(),
                        state,
                        graph=self._backend.run.graph,
                        in_sandbox=True,
                        sandbox_id=opened.sandbox_id,
                        sandbox_error=opened.error,
                        # What the first model call would ask next comes back with the preparation.
                        inbox=self._inbox_read().model_dump(mode="json")
                        if self._inbox is not None
                        else None,
                        bind_later=binds_later,
                        memory_guidance=memory_guidance,
                    ),
                )
            if prepared.jump_to == "end":
                binding.abandon()
                return _apply(prepared), False
            await loading
            self._prepared_inbox.get(self._backend.run).keep(prepared.inbox)
            # What the backend's preparation writes wins over where a turn starts from.
            starting = self._loop.starting()
            held = {**state.get(STATE_KEY, {}), **prepared.update}
            route_task: asyncio.Future[Route] | None = classifying
            if prepared.preclassified_route is not None:
                if classifying is not None:
                    classifying.cancel()
                done_route: asyncio.Future[Route] = asyncio.get_running_loop().create_future()
                done_route.set_result(
                    Route(
                        prepared.preclassified_route,
                        persist=prepared.preclassified_persist,
                        answers=dict(prepared.preclassified_answers),
                    )
                )
                route_task = done_route
            with self._labeled():
                routed = await self._loop.routed(held, state["messages"], route_task)
            prepared.update.update(routed)
            # The route the classifier chose, next to the model a person picked on the trace.
            if (route := self._backend.run.route) not in (None, "default"):
                trace.update({"model_route": route})
            # What Jev said the request is, on both arms of the routing experiment.
            if classified := self._backend.run.classified:
                trace.update(classified)
        except BaseException:
            # The run ends here, so nothing waits for the sandbox it was reporting.
            binding.abandon()
            raise
        finally:
            if not binds_later:
                opening.cancel()
            loading.cancel()
            if classifying is not None:
                classifying.cancel()
        update = _apply(prepared.model_copy(update={"update": {**starting, **prepared.update}}))
        self._backend.outbox.notify(RUN_STARTED, self._started(state, prepared))
        update = {**update, "open_swe_prepared_for": invocation}
        if (thread_id := self._thread_id()) is not None:
            update["open_swe_thread"] = thread_id
        if classified and (starts_thread or task_type == _PENDING_TASK):
            task_type = self._accepted_task_type(classified, prepared)
            if task_type:
                trace.update({"thread_task_type": task_type})
            update["open_swe_thread_task_type"] = task_type or _PENDING_TASK
        elif starts_thread and "open_swe_thread_task_type" in state:
            # A Slack branch may inherit the source's route, but never its task.
            update["open_swe_thread_task_type"] = None
        return update, opened.error is None

    def _accepted_task_type(
        self, classified: Mapping[str, JsonValue], prepared: Prepared
    ) -> str | None:
        rules = self._loop.rules.routing
        if rules is not None and rules.preclassified_route is not None:
            outcome = rules.preclassified_task_type_outcome
        elif prepared.preclassified_route is not None:
            outcome = prepared.preclassified_task_type_outcome
        else:
            outcome = classified.get("jev_task_type_outcome")
        task = classified.get("jev_task_type")
        if outcome == "accepted" and isinstance(task, str) and task != TaskRoute.NO_TASK:
            return task
        return None

    def _memory_guidance(self, runtime: Runtime) -> bool:
        """Whether MDA mounts memory on this run, by ``memory.memory_is_internal``'s rule: a
        run a channel started mounts it only from Slack, any other only where its scope is
        internal."""
        scope = self._backend.run.catalog.memory
        if scope is None or not scope.internal:
            return False
        auth_user: object = get_config().get("configurable", {}).get("langgraph_auth_user")
        channel_fields = (
            auth_user.get(key) if isinstance(auth_user, Mapping) else getattr(auth_user, key, None)
            for key in ("mda_source_provider", "mda_source_thread_id")
        )
        if not all(isinstance(field, str) and field.strip() for field in channel_fields):
            return True
        origin = runtime.thread.origin if isinstance(runtime, ManagedRuntime) else None
        return origin is not None and origin.channel.provider == INTERNAL_CHANNEL_PROVIDER

    @staticmethod
    def _from_pre_prepared(
        prepared: Prepared,
        state: RunState,
        *,
        has_unsent_receipts: bool = False,
        memory_guidance: bool,
    ) -> Prepared | None:
        """Validate and filter pre-prepared context against checkpointed ``state``.

        Returns ``None`` to fall back to ``/agent-api/prepare`` when the checkpoint has no
        baseline system prompt or when execution instructions changed since it was rendered.
        """
        held_before = state.get(STATE_KEY, {})
        if not isinstance(held_before.get("rendered_system_prompt"), str):
            return None
        # Prepared ahead for a run with memory, it lacks the note that the prompt's memory
        # guidance does not apply.
        if not memory_guidance:
            return None
        if (
            prepared.execution_prompt is not None
            and held_before.get("rendered_execution_prompt") != prepared.execution_prompt
        ):
            return None
        updates: dict[str, object] = {}
        if has_unsent_receipts and prepared.inbox is not None:
            updates["inbox"] = None
        visible = dynamic_context_hashes_from_messages(
            [{"content": message.content} for message in visible_messages(state)]
        )
        if visible and prepared.messages:
            kept: list[dict[str, JsonValue]] = []
            for raw in prepared.messages:
                data = raw.get("data")
                content = data.get("content") if isinstance(data, Mapping) else None
                context_hash = dynamic_context_hash(content) if isinstance(content, str) else None
                if context_hash is not None and context_hash in visible:
                    continue
                kept.append(raw)
            if len(kept) != len(prepared.messages):
                updates["messages"] = kept
        return prepared.model_copy(update=updates) if updates else prepared

    def _started(self, state: RunState, prepared: Prepared) -> RunStarted:
        """The run's start, for the transcript to open its turn and the thread to record it."""
        held = {**state.get(STATE_KEY, {}), **prepared.update}

        def chosen(key: str) -> str | None:
            value = held.get(key)
            return value if isinstance(value, str) else None

        return RunStarted(
            run_id=run_id(),
            humans=human_messages(since_last_reply(state["messages"])),
            model_id=chosen("selected_model_id"),
            effort=chosen("selected_effort"),
            model_route=kept_route(self._backend.run.route or held.get("model_route")),
            model_experiment=self._backend.run.catalog.loop.model_experiment,
            invocation_id=self._backend.invocation_id,
            sender=prepared.sender,
        )

    async def _load_tool_specs(self) -> None:
        async with trace("tool_specs.load", run_type="chain") as span:
            run = self._backend.run
            source = await run.load_tool_specs(run_id())
            if source is not None:
                key = ListedSpecs.key(run.catalog)
                span.add_metadata(
                    {
                        "tool_specs_from": source,
                        "tool_specs_kept_by": None if key is None else key[0],
                    }
                )

    async def _proxied(self, runtime: Runtime, opened: OpenedSandbox) -> OpenedSandbox:
        """``opened``, once it has booted with the run's proxy config written there; or why it
        could not be. An external sandbox keeps its own.

        Preparing works in the sandbox here (a review fetches its pull request there, a task
        worker attaches to its coordinator's), through the backend's commands, which MDA
        writes no proxy config before.
        """
        if (
            opened.sandbox_id is None
            or self._boot_sandbox is None
            or self._backend.run.sandbox.proxy_config is None
        ):
            return opened
        async with trace("sandbox.proxy_first_write", run_type="chain"):
            booted = await self._boot_sandbox(runtime)
        return opened if booted.error is None else booted

    async def _opened(self, runtime: Runtime) -> OpenedSandbox:
        if self._open_sandbox is None:
            return OpenedSandbox()
        # The run's first model call waits on this, and nothing else in the trace shows it.
        async with trace("sandbox.open", run_type="chain"):
            return await self._open_sandbox(runtime)

    async def _ensure_adopted(self, state: Mapping[str, object]) -> None:
        """Adopt a launched worker's run token before acting on any hook, including after a drain."""
        if self._backend.awaiting_adoption:
            await self._backend.run.adopt_current(run_id(), state=state)

    @hook_config(can_jump_to=["end"])
    async def abefore_model(self, state: RunState, runtime: Runtime) -> dict[str, object] | None:
        try:
            return await self._before_model_hook(state, runtime)
        except Exception, asyncio.CancelledError:
            await self._finish_team_review(cancel=True)
            raise

    async def _before_model_hook(
        self, state: RunState, runtime: Runtime
    ) -> dict[str, object] | None:
        await self._ensure_adopted(state)
        self._backend.outbox.adopt(state)
        if self._loop.rules.offload_conversation:
            return self._carrying(state, await self._offload(state, runtime))
        update = await self._before_model(state)
        if update is not None and update.get("jump_to") == "end":
            return self._carrying(state, update)
        if self._pre_model:
            merged: dict[str, object] = dict(update) if update is not None else {}
            current = cast(
                AgentState,
                {
                    **state,
                    **merged,
                    **(
                        {
                            "messages": add_messages(
                                [*cast("list[BaseMessage]", state.get("messages", []))],
                                [*cast("list[BaseMessage]", merged["messages"])],
                            )
                        }
                        if "messages" in merged
                        else {}
                    ),
                },
            )
            for step in self._pre_model:
                step_update = await step(current, runtime)
                if not step_update:
                    continue
                if "messages" in step_update:
                    added = cast("list[BaseMessage]", step_update["messages"])
                    existing = cast("list[BaseMessage]", merged.get("messages", []))
                    merged["messages"] = [*existing, *added]
                    current = cast(
                        AgentState,
                        {
                            **current,
                            "messages": add_messages(
                                [*cast("list[BaseMessage]", current.get("messages", []))],
                                [*added],
                            ),
                        },
                    )
                for key, value in step_update.items():
                    if key != "messages":
                        merged[key] = value
                        current = cast(AgentState, {**current, key: value})
                if merged.get("jump_to") == "end":
                    break
            update = merged or None
        return self._carrying(state, update)

    async def _offload(self, state: RunState, runtime: Runtime) -> dict[str, object]:
        """Summarize the conversation now, as the run was asked to, and end the run."""
        # Where MDA's own summarization keeps the history: the sandbox.
        files = getattr(runtime, "backend", None)
        if not isinstance(files, BackendProtocol):
            raise BackendCallError("The run has no files to offload the conversation to")
        update = await RequestedOffload(self._models.get(self._backend.run), files).offload(
            state, runtime
        )
        return {**update, "jump_to": "end"}

    async def _before_model(self, state: RunState) -> dict[str, object] | None:
        inbox = await self._read_inbox()
        # The phase sees what the inbox brought, as the model will.
        with_inbox = {
            **state,
            "messages": [*state["messages"], *messages_from_dict(inbox.messages)],
            STATE_KEY: {**state.get(STATE_KEY, {}), **inbox.update},
        }
        planned = await self._loop.before_model(with_inbox)
        if planned.jump_to is not None:
            # No model call answers the inbox now: it stays for the run that comes next.
            return _apply(planned)
        if inbox.items.queued or inbox.items.events:
            # Alongside the call it is answered by, as the transcript's reports go.
            self._backend.outbox.received(InboxReceipt(run_id=run_id(), items=inbox.items))
        update = _apply(
            planned.model_copy(
                update={
                    "messages": [*inbox.messages, *planned.messages],
                    "update": {**inbox.update, **planned.update},
                }
            )
        )
        if planned.call is not None:
            update["open_swe_call"] = planned.call.model_dump()
        return update

    async def _read_inbox(self) -> Inbox:
        if (prepared := self._prepared_inbox.get(self._backend.run).take()) is not None:
            return prepared
        if self._inbox is None:
            return Inbox()
        if (ahead := self._inbox_ahead.get(self._backend.run).take()) is not None:
            try:
                return await ahead
            except Exception:
                # Read again, which fails the run as any read would if the backend still does.
                logger.info("The inbox read ahead of the model call failed", exc_info=True)
        return await call(self._backend, INBOX, self._inbox_read())

    def _inbox_read(self) -> InboxRead:
        # With what earlier calls received, so none of it comes again.
        return InboxRead(
            run_id=run_id(), spec=self._inbox, received=self._backend.outbox.receiving()
        )

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        await self._ensure_adopted(request.state)
        run = self._backend.run
        with self._labeled():
            if (
                run.graph == "reviewer"
                and (invocation_run := _current_run_id()) is not None
                and not _run_attempt()
                and invocation_run not in (tasks := self._team_reviews.get(run))
            ):
                tasks[invocation_run] = asyncio.create_task(
                    TeamReview.run(self._backend, invocation_run)
                )
            try:
                response = await self._call_model(request, handler)
            except Exception, asyncio.CancelledError:
                await self._finish_team_review(cancel=True)
                raise
        update: dict[str, object] = {}
        # A web follow-up the run took just now moves its answers there before any tool the
        # reply calls, or a reply posted for the model, reads where they go.
        if (moved := self._loop.moved_to_web(request.state)) is not None:
            update[STATE_KEY] = moved
        # The reply's report rides with the reply into the run's checkpoint.
        if (carried := self._backend.outbox.carried(request.state)) is not None:
            update[OUTBOX_KEY] = carried
        if not update:
            return response
        return ExtendedModelResponse(model_response=response, command=Command(update=update))

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        await self._ensure_adopted(request.state)
        # A run resumed at its tools reads the inbox ahead from here, so the receipts its
        # checkpoint carries must be held first, or the read gets their items again.
        self._backend.outbox.adopt(request.state)
        ahead = self._inbox_ahead.get(self._backend.run)
        ahead.calling += 1
        try:
            with self._labeled():
                result = await handler(request)
        except Exception, asyncio.CancelledError:
            await self._finish_team_review(cancel=True)
            raise
        finally:
            ahead.calling -= 1
        if not ahead.calling and self._inbox is not None:
            # The step's last tool call: its next model call reads the inbox from here, so
            # the read overlaps the step starting rather than delaying the model call.
            ahead.start(call(self._backend, INBOX, self._inbox_read()))
        # The call's reports, and its subagent's, ride with its result into the checkpoint.
        messages = (
            [result]
            if isinstance(result, ToolMessage)
            else result.update.get("messages", [])
            if isinstance(result.update, dict)
            else []
        )
        carried = self._backend.outbox.carried(
            {**request.state, "messages": add_messages(request.state["messages"], messages)}
        )
        if carried is None:
            return result
        if isinstance(result, ToolMessage):
            return Command(update={"messages": [result], OUTBOX_KEY: carried})
        if isinstance(result.update, dict):
            return dataclasses.replace(result, update={**result.update, OUTBOX_KEY: carried})
        return result

    async def _finish_team_review(self, *, cancel: bool = False) -> None:
        run = self._backend.run
        if (
            run.graph == "reviewer"
            and (invocation_run := _current_run_id()) is not None
            and (task := self._team_reviews.get(run).get(invocation_run)) is not None
        ):
            if not cancel:
                _, pending = await asyncio.wait((task,), timeout=_SHADOW_REVIEW_GRACE_SECONDS)
                if not pending:
                    if not task.cancelled():
                        task.result()
                    await TeamReview.publish(self._backend, invocation_run)
                    return
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if not cancel:
                await TeamReview.publish(self._backend, invocation_run)

    def _labeled(self) -> AbstractContextManager[None]:
        """Tag the call made inside with the person, repo and branch."""
        run = self._backend.run
        return run.trace.labeled({**self._trace_metadata(), **turn_git(run).known()})

    async def _call_model(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        try:
            # Before this call's model is swapped in, the model deepagents' summarization
            # compacts for: the call is checked against it as it goes out.
            with routing_from(request.model):
                response = await self._call_planned(request, handler)
        except GraphBubbleUp:
            # Paused before the call for an MCP server's connection the person has not
            # granted; another model would be paused alike.
            raise
        except RoutedContextOverflowError:
            raise
        except Exception as exc:
            await self._report_failure(exc)
            raise
        if any(is_model_failure_reply(message) for message in response.result):
            self._replies.report(request, response)
        return response

    async def _call_planned(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        trace = self._backend.run.trace
        own = self._own_model()
        own_spec: ModelSpec | None = None
        if own is not None:
            # The run's own model, unless the loop names another for this call.
            request = request.override(model=own)
            models = self._backend.run.catalog.models
            if models is not None:
                own_spec = models.model
                trace.record_model(own_spec.model_id)
        raw = request.state.get("open_swe_call")
        if not isinstance(raw, Mapping):
            with _REPLY_MODEL.set(own_spec):
                return await handler(request)
        planned = ModelCall.model_validate(raw)
        model = (
            planned.vision if planned.vision is not None and _has_image(request) else planned.model
        )
        if model is not None:
            request = request.override(model=build_model(model))
            trace.record_model(model.model_id)
        fallback = planned.fallback
        trace.record_configured_fallback(fallback.model_id if fallback is not None else None)
        planned_spec = model or own_spec
        planned_model_id = planned_spec.model_id if planned_spec is not None else None
        fell_back: ModelFallback | None = (
            {"planned": planned_model_id, "answered": fallback.model_id}
            if fallback is not None and planned_model_id is not None
            else None
        )
        on_fallback_now = False

        def attempting(on_fallback: bool) -> None:
            nonlocal on_fallback_now
            on_fallback_now = on_fallback
            attempted = fallback if on_fallback else model
            if attempted is not None:
                trace.record_model(attempted.model_id)

        async def attempt(attempt_request: ModelRequest) -> ModelResponse:
            answering = fell_back if on_fallback_now else None
            spec = fallback if on_fallback_now else planned_spec
            with _ON_FALLBACK.set(answering), _REPLY_MODEL.set(spec):
                response = await handler(attempt_request)
            if answering is not None:
                trace.record_fallback(answering["planned"], answering["answered"])
            return response

        # As the in-process graph did: another provider, and this one again, before
        # failing the run. Without a fallback the call is made once, but still through
        # here, which first checks the run may call models as whoever it acts for.
        async def call_planned(planned_request: ModelRequest) -> ModelResponse:
            return await call_with_fallback(
                planned_request,
                attempt,
                None if fallback is None else lambda: build_model(fallback),
                attempting=attempting,
            )

        return await RUN_GATEWAY.call(request, call_planned, run=self._backend.run)

    async def _report_failure(self, exc: Exception) -> None:
        code = classify_exception(exc)
        logger.exception("Model call failed the run", extra={"model_call_failure": {"code": code}})
        if code is not None:
            await report_model_failure(self._backend, exc, code)

    @hook_config(can_jump_to=["model", "end"])
    async def aafter_model(self, state: RunState, runtime: Runtime) -> dict[str, object] | None:  # noqa: ARG002
        try:
            await self._ensure_adopted(state)
            self._backend.outbox.adopt(state)
            return self._carrying(state, await self._after_model(state))
        except Exception, asyncio.CancelledError:
            await self._finish_team_review(cancel=True)
            raise

    async def _after_model(self, state: RunState) -> dict[str, object] | None:
        last = state["messages"][-1] if state["messages"] else None
        # Only an answer that calls no tool may owe a reply or a CLI result.
        if not self._loop.looks_at_answers or (isinstance(last, AIMessage) and last.tool_calls):
            return None
        return _apply(await self._loop.after_model(state))

    async def aafter_agent(self, state: RunState, runtime: Runtime) -> dict[str, object] | None:  # noqa: ARG002
        try:
            await self._ensure_adopted(state)
            self._backend.outbox.adopt(state)
            git = turn_git(self._backend.run)
            git.finish()
            update = await self._after_agent(state)
            if carried := await git.carried_update():
                update = {**(update or {}), **carried}
            await self._finish_team_review()
            # What the backend has not taken by now waits in the thread's state for its next run.
            return self._carrying(state, update)
        except Exception, asyncio.CancelledError:
            await self._finish_team_review(cancel=True)
            raise

    async def _after_agent(self, state: RunState) -> dict[str, object] | None:
        run = self._backend.run
        try:
            self._loop.after_agent(state)
            # Not before the backend took the run's reports: once the run is done, its
            # completion closes the transcript turn, and a report after that is lost.
            await self._backend.outbox.drain()
            return None
        except BackendCallError:
            logger.warning("The backend's end-of-run hooks failed", exc_info=True)
            return None
        finally:
            try:
                await self._bound_at_end()
            finally:
                git = turn_git(run)
                run.trace.end(self._trace_metadata(), git.finished, git.start_commits)

    async def _bound_at_end(self) -> None:
        """Let a sandbox the run opened behind its preparation be bound to the thread before
        the run ends, so the thread is never left with a sandbox it is not bound to.

        A run that called no tool ends as it would have with a sandbox it could not open.
        """
        bound = await SandboxBinding.of(self._backend.run).settled()
        if bound is not None and bound.error is not None:
            logger.warning(
                "The run ended without a sandbox it never needed", extra={"cause": bound.error}
            )


class ReportRepliesMiddleware(AgentMiddleware):
    """Hand each reply to the backend, where the graph's transcript and usage middleware see it.

    The run never waits for it: each reply is stamped here with what the run's usage
    counts it by, and the report goes out in line behind the tool calls it follows.
    """

    def __init__(self, backend: OpenSweBackend) -> None:
        self._backend = backend

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        if namespace():
            response = await handler(request)
        else:
            # Only the agent's own replies time a send; a subagent's come after them.
            first = FirstOutput()
            with first.watching():
                response = await handler(request)
            first.stamp(response.result)
        self.report(request, response)
        return response

    def report(self, request: ModelRequest, response: ModelResponse) -> None:
        """Stamp ``response``'s replies and queue them for the backend."""
        held = request.state.get(STATE_KEY)
        held = held if isinstance(held, Mapping) else {}
        # The run's own route, which a route Jev was unsure of never leaves in ``held``.
        route = kept_route(self._backend.run.route or held.get("model_route"))
        experiment = self._backend.run.catalog.loop.model_experiment
        # Read per call: a worker learns its invocation only once it adopts its run.
        invocation_id = self._backend.invocation_id
        fell_back = _ON_FALLBACK.get()
        inside = namespace()
        model = _REPLY_MODEL.get() if not inside else None
        model_id = model.model_id if model is not None else None
        effort = model.reasoning_effort if model is not None else None
        selection = held.get(MODEL_SELECTION_KEY) if not inside else None
        attempt = _run_attempt() if not inside else None
        switch = (
            self._switch(request, held, model_id, fell_back=fell_back is not None)
            if model_id
            else None
        )
        for message in response.result:
            if isinstance(message, AIMessage):
                message.response_metadata = {
                    **message.response_metadata,
                    **({MODEL_FALLBACK_KEY: dict(fell_back)} if fell_back else {}),
                    **({MODEL_SWITCH_KEY: dict(switch)} if switch else {}),
                    **({REPLY_MODEL_ID_KEY: model_id} if model_id else {}),
                    **({REPLY_MODEL_EFFORT_KEY: effort} if effort else {}),
                    **({MODEL_SELECTION_KEY: selection} if selection is not None else {}),
                    **({RUN_ATTEMPT_KEY: attempt} if attempt is not None else {}),
                    **({} if inside else {RUN_STARTED_AT_KEY: self._backend.run.started_at_ms}),
                    **(
                        {
                            MODEL_ROUTE_KEY: route,
                            MODEL_ROUTE_KEPT_KEY: self._backend.run.route_kept,
                        }
                        if route
                        else {}
                    ),
                    **({MODEL_EXPERIMENT_KEY: experiment} if experiment else {}),
                    **(
                        {
                            "open_swe_invocation_id": invocation_id,
                            "open_swe_run_id": invocation_id,
                        }
                        if invocation_id
                        else {}
                    ),
                }
        answered = _ANSWERED.get(self._backend.run)
        self._backend.outbox.replied(
            ModelResult(
                run_id=run_id(),
                namespace=inside,
                response=_json_dicts.validate_python(messages_to_dict(response.result)),
                # A subagent's own messages are its task, never something a person said.
                humans=[]
                if inside
                else human_messages(
                    [
                        message
                        for message in since_last_reply(request.messages)
                        if not OutputLimitContinuationMiddleware.is_nudge(message)
                    ]
                ),
                mid_turn=not inside and answered.yet,
                first_in_thread=not inside and self._first_in_thread(request.state),
                model_route=route,
            )
        )
        if not inside:
            answered.yet = True

    def _switch(
        self,
        request: ModelRequest,
        held: Mapping[str, object],
        model_id: str,
        *,
        fell_back: bool,
    ) -> ModelSwitch | None:
        """How the reply's model differs from the one that wrote the conversation's previous
        reply; None when it is the same model, or no earlier reply says which it was."""
        previous = next(
            (
                message.response_metadata
                for message in reversed(request.messages)
                if isinstance(message, AIMessage)
                and isinstance(message.response_metadata.get(REPLY_MODEL_ID_KEY), str)
            ),
            None,
        )
        if previous is None or previous[REPLY_MODEL_ID_KEY] == model_id:
            return None
        previous_model = cast(str, previous[REPLY_MODEL_ID_KEY])
        planned = request.state.get("open_swe_call")
        vision = ModelCall.model_validate(planned).vision if isinstance(planned, Mapping) else None
        reason: ModelSwitchReason
        if fell_back or previous.get(MODEL_FALLBACK_KEY):
            reason = "provider_fallback"
        elif vision is not None and vision.model_id in (model_id, previous_model):
            reason = "image_input"
        elif held.get("requested_model") == model_id:
            reason = "requested"
        elif self._backend.run.route in ROUTES:
            reason = "routed"
        else:
            reason = "other"
        return {"previous": previous_model, "reason": reason}

    @staticmethod
    def _first_in_thread(state: Mapping[str, object]) -> bool:
        """Whether no model has answered on the thread yet, in any of its runs.

        Only a provider's reply carries usage: a failed call's stand-in leaves the next
        call first. Summarization keeps the messages it hides in state.
        """
        messages = state.get("messages")
        return not any(
            isinstance(message, AIMessage) and message.usage_metadata
            for message in (messages if isinstance(messages, list) else [])
        )


async def reported(
    backend: OpenSweBackend,
    request: ToolCallRequest,
    handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
) -> ToolMessage | Command:
    """Run ``request``, telling the backend it started and how it ended.

    The reports go out alongside the call rather than before it. A ``task`` call's
    subagent runs here, so every call made within it names the ``task`` call.
    """
    tool_call_id = request.tool_call.get("id")
    if not tool_call_id:
        return await handler(request)
    report = tool_report(
        name=request.tool_call["name"],
        arguments=request.tool_call["args"],
        tool_call_id=tool_call_id,
    )
    backend.outbox.started(report)
    try:
        with subagent_of(tool_call_id), reporting(tool_call_id):
            result = await handler(request)
    except asyncio.CancelledError, GraphBubbleUp:
        # A stopped call stays open, as it does in-process, and so does one paused for
        # a connection the person has not granted: it runs again once they do.
        raise
    except Exception as exc:
        failure = ToolMessage(
            content=f"{type(exc).__name__}: {exc}", tool_call_id=tool_call_id, status="error"
        )
        backend.run.tool_finished(report, failure)
        raise
    backend.run.tool_finished(report, _tool_message(result, tool_call_id))
    return result


class RuntimeToolsMiddleware(AgentMiddleware):
    """Report every tool call this runtime makes to the backend's transcript.

    ``FileToolsMiddleware`` reports the file and shell calls itself, as ``reported``
    is around the checks it applies; ``reported_elsewhere`` names them.
    """

    def __init__(self, backend: OpenSweBackend, reported_elsewhere: Collection[str]) -> None:
        self._backend = backend
        self._served = frozenset(reported_elsewhere)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        if request.tool_call["name"] in self._served:
            return await handler(request)
        return await reported(self._backend, request, handler)


class _Launched(BaseModel):
    thread_id: str
    run_id: str


class _LaunchErrors(logging.Filter):
    """What ``start_async_task`` failed with: deepagents logs the exception, then answers with text."""

    def __init__(self) -> None:
        super().__init__()
        self._caught: ContextVar[list[BaseException] | None] = ContextVar(
            "open_swe_launch_errors", default=None
        )

    def filter(self, record: logging.LogRecord) -> bool:
        caught = self._caught.get()
        if caught is not None and isinstance(record.args, tuple):
            caught.extend(arg for arg in record.args if isinstance(arg, BaseException))
        return True

    @contextmanager
    def catching(self) -> Iterator[list[BaseException]]:
        caught: list[BaseException] = []
        token = self._caught.set(caught)
        try:
            yield caught
        finally:
            self._caught.reset(token)


_LAUNCH_ERRORS: Final = _LaunchErrors()
logging.getLogger(async_subagents.__name__).addFilter(_LAUNCH_ERRORS)


def _transient(error: BaseException) -> bool:
    """Whether MDA may start the worker if asked again: it did not answer, or was overloaded or failing."""
    if isinstance(error, APIStatusError):
        return error.status_code == 429 or error.status_code >= 500
    return isinstance(
        error, httpx.TransportError | APIConnectionError | TimeoutError | ConnectionError
    )


class AsyncWorkerLaunchMiddleware(AgentMiddleware):
    """Launch task workers with deepagents' ``start_async_task``, each an Open SWE worker.

    The launch would hand the worker this run's context, run token included, so the
    worker would act as this run; and deepagents would wake this agent with the
    worker's context when the worker ends. Instead the worker gets a worker grant to
    adopt a run token of its own, and no assistant of this agent's to wake. Open SWE
    registers it under this agent's task and returns its results as task messages,
    so deepagents does not track the task here, and its own task tools stay unused.

    A launch MDA failed to start for a reason that may pass is made again, for the
    same tool call, with a grant for that same call: a worker an earlier attempt
    started after all is returned, and of two such threads only the first to register
    becomes the worker, the other refused and stopped.
    """

    def __init__(self, backend: OpenSweBackend) -> None:
        self._backend = backend
        self._tools = OfferedTools(backend)

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        # deepagents' launch, with the worker's model to pick as well.
        tools = [
            self._tools.extended(tool, _WORKER_PROPERTIES)
            if isinstance(tool, BaseTool) and tool.name == LAUNCH_WORKER_TOOL
            else tool
            for tool in request.tools
        ]
        return await handler(request.override(tools=tools))

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        tool_call = request.tool_call
        tool_call_id = tool_call.get("id") or ""
        if tool_call["name"] in _TRACKED_BY_OPEN_SWE:
            return _refused(
                tool_call["name"],
                tool_call_id,
                "Robin tracks its workers itself: use task_status, message_task_thread "
                "or control_worker instead.",
            )
        if tool_call["name"] != LAUNCH_WORKER_TOOL:
            return await handler(request)
        args = tool_call["args"]
        description = args.get("description")
        picked = (args.get("model_id"), args.get("effort"))
        if any(value is not None and not isinstance(value, str) for value in picked):
            return _refused(tool_call["name"], tool_call_id, "model_id and effort must be strings.")
        model_id, effort = (
            value.strip() if isinstance(value, str) and value.strip() else None for value in picked
        )
        launch = Launch(
            tool_call_id=tool_call_id,
            instructions=description if isinstance(description, str) else "",
            model_id=model_id,
            effort=effort,
            user_requested=args.get("user_requested") is True,
            inherits_auto=model_id is None
            and model_route(request.state, self._backend.run) == "auto",
        )
        request = request.override(
            tool_call={
                **tool_call,
                "args": {k: v for k, v in args.items() if k not in _WORKER_PROPERTIES},
            }
        )
        try:
            return await self._launch(request, handler, launch)
        except BackendCallError as exc:
            return _refused(tool_call["name"], tool_call_id, str(exc))

    async def _launch(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
        launch: Launch,
    ) -> ToolMessage | Command:
        tool_call = request.tool_call
        tool_call_id = tool_call.get("id") or ""
        waits = iter(_LAUNCH_RETRY_SECONDS)
        while True:
            reply = await call(self._backend, LAUNCH_WORKER, launch)
            if reply.worker is not None:
                # A replay of a launch that already made its worker.
                return _worker_message(reply.worker, tool_call_id)
            if reply.grant is None or reply.assignment is None:
                raise BackendCallError("launch_worker returned no grant")
            if reply.model_id is None and (launch.model_id or launch.effort):
                raise BackendCallError(
                    "This deployment can't pick a worker's model yet; launch it without "
                    "model_id and effort, or try again in a few minutes."
                )
            # The worker is told its assignment as Open SWE words it, not the bare description.
            launched_call = ToolCall(
                name=tool_call["name"],
                args={**tool_call["args"], "description": reply.assignment},
                id=tool_call.get("id"),
            )
            with _LAUNCH_ERRORS.catching() as errors:
                result = await handler(
                    request.override(
                        tool_call=launched_call,
                        runtime=_launch_runtime(
                            request.runtime,
                            reply.grant,
                            # A worker runs on its coordinator's catalog until it adopts its own.
                            _json_object.validate_python(
                                self._launch_catalog(launch, reply).model_dump(mode="json")
                            ),
                        ),
                    )
                )
            if (launched := _launched_task(result)) is not None:
                # Registered on the model the backend resolved, as the worker's grant is.
                resolved = launch.model_copy(
                    update={
                        "model_id": reply.model_id,
                        "effort": reply.effort,
                        "inherits_auto": reply.inherits_auto,
                    }
                )
                return await self._register(resolved, launched, tool_call_id)
            if any(map(_transient, errors)) and (wait := next(waits, None)) is not None:
                logger.warning(
                    "MDA did not start a task worker; launching it again",
                    extra={"tool_call_id": tool_call_id, "wait_seconds": wait},
                    exc_info=errors[-1],
                )
                await asyncio.sleep(wait)
                continue
            return _refused(tool_call["name"], tool_call_id, _not_launched(result, tool_call_id))

    def _launch_catalog(self, launch: Launch, reply: LaunchReply) -> Catalog:
        """The catalog the worker's graph is built from until it adopts its own: its
        coordinator's, with the model the backend resolved for the worker, which deepagents
        summarizes with. That differs from the coordinator's when picked, or when routing
        moved the thread off the model the coordinator's run started on.

        It names no sandbox: the coordinator's catalog was planned as its run started, maybe
        before its thread had one, so only the worker's adopted catalog names the sandbox
        they share.
        """
        catalog = self._backend.run.catalog.names_only().model_copy(update={"sandbox": None})
        models = catalog.models
        picked = launch.model_id is not None or launch.effort is not None
        # The graph keeps its model for the whole run, past the backend's Fable switch,
        # so a Fable pick takes it only from its adopted catalog's own calls.
        if models is None or reply.model_id is None or reply.model_id in FABLE_MODEL_IDS:
            return catalog
        if not picked and reply.model_id == models.model.model_id:
            return catalog
        model = chosen_model(reply.model_id, reply.effort, fallbacks=FallbackModels.of(models))
        return catalog.model_copy(update={"models": models.model_copy(update={"model": model})})

    async def _register(
        self, launch: Launch, launched: _Launched, tool_call_id: str
    ) -> ToolMessage | Command:
        try:
            registered = await call(
                self._backend,
                WORKER_LAUNCHED,
                Launched(
                    **launch.model_dump(),
                    worker_thread_id=launched.thread_id,
                    worker_run_id=launched.run_id,
                ),
            )
        except BackendCallError:
            # The worker is running and registers itself when it adopts its run token;
            # reporting a failed launch would only start a second worker.
            logger.warning("The backend did not register a launched worker", exc_info=True)
            return _worker_message({"worker_thread_id": launched.thread_id}, tool_call_id)
        message = _worker_message(registered.worker, tool_call_id)
        if registered.task_context is None:
            return message
        # The first worker made the thread its task's coordinator: the run's later calls
        # tell the model the task, as the next run's catalog will.
        return Command(
            update={
                "messages": [message],
                STATE_KEY: {JOINED_TASK_CONTEXT: registered.task_context},
            }
        )


def _launch_runtime(runtime: ToolRuntime, grant: str, catalog: dict[str, JsonValue]) -> ToolRuntime:
    """The tool runtime the launch sees: a worker grant for context, in place of the run's."""
    context = RunContext.model_validate(runtime.context or {})
    return dataclasses.replace(
        runtime,
        context={
            "graph": "agent",
            WORKER_GRANT_KEY: grant,
            CATALOG_KEY: catalog,
            "origin": context.origin or "automation",
            "owner_ls_user_id": context.owner_ls_user_id,
            "visibility": context.visibility,
            # A worker's conversation traces where its coordinator's does.
            **({"__trace_project": context.trace_project} if context.trace_project else {}),
        },
    )


def _launched_task(result: ToolMessage | Command) -> _Launched | None:
    """The thread and run ``start_async_task`` launched, from the task it would track."""
    update = result.update if isinstance(result, Command) else None
    tasks = update.get("async_tasks") if isinstance(update, Mapping) else None
    if not isinstance(tasks, Mapping) or len(tasks) != 1:
        return None
    [task] = tasks.values()
    return _Launched.model_validate(task)


def _not_launched(result: ToolMessage | Command, tool_call_id: str) -> str:
    cause = _tool_message(result, tool_call_id).text.strip() or "MDA started no worker."
    return (
        f"The worker did not launch. {cause} Calling start_async_task again is safe: "
        "one launch never starts more than one worker."
    )


def _worker_message(worker: object, tool_call_id: str) -> ToolMessage:
    return ToolMessage(
        content=json.dumps(worker), tool_call_id=tool_call_id, name=LAUNCH_WORKER_TOOL
    )


def _refused(name: str, tool_call_id: str, reason: str) -> ToolMessage:
    return ToolMessage(
        content=f"Error: {reason}", tool_call_id=tool_call_id, name=name, status="error"
    )


def _tool_message(result: ToolMessage | Command, tool_call_id: str) -> ToolMessage:
    """The message a call answered with; a ``task`` call answers with a command carrying it."""
    if isinstance(result, ToolMessage):
        return result
    update = result.update
    messages = update.get("messages") if isinstance(update, Mapping) else None
    for message in messages if isinstance(messages, Sequence) else ():
        if isinstance(message, ToolMessage) and message.tool_call_id == tool_call_id:
            return message
    return ToolMessage(content="", tool_call_id=tool_call_id)
