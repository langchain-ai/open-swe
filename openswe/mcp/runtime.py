"""MCP discovery and execution over ordered, caller-authorized connection sources."""

import asyncio
import hashlib
import json
import logging
import re
import weakref
from collections import Counter
from collections.abc import Awaitable, Callable, Generator, Iterable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from time import perf_counter, thread_time, time
from typing import TYPE_CHECKING, Any, Literal, Self, get_args

import httpx2
from fastmcp import Client
from fastmcp.client.elicitation import ElicitationHandler
from fastmcp.client.transports import SSETransport, StreamableHttpTransport
from langchain.mcp import as_langchain_tool
from langchain_core.tools import BaseTool, StructuredTool, ToolException
from langsmith import tracing_context
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import ValidationError
from runtime_api.mcp_errors import McpCallFailure
from runtime_api.mcp_secrets import HELD_SESSIONS, McpResult

from mcp.shared.exceptions import MCPError
from mcp.types import (
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    UNSUPPORTED_PROTOCOL_VERSION,
    CallToolResult,
    DiscoverResult,
    Tool,
)
from openswe.mcp.choices import ChoiceAsker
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
# The default for callers that need a complete listing.
_LISTING_WAIT = _TIMEOUT_SECONDS + 5
type _ListingTask = asyncio.Task[SWRResult[object]] | asyncio.Task[MCPTools] | asyncio.Task[object]
_DEFERRED_LISTINGS: set[_ListingTask] = set()


class MCPTools(list[BaseTool]):
    """The tools of the MCP servers the backend serves."""

    def __init__(self, tools: Iterable[BaseTool] = ()) -> None:
        super().__init__(tools)
        self.failures: list[str] = []
        # Managed tools services the private thread's owner could connect, which the prompt names.
        self.connectable: list[str] = []
        self.loading: list[str] = []
        self.discovery_pending = False
        self.stale = False
        # Where loading them spent its time, in milliseconds unless named otherwise: reading
        # the connections, waiting for the shared listings, opening them, making the tools.
        self.spent: dict[str, float | int] = {}

    @property
    def reusable(self) -> bool:
        """Only keep a complete listing. A stale one is already being refreshed."""
        return bool(self) and not self.pending and not self.failures and not self.stale

    @staticmethod
    def target(tool: BaseTool | None) -> str | None:
        value = (tool.metadata or {}).get("mcp_target") if isinstance(tool, _MCPTool) else None
        return value if isinstance(value, str) else None

    @property
    def pending(self) -> bool:
        return self.discovery_pending or bool(self.loading)

    @classmethod
    async def within(cls, discovery: asyncio.Task[MCPTools], seconds: float) -> MCPTools:
        """Bound the wait for connection discovery as well as tool listing."""
        try:
            await asyncio.wait((discovery,), timeout=seconds)
        finally:
            if not discovery.done():
                _keep_listing(discovery)
        if discovery.done():
            return discovery.result()
        logger.info("MCP connection discovery deferred", extra={"mcp_catalog_deferred": 1})
        pending = cls()
        pending.discovery_pending = True
        return pending

    @property
    def catalog_note(self) -> str:
        return catalog_note(self.failures, self.connectable, self.loading, pending=self.pending)

    def without(self, tool_name: str) -> MCPTools:
        """These tools less every one named ``tool_name`` on its server."""
        return self.where(lambda t: (t.metadata or {}).get("mcp_tool_name") != tool_name)

    def plus(self, more: MCPTools) -> MCPTools:
        """These tools and ``more``, with both listings' failures and loading connections;
        only this listing's services to connect, so ``more`` never offers one."""
        combined = self.where(lambda _tool: True)
        combined.extend(more)
        combined.stale = self.stale or more.stale
        combined.failures = list(dict.fromkeys([*self.failures, *more.failures]))
        combined.loading = list(dict.fromkeys([*self.loading, *more.loading]))
        return combined

    def where(self, keep: Callable[[BaseTool], bool]) -> MCPTools:
        """These tools less every one ``keep`` rejects."""
        kept = MCPTools(t for t in self if keep(t))
        kept.failures = list(self.failures)
        kept.connectable = list(self.connectable)
        kept.loading = list(self.loading)
        kept.discovery_pending = self.discovery_pending
        kept.stale = self.stale
        return kept


def catalog_note(
    failures: Sequence[str],
    connectable: Sequence[str] = (),
    loading: Sequence[str] = (),
    *,
    pending: bool = False,
) -> str:
    """What the system prompt says of managed tool discovery that ``failures`` broke, of
    the ``connectable`` services the requester has yet to connect, and of the connections
    still ``loading``."""
    if not failures and not connectable and not loading and not pending:
        return ""
    return "\n\n" + prompt(
        "tools/mcp-catalog-note",
        failures=list(dict.fromkeys(failures)),
        connectable=list(dict.fromkeys(connectable)),
        loading=list(dict.fromkeys(loading)),
        pending=pending or bool(loading),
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


class ListedTools(list[Tool]):
    """A connection's tools as its server listed them, with what the server answered the
    discovery probe that listing sent, when it answered one.

    A call that holds that answer speaks the protocol version it settled without probing
    again. The answer carries the server's versions, capabilities and instructions, never
    a credential, and is kept only with its owner's tools.

    The answer lives as long as the tools it came with, not for the ``ttlMs`` the server
    gave it: the tool list carries a ``ttlMs`` too and is kept the same way, and LangSmith
    Managed Tools answers 0 for both, so honoring it would probe on every call. An answer
    the server has outgrown is refused before the tool runs and is then dropped.
    """

    def __init__(self, tools: Iterable[Tool] = (), discovery: DiscoverResult | None = None) -> None:
        super().__init__(tools)
        self.discovery = discovery

    @classmethod
    def of(cls, tools: list[Tool]) -> Self:
        """``tools`` as a listing; a plain list has no discovery answer."""
        return tools if isinstance(tools, cls) else cls(tools)

    def sealed(self) -> dict[str, object]:
        """The cache entry for this listing."""
        entry: dict[str, object] = {
            "tools": [tool.model_dump(mode="json", exclude_none=True) for tool in self]
        }
        if self.discovery is not None:
            entry["discovery"] = self.discovery.model_dump(mode="json", exclude_none=True)
        return entry

    @classmethod
    def opened(cls, stored: object) -> Self | None:
        """The listing a cache entry holds; None when its tools can't be read. An entry
        with no discovery answer, or one this client can't read, lists the tools alone."""
        tools = stored.get("tools") if isinstance(stored, dict) else None
        if not isinstance(stored, dict) or not isinstance(tools, list):
            return None
        try:
            listed = cls(Tool.model_validate(tool) for tool in tools)
        except ValidationError:
            return None
        if (answer := stored.get("discovery")) is not None:
            try:
                listed.discovery = DiscoverResult.model_validate(answer)
            except ValidationError:
                logger.info("MCP discovery answer unreadable; calls will probe")
        return listed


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

    async def catalog(self, record: MCPConnection) -> SealedListing:
        """Where ``record``'s tool list is cached: under this owner's namespace, so one
        person's list (LangSmith builds the ``me`` kit per caller) never reaches another's
        run. It holds the tools' definitions and the server's discovery answer, encrypted,
        never the connection's headers."""
        caller = asyncio.current_task()
        namespace = self.namespace

        async def discover() -> object:
            async with asubphase(
                "mcp.discover",
                mcp_name=record.name,
                background=asyncio.current_task() is not caller,
            ):
                return ListedTools.of(await discover_tools(record, namespace)).sealed()

        digest = hashlib.sha256(
            json.dumps((namespace, record.name, record.revision)).encode()
        ).hexdigest()
        # A replica still on the tools-only format keeps its own entries during a rollout.
        return SealedListing(
            f"mcp:v2:{digest}", discover, fresh_for=_CATALOG_TTL, max_age=_CATALOG_MAX_AGE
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


class _ListedClient(Client[SSETransport | StreamableHttpTransport]):
    """A client for one tool that discovery already listed.

    Given the server's ``discovery`` answer from that listing, it speaks the version the
    answer settled and sends no probe of its own.

    A session checks a call's result against the tool's output schema, and a fresh one,
    as every call opens, lists all the server's tools to learn it: about half a second on
    a large server. The discovered definition already holds that schema. A result it
    rejects is checked again against a fresh listing, so a schema the server changed since
    discovery can't fail a call that ran. One an older, looser schema accepts passes: the
    check guards against malformed replies, not against the server itself.
    """

    def __init__(
        self,
        transport: SSETransport | StreamableHttpTransport,
        *,
        tool: Tool,
        timeout: float,
        elicitation_handler: ElicitationHandler | None = None,
        discovery: DiscoverResult | None = None,
    ) -> None:
        # The newest version both sides speak is the one a probe would settle on.
        version = next(
            (
                version
                for version in reversed(MODERN_PROTOCOL_VERSIONS)
                if discovery is not None and version in discovery.supported_versions
            ),
            "auto",
        )
        super().__init__(
            transport,
            timeout=timeout,
            elicitation_handler=elicitation_handler,
            mode=version,
            prior_discover=discovery,
        )
        self.tool = tool
        self.answered = False

    def turned_away(self, error: BaseException, *codes: int) -> bool:
        """Whether the server turned the call itself away with one of ``codes``. Once the
        call is answered the tool has run, and an error is from a request made after it."""
        return not self.answered and any(
            isinstance(cause, MCPError) and cause.code in codes
            for cause in McpCallFailure.iter_causes(error)
        )

    def version_refused(self, error: BaseException) -> bool:
        """Whether the server refused the call for its protocol version, which it checks
        before it runs anything."""
        return self.turned_away(error, UNSUPPORTED_PROTOCOL_VERSION)

    def version_doubted(self, error: BaseException) -> bool:
        """Whether the server turned the call away as one it can't read, as a server back
        on the initialize handshake may; it does not say whether the tool ran."""
        return self.turned_away(error, INVALID_REQUEST, METHOD_NOT_FOUND)

    async def __aenter__(self) -> Self:
        await super().__aenter__()
        # The MCP SDK takes a listing only from tools/list; this is the cache it fills.
        session = self.session
        session._tool_output_schemas.setdefault(  # noqa: SLF001
            self.tool.name, self.tool.output_schema
        )
        validate = session.validate_tool_result

        async def revalidated(name: str, result: CallToolResult) -> None:
            self.answered = True
            try:
                await validate(name, result)
            except RuntimeError:
                # The server may have changed the tool's output schema since discovery. The
                # call already ran, so check the same result against what it lists now
                # rather than fail a call that succeeded.
                session._tool_output_schemas.pop(name, None)  # noqa: SLF001
                await validate(name, result)

        session.validate_tool_result = revalidated  # ty: ignore[invalid-assignment]
        return self


def _client(
    record: MCPConnection,
    tool: Tool | None = None,
    elicitation_handler: ElicitationHandler | None = None,
    *,
    failure: McpCallFailure | None = None,
    discovery: DiscoverResult | None = None,
) -> Client[SSETransport | StreamableHttpTransport]:
    """A client for ``record``; given the ``tool`` it will call, one that won't list tools,
    answers the server's forms with ``elicitation_handler``, and with the server's
    ``discovery`` answer won't probe for it either."""
    headers = record.connection_headers()

    def factory(
        headers: dict[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        auth: httpx2.Auth | None = None,
        follow_redirects: bool = False,
    ) -> httpx2.AsyncClient:
        client = mcp_http_client(record.url, headers, timeout, auth, follow_redirects)
        client.event_hooks["response"].append(record.check_response)
        if failure is not None:
            client.event_hooks["response"].append(failure.record_response)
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
    if tool is not None:
        return _ListedClient(
            transport,
            tool=tool,
            timeout=_TIMEOUT_SECONDS,
            elicitation_handler=elicitation_handler,
            discovery=discovery,
        )
    return Client(transport, timeout=_TIMEOUT_SECONDS)


async def _discover_tools(record: MCPConnection) -> list[Tool]:
    tools: list[Tool] = []
    async with _client(record) as client:
        # None when the server settled on the initialize handshake instead.
        discovery = client.session.discover_result
        cursor: str | None = None
        for _ in range(_MAX_TOOL_PAGES):
            page = await client.list_tools_mcp(cursor=cursor)
            tools.extend(page.tools)
            if (cursor := page.next_cursor) is None:
                break
        else:
            raise MCPDiscoveryError("MCP server returned too many pages of tools")
    keep = await record.tool_filter()
    tools = [tool for tool in tools if keep(tool.name)]
    if len({tool.name for tool in tools}) != len(tools):
        raise MCPDiscoveryError("MCP server returned duplicate tool names")
    return ListedTools(tools, discovery)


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


def _call_failure(error: BaseException, *, failure: McpCallFailure | None = None) -> str:
    """What the model should do about a failed call, without echoing request details."""
    for current in McpCallFailure.iter_causes(error):
        if isinstance(current, MCPCredentialMissing):
            if current.admin_only:
                return prompt("tools/managed-tools-bot-not-connected")
            return prompt("tools/managed-tools-requester-not-connected")
    return (failure or McpCallFailure()).message(
        error, timeout_seconds=_TIMEOUT_SECONDS, mcp_error_type=MCPError
    )


def _discovery_slots() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    slots = _DISCOVERY_SLOTS.get(loop)
    if slots is None:
        slots = _DISCOVERY_SLOTS[loop] = asyncio.Semaphore(_DISCOVERY_CONCURRENCY)
    return slots


async def discover_tools(record: MCPConnection, namespace: tuple[str, ...]) -> list[Tool]:
    """The connection's tools, listed now, unless a failure is backing off."""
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
    listed: ListedTools,
    namespace: tuple[str, ...],
    sources: tuple[MCPSource, ...],
    provenance: MCPToolProvenance,
) -> BaseTool:
    async def invoke(**arguments: Any) -> Any:
        failure = McpCallFailure()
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
            asker = (
                ChoiceAsker.for_run(_tool_name(name, definition.name), arguments)
                if record.answers_forms
                else None
            )
            if (
                namespace[:1] == ("managed_tools",)
                and definition.name == "slack_user_slack_search_public_and_private"
                and arguments.get("context_channel_id") == ""
                and "context_channel_id" not in definition.input_schema.get("required", ())
                and "allOf" not in definition.input_schema
            ):
                del arguments["context_channel_id"]
            while True:
                discovery = listed.discovery
                client = _client(record, definition, asker, failure=failure, discovery=discovery)
                fresh = await as_langchain_tool(definition, client)
                if not isinstance(fresh, StructuredTool) or fresh.coroutine is None:
                    raise ToolException("MCP tool has no async implementation")
                # Call the coroutine directly so remote arguments LangChain reserves pass through.
                with tracing_context(enabled=False):
                    try:
                        content, artifact = await asyncio.wait_for(
                            fresh.coroutine(**arguments), timeout=_TIMEOUT_SECONDS
                        )
                    except Exception as exc:
                        if asker is not None and asker.connect:
                            raise ToolException(
                                prompt("tools/managed-tools-requester-not-connected")
                            ) from None
                        if asker is not None and asker.asked:
                            raise ToolException(prompt("tools/mcp-choice-asked")) from None
                        if (
                            discovery is not None
                            and isinstance(client, _ListedClient)
                            and (client.version_refused(exc) or client.version_doubted(exc))
                        ):
                            # The server may no longer speak the version its listing
                            # settled: this listing's calls probe again, as a first call
                            # does, until it is read again.
                            logger.info(
                                "MCP server turned the listed protocol version away",
                                extra={"mcp_name": name},
                            )
                            if listed.discovery is discovery:
                                listed.discovery = None
                                _keep_listing(
                                    asyncio.ensure_future(refresh_mcp_catalog(source, name))
                                )
                            # Only a refusal for the version says the tool did not run.
                            if client.version_refused(exc):
                                continue
                        if not isinstance(exc, ToolException):
                            raise
                        if exc.__cause__ is None and failure.http_status is None:
                            raise ToolException(McpResult.scrub(str(exc))) from None
                        logger.warning(
                            "MCP call failed",
                            extra=failure.log_fields(exc, mcp_name=name, tool_name=definition.name),
                        )
                        raise ToolException(_call_failure(exc, failure=failure)) from None
                    return McpResult(content, artifact).withheld(HELD_SESSIONS.get())
        except ToolException:
            raise
        except Exception as exc:
            logger.warning(
                "MCP call failed",
                extra=failure.log_fields(exc, mcp_name=name, tool_name=definition.name),
            )
            raise ToolException(_call_failure(exc, failure=failure)) from None

    return _MCPTool.from_function(
        coroutine=invoke,
        name=_tool_name(name, definition.name),
        description=definition.description or definition.name,
        args_schema=definition.input_schema,
        response_format="content_and_artifact",
        handle_tool_error=True,
        metadata={
            "mcp_tool_name": definition.name,
            "mcp_provenance": provenance,
            # Match the identity checked at invocation, independent of token rotation.
            "mcp_target": hashlib.sha256(
                json.dumps((namespace, name, url, transport, definition.name)).encode()
            ).hexdigest(),
        },
    )


def _keep_listing(task: _ListingTask) -> None:
    _DEFERRED_LISTINGS.add(task)

    def finished(done: _ListingTask) -> None:
        _DEFERRED_LISTINGS.discard(done)
        if not done.cancelled() and (error := done.exception()) is not None:
            logger.warning("Deferred MCP discovery failed", exc_info=error)

    task.add_done_callback(finished)


@contextmanager
def _unawaited(learned: dict[str, Any], step: str) -> Generator[None]:
    """Time a block that never awaits, so all of its time holds the event loop: how long
    it took (``<step>_ms``) and how much of that the thread spent running
    (``<step>_cpu_ms``). The rest it spent waiting for the interpreter."""
    cpu, start = thread_time(), perf_counter()
    try:
        yield
    finally:
        learned[f"{step}_ms"] = round((perf_counter() - start) * 1000, 1)
        learned[f"{step}_cpu_ms"] = round((thread_time() - cpu) * 1000, 1)


async def _cached_definitions(
    source: MCPSource, record: MCPConnection, listing_wait: float, learned: dict[str, Any]
) -> tuple[ListedTools, CatalogOutcome]:
    """Read a shared listing, leaving an in-flight lookup to finish if it takes too long.
    ``learned`` gets where the time went: waiting for the shared copy, then opening it."""
    catalog = await source.catalog(record)
    started = perf_counter()
    lookup = asyncio.ensure_future(catalog.lookup())
    await asyncio.wait((lookup,), timeout=listing_wait)
    learned["read_ms"] = round((perf_counter() - started) * 1000, 1)
    if not lookup.done():
        _keep_listing(lookup)
        logger.info("MCP tool listing deferred", extra={"mcp_name": record.name})
        return ListedTools(), "deferred"
    result = lookup.result()
    if isinstance(result.value, str):
        learned["sealed_bytes"] = len(result.value)
    # Decrypting, parsing and validating the copy: ``open`` is a coroutine that never awaits.
    with _unawaited(learned, "open"):
        definitions = ListedTools.opened(await SealedListing.open(result.value))
    if definitions is None:
        # Unreadable (a retired key, a damaged entry): as if nothing were cached.
        _keep_listing(asyncio.ensure_future(result.mutate()))
        logger.info("MCP catalog unreadable; listing it again", extra={"mcp_name": record.name})
        return ListedTools(), "deferred"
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
    listing_wait: float,
) -> tuple[list[BaseTool], CatalogOutcome, dict[str, Any]]:
    """One connection's tools, how its listing was found, and where loading it spent its
    time (``_cached_definitions``, then making a tool of each definition)."""
    learned: dict[str, Any] = {}
    try:
        definitions, outcome = await _cached_definitions(source, record, listing_wait, learned)
        with _unawaited(learned, "wrap"):
            tools = [
                _wrap_tool(
                    record.name,
                    record.url,
                    record.transport,
                    definition,
                    definitions,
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
        return tools, outcome, learned
    except Exception as exc:
        if source.scope == "managed":
            failures.append(_discovery_error(exc))
        logger.warning("MCP discovery failed", extra={"mcp_name": record.name})
        return [], "failed", learned


async def load_mcp_tools(
    *sources: MCPSource,
    connection_name: str | None = None,
    listing_wait: float | None = None,
) -> MCPTools:
    """Combine sources in precedence order; later connections replace earlier names entirely."""
    result = MCPTools()
    started = perf_counter()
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
    result.spent["connections_ms"] = round((perf_counter() - started) * 1000, 1)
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
                _LISTING_WAIT if listing_wait is None else listing_wait,
            )
            for source, record in connections
        )
    )
    outcomes = Counter(outcome for _, outcome, _ in groups)
    result.stale = bool(outcomes["stale"])
    result.extend(tool for tools, _, _ in groups for tool in tools)
    result.loading = [
        record.name
        for (_, record), (_, outcome, _) in zip(connections, groups, strict=True)
        if outcome == "deferred"
    ]
    spent = [learned for _, _, learned in groups]
    # The connections are read at once, so their waits overlap; opening a listing and
    # making its tools hold the event loop, so those add up.
    result.spent.update(
        tools_listed=len(result),
        listing_read_ms=max((entry.get("read_ms", 0.0) for entry in spent), default=0.0),
        listing_sealed_bytes=sum(entry.get("sealed_bytes", 0) for entry in spent),
        **{
            f"{name}_{unit}": round(sum(entry.get(f"{step}_{unit}", 0.0) for entry in spent), 1)
            for step, name in (("open", "listing_open"), ("wrap", "tool_wrap"))
            for unit in ("ms", "cpu_ms")
        },
    )
    logger.info(
        "MCP catalogs resolved",
        extra={
            **{
                f"mcp_catalog_{outcome}": outcomes[outcome]
                for outcome in get_args(CatalogOutcome.__value__)
            },
            # Every load's, where a trace is kept for only some.
            **{f"mcp_{name}": value for name, value in result.spent.items()},
        },
    )
    return result
