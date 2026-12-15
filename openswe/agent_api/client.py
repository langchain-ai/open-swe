"""The Managed Deep Agents deployment that hosts every Open SWE graph.

``mda`` serves them as one graph; a run's context names the graph it
plays. Dispatch stamps a signed run token and the run's catalog, worked out once as
the run starts, into that context, and the deployment calls back with the token for the graph's tools
and run hooks.
"""

import asyncio
import logging
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Final, Literal, NotRequired, TypedDict, get_args
from urllib.parse import urlsplit

from pydantic import JsonValue, TypeAdapter
from runtime_api.catalog import Catalog
from runtime_api.classifier import Jev
from runtime_api.route_questions import TaskDecision, TaskRoute

from openswe.agent_api.tokens import RemoteRun, runtime_tokens_configured, sign_runtime_token
from openswe.config import ENV
from openswe.run_auth import RunAuth
from openswe.run_config import RunConfig
from openswe.trace_metadata import RunOrigin
from openswe.utils.startup_trace import apm_span

logger = logging.getLogger(__name__)

# The graph id `mda build` derives from the project's agent name.
MDA_GRAPH_ID: Final = "open-swe"
# The graph `mda build` adds for the agent's async general-purpose subagent, which
# async task workers run on, assignment and follow-ups alike.
MDA_WORKER_GRAPH_ID: Final = f"{MDA_GRAPH_ID}--general-purpose"
# Thread metadata naming the MDA graph a thread's runs go to, when not MDA_GRAPH_ID.
MDA_GRAPH_METADATA_KEY: Final = "mda_graph_id"
_MDA_GRAPHS: Final = frozenset({MDA_GRAPH_ID, MDA_WORKER_GRAPH_ID})
HostedGraph = Literal["agent", "reviewer", "review-scout"]
HOSTED_GRAPHS: Final[frozenset[str]] = frozenset(get_args(HostedGraph))
# Thread metadata naming where a thread's runs and checkpoints live.
RUNTIME_METADATA_KEY: Final = "runtime"
MDA_RUNTIME: Final = "mda"

_json_object = TypeAdapter(dict[str, JsonValue])
_hosted_graph = TypeAdapter(HostedGraph)
_PRECLASSIFY_TASK: ContextVar[str | None] = ContextVar("preclassify_task", default=None)
_PRECLASSIFY_FUTURE: ContextVar[asyncio.Task[TaskDecision | None] | None] = ContextVar(
    "preclassify_future", default=None
)
_INFLIGHT_ROUTES: Final[dict[str, tuple[float, asyncio.Task[TaskDecision | None]]]] = {}
_INFLIGHT_ROUTE_TTL_SECONDS: Final = 15.0


@contextmanager
def with_preclassify_task(task: str | None) -> Iterator[None]:
    """Attach an opening request's text so ``start_remote_run`` can classify its route early."""
    token = _PRECLASSIFY_TASK.set(task)
    try:
        yield
    finally:
        _PRECLASSIFY_TASK.reset(token)


@contextmanager
def with_preclassify_future(task: asyncio.Task[TaskDecision | None] | None) -> Iterator[None]:
    """Attach an already-running opening route classification started before ``start_run``."""
    token = _PRECLASSIFY_FUTURE.set(task)
    try:
        yield
    finally:
        _PRECLASSIFY_FUTURE.reset(token)


# The run context the MDA deployment builds its graph from. The token's and the
# catalog's keys are dunders so they stay out of the trace metadata the Agent Server
# mirrors context into. The catalog is JSON: the gRPC runtime serializes only the
# context's top level.
RemoteRunContext = TypedDict(
    "RemoteRunContext",
    {
        "graph": HostedGraph,
        "__run_token": str,
        "__catalog": dict[str, JsonValue],
        "invocation_id": NotRequired[str],
        "origin": str,
    },
)


class RemoteRuntimeConfigurationError(RuntimeError):
    """Managed Deep Agents is missing or configured in a way this backend cannot safely call."""


def mda_runtime_url() -> str:
    url = ENV.MDA_RUNTIME_URL.optional()
    if url is None:
        raise RemoteRuntimeConfigurationError(
            "MDA_RUNTIME_URL is required: Robin's graphs run on Managed Deep Agents"
        )
    return _checked_runtime_url("MDA_RUNTIME_URL", url)


def poorwill_runtime_url() -> str | None:
    """The poorwill deployment some people's dashboard threads run on, if there is one."""
    url = ENV.MDA_POORWILL_RUNTIME_URL.optional()
    return None if url is None else _checked_runtime_url("MDA_POORWILL_RUNTIME_URL", url)


def poorwill_runtime_configured() -> bool:
    return ENV.MDA_POORWILL_RUNTIME_URL.is_set()


def _checked_runtime_url(name: str, url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise RemoteRuntimeConfigurationError(f"{name} is not absolute")
    if parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise RemoteRuntimeConfigurationError(f"{name} must use HTTPS")
    if not runtime_tokens_configured():
        raise RemoteRuntimeConfigurationError(
            "REMOTE_RUNTIME_TOKEN_SECRET is required to run graphs on Managed Deep Agents"
        )
    return url.rstrip("/")


def validate_mda_startup_config() -> None:
    """Refuse to start without the Managed Deep Agents deployment every agent run needs,
    or with a poorwill deployment the backend can't safely call."""
    mda_runtime_url()
    poorwill_runtime_url()


def mda_graph_for(metadata: Mapping[str, JsonValue]) -> str:
    """The MDA graph a thread's runs go to."""
    graph = metadata.get(MDA_GRAPH_METADATA_KEY)
    return graph if isinstance(graph, str) and graph in _MDA_GRAPHS else MDA_GRAPH_ID


def mda_runtime_api_key() -> str | None:
    return ENV.MDA_RUNTIME_API_KEY.optional() or ENV.LANGSMITH_API_KEY.optional()


def poorwill_runtime_api_key() -> str | None:
    return ENV.MDA_POORWILL_RUNTIME_API_KEY.optional() or mda_runtime_api_key()


#: Sent with the LangSmith key on reads only: MDA then treats the call as LangSmith
#: Studio's, which may read and search every thread, channel threads included. Writes
#: go without it, so MDA keeps them scoped to the threads the backend owns.
MDA_STUDIO_READ_HEADERS: Final[Mapping[str, str]] = {"x-auth-scheme": "langsmith"}


@dataclass(frozen=True)
class StartedRun:
    """An MDA run as the backend starts it: who it is, and what its graph is built from."""

    graph: HostedGraph
    token: str
    catalog: Catalog
    invocation_id: str | None = None

    def context(self) -> RemoteRunContext:
        context: RemoteRunContext = {
            "graph": self.graph,
            "origin": RunOrigin.resolve(self.catalog.trace_metadata.get("origin")).value,
            "__run_token": self.token,
            # Its tools by name alone; the run reads their specs from the backend.
            "__catalog": _json_object.validate_python(
                self.catalog.names_only().model_dump(mode="json")
            ),
        }
        if self.invocation_id:
            context["invocation_id"] = self.invocation_id
        return context

    @staticmethod
    async def preclassify_route(
        task: str,
        configurable: Mapping[str, JsonValue],
        metadata: Mapping[str, JsonValue],
    ) -> TaskDecision | None:
        """Classify an opening Auto-routed request in parallel with run startup."""
        from openswe.dashboard.langsmith_oauth import LangSmithModelAccess
        from openswe.prompts import prompt

        try:
            bearer = LangSmithModelAccess.for_run(
                {"configurable": dict(configurable), "metadata": dict(metadata)}
            )
            return await TaskRoute.decide(task, prompt=prompt, jev=Jev(token=bearer.token))
        except Exception:
            logger.debug("Pre-classifying run route failed; MDA will classify", exc_info=True)
            return None

    @staticmethod
    def store_inflight_route(invocation_id: str, task: asyncio.Task[TaskDecision | None]) -> None:
        now = time.monotonic()
        expired = [
            key
            for key, (stored_at, _) in _INFLIGHT_ROUTES.items()
            if now - stored_at > _INFLIGHT_ROUTE_TTL_SECONDS
        ]
        for key in expired:
            _, stale = _INFLIGHT_ROUTES.pop(key)
            if not stale.done():
                stale.cancel()
        _INFLIGHT_ROUTES[invocation_id] = (now, task)

    @staticmethod
    def take_inflight_route(invocation_id: str) -> asyncio.Task[TaskDecision | None] | None:
        entry = _INFLIGHT_ROUTES.pop(invocation_id, None)
        return None if entry is None else entry[1]


async def start_remote_run(
    configurable: dict[str, JsonValue],
    *,
    metadata: dict[str, JsonValue],
    thread_id: str,
    assistant_id: str,
) -> StartedRun:
    """Resolve the run's catalog and settings, once, and sign its token, before MDA starts it.

    The configurable and metadata ride inside the signed token; the deployment calls
    back with the token rather than reading it. A run whose catalog cannot be resolved is
    not started: resolving it raises here, to whoever asked for the run.
    """
    preclassify_task = _PRECLASSIFY_TASK.get()
    if assistant_id not in HOSTED_GRAPHS:
        raise RemoteRuntimeConfigurationError(f"Managed Deep Agents does not host {assistant_id}")
    graph = _hosted_graph.validate_python(assistant_id)
    run = RemoteRun(
        thread_id=thread_id,
        assistant_id=assistant_id,
        configurable=_json_object.validate_python(configurable),
        metadata=_json_object.validate_python(metadata),
    )
    # The webapp must not import the agent stack at startup.
    from openswe.agent_api.hosted import run_kinds
    from openswe.agent_api.run_catalog import RunCatalog
    from openswe.dashboard.settings_cache import cached_settings
    from openswe.execution import ExecutionProfile
    from openswe.utils.thread_reads import shared_thread_reads

    async def _authorize() -> None:
        if RunConfig.unlinked(configurable):
            from openswe.threads.identity import ThreadIdentity

            user_id = configurable.get("user_id")
            if not isinstance(user_id, str):
                raise PermissionError("LangSmith-authenticated runs require a user identity")
            with apm_span("start_run.authorize", {}):
                await ThreadIdentity(f"user:{user_id}").authorize()
        elif (
            assistant_id == "agent"
            and configurable.get("source") in {"dashboard", "slack", "web", "schedule"}
            and not configurable.get("started_by_id")
            and isinstance(login := configurable.get("github_login"), str)
            and login
        ):
            from openswe.threads.identity import ThreadIdentity

            with apm_span("start_run.authorize", {}):
                await ThreadIdentity(login).authorize()

    async def _resolve_auth() -> RunAuth | None:
        with apm_span("start_run.auth", {}):
            try:
                return await RunAuth.at_start(
                    RunConfig.parse(configurable), run_metadata=metadata, thread_id=thread_id
                )
            except Exception:
                logger.warning("Could not resolve the run's auth; signing none", exc_info=True)
                return None

    # Before the catalog, whose credential checks compare with it, and from the same read.
    async with shared_thread_reads():
        _, auth, execution, defaults = await asyncio.gather(
            _authorize(),
            _resolve_auth(),
            ExecutionProfile.resolve(),
            cached_settings(),
        )
        preclassify: asyncio.Task[TaskDecision | None] | None = _PRECLASSIFY_FUTURE.get()
        owns_preclassify = preclassify is None
        if (
            preclassify is None
            and preclassify_task
            and graph == "agent"
            and defaults.model_routing_enabled
            and not defaults.model_routing_split
        ):
            preclassify = asyncio.create_task(
                StartedRun.preclassify_route(preclassify_task, configurable, metadata)
            )
        try:
            with RunAuth.bind(auth), ExecutionProfile.bind(execution), defaults.bind():
                with apm_span("start_run.catalog.resolve", {"graph": graph}):
                    catalog = await RunCatalog.of(run_kinds()[graph], run)
                with apm_span("start_run.catalog.start", {"graph": graph}):
                    started = await catalog.start()
            routing = started.catalog.loop.routing
            invocation_id = RunConfig.parse(configurable).invocation_id
            if preclassify is not None:
                if routing is not None and routing.mode == "auto":
                    if preclassify.done():
                        decision = preclassify.result() if not preclassify.cancelled() else None
                        if decision is not None and decision.route is not None:
                            started = type(started)(
                                catalog=started.catalog.model_copy(
                                    update={
                                        "loop": started.catalog.loop.model_copy(
                                            update={
                                                "routing": routing.model_copy(
                                                    update={
                                                        "preclassified_route": decision.route,
                                                        "preclassified_persist": decision.persist,
                                                        "preclassified_answers": dict(
                                                            decision.answers
                                                        ),
                                                    }
                                                )
                                            }
                                        )
                                    }
                                ),
                                settings=started.settings,
                            )
                    elif invocation_id is not None:
                        StartedRun.store_inflight_route(invocation_id, preclassify)
                    elif owns_preclassify:
                        preclassify.cancel()
                        await asyncio.gather(preclassify, return_exceptions=True)
                elif owns_preclassify:
                    preclassify.cancel()
                    await asyncio.gather(preclassify, return_exceptions=True)
        except BaseException:
            if preclassify is not None and owns_preclassify:
                preclassify.cancel()
                await asyncio.gather(preclassify, return_exceptions=True)
            raise
    # Signed, so every later call reads the settings the run started with.
    run = run.model_copy(update={"settings": started.settings.model_copy(update={"auth": auth})})
    with apm_span("start_run.sign_token", {}):
        token = sign_runtime_token(run)
    return StartedRun(
        graph=graph,
        token=token,
        catalog=started.catalog,
        invocation_id=RunConfig.parse(configurable).invocation_id,
    )


async def remote_run_context(
    configurable: dict[str, JsonValue],
    *,
    metadata: dict[str, JsonValue],
    thread_id: str,
    assistant_id: str,
) -> RemoteRunContext:
    """Everything an MDA run needs, since a run takes either context or configurable."""
    started = await start_remote_run(
        configurable,
        metadata=metadata,
        thread_id=thread_id,
        assistant_id=assistant_id,
    )
    with apm_span("start_run.context", {}):
        return started.context()
