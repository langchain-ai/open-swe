"""The Open SWE backend this deployment calls back into, as the current run.

MDA builds a thread's graph once for all its runs, so the graph holds no run of its
own: each call finds the run in progress (``current_run``) in the context LangGraph
hands it, and calls as that run.

Dispatch signs a run token into each run's context. The backend reads the thread,
repository and run configuration from that token, so nothing the model writes can
point a call elsewhere. Every call, the loop's and the tools', is one endpoint of
the typed API both sides import (``runtime_api``), under ``/agent-api/``.

A task worker launched as an async subagent starts with a worker grant instead:
enough to read its coordinator's catalog, then ``adopt`` a run token and catalog of
its own.
"""

import asyncio
import json
import logging
import os
import socket
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import ClassVar, Final, Literal, Protocol, cast
from weakref import WeakKeyDictionary

import httpx2
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    ToolMessage,
    add_notification_metadata,
    messages_to_dict,
)
from langgraph.config import get_config
from langgraph.runtime import get_runtime
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    PrivateAttr,
    TypeAdapter,
    ValidationError,
)
from runtime_api.catalog import Catalog, ModelSpec, SandboxSpec, ToolSpec
from runtime_api.endpoint import Delivery, call
from runtime_api.loop import VISIBLE_FROM, RunCall, ToolCallReport
from runtime_api.provenance import Provenance
from runtime_api.sandbox_setup import GitIdentity
from runtime_api.tool_search import TOOL_SPECS, ToolNames
from runtime_api.workers import ADOPT, Adopt

from rt.kinds import KINDS, Graph
from rt.outbox import Outbox
from rt.tracing import TurnTrace

logger = logging.getLogger(__name__)

BACKEND_URL_ENV: Final = "OPEN_SWE_BACKEND_URL"
# Graph state the backend's hooks read that MDA's own middleware keeps.
# The graph state the backend's hooks keep, which goes back with every call.
STATE_KEY: Final = "open_swe_state"
_FORWARDED_STATE_KEYS: Final = ("run_model_call_count", "thread_model_call_count")
# What MDA's summarization records; the backend hears only where it cut the conversation.
_SUMMARIZATION_EVENT: Final = "_summarization_event"
# What a call takes past its own ``timeout`` before it answers that it ran out: the
# sandbox's grace for an overrunning command, and killing it.
TOOL_CALL_SLACK_SECONDS: Final = 300.0
# Waits before sending again a call that got no usable answer, for as long as a
# backend rollout takes; which calls are sent again is each endpoint's ``delivery``.
_RETRY_SECONDS: Final = (1.0, 2.0, 4.0, 8.0, 15.0, 30.0, 30.0, 30.0, 30.0, 30.0)
_GATEWAY_STATUSES: Final = frozenset({502, 503, 504})
# How long a call waits to open a connection to the backend, whatever its own timeout.
# A connection attempt nothing answers otherwise waits out the kernel's SYN retries
# (about two minutes) before it is sent again; one that never opened sent nothing, so
# every call can go again.
_CONNECT_SECONDS: Final = 10.0
# The firewall between the runtime and the backend forgets a connection after about ten
# idle minutes and drops the reply to a call held open longer, so a probe goes out
# every minute while one waits.
_KEEPALIVE_SECONDS: Final = 60
_KEEPALIVE: Final = (
    (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),
    # macOS names the idle time TCP_KEEPALIVE; Linux has only TCP_KEEPIDLE.
    (
        socket.IPPROTO_TCP,
        socket.TCP_KEEPIDLE if hasattr(socket, "TCP_KEEPIDLE") else socket.TCP_KEEPALIVE,
        _KEEPALIVE_SECONDS,
    ),
    (socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, _KEEPALIVE_SECONDS),
)
# How long an idle connection stays open for the next call. httpx2's default of 5s is
# shorter than most gaps between a run's calls, so nearly every call would open a new
# connection, and each new one is another chance at a connection attempt nothing answers.
_IDLE_SECONDS: Final = 30.0
_LIMITS: Final = httpx2.Limits(
    max_connections=100, max_keepalive_connections=20, keepalive_expiry=_IDLE_SECONDS
)
_json = TypeAdapter(JsonValue)
_json_object = TypeAdapter(dict[str, JsonValue])
_json_list = TypeAdapter(list[JsonValue])
_json_dicts = TypeAdapter(list[dict[str, JsonValue]])

# The ``task`` calls whose subagent is running right now; empty for the agent itself.
_namespace: ContextVar[tuple[str, ...]] = ContextVar("open_swe_namespace", default=())


# The tool call the agent's own tool-call chain is reporting right now, if any.
_reported_call: ContextVar[str | None] = ContextVar("open_swe_reported_call", default=None)


@contextmanager
def reporting(tool_call_id: str) -> Iterator[None]:
    """Name ``tool_call_id`` as the call being reported while the block runs it."""
    token = _reported_call.set(tool_call_id)
    try:
        yield
    finally:
        _reported_call.reset(token)


def reported_call() -> str | None:
    """The call the tool-call chain is reporting, or None outside any."""
    return _reported_call.get()


@contextmanager
def subagent_of(tool_call_id: str) -> Iterator[None]:
    """Name ``tool_call_id`` in the block's calls, as the ``task`` call its subagent runs in."""
    token = _namespace.set((*_namespace.get(), tool_call_id))
    try:
        yield
    finally:
        _namespace.reset(token)


class BackendCallError(RuntimeError):
    """The backend refused or could not answer a call; never carries the token."""


class BackendTimeoutError(BackendCallError):
    """The backend did not answer in time; what the call started may still be running."""


class CallFailure(BaseModel):
    """The exception the backend raised answering a call, as it reports it."""

    error: str
    message: str = ""

    def describe(self) -> str:
        return ": ".join(part for part in (self.error, self.message) if part)


class BackendUnavailableError(BackendCallError):
    """A transport or gateway failure left the call without a usable response."""


class BackendRefusedError(BackendCallError):
    """The backend answered that the run may not make this call."""


def held_state(
    state: Mapping[str, object], *, keys: Sequence[str] | None = None
) -> dict[str, JsonValue]:
    """The graph state the backend keeps, optionally limited to what an operation reads."""
    if keys is not None and not keys:
        return {}
    held = state.get(STATE_KEY)
    forwarded = {key: state[key] for key in _FORWARDED_STATE_KEYS if key in state}
    event = state.get(_SUMMARIZATION_EVENT)
    cutoff = event.get("cutoff_index") if isinstance(event, Mapping) else None
    if isinstance(cutoff, int):
        forwarded[VISIBLE_FROM] = cutoff
    values = {**(held if isinstance(held, dict) else {}), **forwarded}
    if keys is not None:
        values = {key: values[key] for key in keys if key in values}
    return _json_object.validate_python(values)


def namespace() -> list[str]:
    """The ``task`` calls the running subagent is nested in; empty for the agent itself."""
    return list(_namespace.get())


def harness_message(
    content: str, *, message_id: str, source: str, provenance: Provenance | None = None
) -> HumanMessage:
    """A message the harness adds for ``source``, marked so as to the model's integrations
    and, with ``provenance`` or as ``source``'s context, to code reading what it is."""
    stamped = provenance or Provenance.harness(source)
    return add_notification_metadata(
        HumanMessage(content=content, id=message_id, additional_kwargs=stamped.stamp()),
        source=source,
    )


def human_messages(messages: Sequence[object]) -> list[dict[str, JsonValue]]:
    return _json_dicts.validate_python(
        messages_to_dict([message for message in messages if isinstance(message, HumanMessage)])
    )


def since_last_reply[T](messages: Sequence[T]) -> Sequence[T]:
    """What the model is handed that it has not answered yet."""
    for index in range(len(messages) - 1, -1, -1):
        if isinstance(messages[index], AIMessage):
            return messages[index + 1 :]
    return messages


class ListedSpecs:
    """The specs of the tools runs' catalogs name, as this process read them, without grants.

    Kept by the digest of the named specs themselves (``Catalog.tool_specs_digest``), so
    runs that name the same specs share what one of them read, whoever each acts for; a
    backend from before that digest has its runs' kept by their whole tool set
    (``Catalog.tool_set``), which differs from person to person.
    """

    def __init__(self, limit: int) -> None:
        self._limit = limit
        # Least recently used first.
        self._kept: OrderedDict[tuple[str, str], dict[str, ToolSpec]] = OrderedDict()

    @staticmethod
    def key(catalog: Catalog) -> tuple[Literal["specs", "tool_set"], str] | None:
        """What ``catalog``'s specs are kept by; None for a catalog that names neither digest."""
        if catalog.tool_specs_digest:
            return "specs", catalog.tool_specs_digest
        if catalog.tool_set:
            return "tool_set", catalog.tool_set
        return None

    def granted(self, catalog: Catalog) -> list[ToolSpec] | None:
        """The specs ``catalog`` names, in its order, each with the run's own grant of it.

        None when one has yet to be read, or the catalog carries no grant of one the run
        may call: the backend then answers with them all.
        """
        key = self.key(catalog)
        kept = self._kept.get(key) if key is not None else None
        if key is None or kept is None or any(name not in kept for name in catalog.tool_names):
            return None
        grants = catalog.tool_grants
        disabled = frozenset(catalog.disabled)
        if any(name not in disabled and name not in grants for name in catalog.tool_names):
            return None
        self._kept.move_to_end(key)
        return [
            kept[name].model_copy(update={"grant": grants.get(name)}) for name in catalog.tool_names
        ]

    def keep(self, catalog: Catalog, specs: Sequence[ToolSpec]) -> None:
        """Keep ``specs``, which the backend answered a run of ``catalog`` with, without
        the run's grants."""
        key = self.key(catalog)
        if key is None:
            return
        kept = self._kept.setdefault(key, {})
        for spec in specs:
            kept[spec.name] = spec.model_copy(update={"grant": None})
        self._kept.move_to_end(key)
        while len(self._kept) > self._limit:
            self._kept.popitem(last=False)


# The specs of 112 named tools, the most a run names today, hold about 0.6 MB once read,
# and of every tool the backend has about 0.7 MB, so this many hold under 50 MB.
LISTED_SPECS: Final = ListedSpecs(64)
_SUMMARIZATION_EVENT: Final = "_summarization_event"


def _strip_large_media(message: HumanMessage) -> HumanMessage:
    """Drop inline base64/data-URL bytes ``prepare`` never reads, preserving block types."""
    content = message.content
    if not isinstance(content, list):
        return message
    changed = False
    slimmed: list[str | dict[object, object]] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") in {"image", "image_url"}:
            changed = True
            slimmed.append({"type": "image"})
        else:
            slimmed.append(block)
    return message.model_copy(update={"content": slimmed}) if changed else message


def prepare_call[Call: RunCall](
    request: type[Call],
    run_id: str | None,
    state: Mapping[str, object],
    *,
    graph: Graph,
    **extra: JsonValue,
) -> Call:
    """A ``Prepare`` call carrying only what the backend's preparation actually reads.

    Agent preparation only reads visible human messages (opening request, latest sender,
    dynamic-context hashes, and whether an image block is present), never AI replies,
    tool outputs, or image bytes. Sending only those avoids serializing megabytes of
    conversation history on long threads.
    """
    messages = _messages(state.get("messages"))
    held = held_state(state)
    if graph == "agent":
        event = state.get(_SUMMARIZATION_EVENT)
        cutoff = event.get("cutoff_index") if isinstance(event, Mapping) else None
        if isinstance(cutoff, int) and cutoff > 0:
            messages = messages[cutoff:]
        messages = [_strip_large_media(m) for m in messages if isinstance(m, HumanMessage)]
        held = {
            key: value
            for key, value in held.items()
            if key not in (_SUMMARIZATION_EVENT, VISIBLE_FROM)
        }
    return request.model_validate(
        {
            "run_id": run_id,
            "messages": messages_to_dict(messages),
            "state": held,
            "namespace": list(_namespace.get()),
            **extra,
        }
    )


def run_call[Call: RunCall](
    request: type[Call], run_id: str | None, state: Mapping[str, object], **extra: JsonValue
) -> Call:
    """A call of the loop: the run's identity, its conversation and held state, and the subagent calling."""
    return request.model_validate(
        {
            "run_id": run_id,
            "messages": messages_to_dict(_messages(state.get("messages"))),
            "state": held_state(state),
            "namespace": list(_namespace.get()),
            **extra,
        }
    )


def _messages(value: object) -> list[BaseMessage]:
    if not isinstance(value, Sequence):
        return []
    return [message for message in value if isinstance(message, BaseMessage)]


class _Connections:
    """One client per event loop, so calls reuse their connections to the backend.

    The Agent Server runs graphs on more than one loop, and a client belongs to the
    loop it was opened on.
    """

    def __init__(self) -> None:
        self._clients: WeakKeyDictionary[asyncio.AbstractEventLoop, httpx2.AsyncClient] = (
            WeakKeyDictionary()
        )

    def client(self) -> httpx2.AsyncClient:
        loop = asyncio.get_running_loop()
        client = self._clients.get(loop)
        if client is None or client.is_closed:
            client = httpx2.AsyncClient(
                transport=httpx2.AsyncHTTPTransport(socket_options=_KEEPALIVE, limits=_LIMITS)
            )
            self._clients[loop] = client
        return client


_CONNECTIONS: Final = _Connections()


def _call_failure(response: httpx2.Response) -> CallFailure | None:
    """The backend's own exception from an error response, if it reported one."""
    if response.status_code != 500:
        return None
    try:
        return CallFailure.model_validate_json(response.content)
    except ValidationError:
        return None


class Run:
    """One run of a graph, as the backend knows it: what it calls with, what it was
    planned with, and what it has told the backend.

    MDA builds a graph once for every run of every thread, so nothing the graph holds
    may be a run's: its tools and middleware find the run in progress per call
    (``current_run``) and read what they need from it.
    """

    def __init__(self, context: RunContext) -> None:
        self.graph: Graph = context.graph
        # What every run of its kind does, whatever its catalog says.
        self._kind = KINDS[context.graph]
        # Dispatch sends the catalog it planned the run with in every run's context.
        self._carried = context.catalog
        self._token = context.run_token
        # When this attempt of the run began, which its replies carry for the backend to
        # time a follow-up that waited behind a live run from.
        self.started_at_ms = time.time_ns() // 1_000_000
        self._worker_grant = context.worker_grant if context.run_token is None else None
        # The run's invocation, which its usage counts its replies by; a worker learns
        # its own when it adopts a run token.
        self.invocation_id = context.invocation_id
        if OpenSweBackend.in_process() is not None:
            # No backend dispatched the run: what its caller sent cannot change its plan,
            # and each run is an invocation of its own.
            self._carried = self._token = self._worker_grant = None
            self.invocation_id = str(uuid.uuid7())
        self._planned: Catalog | None = None
        # The worker's own catalog, once it adopted a run token.
        self.adopted: Catalog | None = None
        # Tools its catalog leaves out that it called, as the backend resolved each with
        # the run's grant, by the name it called it by.
        self.backend_tools: dict[str, ToolSpec] = {}
        self.backend = OpenSweBackend(self)
        # What the run tells the backend happened, until the backend takes it.
        self.outbox = Outbox(self.backend)
        # The trace of the turn the run plays.
        self.trace = TurnTrace()
        # The route the run's model calls take, once the run starts; its subagents follow it.
        self.route: str | None = None
        # False when Jev was unsure of ``route``, which then holds for this run alone.
        self.route_kept = True
        self.requested: bool | None = None
        # The model a person asked for, once a call planned it; its subagents follow it.
        self.requested_model: ModelSpec | None = None
        # Jev's answers about the run's request, for its trace, once the classifier ran.
        self.classified: dict[str, JsonValue] = {}
        self.wakeup_calls: set[str] = set()
        self._locals: dict[object, object] = {}
        self._adopting = asyncio.Lock()

    def tool_finished(self, report: ToolCallReport, result: ToolMessage) -> None:
        """Tell the backend how a tool call the run made ended, and count it on its trace.

        deepagents answers any shell command that ran with success, and puts its exit code,
        when known, on the result's artifact.
        """
        self.outbox.finished(report, result)
        self.trace.record_tool(
            errored=result.status == "error",
            nonzero_shell_exit=report.name == "execute"
            and isinstance(result.artifact, Mapping)
            and result.artifact.get("exit_code", 0) != 0,
        )
        if (
            (outer := reported_call()) is not None
            and namespace() == [outer]
            and outer != report.tool_call_id
            and (reply := self.catalog.loop.reply) is not None
            and reply.is_wakeup(report.name, report.arguments)
            and not self._tool_failed(result)
        ):
            self.wakeup_calls.add(outer)

    @staticmethod
    def _tool_failed(result: ToolMessage) -> bool:
        if result.status == "error":
            return True
        if not isinstance(result.content, str):
            return False
        try:
            payload = json.loads(result.content)
        except ValueError:
            return False
        return isinstance(payload, dict) and payload.get("success") is False

    def local[T](self, key: object, make: Callable[[], T]) -> T:
        """Keep a lazily created value for this run alone."""
        if key not in self._locals:
            self._locals[key] = make()
        return cast(T, self._locals[key])

    @property
    def bearer(self) -> str | None:
        return self._token or self._worker_grant

    @property
    def has_run(self) -> bool:
        return self.bearer is not None or OpenSweBackend.in_process() is not None

    @property
    def awaiting_adoption(self) -> bool:
        """A launched worker that has not yet traded its grant for a run token of its own."""
        return self._token is None and self._worker_grant is not None

    async def load_tool_specs(
        self, run_id: str | None, *, state: Mapping[str, object] | None = None
    ) -> Literal["kept", "backend"] | None:
        """Read the specs of the tools its catalog names, once: its context names them only.

        A launched worker adopts its own run token and catalog first; an adopted catalog
        already carries its specs unless the backend sent names only. Answers where the
        specs came from, what this process kept or the backend; None when it read none.
        """
        if self.awaiting_adoption:
            await self.adopt_current(run_id, state=state)
        catalog = self.catalog
        if not catalog.needs_tool_specs or self._token is None:
            return None
        kept = LISTED_SPECS.granted(catalog)
        if kept is None:
            names = ToolNames(run_id=run_id, names=catalog.tool_names)
            operations = (await call(self.backend, TOOL_SPECS, names)).tools
            LISTED_SPECS.keep(catalog, operations)
        else:
            operations = kept
        updated = catalog.model_copy(update={"operations": operations})
        if self.adopted is not None:
            self.adopted = updated
        else:
            self._planned = updated
        return "backend" if kept is None else "kept"

    @property
    def planned(self) -> Catalog:
        """The catalog the run started with: its coordinator's, without a sandbox, for a launched worker."""
        if self._planned is None:
            if self._carried is not None:
                self._planned = self._kind.applied(Catalog.model_validate(self._carried))
            elif (in_process := OpenSweBackend.in_process()) is not None:
                self._planned = self._kind.applied(in_process.catalog(self.graph))
            elif self.has_run:
                raise BackendCallError("The run started without its catalog")
            else:
                # Runs without a context (state reads, assistant reads) never call a model or a tool.
                self._planned = Catalog()
        return self._planned

    @property
    def catalog(self) -> Catalog:
        """What the run may do: a launched worker's own catalog once it adopted its run."""
        return self.adopted if self.adopted is not None else self.planned

    @property
    def sandbox(self) -> SandboxSpec:
        """The thread's sandbox the run works in, as its catalog names it; every run has one."""
        sandbox = self.catalog.sandbox
        if sandbox is None:
            raise BackendCallError("This run has no sandbox")
        return sandbox

    @property
    def git_identity(self) -> GitIdentity:
        """Who commits in the run's sandbox: its thread's owner, or the bot."""
        return self.sandbox.git_identity

    async def adopt(
        self,
        thread_id: str,
        run_id: str | None,
        instructions: str,
        *,
        invocation_id: str | None = None,
    ) -> None:
        """Become this worker thread's run: every later call, tools included, acts as it."""
        async with self._adopting:
            if not self.awaiting_adoption:
                return
            adopted = await call(
                self.backend,
                ADOPT,
                Adopt(
                    thread_id=thread_id,
                    run_id=run_id,
                    instructions=instructions,
                    invocation_id=invocation_id,
                ),
            )
            self._token, self._worker_grant = adopted.run_token, None
            self.invocation_id = adopted.invocation_id
            self.adopted = self._kind.applied(adopted.catalog)
            # Resolved under the coordinator's grants.
            self.backend_tools.clear()

    async def adopt_current(
        self, run_id: str | None = None, *, state: Mapping[str, object] | None = None
    ) -> None:
        """Adopt this worker from LangGraph config and optional state when resuming past ``abefore_agent``."""
        if not self.awaiting_adoption:
            return
        config = get_config()
        configurable = config.get("configurable") or {}
        thread_id = configurable.get("thread_id")
        if not isinstance(thread_id, str) or not thread_id:
            raise BackendCallError("Cannot adopt a task worker without a thread_id")
        if run_id is None:
            raw = configurable.get("run_id") or config.get("metadata", {}).get("run_id")
            run_id = str(raw) if raw else None
        messages = state.get("messages") if state is not None else None
        instructions = (
            next((m.text for m in messages if isinstance(m, HumanMessage)), "")
            if isinstance(messages, Sequence)
            else ""
        )
        prepared_for = state.get("open_swe_prepared_for") if state is not None else None
        invocation_id = prepared_for if isinstance(prepared_for, str) and prepared_for else None
        await self.adopt(thread_id, run_id, instructions, invocation_id=invocation_id)

    def grant(self, name: str) -> str | None:
        """The grant to call operation ``name`` with: an adopted worker's own, not its coordinator's."""
        own = next(
            (
                tool
                for tool in (*self.catalog.operations, *self.backend_tools.values())
                if tool.name == name
            ),
            None,
        )
        return None if own is None else own.grant


def current_run() -> Run:
    """The run in progress, which every call the graph makes acts as."""
    context = getattr(get_runtime(), "context", None)
    if isinstance(context, RunContext):
        return context.run()
    if (in_process := OpenSweBackend.in_process()) is not None:
        return in_process.run_context().run()
    raise BackendCallError("This run carries no Robin run context; start it through Robin")


class RunLocal[T]:
    """A lazily created value owned by the run, never retained by the shared graph."""

    def __init__(self, make: Callable[[], T]) -> None:
        self._make = make

    def get(self, run: Run) -> T:
        return run.local(self, self._make)


class RunContext(BaseModel):
    """What Open SWE dispatch passes as the run context.

    LangGraph hands every node of a run the same instance, so the run it describes
    (``run``) is found there by every call the run makes, its subagents' included.
    """

    model_config = ConfigDict(populate_by_name=True)

    graph: Graph = "agent"
    # The Agent Server keeps only context keys this schema names, and reads the
    # protocol v2 stream marker from the context it mirrors into configurable.
    event_streaming_v2: bool = Field(default=False, alias="__event_streaming_v2")
    # Dunder keys stay out of the trace metadata the context is mirrored into.
    run_token: str | None = Field(default=None, alias="__run_token")
    # A launched task worker's first run: traded for its own run token before anything else.
    worker_grant: str | None = Field(default=None, alias="__worker_grant")
    invocation_id: str | None = None
    origin: str | None = None
    owner_ls_user_id: str | None = None
    visibility: str | None = None
    trace_project: str | None = Field(default=None, alias="__trace_project")
    # JSON, not Catalog: the gRPC runtime serializes only the context's top level.
    catalog: dict[str, JsonValue] | None = Field(default=None, alias="__catalog")
    # The trace a run nests in. Named so the backend's empty values reach configurable:
    # a run that left them out would nest in whatever trace its thread last kept.
    # The trace headers a dashboard send starts its run with replace them there.
    nest_trace: str = Field(default="", alias="langsmith-trace")
    nest_trace_metadata: dict[str, JsonValue] = Field(
        default_factory=dict, alias="langsmith-metadata"
    )
    _run: Run | None = PrivateAttr(default=None)

    def run(self) -> Run:
        """The run this context starts."""
        if self._run is None:
            self._run = Run(self)
        return self._run


class InProcessBackend(Protocol):
    """The backend's calls answered in this deployment's own process, for a deployment with
    no Robin backend: it plans every run, which carries no token, and answers its calls."""

    def catalog(self, graph: Graph) -> Catalog:
        """What a run of ``graph`` may do."""
        ...

    def run_context(self) -> RunContext:
        """The run context of a run that arrived without one."""
        ...

    async def post(
        self,
        path: str,
        body: dict[str, JsonValue],
        *,
        timeout: float,
        delivery: Delivery,
        headers: Mapping[str, str] | None = None,
    ) -> JsonValue: ...


class OpenSweBackend:
    """The Open SWE backend, called as one run: ``run``, or else the run in progress."""

    # What a deployment with no Robin backend serves instead; Robin's own never has one.
    _in_process: ClassVar[InProcessBackend | None] = None

    @classmethod
    def serve_in_process(cls, backend: InProcessBackend) -> None:
        """Answer every run's calls with ``backend``, in this process, from now on."""
        cls._in_process = backend

    @classmethod
    def in_process(cls) -> InProcessBackend | None:
        return cls._in_process

    def __init__(self, run: Run | None = None) -> None:
        base = os.environ.get(BACKEND_URL_ENV, "").strip().rstrip("/")
        if not base and self._in_process is None:
            raise BackendCallError(f"{BACKEND_URL_ENV} is not configured")
        self._base = base
        self._run = run

    @property
    def run(self) -> Run:
        return self._run if self._run is not None else current_run()

    @property
    def adopted(self) -> Catalog | None:
        return self.run.adopted

    @property
    def invocation_id(self) -> str | None:
        return self.run.invocation_id

    @property
    def outbox(self) -> Outbox:
        return self.run.outbox

    @property
    def awaiting_adoption(self) -> bool:
        return self.run.awaiting_adoption

    async def adopt(
        self,
        thread_id: str,
        run_id: str | None,
        instructions: str,
        *,
        invocation_id: str | None = None,
    ) -> None:
        await self.run.adopt(thread_id, run_id, instructions, invocation_id=invocation_id)

    async def post(
        self,
        path: str,
        body: dict[str, JsonValue],
        *,
        timeout: float,
        delivery: Delivery,
        headers: Mapping[str, str] | None = None,
    ) -> JsonValue:
        """One call of the typed API, as this run: ``runtime_api``'s transport.

        ``headers`` is the trace position to nest the call's spans under, by default
        the running call's span.
        """
        if (in_process := self._in_process) is not None:
            return await in_process.post(
                path, body, timeout=timeout, delivery=delivery, headers=headers
            )
        return await self._post(path, body, seconds=timeout, delivery=delivery, trace=headers)

    async def _post(
        self,
        path: str,
        body: Mapping[str, JsonValue],
        *,
        seconds: float,
        delivery: Delivery,
        trace: Mapping[str, str] | None = None,
    ) -> JsonValue:
        """POST as this run, its spans nested under ``trace``, by default the running call's span."""
        label = path.rsplit("/", 1)[-1]
        if path != ADOPT.path and self.run.awaiting_adoption:
            await self.run.adopt_current()
        bearer = self.run.bearer
        if bearer is None:
            raise BackendCallError("This run carries no Robin run token; start it through Robin")
        headers = {
            **(TurnTrace.current_headers() if trace is None else trace),
            "Authorization": f"Bearer {bearer}",
        }
        waits = iter(_RETRY_SECONDS)
        while True:
            started = asyncio.get_running_loop().time()
            try:
                response = await _CONNECTIONS.client().post(
                    f"{self._base}{path}",
                    headers=headers,
                    json=dict(body),
                    timeout=httpx2.Timeout(seconds, connect=min(seconds, _CONNECT_SECONDS)),
                )
                response.raise_for_status()
                break
            except httpx2.HTTPError as exc:
                elapsed = asyncio.get_running_loop().time() - started
                if isinstance(exc, httpx2.TimeoutException) and not isinstance(
                    exc, httpx2.ConnectTimeout
                ):
                    logger.warning(
                        "Backend call timed out",
                        extra={
                            "endpoint": label,
                            "error_type": type(exc).__name__,
                            "elapsed_seconds": elapsed,
                        },
                    )
                    raise BackendTimeoutError(f"{label} failed ({type(exc).__name__})") from exc
                status = (
                    exc.response.status_code if isinstance(exc, httpx2.HTTPStatusError) else None
                )
                if isinstance(exc, httpx2.HTTPStatusError) and (
                    failure := _call_failure(exc.response)
                ):
                    # What the backend itself raised, so the run fails with the cause, as in-process.
                    raise BackendCallError(f"{label} failed: {failure.describe()}") from exc
                unreached = (
                    isinstance(exc, (httpx2.ConnectError, httpx2.ConnectTimeout))
                    or (status == 503 and delivery != "once")
                    or (status == 502 and delivery == "idempotent")
                )
                if unreached and (wait := next(waits, None)) is not None:
                    # The error type is in the message too: some log views keep only the message.
                    logger.warning(
                        f"Backend unavailable ({type(exc).__name__}); retrying",
                        extra={
                            "endpoint": label,
                            "error_type": type(exc).__name__,
                            "status_code": status,
                            "elapsed_seconds": elapsed,
                            "wait_seconds": wait,
                        },
                    )
                    await asyncio.sleep(wait)
                    continue
                error: type[BackendCallError] = BackendCallError
                if isinstance(exc, httpx2.TransportError) or status in _GATEWAY_STATUSES:
                    error = BackendUnavailableError
                elif status == 403:
                    error = BackendRefusedError
                logger.warning(
                    "Backend call failed",
                    extra={
                        "endpoint": label,
                        "error_type": type(exc).__name__,
                        "status_code": status,
                        "elapsed_seconds": elapsed,
                    },
                )
                raise error(f"{label} failed ({type(exc).__name__})") from exc
        return _json.validate_python(response.json())

    def grant(self, spec: ToolSpec) -> str | None:
        return self.run.grant(spec.name)
