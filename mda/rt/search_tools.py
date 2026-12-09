"""``search_tools``: the run's operations that best match what the model looks for.

Code mode keeps most tools off the model's list, so the model finds them here, with
the schemas it needs to call them and the name code mode calls them by. The run's
catalog leaves its integrations out; the backend keeps every tool, and the run reads
the set its catalog names (``Catalog.tool_set``) once per process and searches it
here, supplemented by integration tools that finished listing after startup.
"""

import asyncio
import logging
import threading
from collections import OrderedDict
from json import JSONDecodeError
from typing import Final

from langchain_core.tools import BaseTool, StructuredTool
from langchain_quickjs import UnresolvedToolError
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
            listed.update((tool.name, tool) for tool in late.tools)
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
    kept = await call(backend, TOOL_SET, RunRequest(run_id=run_id()))
    index = _StartupToolIndex(kept)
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
    if index is not None and index.resolve(name) is None:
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
    return resolved.tool


def search_tools_tool(backend: OpenSweBackend, description: str | None = None) -> BaseTool:
    """``search_tools`` over every tool the run may call."""

    async def search_tools(query: str) -> list[dict[str, JsonValue]] | str:
        run = backend.run
        if run.awaiting_adoption:
            await run.adopt_current(run_id())
        startup = await _startup_tool_index(backend)
        index: ToolIndex | None = startup
        pending = False
        if run.catalog.mcp_pending:
            late_search = _late_search.get(run)
            await late_search.refresh(run, startup)
            index, pending = late_search.index or startup, late_search.pending
        found = [] if index is None else index.search(query)
        if not found:
            return prompt("tools/search-tools-empty", query=query, pending=pending)
        matches = [
            (ToolIndex.match(tool) if rank < DETAILED else ToolIndex.brief(tool)).model_dump(
                mode="json"
            )
            for rank, tool in enumerate(found)
        ]
        if pending:
            matches.append({"notice": prompt("tools/search-tools-loading")})
        return matches

    # It searches an index in this process and the backend's tool listings, never the sandbox.
    return SandboxUse.free(
        StructuredTool.from_function(
            coroutine=search_tools,
            name=SEARCH_TOOLS,
            # The backend's description, which says how to call what it finds.
            description=description or "Search the tools available in this run.",
        )
    )
