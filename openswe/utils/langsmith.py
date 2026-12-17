"""LangSmith trace URL utilities."""

import asyncio
import logging
import math
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import quote, unquote, urlsplit

from langsmith import AgentAddress, NotFoundError, RateLimitError
from langsmith import AsyncClient as AsyncLangSmithClient
from langsmith import Client as LangSmithClient
from langsmith.address import resolve_destination
from langsmith.utils import (
    LangSmithNotFoundError,
    LangSmithRateLimitError,
    LangSmithUserError,
    get_host_url,
)

from openswe.config import ENV

logger = logging.getLogger(__name__)

REACTIONS_FEEDBACK_KEY = "reactions"

# Both caches are keyed by the credentials that produced the ids, so a rotated
# key or another endpoint (a different workspace) starts over instead of
# building links with the previous workspace's tenant and project ids.
_PROJECT_ID_CACHE: dict[tuple[tuple[str, str], str], str] = {}
_PROJECT_START_CACHE: dict[tuple[tuple[str, str], str], datetime] = {}
_TENANT_ID_CACHE: dict[tuple[str, str], str] = {}
_PROJECT_AGENT_CACHE: dict[tuple[tuple[str, str], str], str] = {}
# How far a dashboard send's trace root can start before its invocation: the client
# clock lead it is trusted for, plus the request that reaches the enrichment.
_SEND_ROOT_LEAD = timedelta(minutes=2)


def _project_cache_key(project_id: str) -> tuple[tuple[str, str], str]:
    return (_workspace_key(), project_id)


def _remember_project_start(project_id: str, value: Any) -> datetime | None:
    start = _parse_langsmith_time(value)
    if start is not None:
        _PROJECT_START_CACHE[_project_cache_key(project_id)] = start
    return start


_ASYNC_CLIENTS: dict[tuple[str, str], AsyncLangSmithClient] = {}
_SYNC_CLIENTS: dict[tuple[str, str], LangSmithClient] = {}


@dataclass(frozen=True)
class LangSmithThreadCost:
    total_cost: float
    last_end_time: datetime
    target_end_time: datetime


@dataclass(frozen=True)
class LangSmithErrorLink:
    url: str
    is_fallback: bool


@dataclass(frozen=True)
class LangSmithLocator:
    kind: Literal["thread", "run"]
    id: str
    project_id: str | None = None


class LangSmithCostUnavailable(RuntimeError):
    pass


def async_langsmith_client(api_key: str, api_url: str) -> AsyncLangSmithClient:
    """Return a pooled ``AsyncClient`` for these credentials.

    Each client owns an ``httpx2`` connection pool bound to the event loop that
    built it, so this assumes one loop per process. Keyed on the credentials so
    a test that repoints the env gets a fresh client instead of a stale pool.
    """
    key = (api_key, api_url)
    client = _ASYNC_CLIENTS.get(key)
    if client is None:
        client = _ASYNC_CLIENTS[key] = AsyncLangSmithClient(api_key=api_key, api_url=api_url)
    return client


def sync_langsmith_client(api_key: str, api_url: str) -> LangSmithClient:
    """Return a pooled sync ``Client``, for the few endpoints AsyncClient lacks."""
    key = (api_key, api_url)
    client = _SYNC_CLIENTS.get(key)
    if client is None:
        client = _SYNC_CLIENTS[key] = LangSmithClient(api_key=api_key, api_url=api_url)
    return client


def langsmith_host_url() -> str:
    """Web host for trace links, derived from the API endpoint."""
    return str(get_host_url(None, ENV.LANGSMITH_ENDPOINT.get())).rstrip("/")


def _build_langsmith_client() -> AsyncLangSmithClient | None:
    """Build the LangSmith client used for project lookups, or None without a key."""
    api_key = ENV.LANGSMITH_API_KEY.optional()
    if not api_key:
        return None
    return async_langsmith_client(api_key, ENV.LANGSMITH_ENDPOINT.get())


def _workspace_key() -> tuple[str, str]:
    return (ENV.LANGSMITH_API_KEY.optional() or "", ENV.LANGSMITH_ENDPOINT.get())


def _remember_tenant_id(value: Any) -> None:
    if value:
        _TENANT_ID_CACHE.setdefault(_workspace_key(), str(value))


def _discover_tenant_id() -> str | None:
    """Any project in the workspace carries the tenant id; read the first one."""
    api_key = ENV.LANGSMITH_API_KEY.optional()
    if not api_key:
        return None
    client = sync_langsmith_client(api_key, ENV.LANGSMITH_ENDPOINT.get())
    for project in client.list_projects(limit=1):
        tenant_id = getattr(project, "tenant_id", None)
        if tenant_id:
            return str(tenant_id)
    return None


async def resolve_tenant_id() -> str | None:
    """Discovered once and cached; ``LANGSMITH_TENANT_ID`` is an explicit override."""
    explicit = ENV.LANGSMITH_TENANT_ID.optional()
    if explicit:
        return explicit
    workspace = _workspace_key()
    cached = _TENANT_ID_CACHE.get(workspace)
    if cached:
        return cached
    try:
        discovered = await asyncio.to_thread(_discover_tenant_id)
    except Exception:  # noqa: BLE001
        logger.debug("Could not discover the LangSmith tenant id", exc_info=True)
        return None
    _remember_tenant_id(discovered)
    return _TENANT_ID_CACHE.get(workspace)


async def resolve_project_id_by_name(project_name: str) -> str | None:
    """Resolve a LangSmith project id from its name, caching definitive results."""
    cache_key = (_workspace_key(), project_name)
    if cache_key in _PROJECT_ID_CACHE:
        return _PROJECT_ID_CACHE[cache_key] or None
    client = _build_langsmith_client()
    if client is None:
        return None
    try:
        project = await client.read_project(project_name=project_name)
    except LangSmithNotFoundError:
        _PROJECT_ID_CACHE[cache_key] = ""
        return None
    except Exception:  # noqa: BLE001
        logger.debug("Could not resolve LangSmith project id for %s", project_name, exc_info=True)
        return None
    project_id = getattr(project, "id", None)
    resolved = str(project_id) if project_id else ""
    _PROJECT_ID_CACHE[cache_key] = resolved
    _remember_tenant_id(getattr(project, "tenant_id", None))
    if resolved:
        _remember_project_start(resolved, getattr(project, "start_time", None))
    return resolved or None


async def _project_lookup_start(project_id: str) -> datetime:
    cached = _PROJECT_START_CACHE.get(_project_cache_key(project_id))
    if cached is not None:
        return cached
    client = _build_langsmith_client()
    if client is None:
        raise LangSmithCostUnavailable("LangSmith credentials are not configured")
    project = await client.read_project(project_id=project_id)
    start = _remember_project_start(project_id, getattr(project, "start_time", None))
    if start is None:
        raise LangSmithCostUnavailable("LangSmith tracing project start is unavailable")
    return start


async def default_trace_project_id() -> str | None:
    """The project to read a run from when nothing on the run names where it traced.

    A run ``ROBIN_TRACE_PROJECT_GROUPS`` routes records its project on the run; any
    other run traces where the MDA deployment sends runs by default: its own project,
    ``MDA_LANGSMITH_PROJECT``. Unset, the deployments are taken to share this backend's
    LangSmith settings, so the SDK's own rule decides: an agent address from
    ``LANGSMITH_AGENT_ID`` and ``LANGSMITH_AGENT_ENVIRONMENT``, else ``LANGSMITH_PROJECT``.
    """
    if project := ENV.MDA_LANGSMITH_PROJECT.optional():
        return await resolve_project_id_by_name(project)
    try:
        project, address = resolve_destination()
    except LangSmithUserError:
        logger.warning("LangSmith's settings name no single default destination", exc_info=True)
        return None
    if address is None:
        return await resolve_project_id_by_name(project or ENV.LANGSMITH_PROJECT.get())
    return await _resolve_address_project_id(address)


async def _resolve_address_project_id(address: AgentAddress) -> str | None:
    """The id of the project an agent address names, caching definitive results."""
    cache_key = (_workspace_key(), f"address:{address['id']}:{address['environment']}")
    if cache_key in _PROJECT_ID_CACHE:
        return _PROJECT_ID_CACHE[cache_key] or None
    api_key = ENV.LANGSMITH_API_KEY.optional()
    if not api_key:
        return None
    client = sync_langsmith_client(api_key, ENV.LANGSMITH_ENDPOINT.get())
    try:
        # Checking the LangSmith version this needs reads it once, blocking.
        sessions = await asyncio.to_thread(lambda: client.sessions)
        resolved = await sessions.resolve(**address)
    except NotFoundError:
        _PROJECT_ID_CACHE[cache_key] = ""
        return None
    except Exception:  # noqa: BLE001
        logger.debug("Could not resolve LangSmith's agent address", exc_info=True)
        return None
    _PROJECT_ID_CACHE[cache_key] = resolved.session_id
    return resolved.session_id or None


async def trace_project_id(project_name: str | None) -> str | None:
    """The id of ``project_name``, or of the default project when a run names none."""
    if project_name:
        return await resolve_project_id_by_name(project_name)
    return await default_trace_project_id()


async def run_trace_project_id(thread_id: str, run_id: str) -> str | None:
    """The id of the project ``run_id`` traced into, or None when MDA can't return the run."""
    from openswe.threads.runtimes import RUNTIMES
    from openswe.trace_metadata import TRACE_PROJECT_KEY

    try:
        # The Studio read client of the thread's own deployment sees channel-owned threads too.
        runtime = await RUNTIMES.mda_runtime_of(thread_id)
        run = await runtime.run(thread_id, run_id)
    except Exception:  # noqa: BLE001
        logger.warning("Could not read a run's tracing project", exc_info=True)
        return None
    if run is None:
        return None
    project = run.metadata.get(TRACE_PROJECT_KEY)
    return await trace_project_id(project if isinstance(project, str) else None)


async def _compose_langsmith_project_url(project_name: str | None = None) -> str | None:
    """URL base of a LangSmith project, or None when tracing isn't configured.

    Defaults to the project this deployment traces into; the review trace
    context passes the team-configured project it searches for the reviewed
    change's own traces.
    """
    tenant_id = await resolve_tenant_id()
    if not tenant_id:
        return None
    project_id = await trace_project_id(project_name)
    if not project_id:
        return None
    agent_id = await _resolve_project_agent_id(project_id)
    agent_segment = f"/a/{quote(agent_id, safe='')}" if agent_id else ""
    return f"{langsmith_host_url()}/o/{tenant_id}{agent_segment}/projects/p/{project_id}"


def _is_definitive_client_error(exc: BaseException) -> bool:
    """Whether a failed request got a 4xx that retrying won't change (not 408 or 429)."""
    status = getattr(getattr(exc.__cause__, "response", None), "status_code", None)
    return isinstance(status, int) and 400 <= status < 500 and status not in {408, 429}


async def _resolve_project_agent_id(project_id: str) -> str | None:
    """The single agent owning a tracing project, so links skip LangSmith's agent redirect."""
    cache_key = _project_cache_key(project_id)
    if cache_key in _PROJECT_AGENT_CACHE:
        return _PROJECT_AGENT_CACHE[cache_key] or None
    client = _build_langsmith_client()
    if client is None:
        return None
    base = ENV.LANGSMITH_ENDPOINT.get().rstrip("/").removesuffix("/api/v1").removesuffix("/api")
    try:
        async with asyncio.timeout(5):
            response = await client._arequest_with_retries(  # noqa: SLF001
                "GET",
                f"{base}/api/v1/agents",
                params={"tracer_session_id": project_id, "page_size": 2},
                stop_after_attempt=1,
            )
        items = response.json().get("items") or []
    except Exception as exc:  # noqa: BLE001
        if _is_definitive_client_error(exc):
            _PROJECT_AGENT_CACHE[cache_key] = ""
        logger.debug(
            "Could not resolve the agent for LangSmith project %s", project_id, exc_info=True
        )
        return None
    agent_id = str(items[0].get("id") or "") if len(items) == 1 else ""
    _PROJECT_AGENT_CACHE[cache_key] = agent_id
    return agent_id or None


async def get_langsmith_trace_url(
    thread_id: str,
    project_name: str | None = None,
) -> str | None:
    """Build the LangSmith thread URL for a given thread ID, or None if tracing
    isn't configured. This is a best-effort convenience link, not an error path."""
    from openswe.threads.store import THREADS

    project_url = await _compose_langsmith_project_url(
        project_name or await THREADS.trace_project(thread_id, reuse=True)
    )
    return f"{project_url}/t/{thread_id}" if project_url else None


async def get_langsmith_error_url(
    thread_id: str,
    invocation_id: str | None,
    terminal_error: str | None = None,
    *,
    project_name: str | None = None,
) -> LangSmithErrorLink | None:
    """Follow the terminal error's unique parent chain, otherwise link to its root."""
    from openswe.threads.store import THREADS

    project_name = project_name or await THREADS.trace_project(thread_id)
    thread_url = await get_langsmith_trace_url(thread_id, project_name)
    fallback = LangSmithErrorLink(thread_url, is_fallback=True) if thread_url else None
    client = _build_langsmith_client()
    if not thread_url or not invocation_id or client is None:
        return fallback
    try:
        async with asyncio.timeout(5):
            project_id = await trace_project_id(project_name)
            if not project_id:
                return fallback
            lookup_start = await _project_lookup_start(project_id)
            for field in ("invocation_id", "prepare_run_id"):
                runs = client.runs.query(
                    project_ids=[project_id],
                    has_error=True,
                    filter=(
                        f"and({_langsmith_metadata_filter('thread_id', thread_id)}, "
                        f"{_langsmith_metadata_filter(field, invocation_id)})"
                    ),
                    selects=["ID", "DOTTED_ORDER", "ERROR"],
                    min_start_time=lookup_start,
                )
                failed_runs = [run async for run in runs]
                if not failed_runs:
                    continue
                # The shallowest failure: the run's own root, or the dashboard send it
                # nests in when the send was traced.
                depths = [
                    (run.dotted_order.count("."), run) for run in failed_runs if run.dotted_order
                ]
                shallowest = min((depth for depth, _ in depths), default=0)
                roots = [run for depth, run in depths if depth == shallowest]
                if len(roots) != 1:
                    return fallback
                root = failed_run = roots[0]
                if terminal_error and root.error and terminal_error in root.error:
                    signature = root.error.splitlines()[0]
                    while children := [
                        run
                        for run in failed_runs
                        if run.dotted_order
                        and run.dotted_order.rpartition(".")[0] == failed_run.dotted_order
                        and run.error
                        and run.error.splitlines()[0] == signature
                    ]:
                        if len(children) != 1:
                            failed_run = root
                            break
                        failed_run = children[0]
                return LangSmithErrorLink(
                    f"{thread_url.rsplit('/t/', 1)[0]}/r/{failed_run.id}", is_fallback=False
                )
    except Exception:
        logger.warning(
            "Could not resolve the failing LangSmith span",
            extra={"thread_id": thread_id, "invocation_id": invocation_id},
            exc_info=True,
        )
    return fallback


def _langsmith_web_origins() -> set[str]:
    values = ["https://smith.langchain.com", langsmith_host_url()]
    origins: set[str] = set()
    for value in values:
        try:
            parsed = urlsplit(value.strip())
            port = parsed.port
        except ValueError:
            continue
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            continue
        default_port = 443 if parsed.scheme == "https" else 80
        suffix = f":{port}" if port is not None and port != default_port else ""
        origins.add(f"{parsed.scheme.lower()}://{parsed.hostname.lower()}{suffix}")
    return origins


def parse_langsmith_locator(locator: str) -> LangSmithLocator | None:
    """Parse a trusted LangSmith thread or run URL without fetching it."""
    value = locator.strip().strip("<>")
    if "|" in value:
        value = value.split("|", 1)[0]
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    default_port = 443 if parsed.scheme == "https" else 80
    suffix = f":{port}" if port is not None and port != default_port else ""
    origin = f"{parsed.scheme.lower()}://{parsed.hostname.lower()}{suffix}"
    if origin not in _langsmith_web_origins():
        return None
    segments = parsed.path.split("/")
    for index in range(len(segments) - 2, -1, -1):
        if segments[index] not in {"t", "r"} or index + 2 != len(segments):
            continue
        try:
            identifier = unquote(segments[index + 1], errors="strict")
        except UnicodeDecodeError:
            return None
        if not identifier or "/" in identifier:
            return None
        project_id = (
            unquote(segments[index - 1])
            if index >= 3 and segments[index - 3 : index - 1] == ["projects", "p"]
            else None
        )
        return LangSmithLocator(
            kind="thread" if segments[index] == "t" else "run",
            id=identifier,
            project_id=project_id or None,
        )
    return None


async def get_open_swe_thread_id_from_langsmith(locator: str) -> str | None:
    """Resolve a LangSmith thread/run URL or run UUID to its Open SWE thread ID."""
    parsed = parse_langsmith_locator(locator)
    if parsed is None:
        try:
            run_id = str(uuid.UUID(locator.strip()))
        except ValueError, AttributeError:
            return None
        parsed = LangSmithLocator(kind="run", id=run_id)
    if parsed.kind == "thread":
        return parsed.id
    client = _build_langsmith_client()
    if client is None:
        return None
    project_id = parsed.project_id or await default_trace_project_id()
    if not project_id:
        return None
    try:
        run = await client.runs.retrieve(
            parsed.id, project_id=project_id, selects=["METADATA", "EXTRA"]
        )
    except Exception:  # noqa: BLE001
        logger.debug("Could not resolve LangSmith run %s", parsed.id, exc_info=True)
        return None
    metadata = _langsmith_value(run, "metadata")
    if not isinstance(metadata, dict):
        extra = _langsmith_value(run, "extra")
        metadata = extra.get("metadata") if isinstance(extra, dict) else None
    thread_id = metadata.get("thread_id") if isinstance(metadata, dict) else None
    return thread_id if isinstance(thread_id, str) and thread_id else None


def _langsmith_value(value: Any, name: str) -> Any:
    return value.get(name) if isinstance(value, dict) else getattr(value, name, None)


def _parse_langsmith_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _langsmith_metadata_filter(key: str, value: str) -> str:
    escaped_key = key.replace("\\", "\\\\").replace('"', '\\"')
    escaped_value = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'and(eq(metadata_key, "{escaped_key}"), eq(metadata_value, "{escaped_value}"))'


def _langsmith_trace_filter(trace_ids: list[str]) -> str:
    filters = [f'eq(trace_id, "{trace_id}")' for trace_id in trace_ids]
    return filters[0] if len(filters) == 1 else f"or({', '.join(filters)})"


async def get_langsmith_thread_cost(
    thread_id: str,
    invocation_id: str,
    *,
    run_only: bool = False,
    lookup_start: datetime | str | None = None,
    project_name: str | None = None,
) -> LangSmithThreadCost | None:
    """Return fresh trace cost correlated to one completed invocation."""
    client = _build_langsmith_client()
    if client is None:
        raise LangSmithCostUnavailable("LangSmith credentials are not configured")
    from openswe.threads.store import THREADS

    project_id = await trace_project_id(project_name or await THREADS.trace_project(thread_id))
    if not project_id:
        raise LangSmithCostUnavailable("LangSmith tracing project is unavailable")
    try:
        # A dashboard send's root starts at the click, before the invocation is stamped.
        if (started := _parse_langsmith_time(lookup_start)) is not None:
            lookup_start = started - _SEND_ROOT_LEAD
        lookup_start = lookup_start or await _project_lookup_start(project_id)
        matched_traces: dict[str, datetime] = {}
        for field in ("invocation_id", "prepare_run_id"):
            roots = client.runs.query(
                project_ids=[project_id],
                is_root=True,
                filter=_langsmith_metadata_filter(field, invocation_id),
                selects=["ID", "END_TIME"],
                min_start_time=lookup_start,
            )
            async for run in roots:
                root_id = _langsmith_value(run, "id")
                end_time = _parse_langsmith_time(_langsmith_value(run, "end_time"))
                if root_id and end_time is not None:
                    key = str(root_id)
                    matched_traces[key] = max(end_time, matched_traces.get(key, end_time))
            if matched_traces:
                break
        # An async worker's run nests in its coordinator's trace and has no root of its own;
        # thread stats scoped to that trace still price only the worker thread's calls.
        nested = not matched_traces and run_only
        if nested:
            runs = client.runs.query(
                project_ids=[project_id],
                filter=_langsmith_metadata_filter("invocation_id", invocation_id),
                selects=["TRACE_ID", "END_TIME"],
                min_start_time=lookup_start,
            )
            async for run in runs:
                trace_id = _langsmith_value(run, "trace_id")
                end_time = _parse_langsmith_time(_langsmith_value(run, "end_time"))
                if trace_id and end_time is not None:
                    key = str(trace_id)
                    matched_traces[key] = max(end_time, matched_traces.get(key, end_time))
        if not matched_traces:
            return None
        if nested:
            trace_roots = client.runs.query(
                project_ids=[project_id],
                is_root=True,
                filter=_langsmith_trace_filter(list(matched_traces)),
                selects=["ID", "THREAD_ID"],
                min_start_time=await _project_lookup_start(project_id),
            )
            foreign_roots = set()
            async for root in trace_roots:
                root_id = _langsmith_value(root, "id")
                root_thread = _langsmith_value(root, "thread_id")
                if root_id and root_thread and str(root_thread) != thread_id:
                    foreign_roots.add(str(root_id))
            if not matched_traces.keys() <= foreign_roots:
                return None
        stats_kwargs: dict[str, Any] = {
            "session_id": project_id,
            "selects": ["TOTAL_COST", "LAST_END_TIME"],
        }
        if run_only:
            stats_kwargs["filter"] = _langsmith_trace_filter(list(matched_traces))
        stats = await client.threads.stats(thread_id, **stats_kwargs)
    except LangSmithNotFoundError as exc:
        raise LangSmithCostUnavailable("LangSmith thread stats are unsupported") from exc
    except Exception as exc:  # noqa: BLE001
        status_code = None
        cause: BaseException | None = exc
        seen: set[int] = set()
        while cause is not None and id(cause) not in seen:
            seen.add(id(cause))
            status_code = getattr(cause, "status_code", None) or getattr(
                getattr(cause, "response", None), "status_code", None
            )
            if isinstance(status_code, int):
                break
            cause = cause.__cause__
        if (
            isinstance(status_code, int)
            and 400 <= status_code < 500
            and status_code not in {408, 429}
        ):
            raise LangSmithCostUnavailable(
                f"LangSmith cost lookup rejected (HTTP {status_code})"
            ) from exc
        logger.warning(
            "LangSmith cost lookup failed",
            extra={"cost_error_type": type(exc).__name__, "cost_http_status": status_code},
        )
        return None

    raw_cost = _langsmith_value(stats, "total_cost")
    if isinstance(raw_cost, bool):
        return None
    target_end_time = max(matched_traces.values())
    last_end_time = _parse_langsmith_time(_langsmith_value(stats, "last_end_time"))
    if nested and raw_cost is not None:
        # Thread stats read the end time from roots, which a nested run's thread lacks.
        last_end_time = last_end_time or target_end_time
    if last_end_time is None or last_end_time < target_end_time:
        return None
    try:
        # LangSmith leaves the cost empty when the run made no priced model call.
        total_cost = 0.0 if raw_cost is None else float(raw_cost)
    except TypeError, ValueError:
        return None
    if not math.isfinite(total_cost) or total_cost < 0:
        return None
    return LangSmithThreadCost(
        total_cost=total_cost,
        last_end_time=last_end_time,
        target_end_time=target_end_time,
    )


@dataclass(frozen=True)
class LangSmithLiveCalls:
    """What LangSmith has priced so far of an invocation still running."""

    # The invocation's traces, to read again without finding them.
    traces: list[str]
    # Each priced call that ended after the read's cutoff: when it ended, and its cost.
    calls: list[tuple[datetime, float]]


async def read_langsmith_live_calls(
    thread_id: str,
    invocation_id: str,
    *,
    lookup_start: datetime | str | None = None,
    traces: Sequence[str] = (),
    ended_after: datetime | None = None,
) -> LangSmithLiveCalls | None:
    """The thread's priced LLM calls in an invocation still running, ended after ``ended_after``.

    Rate-limit errors propagate so the job queue can retry with backoff.

    Until a trace's root ends, thread stats leave it out and its root doesn't match a
    metadata filter, so without ``traces`` the invocation's roots are found by thread and
    read for its id. Calls are read by the thread too: a worker's run can share the trace.
    """
    client = _build_langsmith_client()
    if client is None:
        return None
    project_id = await default_trace_project_id()
    if not project_id:
        return None
    escaped_thread = thread_id.replace("\\", "\\\\").replace('"', '\\"')
    try:
        if (started := _parse_langsmith_time(lookup_start)) is not None:
            lookup_start = started - _SEND_ROOT_LEAD
        lookup_start = lookup_start or await _project_lookup_start(project_id)
        found = list(traces)
        if not found:
            roots = client.runs.query(
                project_ids=[project_id],
                is_root=True,
                filter=f'eq(thread_id, "{escaped_thread}")',
                selects=["ID", "EXTRA"],
                min_start_time=lookup_start,
            )
            async for root in roots:
                extra = _langsmith_value(root, "extra")
                metadata = extra.get("metadata") if isinstance(extra, dict) else None
                metadata = metadata if isinstance(metadata, dict) else {}
                root_id = _langsmith_value(root, "id")
                if root_id and invocation_id in (
                    metadata.get("invocation_id"),
                    metadata.get("prepare_run_id"),
                ):
                    found.append(str(root_id))
        if not found:
            return None
        conditions = [
            'eq(run_type, "llm")',
            f'eq(thread_id, "{escaped_thread}")',
            _langsmith_trace_filter(found),
        ]
        if ended_after is not None:
            conditions.append(f'gt(end_time, "{ended_after.isoformat()}")')
        priced = client.runs.query(
            project_ids=[project_id],
            filter=f"and({', '.join(conditions)})",
            selects=["END_TIME", "TOTAL_COST"],
            min_start_time=lookup_start,
        )
        calls: list[tuple[datetime, float]] = []
        async for call in priced:
            cost = _langsmith_value(call, "total_cost")
            ended = _parse_langsmith_time(_langsmith_value(call, "end_time"))
            if (
                ended is not None
                and isinstance(cost, (int, float))
                and not isinstance(cost, bool)
                and math.isfinite(cost)
            ):
                calls.append((ended, float(cost)))
    except RateLimitError, LangSmithRateLimitError:
        raise
    except Exception:  # noqa: BLE001
        logger.warning("LangSmith live cost lookup failed", exc_info=True)
        return None
    return LangSmithLiveCalls(traces=found, calls=calls)


def _build_langsmith_feedback_clients() -> tuple[tuple[str, str], ...]:
    """Resolve feedback client configs from current env. Re-read each call so
    rotated keys / late secret hydration are picked up."""
    configs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    client_configs = ((ENV.LANGSMITH_API_KEY.optional(), ENV.LANGSMITH_ENDPOINT.get()),)

    for api_key, api_url in client_configs:
        if not api_key or not api_url:
            continue
        identity = (api_key, api_url)
        if identity in seen:
            continue
        configs.append(identity)
        seen.add(identity)

    return tuple(configs)


def _feedback_id(run_id: str, key: str) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"langsmith-feedback:{run_id}:{key}")


async def create_langsmith_thread_feedback(
    thread_id: str,
    key: str,
    *,
    score: float | None,
    comment: str | None = None,
    source_info: dict[str, Any] | None = None,
    value: str | None = None,
    event_id: str | None = None,
) -> bool:
    """Create or update feedback ``key`` on the thread's traces.

    One row per thread and key, or per ``event_id`` when given, so the same key can
    be recorded once for each event and a retried event updates its own row.
    """
    client = _build_langsmith_client()
    if client is None:
        logger.warning("No LangSmith API key configured, skipping thread feedback")
        return False
    from openswe.threads.store import THREADS

    project_id = await trace_project_id(await THREADS.trace_project(thread_id))
    if not project_id:
        logger.warning("LangSmith tracing project is unavailable, skipping thread feedback")
        return False
    feedback_id = _feedback_id(thread_id, key if event_id is None else f"{key}:{event_id}")
    payload = {
        "id": str(feedback_id),
        "key": key,
        "score": score,
        "comment": comment,
        "session_id": project_id,
        "feedback_thread_id": thread_id,
        "feedback_source": {"type": "api", "metadata": source_info or {}},
        **({} if value is None else {"value": value}),
    }
    try:
        await client._arequest_with_retries("POST", "/feedback", json=payload)  # noqa: SLF001
        return True
    except Exception:  # noqa: BLE001
        pass
    try:
        await client._arequest_with_retries(  # noqa: SLF001
            "PATCH",
            f"/feedback/{feedback_id}",
            json={
                "score": score,
                "comment": comment,
                **({} if value is None else {"value": value}),
            },
        )
        return True
    except Exception:
        logger.exception("Failed to create or update LangSmith thread feedback for %s", thread_id)
        return False


async def _update_feedback(
    api_key: str,
    api_url: str,
    feedback_id: uuid.UUID,
    *,
    score: float | None,
    value: dict[str, list[str]] | None,
    comment: str | None,
) -> None:
    # AsyncClient exposes no update_feedback; the sync one runs off-loop.
    client = sync_langsmith_client(api_key, api_url)
    await asyncio.to_thread(
        client.update_feedback, feedback_id, score=score, value=value, comment=comment
    )


async def create_langsmith_feedback(
    run_id: str,
    key: str,
    *,
    session_id: str | None = None,
    thread_id: str | None = None,
    score: float | None = None,
    value: dict[str, list[str]] | None = None,
    comment: str | None = None,
    source_info: dict[str, Any] | None = None,
    identity: str | None = None,
) -> bool:
    """Create or update deterministic feedback on all configured LangSmith tenants.

    ``identity`` replaces ``key`` in the feedback's ID, so one key can hold several rows.
    Without ``session_id``, the project is read from the run on ``thread_id``, since
    LangSmith finds a run by its id alone only for a few hours after it ran.
    """
    configs = _build_langsmith_feedback_clients()
    if not configs:
        logger.warning("No LangSmith API key configured, skipping feedback")
        return False
    if session_id is None and thread_id:
        session_id = await run_trace_project_id(thread_id, run_id)

    feedback_id = _feedback_id(run_id, identity or key)
    any_success = False
    for api_key, api_url in configs:
        try:
            await async_langsmith_client(api_key, api_url).create_feedback(
                run_id=run_id,
                session_id=session_id,
                key=key,
                score=score,
                value=value,
                comment=comment,
                source_info=source_info,
                feedback_source_type="api",
                feedback_id=feedback_id,
            )
            any_success = True
            continue
        except Exception:  # noqa: BLE001 - feedback already exists; update in place
            pass
        try:
            await _update_feedback(
                api_key, api_url, feedback_id, score=score, value=value, comment=comment
            )
            any_success = True
        except Exception:
            logger.exception("Failed to create or update LangSmith feedback for run %s", run_id)
    return any_success


async def delete_langsmith_feedback(run_id: str, key: str) -> bool:
    """Delete deterministic feedback from all configured LangSmith tenants."""
    configs = _build_langsmith_feedback_clients()
    if not configs:
        logger.warning("No LangSmith API key configured, skipping feedback deletion")
        return False

    feedback_id = _feedback_id(run_id, key)
    any_success = False
    for api_key, api_url in configs:
        try:
            await async_langsmith_client(api_key, api_url).delete_feedback(feedback_id)
            any_success = True
        except LangSmithNotFoundError:
            any_success = True
        except Exception:
            logger.exception("Failed to delete LangSmith feedback for run %s", run_id)
    return any_success
