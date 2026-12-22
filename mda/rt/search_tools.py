"""``search_tools``: the run's operations that best match what the model looks for.

Code mode keeps most tools off the model's list, so the model finds them here, with
the schemas it needs to call them and the name code mode calls them by. The run's
catalog leaves its integrations out; the backend keeps every tool, and the run reads
the set its catalog names (``Catalog.tool_set``) once per process and searches it
here, supplemented by integration tools that finished listing after startup.
LangChain's ``ToolSearchMiddleware`` offers the search to the model and, in
traditional mode, ``call_tool``; ``RunToolSearch`` gives it that set, ranked by
``runtime_api.tool_search``, and searches the same set for code mode.
"""

import asyncio
import json
import logging
import threading
import weakref
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from json import JSONDecodeError
from typing import Final, Literal, NoReturn

from langchain.agents.middleware import ToolSearchMiddleware
from langchain.agents.middleware.tool_search import DISPATCH_TOOL_NAME, SearchHit
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain.tools import ToolRuntime
from langchain_core.messages import AIMessage, AnyMessage, ToolMessage
from langchain_core.tools import BaseTool, StructuredTool
from langchain_quickjs import UnresolvedToolError
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.runtime import Runtime
from langgraph.types import Command
from langsmith import get_current_run_tree, trace
from pydantic import JsonValue, ValidationError
from runtime_api.catalog import SEARCH_TOOLS, Catalog, ToolSpec
from runtime_api.endpoint import call
from runtime_api.operations import RunRequest
from runtime_api.tool_search import (
    DETAILED,
    LATE_TOOLS,
    RESOLVE,
    TOOL_SET,
    KeptTools,
    ToolIndex,
    ToolLookup,
)

from rt.backend import BackendCallError, OpenSweBackend, Run, RunLocal
from rt.models import calls_google_genai
from rt.prompts import prompt
from rt.sandbox_use import SandboxUse
from rt.tools import run_id

logger = logging.getLogger(__name__)


class McpToolsPendingError(UnresolvedToolError):
    """The tool could not be resolved before its listing finished."""


class _StartupToolIndex(ToolIndex):
    def __init__(self, kept: KeptTools) -> None:
        super().__init__(kept.tools, kept.excluded)
        self._kept = kept

    @property
    def kept(self) -> KeptTools:
        """The set as the backend answered it."""
        return self._kept

    def with_late_tools(self, tools: list[ToolSpec], catalog: Catalog) -> ToolIndex:
        """Build a separate index with the startup names taking precedence."""
        reserved = {SEARCH_TOOLS, *self._kept.excluded, *catalog.excluded, *catalog.disabled}
        for tool in (*self._kept.tools, *catalog.operations):
            reserved.add(tool.name)
            if tool.code_name is not None:
                reserved.add(tool.code_name)
        added: list[ToolSpec] = []
        for tool in tools:
            names = {tool.name} if tool.code_name is None else {tool.name, tool.code_name}
            if reserved.isdisjoint(names):
                added.append(tool)
                reserved.update(names)
        return ToolIndex([*self._kept.tools, *added], self._kept.excluded) if added else self


class _LateToolSearch:
    def __init__(self) -> None:
        self.index: ToolIndex | None = None
        self.pending = True
        self._listed: dict[str, ToolSpec] = {}
        self._loading = asyncio.Lock()

    async def refresh(self, run: Run, startup: _StartupToolIndex | None) -> None:
        """Searches that overlap share one bounded check for newly available tools."""
        already_loading = self._loading.locked()
        async with self._loading:
            if already_loading or not self.pending:
                return
            try:
                async with asyncio.timeout(LATE_TOOLS.seconds):
                    late = await call(run.backend, LATE_TOOLS, RunRequest(run_id=run_id()))
            except (BackendCallError, TimeoutError, JSONDecodeError, ValidationError) as exc:
                logger.warning(
                    "Could not refresh late MCP tools", extra={"error_type": type(exc).__name__}
                )
                return
            self.pending = late.pending
            listed = dict(self._listed) if late.pending else {}
            # Keep the route first advertised under a name through partial refreshes.
            for tool in late.tools:
                prior = self._listed.get(tool.name)
                listed[tool.name] = prior if prior and prior.mcp_target != tool.mcp_target else tool
            if listed != self._listed:
                self._listed = listed
                base = startup if startup is not None else _StartupToolIndex(KeptTools(digest=""))
                self.index = base.with_late_tools(list(listed.values()), run.catalog)


_late_search = RunLocal(_LateToolSearch)

# How many sets this process keeps read: a set never changes under its digest, and
# one may come to a megabyte.
_READ_LIMIT: Final = 16
# The sets read, least recently used first; runs on other event loops share them.
_read: OrderedDict[str, _StartupToolIndex] = OrderedDict()
_reading = threading.Lock()


async def _read_set(backend: OpenSweBackend) -> _StartupToolIndex:
    """The run's set, read from the backend and indexed, in a span of the trace that waits
    on it: a set may come to megabytes, and nothing else shows where that wait went."""
    if get_current_run_tree() is None:
        return _StartupToolIndex(await call(backend, TOOL_SET, RunRequest(run_id=run_id())))
    async with trace("tool_set.read", run_type="chain") as span:
        index = _StartupToolIndex(await call(backend, TOOL_SET, RunRequest(run_id=run_id())))
        span.add_metadata({"tool_set.tools": len(index.kept.tools)})
        return index


async def _startup_tool_index(backend: OpenSweBackend) -> _StartupToolIndex | None:
    """The immutable tool set the calling run started with, when its catalog names one."""
    digest = backend.run.catalog.tool_set
    if digest is None:
        return None
    with _reading:
        index = _read.get(digest)
        if index is not None:
            _read.move_to_end(digest)
            return index
    # Two runs missing the same set at once both read it, which costs a read, no more.
    index = await _read_set(backend)
    kept = index.kept
    if kept.digest == digest:
        with _reading:
            _read[digest] = index
            while len(_read) > _READ_LIMIT:
                _read.popitem(last=False)
    return index


async def run_tool_index(backend: OpenSweBackend) -> ToolIndex | None:
    """The tools already known to this run; never wait for late integrations here."""
    run = backend.run
    if run.awaiting_adoption:
        await run.adopt_current(run_id())
    if run.catalog.mcp_pending and (index := _late_search.get(run).index) is not None:
        return index
    return await _startup_tool_index(backend)


async def resolve_tool(backend: OpenSweBackend, name: str) -> ToolSpec | None:
    """Resolve the run's grant for a tool known by its own name or its code name."""
    index = await run_tool_index(backend)
    advertised = index.resolve(name) if index is not None else None
    if index is not None and advertised is None:
        run = backend.run
        mcp_name = name.startswith("mcp_") or (name.startswith("mcp") and name[3:4].isupper())
        if not (mcp_name and run.catalog.mcp_pending and _late_search.get(run).pending):
            return None
    lookup = ToolLookup(run_id=run_id(), name=name)
    resolved = await call(backend, RESOLVE, lookup)
    if resolved.pending and resolved.tool is None:
        raise McpToolsPendingError(
            f"{name} did not run: integration tools are still loading. Retry shortly."
        )
    if (
        advertised is not None
        and resolved.tool is not None
        and (advertised.mcp_target != resolved.tool.mcp_target)
    ):
        return None
    return resolved.tool


class SpecTool(BaseTool):
    """A tool of the run's set as a search finds it. The run calls the tool itself
    through ``BackendTools``, never this."""

    spec: ToolSpec

    @classmethod
    def of(cls, spec: ToolSpec) -> SpecTool:
        return cls(
            name=spec.name, description=spec.description, args_schema=spec.parameters, spec=spec
        )

    def _run(self, *_args: object, **_kwargs: object) -> NoReturn:
        raise NotImplementedError(f"`{self.name}` runs through the backend.")


# What the search running in this context looked for, and whether integration tools
# were still loading: ``format_results`` is given only what it found.
_searched: ContextVar[tuple[str, bool]] = ContextVar("searched", default=("", False))


# Whether the search's tools are asked for to shape a model call, which goes without them.
_shaping_model_call: ContextVar[bool] = ContextVar("shaping_model_call", default=False)


def _dispatches(reply: ModelResponse | AIMessage) -> bool:
    """Whether the model's reply calls ``call_tool``."""
    messages = [reply] if isinstance(reply, AIMessage) else reply.result
    return any(
        call["name"] == DISPATCH_TOOL_NAME
        for message in messages
        if isinstance(message, AIMessage)
        for call in message.tool_calls
    )


class RobinToolSearchMiddleware(ToolSearchMiddleware):
    """The tool search as Robin runs it: a model call does not wait for the run's set, and
    Gemini is kept from mangling argument keys such as Notion's ``date:Date:start``."""

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse | AIMessage:
        """Call the model without reading the run's set, unless its reply calls ``call_tool``.

        The middleware asks for the searchable tools before every model call, to take them
        off the request and to turn a ``call_tool`` reply into the call it names. A run's
        searchable tools are never on its request (``RunToolSearch.searchable`` leaves out
        what the caller is offered), so only the second needs them. Reading them first held
        the first model call of most runs for a set of megabytes that few of them search.

        The call is shaped with no searchable tools, which hides nothing. A reply that calls
        ``call_tool`` is then recorded again with the run's set, without calling the model
        again.
        """
        if self.loading != "dispatch":
            # Any other loading lists a call's tools from the set.
            return await super().awrap_model_call(request, handler)
        replies: list[ModelResponse] = []

        async def call_model(shaped: ModelRequest) -> ModelResponse:
            # Only the shaping goes without the set: whatever the call starts reads it.
            _shaping_model_call.set(False)
            replies.append(await handler(shaped))
            return replies[-1]

        async def replied(_: ModelRequest) -> ModelResponse:
            return replies[-1]

        _shaping_model_call.set(True)
        try:
            recorded = await super().awrap_model_call(request, call_model)
        finally:
            _shaping_model_call.set(False)
        if not replies or not _dispatches(replies[-1]):
            return recorded
        return await super().awrap_model_call(request, replied)

    def prepare_request(
        self, request: ModelRequest, catalog: Mapping[str, BaseTool]
    ) -> ModelRequest:
        request = super().prepare_request(request, catalog)
        if not calls_google_genai(request.model):
            return request
        tools = list(request.tools)
        for i, tool in enumerate(tools):
            if isinstance(tool, BaseTool) and tool.name == DISPATCH_TOOL_NAME:
                tools[i] = tool.model_copy(
                    update={
                        "description": (
                            f"Run a tool found by {self.search_tool_name}. Pass its exact name and "
                            'encode its arguments as one JSON string, such as `{"query": "x"}`.'
                        ),
                        "args_schema": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "arguments": {"type": "string", "default": "{}"},
                            },
                            "required": ["name"],
                        },
                    }
                )
                return request.override(
                    tools=tools,
                    messages=[self._gemini_history(message) for message in request.messages],
                )
        return request

    @staticmethod
    def _gemini_history(message: AnyMessage) -> AnyMessage:
        if not isinstance(message, AIMessage):
            return message
        calls = []
        for tool_call in message.tool_calls:
            arguments = tool_call["args"].get("arguments")
            if tool_call["name"] == DISPATCH_TOOL_NAME and isinstance(arguments, dict):
                tool_call = {
                    **tool_call,
                    "args": {**tool_call["args"], "arguments": json.dumps(arguments)},
                }
            calls.append(tool_call)
        return (
            message.model_copy(update={"tool_calls": calls})
            if calls != message.tool_calls
            else message
        )

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        call = request.tool_call
        arguments = call["args"].get("arguments")
        if call["name"] == DISPATCH_TOOL_NAME and isinstance(arguments, str):
            try:
                parsed: object = json.loads(arguments)
            except JSONDecodeError:
                parsed = None
            if not isinstance(parsed, dict):
                return ToolMessage(
                    content="Error: `arguments` must be one JSON object encoded as a string.",
                    tool_call_id=call["id"],
                    name=DISPATCH_TOOL_NAME,
                    status="error",
                )
            request = request.override(
                tool_call={**call, "args": {**call["args"], "arguments": parsed}}
            )
        return await super().awrap_tool_call(request, handler)


class RunToolSearch:
    """The run's tool set as ``ToolSearchMiddleware`` searches it: ranked by its
    ``ToolIndex``, and shown as the run has always shown a search.

    ``listed`` gives the tools the caller is offered directly, which the middleware
    would otherwise take off its list as searchable.
    """

    def __init__(
        self,
        backend: OpenSweBackend,
        listed: Callable[[Mapping[str, object]], Awaitable[frozenset[str]]],
    ) -> None:
        self._backend = backend
        self._listed = listed
        # Each index's tools as a search finds them, made once per index.
        self._tools: weakref.WeakKeyDictionary[ToolIndex, dict[str, SpecTool]] = (
            weakref.WeakKeyDictionary()
        )
        # ``search_tools``, with ``call_tool`` for traditional mode's model.
        self.middleware = RobinToolSearchMiddleware(
            retriever=self,
            searchable_tools=self.searchable,
            loading="dispatch",
            format_results=self.format,
            search_tool_name=SEARCH_TOOLS,
        )
        self.tool = SandboxUse.free(
            next(tool for tool in self.middleware.tools if tool.name == SEARCH_TOOLS)
        )

    def code_tool(self, description: str) -> BaseTool:
        """``search_tools`` for code mode, which answers its matches as objects."""

        async def search_tools(query: str) -> list[dict[str, JsonValue]] | str:
            index, pending = await self._searched_index()
            found = [] if index is None else index.search(query)
            return self.results(found, query, pending)

        return SandboxUse.free(
            StructuredTool.from_function(
                coroutine=search_tools, name=SEARCH_TOOLS, description=description
            )
        )

    async def searchable(
        self,
        state: Mapping[str, object],
        runtime: Runtime,  # noqa: ARG002
    ) -> list[BaseTool]:
        """The run's tools a search finds and ``call_tool`` runs, as far as the run knows
        them; never waits for integrations still listing. None to shape a model call
        (``RobinToolSearchMiddleware.awrap_model_call``), which lists none of them."""
        if _shaping_model_call.get() or not self._backend.run.catalog.search_tools:
            return []
        index = await run_tool_index(self._backend)
        if index is None:
            return []
        listed = await self._listed(state)
        return [tool for name, tool in self._spec_tools(index).items() if name not in listed]

    def retrieve(self, query: str, tools: Sequence[BaseTool], runtime: ToolRuntime) -> NoReturn:
        raise NotImplementedError

    async def aretrieve(
        self,
        query: str,
        tools: Sequence[BaseTool],  # noqa: ARG002
        runtime: ToolRuntime,
    ) -> list[SearchHit]:
        """The run's tools that best match ``query``, as its index ranks them, with the
        integration tools that finished listing since the run's last model call."""
        index, pending = await self._searched_index()
        _searched.set((query, pending))
        if index is None:
            return []
        listed = await self._listed(runtime.state)
        among = {name: tool for name, tool in self._spec_tools(index).items() if name not in listed}
        return [SearchHit(among[spec.name]) for spec in index.search(query, among)]

    def format(
        self,
        hits: Sequence[SearchHit],
        loading: Literal["bind", "dispatch"] | None,  # noqa: ARG002
    ) -> str:
        """The matches as the model reads them."""
        query, pending = _searched.get()
        found = [hit.tool.spec for hit in hits if isinstance(hit.tool, SpecTool)]
        results = self.results(found, query, pending)
        return results if isinstance(results, str) else json.dumps(results, ensure_ascii=False)

    @staticmethod
    def results(
        found: Sequence[ToolSpec], query: str, pending: bool
    ) -> list[dict[str, JsonValue]] | str:
        """The best matches with their schemas, the rest a line each."""
        if not found:
            return prompt("tools/search-tools-empty", query=query, pending=pending)
        matches: list[dict[str, JsonValue]] = [
            (ToolIndex.match(spec) if rank < DETAILED else ToolIndex.brief(spec)).model_dump(
                mode="json"
            )
            for rank, spec in enumerate(found)
        ]
        if pending:
            matches.append({"notice": prompt("tools/search-tools-loading")})
        return matches

    async def _searched_index(self) -> tuple[ToolIndex | None, bool]:
        """The index a search reads, after a bounded check for integration tools that
        finished listing, and whether some are still listing."""
        backend = self._backend
        run = backend.run
        if run.awaiting_adoption:
            await run.adopt_current(run_id())
        startup = await _startup_tool_index(backend)
        if not run.catalog.mcp_pending:
            return startup, False
        late_search = _late_search.get(run)
        await late_search.refresh(run, startup)
        return late_search.index or startup, late_search.pending

    def _spec_tools(self, index: ToolIndex) -> dict[str, SpecTool]:
        if index not in self._tools:
            self._tools[index] = {spec.name: SpecTool.of(spec) for spec in index.tools}
        return self._tools[index]
