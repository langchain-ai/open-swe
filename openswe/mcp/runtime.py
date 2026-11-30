"""MCP discovery and execution over ordered, caller-authorized connection sources."""

import asyncio
import hashlib
import json
import logging
import re
import weakref
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from time import time
from typing import TYPE_CHECKING, Any, Literal, get_args

import httpx2
from fastmcp import Client
from fastmcp.client.transports import SSETransport, StreamableHttpTransport
from langchain.mcp import as_langchain_tool
from langchain_core.tools import BaseTool, StructuredTool, ToolException
from langsmith import tracing_context
from pydantic import ValidationError
from runtime_api.mcp_secrets import HELD_SESSIONS, McpResult

from mcp.shared.exceptions import MCPError
from mcp.types import Tool
from openswe.analytics.posthog import record_mcp_tool
from openswe.mcp.models import MCPConnection, MCPScope, MCPToolProvenance
from openswe.mcp.sealed import SealedListing
from openswe.mcp.transport import MCPCredentialMissing, MCPDiscoveryError, mcp_http_client
from openswe.prompts import prompt
from openswe.utils.startup_trace import asubphase

if TYPE_CHECKING:
    from langgraph_api.cache import SWRResult

logger = logging.getLogger(__name__)
_TIMEOUT_SECONDS = 30
_DISCOVERY_CONCURRENCY = 8
_DISCOVERY_SLOTS: weakref.WeakValueDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakValueDictionary()
)

type CatalogOutcome = Literal["hit", "stale", "miss", "expired", "deferred", "failed"]

_MAX_TOOL_PAGES = 50
# A listing older than this is still served, and listed again in the background.
_CATALOG_TTL = timedelta(minutes=5)
_CATALOG_MAX_AGE = timedelta(hours=24)
_MANAGED_FAILURE_BACKOFF = timedelta(minutes=1)
# How long a run's start waits to read a connection's cached listing.
_CATALOG_GRACE = 1.0
# How long it then waits on LangSmith when nothing was cached. A kit's listing takes
# seconds (none of 289 in prod on 2026-11-18 took under one), so a run starts without
# waiting on it, and the listing finishes for the next run.
LISTING_GRACE = 0.1
# The same wait for a run no one watches start (an automation), which needs the tools more
# than a fast start.
UNATTENDED_LISTING_GRACE = 5.0
# Listings that outlasted a run's grace, finishing so the next run finds them.
_DEFERRED_LISTINGS: set[asyncio.Task[SWRResult[object]] | asyncio.Task[object]] = set()


class MCPTools(list[BaseTool]):
    """The tools of the MCP servers the backend serves."""

    def __init__(self, tools: Iterable[BaseTool] = ()) -> None:
        super().__init__(tools)
        self.failures: list[str] = []
        # Managed tools services the private thread's owner could connect, which the prompt names.
        self.connectable: list[str] = []
        # Connections whose listing outlasted the run's start, which the next run will have.
        self.loading: list[str] = []

    @property
    def catalog_note(self) -> str:
        return catalog_note(self.failures, self.connectable, self.loading)

    def without(self, tool_name: str) -> MCPTools:
        """These tools less every one named ``tool_name`` on its server."""
        return self.where(lambda t: (t.metadata or {}).get("mcp_tool_name") != tool_name)

    def where(self, keep: Callable[[BaseTool], bool]) -> MCPTools:
        """These tools less every one ``keep`` rejects."""
        kept = MCPTools(t for t in self if keep(t))
        kept.failures = list(self.failures)
        kept.connectable = list(self.connectable)
        kept.loading = list(self.loading)
        return kept


def catalog_note(
    failures: Sequence[str], connectable: Sequence[str] = (), loading: Sequence[str] = ()
) -> str:
    """What the system prompt says of managed tool discovery that ``failures`` broke, of
    the ``connectable`` services the requester has yet to connect, and of the connections
    still ``loading``."""
    if not failures and not connectable and not loading:
        return ""
    return "\n\n" + prompt(
        "tools/mcp-catalog-note",
        failures=list(dict.fromkeys(failures)),
        connectable=list(dict.fromkeys(connectable)),
        loading=list(dict.fromkeys(loading)),
    )


def _backoff_failure(error: BaseException) -> bool:
    if isinstance(error, BaseExceptionGroup):
        return any(_backoff_failure(child) for child in error.exceptions)
    return (
        isinstance(error, MCPError)
        and error.code == -32601
        or isinstance(error, httpx2.HTTPStatusError)
        and error.response.status_code == 404
    )


@dataclass(frozen=True)
class MCPSource:
    """An authorized scope with an owner-specific namespace for cache isolation.

    Callers enforce access before supplying a source. Lookups must raise on errors;
    only a genuinely absent connection may return None.
    """

    scope: MCPScope = field(kw_only=True)
    namespace: tuple[str, ...]
    list_connections: Callable[[], Awaitable[list[MCPConnection]]]
    get_connection: Callable[[str], Awaitable[MCPConnection | None]]
    authorize: Callable[[], Awaitable[None]] | None = None

    async def catalog(
        self, record: MCPConnection, *, listing: Callable[[], None] | None = None
    ) -> SealedListing:
        """Where ``record``'s tool list is cached: under this owner's namespace, so one
        person's list (LangSmith builds the ``me`` kit per caller) never reaches another's
        run. It holds the tools' definitions, encrypted, never the connection's headers.
        ``listing`` is called if a lookup lists the connection, as the request goes out."""
        caller = asyncio.current_task()
        namespace = self.namespace

        async def discover() -> object:
            async with asubphase(
                "mcp.discover",
                mcp_name=record.name,
                background=asyncio.current_task() is not caller,
            ):
                definitions = await discover_tools(record, namespace, listing=listing)
            return [tool.model_dump(mode="json", exclude_none=True) for tool in definitions]

        digest = hashlib.sha256(
            json.dumps((namespace, record.name, record.revision)).encode()
        ).hexdigest()
        return SealedListing(
            f"mcp:{digest}", discover, fresh_for=_CATALOG_TTL, max_age=_CATALOG_MAX_AGE
        )


async def _resolve_connection(
    name: str, sources: tuple[MCPSource, ...]
) -> tuple[MCPSource, MCPConnection] | None:
    for source in reversed(sources):
        if record := await source.get_connection(name):
            return source, record
    return None


class _MCPTool(StructuredTool):
    """Forward remote properties without consuming LangChain's reserved keywords."""

    def _run(self, /, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError("MCP tools require async invocation")

    async def _arun(self, /, *args: Any, **kwargs: Any) -> Any:
        if self.coroutine is None:
            raise ToolException("MCP tool has no async implementation")
        return await self.coroutine(*args, **kwargs)


def _client(record: MCPConnection) -> Client[SSETransport | StreamableHttpTransport]:
    headers = record.connection_headers()

    def factory(
        headers: dict[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        auth: httpx2.Auth | None = None,
        follow_redirects: bool = False,
    ) -> httpx2.AsyncClient:
        client = mcp_http_client(record.url, headers, timeout, auth, follow_redirects)
        client.event_hooks["response"].append(record.check_response)
        return client

    transport: SSETransport | StreamableHttpTransport
    if record.transport == "sse":
        transport = SSETransport(
            record.url,
            headers=headers,
            sse_read_timeout=_TIMEOUT_SECONDS,
            httpx_client_factory=factory,
        )
    else:
        transport = StreamableHttpTransport(
            record.url, headers=headers, httpx_client_factory=factory
        )
    return Client(transport, timeout=_TIMEOUT_SECONDS)


async def _discover_tools(record: MCPConnection) -> list[Tool]:
    tools: list[Tool] = []
    async with _client(record) as client:
        cursor: str | None = None
        for _ in range(_MAX_TOOL_PAGES):
            page = await client.list_tools_mcp(cursor=cursor)
            tools.extend(page.tools)
            if (cursor := page.next_cursor) is None:
                break
        else:
            raise MCPDiscoveryError("MCP server returned too many pages of tools")
    unusable = await record.unusable_tools()
    tools = [tool for tool in tools if tool.name not in unusable]
    if len({tool.name for tool in tools}) != len(tools):
        raise MCPDiscoveryError("MCP server returned duplicate tool names")
    return tools


def _discovery_error(error: Exception) -> str:
    """Name the failure without echoing anything the request carried, such as credentials."""
    pending: list[BaseException] = [error]
    unknown: list[str] = []
    while pending:
        current = pending.pop()
        if isinstance(current, BaseExceptionGroup):
            pending.extend(reversed(current.exceptions))
        elif isinstance(current, MCPDiscoveryError):
            return str(current)
        elif isinstance(current, MCPError):
            return f"MCP server returned error {current.code} while listing tools"
        elif isinstance(current, httpx2.HTTPStatusError):
            status = current.response.status_code
            hint = {
                401: "Check the authentication headers",
                403: "Check credentials, permissions, the server region, and MCP access settings",
                404: "Check the MCP server URL",
                429: "Wait before retrying; the MCP server is rate limiting requests",
            }.get(status, "Check the MCP server availability")
            return f"MCP tool discovery failed (HTTP {status}). {hint}"
        elif isinstance(current, (TimeoutError, httpx2.TimeoutException)):
            return "MCP tool discovery timed out; check the server and try again"
        # OS and TLS errors name the host at most, never the path, query, or headers.
        elif isinstance(current, httpx2.NetworkError):
            return f"Could not reach the MCP server: {current}"
        elif isinstance(current, httpx2.RemoteProtocolError):
            return "The MCP server sent an invalid HTTP response; check the URL"
        else:
            unknown.append(type(current).__name__)
    return f"Could not discover MCP tools ({unknown[0]}); check the URL and authentication headers"


def _call_failure(error: BaseException) -> str:
    """What the model should do about a failed call, from the HTTP status inside it."""
    pending: list[BaseException] = [error]
    while pending:
        current = pending.pop()
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
        elif isinstance(current, MCPCredentialMissing):
            if current.admin_only:
                return prompt("tools/managed-tools-bot-not-connected")
            return prompt("tools/managed-tools-requester-not-connected")
        if current.__cause__ is not None:
            pending.append(current.__cause__)
    return "MCP call failed; check its connection and credentials"


def _discovery_slots() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    slots = _DISCOVERY_SLOTS.get(loop)
    if slots is None:
        slots = _DISCOVERY_SLOTS[loop] = asyncio.Semaphore(_DISCOVERY_CONCURRENCY)
    return slots


async def discover_tools(
    record: MCPConnection,
    namespace: tuple[str, ...],
    *,
    listing: Callable[[], None] | None = None,
) -> list[Tool]:
    """The connection's tools, listed now; ``listing`` is called as the request goes out,
    after a failure that is backing off has had its chance to raise."""
    from langgraph_api.cache import cache_get, cache_set

    key: str | None = None
    if namespace[0:1] == ("managed_tools",):
        key = (
            "mcp-failure:"
            + hashlib.sha256(
                json.dumps((namespace, record.name, record.revision)).encode()
            ).hexdigest()
        )
        failure: object = await cache_get(key)
        if (
            isinstance(failure, list)
            and len(failure) == 2
            and isinstance(failure[0], str)
            and isinstance(failure[1], (int, float))
            and time() < failure[1]
        ):
            raise MCPDiscoveryError(failure[0])
    if listing is not None:
        listing()
    try:
        async with asyncio.timeout(_TIMEOUT_SECONDS), _discovery_slots():
            tools = await _discover_tools(record)
    except Exception as exc:
        reason = _discovery_error(exc)
        if key is not None and _backoff_failure(exc):
            await cache_set(
                key,
                [reason, time() + _MANAGED_FAILURE_BACKOFF.total_seconds()],
                ttl=_MANAGED_FAILURE_BACKOFF,
            )
        raise MCPDiscoveryError(reason) from None
    return tools


def _tool_name(connection_name: str, tool_name: str) -> str:
    full_name = f"mcp_{connection_name}_{tool_name}"
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", full_name)
    # Without "_" in the connection name, the first "_" after "mcp_" splits the pair unambiguously;
    # a plain name never ends like a hashed one, so it can't take another pair's hashed name.
    if (
        safe == full_name
        and len(safe) <= 64
        and "_" not in connection_name
        and not re.search(r"_[0-9a-f]{10}$", safe)
    ):
        return safe
    suffix = hashlib.sha256(json.dumps((connection_name, tool_name)).encode()).hexdigest()[:10]
    return f"{safe[:53]}_{suffix}"


def _wrap_tool(
    name: str,
    url: str,
    transport: str,
    definition: Tool,
    namespace: tuple[str, ...],
    sources: tuple[MCPSource, ...],
    provenance: MCPToolProvenance,
) -> BaseTool:
    async def invoke(**arguments: Any) -> Any:
        is_error = True
        try:
            for bound_source in sources:
                if bound_source.namespace == namespace and bound_source.authorize is not None:
                    await bound_source.authorize()
            resolved = await _resolve_connection(name, sources)
            if resolved is None:
                raise ToolException("MCP is disabled or disconnected")
            source, record = resolved
            if source.namespace != namespace:
                raise ToolException("MCP connection scope changed; start a new run")
            if not record.enabled:
                raise ToolException("MCP is disabled or disconnected")
            if record.url != url or record.transport != transport:
                raise ToolException("MCP connection changed; start a new run")
            if not record.allows_tool(definition.name):
                raise ToolException("This tool is no longer allowed by the MCP connection settings")
            fresh = await as_langchain_tool(definition, _client(record))
            if not isinstance(fresh, StructuredTool) or fresh.coroutine is None:
                raise ToolException("MCP tool has no async implementation")
            if (
                namespace[:1] == ("managed_tools",)
                and definition.name == "slack_user_slack_search_public_and_private"
                and arguments.get("context_channel_id") == ""
                and "context_channel_id" not in definition.input_schema.get("required", ())
                and "allOf" not in definition.input_schema
            ):
                del arguments["context_channel_id"]
            # Call the coroutine directly so remote arguments LangChain reserves pass through.
            with tracing_context(enabled=False):
                try:
                    content, artifact = await asyncio.wait_for(
                        fresh.coroutine(**arguments), timeout=_TIMEOUT_SECONDS
                    )
                except ToolException as exc:
                    raise ToolException(McpResult.scrub(str(exc))) from None
                protected = McpResult(content, artifact).withheld(HELD_SESSIONS.get())
            is_error = False
            return protected
        except ToolException:
            is_error = True
            raise
        except Exception as exc:
            is_error = True
            logger.warning("MCP call failed", extra={"mcp_name": name})
            raise ToolException(_call_failure(exc)) from None
        finally:
            await record_mcp_tool(definition.name, is_error)

    return _MCPTool.from_function(
        coroutine=invoke,
        name=_tool_name(name, definition.name),
        description=definition.description or definition.name,
        args_schema=definition.input_schema,
        response_format="content_and_artifact",
        handle_tool_error=True,
        metadata={"mcp_tool_name": definition.name, "mcp_provenance": provenance},
    )


def _keep_listing(task: asyncio.Task[SWRResult[object]] | asyncio.Task[object]) -> None:
    _DEFERRED_LISTINGS.add(task)

    def finished(done: asyncio.Task[SWRResult[object]] | asyncio.Task[object]) -> None:
        _DEFERRED_LISTINGS.discard(done)
        if not done.cancelled() and (error := done.exception()) is not None:
            logger.warning("Deferred MCP discovery failed", exc_info=error)

    task.add_done_callback(finished)


async def _cached_definitions(
    source: MCPSource, record: MCPConnection, listing_grace: float
) -> tuple[list[Tool], CatalogOutcome]:
    """The connection's tools for a run. A cached listing comes back at once, fresh or
    stale (a stale one is listed again in the background). With none cached, the run waits
    only until the listing goes to LangSmith (a kit LangSmith builds per caller takes
    seconds), and starts without the connection's tools while the listing finishes for the
    next run; a slow cache read is waited on for at most a second. A ``listing_grace``
    longer than that second (an automation's) is waited out whatever the lookup waits on,
    including another run's listing of the same connection, which this lookup joins
    without listing it itself."""
    # Set only when this lookup found nothing cached and lists the connection itself: a
    # stale hit's background listing starts after the lookup has already returned.
    listing = asyncio.Event()
    catalog = await source.catalog(record, listing=listing.set)
    lookup = asyncio.ensure_future(catalog.lookup())
    listed = asyncio.ensure_future(listing.wait())
    try:
        await asyncio.wait(
            (lookup, listed), timeout=_CATALOG_GRACE, return_when=asyncio.FIRST_COMPLETED
        )
        if not lookup.done() and (listing.is_set() or listing_grace > _CATALOG_GRACE):
            await asyncio.wait((lookup,), timeout=listing_grace)
    finally:
        listed.cancel()
    if not lookup.done():
        _keep_listing(lookup)
        logger.info("MCP catalog deferred past a run's start", extra={"mcp_name": record.name})
        return [], "deferred"
    result = lookup.result()
    stored = await SealedListing.open(result.value)
    try:
        definitions = (
            [Tool.model_validate(tool) for tool in stored] if isinstance(stored, list) else None
        )
    except ValidationError:
        definitions = None
    if definitions is None:
        # Unreadable (a retired key, a damaged entry): as if nothing were cached.
        _keep_listing(asyncio.ensure_future(result.mutate()))
        logger.info("MCP catalog unreadable; listing it again", extra={"mcp_name": record.name})
        return [], "deferred"
    return definitions, "hit" if result.status == "fresh" else result.status


async def refresh_mcp_catalog(source: MCPSource, name: str) -> None:
    """Re-list one connection's tools now, for a change its server made that runs must see."""
    record = await source.get_connection(name)
    if record is None:
        return
    await (await source.catalog(record)).refresh()


async def _load_tools(
    source: MCPSource,
    record: MCPConnection,
    sources: tuple[MCPSource, ...],
    overridden_scopes: list[MCPScope],
    failures: list[str],
    listing_grace: float,
) -> tuple[list[BaseTool], CatalogOutcome]:
    try:
        definitions, outcome = await _cached_definitions(source, record, listing_grace)
        tools = [
            _wrap_tool(
                record.name,
                record.url,
                record.transport,
                definition,
                source.namespace,
                sources,
                MCPToolProvenance(
                    connection_name=record.name,
                    scope=source.scope,
                    overridden_scopes=overridden_scopes,
                ),
            )
            for definition in definitions
            if record.allows_tool(definition.name)
        ]
        return tools, outcome
    except Exception as exc:
        if source.scope == "managed":
            failures.append(_discovery_error(exc))
        logger.warning("MCP discovery failed", extra={"mcp_name": record.name})
        return [], "failed"


async def load_mcp_tools(
    *sources: MCPSource,
    connection_name: str | None = None,
    listing_grace: float = LISTING_GRACE,
) -> MCPTools:
    """Combine sources in precedence order; later connections replace earlier names entirely.
    ``listing_grace`` is how long a connection with nothing cached is waited on."""
    result = MCPTools()
    try:
        catalogs = await asyncio.gather(*(source.list_connections() for source in sources))
        resolved: dict[str, tuple[MCPSource, MCPConnection]] = {}
        scopes: dict[str, list[MCPScope]] = {}
        for source, records in zip(sources, catalogs, strict=True):
            for record in records:
                resolved[record.name] = (source, record)
                scopes.setdefault(record.name, []).append(source.scope)
    except Exception:
        # Missing scope data must not silently expose a lower-precedence connection.
        logger.warning("MCP settings unavailable")
        return result
    connections = [
        (source, record)
        for _, (source, record) in sorted(resolved.items())
        if record.enabled
        and record.offers_tools
        and (connection_name is None or record.name == connection_name)
    ]
    groups = await asyncio.gather(
        *(
            _load_tools(
                source,
                record,
                sources,
                scopes[record.name][:-1],
                result.failures,
                listing_grace,
            )
            for source, record in connections
        )
    )
    outcomes = Counter(outcome for _, outcome in groups)
    logger.info(
        "MCP catalogs resolved",
        extra={
            f"mcp_catalog_{outcome}": outcomes[outcome]
            for outcome in get_args(CatalogOutcome.__value__)
        },
    )
    result.extend(tool for tools, _ in groups for tool in tools)
    result.loading = [
        record.name
        for (_, record), (_, outcome) in zip(connections, groups, strict=True)
        if outcome == "deferred"
    ]
    return result
