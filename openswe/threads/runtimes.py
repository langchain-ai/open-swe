"""Where a thread's runs live: this deployment's Agent Server, or Managed Deep Agents.

The index in PostgreSQL answers every thread read. Every new thread is created and
run on MDA. The backend only accesses the local Agent Server for retained thread
metadata; it refuses to create any local thread or run (``openswe.threads.local_writes``).

MDA scopes threads by owner, or by tenant. The backend reads through a second client
that also says ``x-auth-scheme: langsmith``, as LangSmith Studio does, so it can read
every thread; every write goes through the scoped one. A thread an MDA channel owns
stays its conversation's: the backend starts, answers and stops runs there through
MDA's trusted-backend ingress, naming that conversation. A thread the index records a
tenant for (``MDA_TENANT_KEY``) is written through the same ingress, naming the tenant
and the person a run acts as; the backend's other threads are written with its key.
"""

import asyncio
import hashlib
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Literal, Self, cast
from urllib.request import getproxies, proxy_bypass

import httpx
import httpx2
import langgraph_sdk
from langgraph_sdk import get_client
from langgraph_sdk.client import LangGraphClient
from langgraph_sdk.errors import NotFoundError
from langgraph_sdk.schema import Run
from managed_deepagents import STEER_METADATA_KEY
from managed_deepagents._agent_auth import AgentAuth, AgentAuthContext
from managed_deepagents._channels.binding import handler_threads_key
from managed_deepagents._connections import (
    PLATFORM_API_URL_ENV,
    TRUSTED_BACKEND_PROVIDER,
    resolve_agent_auth_base_url,
)
from managed_deepagents._steering import TAKEABLE_METADATA_KEY
from pydantic import BaseModel, JsonValue, TypeAdapter
from pydantic_core import from_json
from runtime_api.provenance import Provenance
from runtime_api.slack import AUTOMATIC_TURN

from openswe import dispatch
from openswe.agent_api.client import (
    MDA_GRAPH_ID,
    MDA_GRAPH_METADATA_KEY,
    MDA_STUDIO_READ_HEADERS,
    MDA_WORKER_GRAPH_ID,
    RemoteRuntimeConfigurationError,
    mda_runtime_api_key,
    mda_runtime_url,
    poorwill_runtime_api_key,
    poorwill_runtime_configured,
    poorwill_runtime_url,
    remote_run_context,
)
from openswe.agent_api.connections import ACTING_USER_KEY, SENDER_USER_KEY, TENANT_RUN_KEY
from openswe.config import ENV
from openswe.source_context import SourceContext
from openswe.threads import index
from openswe.threads.index import (
    INDEXED_FIELDS,
    MDA_DEPLOYMENT_KEY,
    MDA_TENANT_KEY,
    POORWILL,
    IndexedThread,
    Runtime,
    ThreadStatus,
)
from openswe.threads.start_request import RunRefused, StartRequest
from openswe.trace_metadata import (
    BILLING_FIELDS,
    BILLING_USER_FIELDS,
    TRACE_PROJECT_KEY,
    RunOrigin,
    TraceVisibility,
)
from openswe.utils.http_pool import KEEPALIVE_SECONDS, pooled_httpx_transport, pooled_transport
from openswe.utils.langsmith import resolve_project_id_by_name, resolve_tenant_id
from openswe.utils.startup_trace import apm_span
from openswe.utils.timing import phase
from openswe.utils.tracing import default_trace_project

if TYPE_CHECKING:
    from openswe.users import User

logger = logging.getLogger(__name__)

# Marks the thread router's own calls to the local Agent Server, so they skip it.
LOCAL_HEADER: Final = "x-openswe-local-runtime"
# The run metadata the backend reads back from the run token, which travels in a
# header on every hook call: what the graph's hooks read, and the person the run acts
# as, which decides whether its catalog names that person's connections, and the person
# whose message started it, whom its model calls bill to.
_TOKEN_METADATA_KEYS: Final = (
    "human_input",
    "origin",
    "event_match_ids",
    "proactive_check_in_id",
    "ls_attribution_identifier",
    ACTING_USER_KEY,
    SENDER_USER_KEY,
    TENANT_RUN_KEY,
    *BILLING_FIELDS,
    # The dashboard send or Slack message that started the run, which its reports time as
    # the run reaches each mark (``DashboardRunTimeline``, ``SlackRunTimeline``).
    "dashboard_ttft_started_at_ms",
    "dashboard_submitted_at_ms",
    "dashboard_client",
    AUTOMATIC_TURN,
    "slack_trigger_ts",
    "slack_trigger",
    # Whether that message queued behind a run still going in its thread, so its reports
    # label the wait (``SlackRunTimeline.queues_behind``).
    "slack_queued_behind_run",
)
# Whom a run is for, which ``MdaRuntime.run_payload`` settles before signing its token and
# writes the same into its config metadata, whatever its caller sent.
_ATTRIBUTION_KEYS: Final = BILLING_FIELDS | {SENDER_USER_KEY}

# MDA's channel threads are owned by ``mda:source-thread:<provider>:<conversation key>``.
_CHANNEL_OWNER_PREFIX: Final = "mda:source-thread:"
# Who the backend's ingress writes that name no person's principal are from: MDA's
# channel service principal, which owns no user connections. Keep it a service id: MDA
# takes any other id for a person, so every such write would share that one id's user
# connections.
CHANNEL_SERVICE_USER: Final = "mda:channel"
# Beside ``x-mda-user-id``, the Agent Auth principal MDA's channels stamp a run's sender with.
_PRINCIPAL_HEADER: Final = "x-mda-agent-auth-principal-id"
# The ingress header naming a tenant, and the thread metadata MDA scopes a thread to it
# by, which only its ingress writes.
_TENANT_HEADER: Final = "x-mda-tenant-id"
_TENANT_METADATA: Final = "ls_mda_tenant_id"
# How many channel threads' conversations an ``MdaRuntime`` keeps.
_CHANNEL_CONVERSATIONS_LIMIT: Final = 4096
#: How long a channel thread's conversation is kept before MDA is asked again: a run
#: may hand its thread to another conversation, a Slack thread it moved to.
_CHANNEL_CONVERSATION_SECONDS: Final = 60.0
#: How long MDA's ``/info`` flags are cached in process before refreshing.
_INFO_TTL_SECONDS: Final = 300.0
_INFO_RESPONSE_HEADERS: Final = ("content-type", "cache-control")
# Connections each MDA client holds at once: the short calls, then the streams, which
# stay open as long as someone watches a thread.
_MDA_CONNECTIONS: Final = 100
_MDA_STREAM_CONNECTIONS: Final = 1000
MDA_BLOB_CONNECTIONS: Final = 20
_MDA_BLOB_READ_SECONDS: Final = 60.0
"""Long enough for MDA to start the thread's stopped sandbox to read an image from it."""
_BLOB_DIGEST: Final = re.compile(r"[0-9a-f]{64}")

_object = TypeAdapter(dict[str, JsonValue])
# What a sandbox deployment refuses in a run-create body: a run there runs only on a
# thread that exists, every run is kept, and no run posts a webhook.
_SANDBOX_REFUSED_RUN_FIELDS: Final = ("if_not_exists", "on_completion", "webhook")
# A sandbox deployment runs one program, which answers only to the assistant "agent".
_SANDBOX_ASSISTANT_ID: Final = "agent"


def now_ms() -> int:
    return int(time.time() * 1000)


class _RunError(BaseModel):
    """The exception LangGraph records on a thread whose latest run failed."""

    error: str = ""
    message: str = ""

    def describe(self) -> str:
        return ": ".join(part for part in (self.error, self.message) if part)


class _ErroredThread(BaseModel):
    error: _RunError | None = None


class _ServerHost(BaseModel):
    kind: str | None = None


class _ServerInfo(BaseModel):
    """What the backend reads of a deployment's ``/info``."""

    host: _ServerHost | None = None


type RunStatus = Literal["pending", "running", "success", "error", "timeout", "interrupted"]


# What of a run's kwargs a dashboard client reads: a queued run's message or answer, and
# how the run streams. The rest stays here, the context above all: it carries the run
# token, which the agent API accepts as the run itself.
_CLIENT_RUN_KWARGS: Final = (
    "input",
    "command",
    "stream_mode",
    "subgraphs",
    "__protocol_stream_run",
)


class MdaRun(BaseModel):
    """A run as MDA reports it."""

    run_id: str
    status: RunStatus
    created_at: datetime
    # When its status last changed: when it ended, once it has.
    updated_at: datetime | None = None
    metadata: dict[str, JsonValue] = {}
    cancel_reason: str | None = None

    @property
    def active(self) -> bool:
        return self.status in ("pending", "running")

    @property
    def taken(self) -> bool:
        """Whether a live run took this queued run's messages into its own (MDA's
        steering), so this one never ran."""
        return self.status == "interrupted" and (self.cancel_reason or "").startswith("taken")

    @staticmethod
    def client_view(run: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
        """``run`` as a dashboard client may see it: its kwargs cut to what a client reads,
        keeping only the stream marker of its configurable."""
        kwargs = run.get("kwargs")
        if not isinstance(kwargs, dict):
            return dict(run)
        visible: dict[str, JsonValue] = {
            key: kwargs[key] for key in _CLIENT_RUN_KWARGS if key in kwargs
        }
        config = kwargs.get("config")
        configurable = config.get("configurable") if isinstance(config, dict) else None
        if isinstance(configurable, dict) and dispatch.V3_STREAMING_CONFIG_KEY in configurable:
            marker = configurable[dispatch.V3_STREAMING_CONFIG_KEY]
            visible["config"] = {"configurable": {dispatch.V3_STREAMING_CONFIG_KEY: marker}}
        return {**run, "kwargs": visible}


_runs = TypeAdapter(list[MdaRun])


class _StoredMessage(BaseModel):
    message: JsonValue


class _MessagesPage(BaseModel):
    """A page of a sandbox deployment's ``GET /threads/{id}/messages``."""

    items: list[_StoredMessage]
    next: str | None = None


# The most messages a page of a sandbox deployment's GET /threads/{id}/messages holds.
_MESSAGES_PAGE: Final = 100
# Enough newest runs to see past the follow-ups a live run took (MDA's steering).
_LATEST_RUN_LOOKBACK: Final = 20
# Without a select MDA lists each run whole, its kwargs (input, config, context) included.
_RUN_FIELDS: Final = tuple(("select", field) for field in MdaRun.model_fields)


class ChannelThreadError(RuntimeError):
    """A thread the backend can't write through MDA's ingress: an MDA channel's thread with
    no owner, or a thread that needs the ingress without its secret."""


@dataclass(frozen=True)
class ChannelWrite:
    """Who a backend write on a thread is from, as MDA is told and as its run token says.

    ``headers`` are MDA's trusted-backend ingress: for a channel's thread its
    conversation (:meth:`MdaRuntime.channel_write`), for a thread scoped to a tenant that
    tenant (:meth:`MdaRuntime.backend_write`). On the backend's other threads there are
    none, and the write is the backend key's. ``user_id`` is the Open SWE user the
    headers name, by their principal or their id, only when they name one.
    """

    headers: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    user_id: str | None = None

    @classmethod
    def ingress(
        cls, secret: str, scope: Mapping[str, str], *, user: str | None, acting: str | None
    ) -> Self:
        """MDA's trusted-backend ingress within ``scope``, as ``user`` (MDA's channel
        service principal without one), acting as ``acting``."""
        headers = {
            "x-mda-ingress-secret": secret,
            "x-mda-user-id": user or CHANNEL_SERVICE_USER,
            **scope,
        }
        return cls(MappingProxyType(headers), acting)

    @property
    def tenant(self) -> str | None:
        """The tenant the write names, which MDA scopes a thread it creates to."""
        return self.headers.get(_TENANT_HEADER)

    def acting(self, metadata: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
        """Run ``metadata`` acting as this write's person or no one, never as it asked.

        So the run's token, whose catalog names a person's connections only for a run
        that acts as them, always agrees with the principal MDA starts it as.
        """
        stamped = {
            key: value
            for key, value in metadata.items()
            if key not in {ACTING_USER_KEY, TENANT_RUN_KEY}
        }
        if self.user_id is not None:
            stamped[ACTING_USER_KEY] = self.user_id
        if self.tenant is not None:
            stamped[TENANT_RUN_KEY] = True
        return stamped


class _SdkThreads:
    """A runtime reached through the LangGraph SDK."""

    def __init__(self, client: LangGraphClient) -> None:
        self.client = client

    async def get(self, thread_id: str) -> dict[str, JsonValue] | None:
        try:
            return _object.validate_python(dict(await self.client.threads.get(thread_id)))
        except NotFoundError:
            return None

    async def indexed(self, thread_id: str) -> IndexedThread | None:
        """The thread as the index keeps it, read without its values."""
        found = await self.client.threads.search(ids=[thread_id], limit=1, select=INDEXED_FIELDS)
        return next(
            (thread for raw in found if (thread := IndexedThread.from_agent_server(raw))), None
        )

    async def state(
        self,
        thread_id: str,
        *,
        select: list[str] | None = None,
        timings: dict[str, float] | None = None,
    ) -> dict[str, JsonValue]:
        """The thread's current state here, only its ``select`` fields when given.

        The SDK parses the state as it reads it, so this read adds no phases to ``timings``.
        """
        state = await self.client.threads.get_state(thread_id, select=select)
        return _object.validate_python(dict(state))

    async def has_active_run(self, thread_id: str) -> bool:
        """Whether a run on the thread here is still pending or running."""
        for status in ("pending", "running"):
            if await self.client.runs.list(thread_id, status=status, limit=1):
                return True
        return False

    async def runs(
        self, thread_id: str, *, status: RunStatus | None = None, limit: int
    ) -> list[Run]:
        """The thread's newest runs here, only those in ``status`` when given."""
        return await self.client.runs.list(thread_id, status=status, limit=limit)

    async def cancel_run(self, thread_id: str, run_id: str) -> None:
        await self.client.runs.cancel(thread_id, run_id)

    async def create(self, thread_id: str, metadata: Mapping[str, JsonValue]) -> None:
        await self.client.threads.create(
            thread_id=thread_id, if_exists="do_nothing", metadata=dict(metadata)
        )

    async def update(self, thread_id: str, metadata: Mapping[str, JsonValue]) -> None:
        await self.client.threads.update(thread_id, metadata=dict(metadata), return_minimal=True)

    async def delete(self, thread_id: str) -> None:
        try:
            await self.client.threads.delete(thread_id)
        except NotFoundError:
            return

    async def status(self, thread_id: str) -> ThreadStatus | None:
        """The thread's status here; one this runtime does not have has nothing running."""
        thread = await self.indexed(thread_id)
        return "idle" if thread is None else thread.status

    async def latest_run(self, thread_id: str) -> MdaRun | None:
        try:
            runs = await self.client.runs.list(thread_id, limit=1)
            if runs and runs[0]["status"] in {"pending", "interrupted"}:
                runs = await self.client.runs.list(thread_id, status="running", limit=1) or runs
        except NotFoundError:
            return None
        return MdaRun.model_validate(runs[0]) if runs else None

    async def run_error(self, thread_id: str) -> str | None:
        """Why the thread's latest run here failed, or ``None`` when it recorded no error."""
        thread = await self.get(thread_id)
        failure = _ErroredThread.model_validate(thread or {}).error
        return (failure.describe() or None) if failure else None


class MdaRuntime:
    """The MDA deployment, reached for the runs of threads the index marks ``mda``."""

    @staticmethod
    def routed_project(groups: Iterable[str]) -> str | None:
        """The separate project ``ROBIN_TRACE_PROJECT_GROUPS`` routes a member of ``groups``
        to: the first rule naming one of them, or ``None`` for the default project."""
        members = set(groups)
        for rule in ENV.ROBIN_TRACE_PROJECT_GROUPS.get_list():
            project, group_id = rule.rsplit(":", 1)
            if group_id in members:
                return project
        return None

    @staticmethod
    async def user_routed_project(user: User) -> str | None:
        """The separate project ``user``'s runs trace into, from their current LangSmith
        User Groups, or ``None`` for the default project."""
        from openswe.dashboard.langsmith_login import LangSmithLogin

        identities = [item for item in user.identities if item.provider == "langsmith"]
        if len(identities) != 1:
            raise ValueError("Missing a unique linked LangSmith identity")
        groups = await LangSmithLogin().user_group_ids(user, identities[0].external_id)
        return MdaRuntime.routed_project(groups)

    def __init__(
        self, url: str, *, sandbox: bool | None = None, api_key: str | None = None
    ) -> None:
        """``sandbox`` says whether the deployment is a sandbox deployment; ``None`` reads
        it from its ``/info`` (:meth:`on_sandbox`). ``api_key`` is the LangSmith key it is
        called with; ``None`` is ``MDA_RUNTIME_API_KEY``'s, read on each call."""
        self.url = url
        self._api_key = api_key
        self._mda_threads: set[str] = set()
        # Each channel thread's conversation on MDA, (provider, key), with when it was read;
        # the most recently used ones.
        self._channel_conversations: OrderedDict[str, tuple[str, str, float]] = OrderedDict()
        self._info_cache: tuple[int, bytes, dict[str, str], float] | None = None
        self._info_lock = asyncio.Lock()
        self._sandbox = sandbox

    def api_key(self) -> str | None:
        """The LangSmith key the backend calls this deployment with."""
        return self._api_key or mda_runtime_api_key()

    async def info(self) -> tuple[int, bytes, dict[str, str]]:
        """MDA's ``/info``, cached for 5 minutes once a ``200`` read succeeds."""
        cached = self._info_cache
        if cached is not None and time.monotonic() - cached[3] < _INFO_TTL_SECONDS:
            return cached[0], cached[1], dict(cached[2])
        async with self._info_lock:
            cached = self._info_cache
            if cached is not None and time.monotonic() - cached[3] < _INFO_TTL_SECONDS:
                return cached[0], cached[1], dict(cached[2])
            async with self.read_http as client:
                response = await client.get("/info")
            headers = {
                name: value
                for name in _INFO_RESPONSE_HEADERS
                if (value := response.headers.get(name)) is not None
            }
            if response.status_code == 200:
                self._info_cache = (
                    response.status_code,
                    response.content,
                    headers,
                    time.monotonic(),
                )
            return response.status_code, response.content, headers

    async def on_sandbox(self) -> bool:
        """Whether the deployment is a sandbox deployment (poorwill), as its ``/info`` says.

        A sandbox deployment refuses parts of the Agent Server API the backend otherwise
        uses: some of a run-create body's fields (:meth:`fit_run`), ``select`` on thread
        searches and state reads, and history filters. Read once; while ``/info`` can't be
        read the deployment counts as an Agent Server.
        """
        if self._sandbox is None:
            try:
                status, content, _ = await self.info()
            except httpx2.HTTPError:
                logger.warning("Could not read MDA's /info", exc_info=True)
                return False
            if status != httpx2.codes.OK:
                return False
            try:
                host = _ServerInfo.model_validate_json(content).host
            except ValueError:
                logger.warning("MDA's /info is not a server description")
                return False
            self._sandbox = host is not None and host.kind == "sandbox"
        return self._sandbox

    async def fit_run(
        self,
        thread_id: str,
        run: dict[str, JsonValue],
        *,
        thread_metadata: Mapping[str, JsonValue],
    ) -> dict[str, JsonValue]:
        """``run``, a run-create body, as the deployment takes it.

        A sandbox deployment refuses the fields in ``_SANDBOX_REFUSED_RUN_FIELDS`` and any
        ``multitask_strategy`` but ``enqueue``: there the thread is made before the run, and
        a run begun while another holds the thread waits behind it. It sends no completion
        webhook: the thread status job completes its runs (``complete_unannounced_runs``). An MDA channel made its own threads.
        """
        if not await self.on_sandbox():
            return run
        if dispatch.channel_of(thread_metadata) is None:
            await self.ensure_remote_thread(thread_id)
        fitted = {
            key: value for key, value in run.items() if key not in _SANDBOX_REFUSED_RUN_FIELDS
        }
        if fitted.get("multitask_strategy", "enqueue") != "enqueue":
            del fitted["multitask_strategy"]
        # The Open SWE graph is the deployment's one program there. Any other graph is
        # left as named, and the deployment refuses it.
        if fitted.get("assistant_id") == MDA_GRAPH_ID:
            fitted["assistant_id"] = _SANDBOX_ASSISTANT_ID
        return fitted

    def _client(
        self,
        extra: Mapping[str, str],
        *,
        pool: str,
        max_connections: int = _MDA_CONNECTIONS,
        read_timeout: float | None = None,
    ) -> httpx2.AsyncClient:
        headers = dict(extra)
        if api_key := self.api_key():
            headers["x-api-key"] = api_key
        return httpx2.AsyncClient(
            base_url=self.url,
            headers=headers,
            timeout=httpx2.Timeout(30.0, read=read_timeout),
            transport=pooled_transport(
                f"mda-{pool}",
                limits=httpx2.Limits(
                    max_connections=max_connections, keepalive_expiry=KEEPALIVE_SECONDS
                ),
                proxy=self._proxy(),
            ),
        )

    def _proxy(self) -> str | None:
        """The proxy the environment names for MDA's URL; a client given its own transport
        reads none from the environment."""
        url = httpx2.URL(self.url)
        proxies = getproxies()
        if proxy_bypass(url.netloc.decode()) or any(
            url.host.lower().endswith(host.strip()[1:].lower())
            for host in proxies.get("no", "").split(",")
            if host.strip().startswith("*.")
        ):
            return None
        return proxies.get(url.scheme, proxies.get("all"))

    @property
    def http(self) -> httpx2.AsyncClient:
        """For writes: thread changes, runs, cancels, answers to interrupts."""
        return self._client({}, pool="write")

    @property
    def read_http(self) -> httpx2.AsyncClient:
        """For reads: threads, state, history, runs and their streams, channel threads too."""
        return self._client(MDA_STUDIO_READ_HEADERS, pool="read")

    @property
    def stream_http(self) -> httpx2.AsyncClient:
        """For reads held open until a run ends or a tab closes: thread and run streams, joins.

        Their own pool, so open dashboard tabs never leave runs unable to start or stop.
        """
        return self._client(
            MDA_STUDIO_READ_HEADERS, pool="stream", max_connections=_MDA_STREAM_CONNECTIONS
        )

    @property
    def blob_http(self) -> httpx2.AsyncClient:
        """For the images MDA offloaded from threads, which can wait on a stopped sandbox.

        Their own pool, with a read timeout, so a page of images from idle threads never
        holds up thread and state reads.
        """
        return self._client(
            MDA_STUDIO_READ_HEADERS,
            pool="blob",
            max_connections=MDA_BLOB_CONNECTIONS,
            read_timeout=_MDA_BLOB_READ_SECONDS,
        )

    async def warm(self, connections: int) -> None:
        """Open ``connections`` to MDA in each of the read and write pools.

        The first requests after startup then reuse them instead of each paying a TLS
        handshake to MDA on a loop still busy with startup.
        """
        async with self.read_http as reads, self.http as writes:
            answered = await asyncio.gather(
                *(client.get("/ok") for client in (reads, writes) for _ in range(connections)),
                return_exceptions=True,
            )
        failures = [result for result in answered if isinstance(result, BaseException)]
        if failures:
            logger.warning(
                "Opening pooled MDA connections failed",
                extra={"failed_connections": len(failures)},
                exc_info=failures[0],
            )

    def sdk(self) -> LangGraphClient:
        """For writes, scoped to the threads the backend owns.

        Its connections come from the running loop's pool, as :attr:`http`'s do, so a
        write reuses a warm connection to MDA rather than opening one, as a client that
        brings its own pool would.
        """
        headers = {"User-Agent": f"langgraph-sdk-py/{langgraph_sdk.__version__}"}
        if api_key := self.api_key():
            headers["x-api-key"] = api_key
        return LangGraphClient(  # langgraph-client: MDA writes on the loop's pooled connections
            httpx.AsyncClient(  # httpx-sdk: the LangGraph SDK takes only an httpx client
                base_url=self.url,
                headers=headers,
                # The SDK's default timeouts.
                timeout=httpx.Timeout(connect=5, read=300, write=300, pool=5),
                transport=pooled_httpx_transport("mda-sdk", proxy=self._proxy()),
            )
        )

    async def channel_write(self, thread_id: str, *, user_id: str | None = None) -> ChannelWrite:
        """What lets the backend start, answer and stop runs on a thread an MDA channel owns.

        MDA's trusted-backend ingress: its ingress secret, the ``MDA_INGRESS_SECRET``
        the deployment gets with the value of the ``MDA_SERVICE_SECRET`` the two share,
        with the reserved headers naming the conversation that owns the thread, read
        from MDA and kept for a minute. The thread keeps that owner, so the
        conversation's later messages still reach it, unless a run hands the thread to
        a Slack thread it moved to (:meth:`forget_channel_conversation`). Raises ``ChannelThreadError`` without the secret or
        when MDA names no channel conversation as the thread's owner.

        ``user_id`` is the Open SWE user the write is for, so a person's run here has
        the principal their channel runs have (:meth:`user_principal`); without one, or
        when Agent Auth can't name it, the write is the channel's own, for no person, and
        acts as no one (:attr:`ChannelWrite.user_id`).
        """
        secret = ENV.MDA_SERVICE_SECRET.optional()
        if not secret:
            raise ChannelThreadError("No MDA_SERVICE_SECRET to act on MDA's channel threads")
        cached = self._channel_conversations.get(thread_id)
        if cached is not None and time.monotonic() - cached[2] < _CHANNEL_CONVERSATION_SECONDS:
            self._channel_conversations.move_to_end(thread_id)
            conversation = cached[:2]
        else:
            async with self.read_http as client:
                response = await client.get(f"/threads/{thread_id}")
            response.raise_for_status()
            metadata = _object.validate_python(response.json()).get("metadata")
            owner = metadata.get("owner") if isinstance(metadata, dict) else None
            if not isinstance(owner, str) or not owner.startswith(_CHANNEL_OWNER_PREFIX):
                raise ChannelThreadError(f"MDA names no conversation owning thread {thread_id}")
            provider, _, key = owner.removeprefix(_CHANNEL_OWNER_PREFIX).partition(":")
            if not provider or not key:
                raise ChannelThreadError(f"MDA names no conversation owning thread {thread_id}")
            conversation = (provider, key)
            self._remember_conversation(thread_id, provider, key)
        provider, key = conversation
        return await self._conversation_write(secret, provider, key, user_id=user_id)

    async def create_handler_thread(self, thread_id: str, *, provider: str, channel: str) -> None:
        """Make ``thread_id`` on MDA one of the threads ``channel``'s handlers choose.

        Such a thread is owned by the channel's handler threads (``handler_threads_key``),
        not by one conversation, so the handler can start later runs on it for whichever
        conversation it joins, as it does on the side threads it opens itself. The
        backend creates it before it starts its first run there (:meth:`channel_write`).
        Raises ``ChannelThreadError`` without the secret.
        """
        secret = ENV.MDA_SERVICE_SECRET.optional()
        if not secret:
            raise ChannelThreadError("No MDA_SERVICE_SECRET to act on MDA's channel threads")
        key = handler_threads_key(channel)
        write = await self._conversation_write(secret, provider, key)
        async with self.http as client:
            response = await client.post(
                "/threads",
                json={"thread_id": thread_id, "if_exists": "do_nothing"},
                headers=write.headers,
            )
        response.raise_for_status()
        self._remember_conversation(thread_id, provider, key)

    def _remember_conversation(self, thread_id: str, provider: str, key: str) -> None:
        self._channel_conversations[thread_id] = (provider, key, time.monotonic())
        self._channel_conversations.move_to_end(thread_id)
        if len(self._channel_conversations) > _CHANNEL_CONVERSATIONS_LIMIT:
            self._channel_conversations.popitem(last=False)

    async def _conversation_write(
        self, secret: str, provider: str, key: str, *, user_id: str | None = None
    ) -> ChannelWrite:
        """MDA's trusted-backend ingress for the conversation ``(provider, key)``, as
        ``user_id``'s principal when Agent Auth names one, else as no person."""
        principal = await self.user_principal(user_id) if user_id else None
        return ChannelWrite.ingress(
            secret,
            {
                "x-mda-source-provider": provider,
                "x-mda-source-thread-id": key,
                **({_PRINCIPAL_HEADER: principal} if principal else {}),
            },
            user=principal,
            acting=user_id if principal else None,
        )

    async def write_for(
        self, thread_id: str, metadata: Mapping[str, JsonValue], *, user_id: str | None = None
    ) -> ChannelWrite:
        """Who a backend write on the thread whose index ``metadata`` this is is from:
        its channel conversation (:meth:`channel_write`) or the backend
        (:meth:`backend_write`), as ``user_id`` when the write is that person's."""
        if dispatch.channel_of(metadata) is not None:
            return await self.channel_write(thread_id, user_id=user_id)
        return await self.backend_write(thread_id, user_id=user_id, metadata=metadata)

    async def backend_write(
        self,
        thread_id: str,
        *,
        user_id: str | None = None,
        metadata: Mapping[str, JsonValue] | None = None,
    ) -> ChannelWrite:
        """Who a write on one of the backend's own threads is from.

        On a thread the index records a tenant for, MDA's trusted-backend ingress naming
        that tenant and ``user_id``, which MDA resolves to the same Agent Auth principal
        as that person's channel runs (``trusted_backend`` in its workspace). On any other
        thread, the backend's key.
        ``metadata`` is the thread's index metadata when the caller already read it.
        Raises ``ChannelThreadError`` without the ingress secret, or for a tenant that is
        not the deployment's workspace, where Agent Auth resolves ``user_id``'s principal.
        """
        tenant = await self.tenant_of(thread_id, metadata)
        if tenant is None:
            return ChannelWrite()
        secret = ENV.MDA_SERVICE_SECRET.optional()
        if not secret:
            raise ChannelThreadError("No MDA_SERVICE_SECRET to write MDA's tenant-scoped threads")
        if tenant != await self._workspace():
            raise ChannelThreadError("A thread's tenant is not the MDA deployment's workspace")
        return ChannelWrite.ingress(secret, {_TENANT_HEADER: tenant}, user=user_id, acting=user_id)

    @staticmethod
    async def tenant_of(
        thread_id: str, metadata: Mapping[str, JsonValue] | None = None
    ) -> str | None:
        """The tenant the index records for the thread, or ``None`` for one MDA scopes by
        owner. ``metadata`` is its index metadata when the caller already read it."""
        if metadata is None:
            thread = await index.get(thread_id)
            metadata = thread.metadata if thread is not None else {}
        tenant = metadata.get(MDA_TENANT_KEY)
        return tenant if isinstance(tenant, str) and tenant else None

    def created(self, thread_id: str, write: ChannelWrite, thread: Mapping[str, object]) -> None:
        """Check that ``write`` created ``thread`` on MDA in its tenant, if it names one.

        Raises ``ChannelThreadError`` when MDA did not scope it to that tenant, as a
        deployment that ignores ``x-mda-tenant-id`` does.
        """
        if write.tenant is None:
            return
        if self.scoped_tenant(thread) != write.tenant:
            raise ChannelThreadError("MDA did not scope a new thread to its tenant")

    @staticmethod
    def scoped_tenant(thread: Mapping[str, object] | None) -> str | None:
        """The tenant MDA scoped ``thread``, as it serves it, to; ``None`` when it scoped it by
        owner."""
        metadata = (thread or {}).get("metadata")
        tenant = metadata.get(_TENANT_METADATA) if isinstance(metadata, Mapping) else None
        return tenant if isinstance(tenant, str) and tenant else None

    def forget_thread(self, thread_id: str) -> None:
        """Drop what is kept of a thread MDA deleted."""
        self._mda_threads.discard(thread_id)

    def forget_channel_conversation(self, thread_id: str) -> None:
        """Ask MDA again which conversation owns ``thread_id`` on its next write: a run
        handed the thread to the Slack thread it moved to."""
        self._channel_conversations.pop(thread_id, None)

    async def user_principal(self, user_id: str) -> str | None:
        """The Agent Auth principal an Open SWE user's channel runs have, or ``None``.

        The backend's ``resolve_user`` names the user (``mda/identity.py``), and MDA
        resolves that as the ``trusted_backend`` identity of the user's id in its
        workspace; this resolves the same identity, with the key the backend calls MDA
        with. The SDK caches each answer.
        """
        extra = {"user_id": user_id}
        try:
            agent_auth = await self._agent_auth()
            if agent_auth is None or not (workspace := agent_auth.context.workspace_id):
                logger.warning("No LangSmith key or workspace to resolve a principal", extra=extra)
                return None
            return await asyncio.to_thread(
                agent_auth.resolve_principal,
                {"provider": TRUSTED_BACKEND_PROVIDER, "issuer": workspace, "subject": user_id},
            )
        except Exception:  # noqa: BLE001
            logger.warning("Could not resolve a user's principal", extra=extra, exc_info=True)
            return None

    async def deployment_secret(self, deployment_id: str, slug: str) -> str | None:
        """The secret the deployment holds for itself in Agent Auth as connection ``slug``:
        one its channel's ``mda deploy`` keeps there, such as the Slack app's bot token.

        ``None`` when the deployment holds none, or the backend has no key or workspace
        to ask with; raises ``CredentialStoreError`` when Agent Auth does not answer.
        """
        agent_auth = await self._agent_auth(deployment_id=deployment_id)
        if agent_auth is None:
            return None
        credential_id = await asyncio.to_thread(agent_auth.find_workspace_credential_id, slug)
        if credential_id is None:
            return None
        return await asyncio.to_thread(agent_auth.read_secret, credential_id)

    async def workspace_agent_auth(self) -> AgentAuth | None:
        """Agent Auth in the deployment's workspace, with no deployment's ownership; ``None``
        without a key or workspace."""
        return await self._agent_auth()

    async def _agent_auth(self, *, deployment_id: str | None = None) -> AgentAuth | None:
        """Agent Auth in the deployment's workspace, asked with the key the backend calls
        MDA with; ``None`` without either. ``deployment_id`` to read what it owns."""
        api_key = self.api_key()
        workspace = await self._workspace()
        if not api_key or not workspace:
            return None
        return AgentAuth(
            AgentAuthContext(
                base_url=resolve_agent_auth_base_url(
                    {PLATFORM_API_URL_ENV: ENV.LANGSMITH_ENDPOINT.get()}
                ),
                principal_id="",
                agent_id=deployment_id,
                api_key=api_key,
                workspace_id=workspace,
            )
        )

    @staticmethod
    async def new_thread_metadata(
        metadata: Mapping[str, JsonValue], *, poorwill: bool = False
    ) -> dict[str, JsonValue]:
        """A new thread's index ``metadata``, with the MDA tenant it is created in, and
        ``MDA_DEPLOYMENT_KEY`` when ``poorwill`` puts it on the poorwill deployment:
        only the backend's own code decides that, never the metadata a caller sent. A
        poorwill thread has no tenant, whatever the flag or the caller names.

        The tenant is the one the server code that built ``metadata`` named (the caller's
        authorized workspace), else Robin's sign-in workspace. None while
        ``MDA_TENANT_SCOPED_THREADS`` is off, and none on a channel's thread, which MDA
        scopes to its conversation. An async worker's thread, which MDA created itself where
        the coordinator's run launched it, keeps the tenant MDA scoped it to, which the caller
        names, or none, whatever the flag. Raises ``ChannelThreadError`` with the flag on but no
        ingress secret or sign-in workspace, or for a tenant that is not the MDA deployment's
        workspace, where Agent Auth resolves its people's principals.
        """
        values = dict(metadata)
        values.pop(MDA_DEPLOYMENT_KEY, None)
        named = values.pop(MDA_TENANT_KEY, None)
        if poorwill:
            # Poorwill takes no tenant: the backend writes the thread with its key, and its
            # runs act as no one, as on MDA with ``MDA_TENANT_SCOPED_THREADS`` off.
            values[MDA_DEPLOYMENT_KEY] = POORWILL
            return values
        if values.get(MDA_GRAPH_METADATA_KEY) == MDA_WORKER_GRAPH_ID:
            if isinstance(named, str) and named:
                values[MDA_TENANT_KEY] = named
            return values
        if not ENV.MDA_TENANT_SCOPED_THREADS.get_bool() or dispatch.channel_of(values) is not None:
            return values
        if not ENV.MDA_SERVICE_SECRET.optional():
            raise ChannelThreadError("MDA_TENANT_SCOPED_THREADS is on without MDA_SERVICE_SECRET")
        if isinstance(named, str) and named.strip():
            tenant = named.strip()
        else:
            from fastapi import HTTPException

            from openswe.dashboard.langsmith_login import LANGSMITH_ORG_DISCOVERY

            try:
                _, tenant = await LANGSMITH_ORG_DISCOVERY.resolve()
            except HTTPException as exc:
                raise ChannelThreadError(
                    "No sign-in workspace to scope a new MDA thread to"
                ) from exc
        # Refused before it is indexed: a thread indexed in a tenant MDA won't take could
        # never be written.
        if tenant != await MdaRuntime._workspace():
            raise ChannelThreadError("A new thread's tenant is not the MDA deployment's workspace")
        values[MDA_TENANT_KEY] = tenant
        return values

    @staticmethod
    async def _workspace() -> str | None:
        """The LangSmith workspace of the MDA deployment."""
        return ENV.MDA_WORKSPACE_ID.optional() or await resolve_tenant_id()

    async def ensure_remote_thread(self, thread_id: str) -> None:
        if thread_id in self._mda_threads:
            return
        write = await self.backend_write(thread_id)
        made = await self.sdk().threads.create(
            thread_id=thread_id, if_exists="do_nothing", headers=write.headers
        )
        self.created(thread_id, write, made)
        self._mda_threads.add(thread_id)

    async def interrupt_if_stopped(self, thread_id: str, run_id: str, *, starting_ms: int) -> None:
        """Interrupt a run whose thread was stopped while it was starting, at ``starting_ms``.

        Until MDA has the run, which takes as long as working out its catalog, a stop
        finds nothing to cancel.
        """
        # The stop comes from another request, so this request's shared reads can't see it.
        thread = await index.get(thread_id, fresh=True)
        if thread is None or not thread.stopped_since(starting_ms):
            return
        logger.info(
            "Interrupting a run its thread was stopped while it started",
            extra={"thread_id": thread_id, "run_id": run_id},
        )
        # A stop that came once MDA had the run may have cancelled it already.
        await self.cancel(thread_id, run_id)

    async def cancel(self, thread_id: str, run_id: str) -> bool:
        """Interrupt the run; ``False`` when MDA refused or could not be reached."""
        extra = {"thread_id": thread_id, "run_id": run_id}
        try:
            thread = await index.get(thread_id)
            write = await self.write_for(thread_id, thread.metadata if thread is not None else {})
            async with self.http as client:
                response = await client.post(
                    f"/threads/{thread_id}/runs/{run_id}/cancel",
                    params={"action": "interrupt"},
                    headers=write.headers,
                )
        except httpx2.HTTPError, ChannelThreadError:
            logger.warning("Could not interrupt an MDA run", extra=extra, exc_info=True)
            return False
        if response.status_code == httpx2.codes.CONFLICT:
            # A sandbox deployment answers 409 for a run that has already ended.
            try:
                ended = await self.run(thread_id, run_id)
            except httpx2.HTTPError, ValueError:
                logger.warning("Could not read an MDA run", extra=extra, exc_info=True)
                ended = None
            if ended is not None and not ended.active:
                return True
        if response.is_error:
            logger.warning(
                "Could not interrupt an MDA run",
                extra={**extra, "status_code": response.status_code},
            )
            return False
        return True

    async def run(self, thread_id: str, run_id: str) -> MdaRun | None:
        async with self.read_http as client:
            response = await client.get(f"/threads/{thread_id}/runs/{run_id}")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return MdaRun.model_validate(response.json())

    async def run_output(self, thread_id: str, run_id: str) -> dict[str, JsonValue]:
        """What an ended run left: the thread's values when it ended, or ``__error__`` with
        why it failed. Read by joining the run, which answers at once for one that ended."""
        async with self.read_http as client:
            response = await client.get(f"/threads/{thread_id}/runs/{run_id}/join", timeout=10.0)
        response.raise_for_status()
        return _object.validate_python(response.json())

    async def run_checkpoint(self, thread_id: str, run_id: str) -> dict[str, JsonValue]:
        """Read the newest root checkpoint written by this run."""
        if await self.on_sandbox():
            # A sandbox deployment keeps one state, its latest run's, and filters no history.
            async with self.read_http as client:
                response = await client.get(f"/threads/{thread_id}/state", timeout=10.0)
            response.raise_for_status()
            state = _object.validate_python(response.json())
            written_by = state.get("metadata")
            if isinstance(written_by, dict) and written_by.get("run_id") == run_id:
                return state
            return {}
        async with self.read_http as client:
            response = await client.post(
                f"/threads/{thread_id}/history",
                json={
                    "limit": 1,
                    "metadata": {"run_id": run_id},
                    "select": ["values.messages", "interrupts", "tasks"],
                },
                timeout=10.0,
            )
        response.raise_for_status()
        history = response.json()
        return _object.validate_python(history[0]) if history else {}

    async def recent_runs(
        self, thread_id: str, *, limit: int = 10, offset: int = 0
    ) -> list[MdaRun]:
        """The thread's newest runs, newest first; none for a thread MDA doesn't have."""
        async with self.read_http as client:
            response = await client.get(
                f"/threads/{thread_id}/runs",
                params=(("limit", str(limit)), ("offset", str(offset)), *_RUN_FIELDS),
            )
        if response.status_code == httpx2.codes.NOT_FOUND:
            return []
        response.raise_for_status()
        return sorted(
            _runs.validate_python(response.json()), key=lambda run: run.created_at, reverse=True
        )

    async def active_runs(self, thread_id: str) -> list[MdaRun]:
        """The thread's unfinished runs in the order they hold it: running, then pending oldest first."""
        active: list[MdaRun] = []
        for status in ("running", "pending"):
            async with self.read_http as client:
                response = await client.get(
                    f"/threads/{thread_id}/runs", params={"status": status, "limit": 10}
                )
            response.raise_for_status()
            active += sorted(_runs.validate_python(response.json()), key=lambda run: run.created_at)
        return active

    async def has_queued_run(self, thread_id: str, *, marked: str) -> bool:
        """Whether a run still waiting to start on the thread has ``marked`` true in its metadata.

        ``False`` when MDA can't list the thread's runs.
        """
        try:
            async with self.read_http as client:
                response = await client.get(
                    f"/threads/{thread_id}/runs",
                    params=(("status", "pending"), ("limit", "10"), *_RUN_FIELDS),
                )
            response.raise_for_status()
            runs = _runs.validate_python(response.json())
        except Exception:  # noqa: BLE001 - callers fall back to acting as if none is queued
            logger.warning(
                "Could not list a thread's queued runs",
                extra={"thread_id": thread_id},
                exc_info=True,
            )
            return False
        return any(run.metadata.get(marked) is True for run in runs)

    @staticmethod
    async def trace_access(thread_id: str) -> tuple[dict[str, JsonValue], str | None]:
        """Resolve root trace metadata and an exclusive project from the stored owner."""
        from openswe.tasks.schemas import ThreadMetadata
        from openswe.threads.store import THREADS

        rules = ENV.ROBIN_TRACE_PROJECT_GROUPS.get_list()
        owner_ls_user_id: str | None = None
        visibility = TraceVisibility.PRIVATE
        project: str | None = None
        try:
            thread = await THREADS.get(thread_id)
            if thread is None and rules:
                raise ValueError("Missing stored thread")
            if thread is not None:
                visibility = TraceVisibility.of(thread.metadata)
                owner_type = thread.metadata.get("owner_type")
                metadata = ThreadMetadata.model_validate(thread.metadata)
                # Only a pinned owner id: a login handle can be reassigned to someone else.
                if owner_type == "user" and metadata.owner_user_id is None:
                    if rules:
                        raise ValueError("Thread owner is not pinned by id")
                elif owner_type == "user":
                    owner = await metadata.owner()
                    identities = [item for item in owner.identities if item.provider == "langsmith"]
                    if len(identities) == 1:
                        owner_ls_user_id = identities[0].external_id
                    if rules:
                        if not owner_ls_user_id:
                            raise ValueError("Missing a unique linked LangSmith identity")
                        project = await MdaRuntime.user_routed_project(owner)
                elif rules and owner_type != "system":
                    raise ValueError("Unverified thread owner type")
        except Exception:
            logger.warning(
                "Could not resolve a run's trace access",
                extra={"thread_id": thread_id},
                exc_info=True,
            )
            project = None
        return {"owner_ls_user_id": owner_ls_user_id, "visibility": visibility.value}, project

    @staticmethod
    async def _available_trace_project(project: str) -> str | None:
        """``project`` when LangSmith has it, else ``None``: the run traces by default."""
        if project != default_trace_project() and await resolve_project_id_by_name(project):
            return project
        return None

    async def run_payload(
        self,
        thread_id: str,
        payload: dict[str, JsonValue],
        *,
        thread_metadata: Mapping[str, JsonValue],
        graph_id: str = MDA_GRAPH_ID,
        human_input: bool = False,
    ) -> dict[str, JsonValue]:
        """Rewrite a run-create body for the thread's MDA graph: configurable becomes context."""
        raw_metadata = payload.get("metadata")
        run_metadata = dict(raw_metadata) if isinstance(raw_metadata, dict) else {}
        config = payload.get("config")
        config = dict(config) if isinstance(config, dict) else {}
        slack_thread = SourceContext.from_metadata(thread_metadata).slack_thread
        if slack_thread is not None and (permalink := slack_thread.permalink.strip()):
            run_metadata["slack_thread_url"] = permalink
            raw_config_metadata = config.get("metadata")
            config["metadata"] = {
                **(raw_config_metadata if isinstance(raw_config_metadata, dict) else {}),
                "slack_thread_url": permalink,
            }
        raw_configurable = config.pop("configurable", None)
        configurable = dict(raw_configurable) if isinstance(raw_configurable, dict) else {}
        config_metadata = config.get("metadata")
        origin = RunOrigin.resolve(
            run_metadata.get("origin"),
            inherited=configurable.get("origin")
            or (config_metadata.get("origin") if isinstance(config_metadata, dict) else None),
            fallback=configurable.get("source"),
        ).value
        assistant_id = payload.get("assistant_id")
        if not isinstance(assistant_id, str):
            raise ValueError("A run needs an assistant_id")
        thread_kind = thread_metadata.get("kind")
        kind = (
            run_metadata.get("kind")
            or (config_metadata.get("kind") if isinstance(config_metadata, dict) else None)
            or (thread_kind if isinstance(thread_kind, str) else assistant_id)
        )
        run_input = payload.get("input")
        messages = run_input.get("messages") if isinstance(run_input, dict) else None
        # Whatever the caller sent, only a person's message marks the run as theirs.
        run_metadata.pop("human_input", None)
        if human_input or (
            isinstance(messages, list)
            and any(
                isinstance(message, dict)
                and (provenance := Provenance.of(message)) is not None
                and provenance.human
                for message in messages
            )
        ):
            run_metadata["human_input"] = True
        run_metadata["kind"] = kind
        configurable["origin"] = origin
        run_metadata["origin"] = origin
        config["metadata"] = {
            **(config_metadata if isinstance(config_metadata, dict) else {}),
            "origin": origin,
            "kind": kind,
        }
        streaming = configurable.pop(dispatch.V3_STREAMING_CONFIG_KEY, None)
        run_metadata.pop("billed_user_id", None)
        run_metadata["created_by"] = None
        run_metadata.setdefault(
            "billing_bucket", "channel" if dispatch.channel_of(thread_metadata) else "system"
        )
        actor = run_metadata.get(ACTING_USER_KEY)
        if (
            assistant_id == "agent"
            and isinstance(actor, str)
            and actor != run_metadata.get("billed_robin_user_id")
        ):
            from uuid import UUID

            from openswe.users import User

            for key in BILLING_USER_FIELDS:
                run_metadata.pop(key, None)
            run_metadata["billing_bucket"] = (
                "channel" if dispatch.channel_of(thread_metadata) else "system"
            )
            try:
                with apm_span("start_run.acting_user", {}):
                    user = await User.get(UUID(actor))
                if user is not None:
                    run_metadata.update(user.billing_trace_metadata())
            except Exception:
                logger.warning("Could not resolve acting user for trace metadata", exc_info=True)
        billed = run_metadata.get("billed_robin_user_id")
        if run_metadata.get("user_id") != billed:
            run_metadata.pop("user_id", None)
        # Its model calls spend the sender's own LangSmith budget, so the token names a
        # sender only when the run is billed to them and, if it acts as anyone, acts as them.
        sender = run_metadata.get(SENDER_USER_KEY)
        if sender is not None and (sender != billed or actor not in (None, sender)):
            run_metadata.pop(SENDER_USER_KEY)
        trace_task: asyncio.Task[tuple[dict[str, JsonValue], str | None]] | None = None

        async def _load_trace_access() -> tuple[dict[str, JsonValue], str | None]:
            with apm_span("start_run.trace_access", {}):
                access, project = await self.trace_access(thread_id)
                if project is not None:
                    project = await self._available_trace_project(project)
                return access, project

        if ENV.ROBIN_TRACE_PROJECT_GROUPS.is_set():
            trace_access, trace_project = await _load_trace_access()
        else:
            trace_task = asyncio.create_task(_load_trace_access())
            trace_access, trace_project = {}, None
        raw_config_metadata = config.get("metadata")
        from openswe.dashboard.ttft import DashboardRunTimeline
        from openswe.threads.runs import QUEUED_BY_KEY

        token_metadata = {k: run_metadata[k] for k in _TOKEN_METADATA_KEYS if k in run_metadata}
        if isinstance(run_metadata.get(QUEUED_BY_KEY), str):
            token_metadata[DashboardRunTimeline.QUEUED_KEY] = True
        preclassify_task = (
            self._opening_task_text(payload.get("input"))
            if (
                assistant_id == "agent"
                and not thread_metadata.get("latest_run_id")
                and not thread_metadata.get("model_route")
                and configurable.get("model_selection") != "explicit"
                and configurable.get("source") != "incidents_agent"
                and AUTOMATIC_TURN not in token_metadata
            )
            else None
        )
        from openswe.agent_api.client import with_preclassify_task

        try:
            with with_preclassify_task(preclassify_task):
                context = dict(
                    await remote_run_context(
                        configurable,
                        metadata={
                            **token_metadata,
                            # Where the run traces, for the backend's own calls for it to trace there
                            # too: empty for the default project, absent when routing is off.
                            **(
                                {TRACE_PROJECT_KEY: trace_project or ""}
                                if ENV.ROBIN_TRACE_PROJECT_GROUPS.is_set()
                                else {}
                            ),
                        },
                        thread_id=thread_id,
                        assistant_id=assistant_id,
                    )
                )
            if trace_task is not None:
                trace_access, trace_project = await trace_task
        except BaseException:
            if trace_task is not None:
                trace_task.cancel()
                await asyncio.gather(trace_task, return_exceptions=True)
            raise
        for key in list(run_metadata):
            if key == TRACE_PROJECT_KEY or key.startswith("owner_ls_group_"):
                del run_metadata[key]
        run_metadata.update(trace_access)
        if trace_project is not None:
            run_metadata[TRACE_PROJECT_KEY] = trace_project
        if isinstance(raw_config_metadata, dict):
            config["metadata"] = {
                **{
                    key: value
                    for key, value in raw_config_metadata.items()
                    if key not in _ATTRIBUTION_KEYS
                    and key not in {"billed_user_id", TRACE_PROJECT_KEY}
                    and not key.startswith("owner_ls_group_")
                },
                **{key: run_metadata[key] for key in _ATTRIBUTION_KEYS if key in run_metadata},
                **trace_access,
                "created_by": None,
            }
        for key in list(context):
            if key.startswith("owner_ls_group_"):
                del context[key]
        context.update(trace_access)
        context.pop("__owner_group_stamps", None)
        context.pop(TRACE_PROJECT_KEY, None)
        # The poorwill deployment traces where the one at MDA_RUNTIME_URL does, so trace
        # links, costs and feedback find its runs in the same default project.
        context["__trace_project"] = trace_project or (
            default_trace_project() if thread_metadata.get(MDA_DEPLOYMENT_KEY) == POORWILL else None
        )
        # No trace to nest in, unless the run's start sends its own trace headers (a
        # dashboard send): otherwise the run nests in the send trace its thread kept,
        # where the cost lookup, which matches a run by its own root, never finds it.
        context["langsmith-trace"] = ""
        context["langsmith-metadata"] = {}
        if isinstance(streaming, bool):
            # Context replaces configurable on the server, so the stream marker rides in
            # it; ``False`` too, or the run inherits the ``True`` its thread kept.
            context[dispatch.V3_STREAMING_CONFIG_KEY] = streaming
        rewritten = {
            **payload,
            "assistant_id": graph_id,
            "context": context,
            "metadata": run_metadata,
        }
        # A tracer the caller names would copy the run to its project too; MDA picks it.
        rewritten.pop("langsmith_tracer", None)
        if config:
            rewritten["config"] = config
        else:
            rewritten.pop("config", None)
        with apm_span("start_run.validate_payload", {}):
            return _object.validate_python(rewritten)

    @staticmethod
    def _opening_task_text(run_input: object) -> str | None:
        """The opening human task text from a run's input payload, for route pre-classification."""
        from runtime_api.provenance import Provenance

        from openswe.input_messages import input_message_text

        if not isinstance(run_input, Mapping):
            return None
        messages = run_input.get("messages")
        if not isinstance(messages, list):
            return None
        for message in reversed(messages):
            if not isinstance(message, Mapping):
                continue
            role = message.get("role") or message.get("type")
            if role not in ("user", "human"):
                continue
            if (provenance := Provenance.of(message)) is not None and not provenance.human:
                continue
            content = message.get("content")
            if (
                isinstance(content, str)
                and "<dynamic-context" in content
                and "<input-message" not in content
            ):
                continue
            text = input_message_text(content)
            if text:
                return text
        return None

    @staticmethod
    def run_body(
        thread_id: str, start: StartRequest, *, write: ChannelWrite
    ) -> dict[str, JsonValue]:
        """The runs API body ``start`` asks for, as :meth:`run_payload` takes it.

        MDA's own ``run.start`` would drop the context, which is what carries the run token,
        so the backend builds the body and creates the run itself (:meth:`create_run`).
        """
        # MDA's steering takes only a run the backend marked so: whatever a client sent
        # for those keys is dropped.
        metadata = {
            key: value
            for key, value in start.metadata.items()
            if key not in {TAKEABLE_METADATA_KEY, STEER_METADATA_KEY}
        }
        payload: dict[str, JsonValue] = {
            "assistant_id": "agent",
            "input": start.input,
            "config": {
                "configurable": {
                    **start.configurable,
                    dispatch.V3_STREAMING_CONFIG_KEY: False,
                    "thread_id": thread_id,
                },
                "metadata": metadata,
            },
            "metadata": write.acting(metadata),
            **start.run_format.run_fields(),
            "on_completion": "keep",
            "if_not_exists": "create",
            # A follow-up waits behind the live run. Any other run begun since the caller
            # found the thread idle is never stopped or queued behind here: the start is
            # refused, and the caller sends it as a follow-up instead. A sandbox deployment
            # queues it (:meth:`fit_run`).
            "multitask_strategy": "enqueue" if start.follow_up is not None else "reject",
        }
        if start.command is not None:
            payload["command"] = start.command
        if start.takeable:
            # MDA's steering takes only a run marked so, and one with the live run's own
            # webhook, which reports the taken message's work when that run ends. Older
            # MDA builds read only ``mda_takeable``.
            payload["metadata"] = {
                **write.acting(metadata),
                TAKEABLE_METADATA_KEY: True,
                STEER_METADATA_KEY: True,
            }
        # As on dispatched runs: the run-complete webhook settles the thread in the index.
        if dispatch.COMPLETION_WEBHOOK_URL:
            payload["webhook"] = dispatch.COMPLETION_WEBHOOK_URL
        return payload

    async def create_run(
        self,
        thread_id: str,
        run: Mapping[str, JsonValue],
        *,
        starting_ms: int,
        write: ChannelWrite,
        thread_metadata: Mapping[str, JsonValue],
        trace_headers: Mapping[str, str] | None = None,
    ) -> str:
        """Create ``run``, rewritten by :meth:`run_payload` and fitted to the deployment
        (:meth:`fit_run`) with the thread's ``thread_metadata``, and return its id.

        ``write`` (:meth:`write_for`) starts the run in its channel conversation or tenant,
        as the person it names; with no headers the run is the backend key's own.
        ``starting_ms`` is when the start was asked for, which a stop since then interrupts.
        ``trace_headers`` name the LangSmith trace the run nests in. A run MDA refuses
        raises :class:`RunRefused` with MDA's status.
        """
        fitted = await self.fit_run(thread_id, dict(run), thread_metadata=thread_metadata)
        async with self.http as client:
            response = await client.post(
                f"/threads/{thread_id}/runs",
                json=fitted,
                headers={**(trace_headers or {}), **write.headers},
            )
        if response.is_error:
            logger.warning(
                "Starting an MDA run failed",
                extra={"thread_id": thread_id, "status_code": response.status_code},
            )
            raise RunRefused(response.status_code, response.text[:500], code="unknown_error")
        created = _object.validate_python(response.json())
        run_id = created.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            raise RunRefused(502, "the runtime started no run", code="unknown_error")
        await self.interrupt_if_stopped(thread_id, run_id, starting_ms=starting_ms)
        return run_id


class _MdaThreads(_SdkThreads):
    """MDA's runtime: SDK writes, as the backend (:meth:`MdaRuntime.backend_write`); reads
    over :attr:`MdaRuntime.read_http`.

    So the backend reads the threads an MDA channel owns too, and writes only its own.
    """

    def __init__(self, runtime: MdaRuntime) -> None:
        super().__init__(runtime.sdk())
        self.runtime = runtime

    async def create(self, thread_id: str, metadata: Mapping[str, JsonValue]) -> None:
        write = await self.runtime.backend_write(thread_id)
        made = await self.client.threads.create(
            thread_id=thread_id,
            if_exists="do_nothing",
            metadata=dict(metadata),
            headers=write.headers,
        )
        self.runtime.created(thread_id, write, made)

    async def update(self, thread_id: str, metadata: Mapping[str, JsonValue]) -> None:
        write = await self.runtime.backend_write(thread_id)
        await self.client.threads.update(
            thread_id, metadata=dict(metadata), return_minimal=True, headers=write.headers
        )

    async def seed_messages(self, thread_id: str, messages: list[dict[str, JsonValue]]) -> None:
        """Seed a fresh thread without running its graph."""
        write = await self.runtime.backend_write(thread_id)
        async with self.runtime.http as client:
            path = f"/threads/{thread_id}/state"
            response = await client.post(
                path, json={"values": {"messages": messages}}, headers=write.headers
            )
            response.raise_for_status()
            response = await client.post(
                path, json={"values": None, "as_node": "__end__"}, headers=write.headers
            )
            response.raise_for_status()

    async def messages(self, thread_id: str) -> list[JsonValue]:
        """Every message of the thread, oldest first, paged from ``/threads/{id}/messages``.

        A sandbox deployment's state holds only the newest messages (its
        ``values.messages_window``); this route holds them all.
        """
        messages: list[JsonValue] = []
        cursor: str | None = ""
        async with self.runtime.read_http as client:
            while cursor is not None:
                response = await client.get(
                    f"/threads/{thread_id}/messages",
                    params={"after": cursor, "limit": str(_MESSAGES_PAGE)},
                )
                response.raise_for_status()
                page = _MessagesPage.model_validate_json(response.content)
                messages.extend(item.message for item in page.items)
                cursor = page.next
        return messages

    async def delete(self, thread_id: str) -> None:
        write = await self.runtime.backend_write(thread_id)
        try:
            await self.client.threads.delete(thread_id, headers=write.headers)
        except NotFoundError:
            pass
        self.runtime.forget_thread(thread_id)

    async def runs(
        self, thread_id: str, *, status: RunStatus | None = None, limit: int
    ) -> list[Run]:
        """The thread's newest runs, read as Studio reads them, so on any thread."""
        params = {"limit": limit, **({"status": status} if status else {})}
        async with self.runtime.read_http as client:
            response = await client.get(f"/threads/{thread_id}/runs", params=params)
        response.raise_for_status()
        return cast(list[Run], response.json())

    async def cancel_run(self, thread_id: str, run_id: str) -> None:
        """Interrupt the run as the thread's writes are (:meth:`MdaRuntime.cancel`)."""
        if not await self.runtime.cancel(thread_id, run_id):
            raise RuntimeError("Could not cancel an MDA run")

    async def copy(self, thread_id: str) -> dict[str, JsonValue]:
        """A copy of the thread, made as its writes are."""
        write = await self.runtime.backend_write(thread_id)
        return _object.validate_python(
            await self.client.http.post(
                f"/threads/{thread_id}/copy", json={}, headers=write.headers
            )
        )

    async def get(self, thread_id: str) -> dict[str, JsonValue] | None:
        async with self.runtime.read_http as client:
            response = await client.get(f"/threads/{thread_id}")
        if response.status_code == httpx2.codes.NOT_FOUND:
            return None
        response.raise_for_status()
        return _object.validate_python(response.json())

    async def blob(self, thread_id: str, digest: str) -> tuple[bytes, str] | None:
        """An image MDA offloaded from the thread's state, with its type; ``None`` when MDA
        has no such blob. The thread's messages name it by ``deepagents_blob``.

        Only an Agent Server serves blobs; on a sandbox deployment read the thread's sandbox
        (:meth:`sandbox_blobs`)."""
        if not _BLOB_DIGEST.fullmatch(digest):
            return None
        async with self.runtime.blob_http as client:
            response = await client.get(f"/threads/{thread_id}/blobs/{digest}")
        if response.status_code == httpx2.codes.NOT_FOUND:
            return None
        response.raise_for_status()
        return response.content, response.headers.get("content-type", "application/octet-stream")

    async def sandbox_blobs(
        self, sandbox_id: str, digests: Iterable[str]
    ) -> dict[str, tuple[bytes, str]]:
        """The images MDA offloaded to ``/blobs/<digest>`` in the sandbox ``sandbox_id``, for
        each of ``digests`` it holds, with their types, read as MDA's own blob route reads
        them on a deployment that serves them.

        All of them are read together, the sandbox connected and asked once, so a copy with
        many images starts a stopped sandbox once, not per image. Bytes count only when they
        hash to their digest, since a sandbox is agent-writable. Past
        ``_MDA_BLOB_READ_SECONDS`` it raises ``httpx2.ReadTimeout``, as the blob pool would."""
        # These import deepagents, which the web app doesn't load.
        from managed_deepagents._sandbox_blob_route import (  # noqa: PLC0415, PLC2701
            _media_type as blob_media_type,
        )
        from managed_deepagents._sandbox_blobs import BLOBS_PREFIX  # noqa: PLC0415, PLC2701

        from openswe.sandboxes.connect import connect_sandbox  # noqa: PLC0415 -- deepagents

        wanted = [digest for digest in dict.fromkeys(digests) if _BLOB_DIGEST.fullmatch(digest)]
        if not wanted:
            return {}
        try:
            async with asyncio.timeout(_MDA_BLOB_READ_SECONDS):
                sandbox = await connect_sandbox(sandbox_id)
                downloads = await sandbox.adownload_files(
                    [f"{BLOBS_PREFIX}/{digest}" for digest in wanted]
                )
        except TimeoutError as exc:
            raise httpx2.ReadTimeout("the thread's sandbox did not answer in time") from exc
        found: dict[str, tuple[bytes, str]] = {}
        for digest, download in zip(wanted, downloads, strict=True):
            data = download.content
            if data is not None and hashlib.sha256(data).hexdigest() == digest:
                found[digest] = (data, blob_media_type(data))
        return found

    async def indexed(self, thread_id: str) -> IndexedThread | None:
        search: dict[str, JsonValue] = {"ids": [thread_id], "limit": 1}
        if not await self.runtime.on_sandbox():
            # A sandbox deployment selects nothing; its search sends a thread's first message.
            search["select"] = list(INDEXED_FIELDS)
        async with self.runtime.read_http as client:
            response = await client.post("/threads/search", json=search)
        response.raise_for_status()
        found = response.json()
        return next(
            (thread for raw in found if (thread := IndexedThread.from_agent_server(raw))), None
        )

    async def latest_run(self, thread_id: str) -> MdaRun | None:
        """The thread's newest run that ran or will run: a queued run a live one took never
        did, and the run that took it is the one that says how the thread ended."""
        async with self.runtime.read_http as client:
            response = await client.get(
                f"/threads/{thread_id}/runs",
                params=(("limit", str(_LATEST_RUN_LOOKBACK)), *_RUN_FIELDS),
            )
        if response.status_code == httpx2.codes.NOT_FOUND:
            return None
        response.raise_for_status()
        runs = [run for run in _runs.validate_python(response.json()) if not run.taken][:1]
        # Follow-ups queued behind the live run are newer than it, and so is one withdrawn
        # from the queue; the live run is still the one that says what the thread is doing.
        # LangGraph also marks the thread idle when that withdrawal cancels a pending run,
        # so this is the only busy signal left.
        if runs and runs[0].status in {"pending", "interrupted"}:
            async with self.runtime.read_http as client:
                response = await client.get(
                    f"/threads/{thread_id}/runs",
                    params=(("status", "running"), ("limit", "1"), *_RUN_FIELDS),
                )
            if response.status_code == httpx2.codes.NOT_FOUND:
                return None
            response.raise_for_status()
            runs = _runs.validate_python(response.json()) or runs
        return runs[0] if runs else None

    async def state(
        self,
        thread_id: str,
        *,
        select: list[str] | None = None,
        timings: dict[str, float] | None = None,
    ) -> dict[str, JsonValue]:
        """The thread's state on MDA: ``mda`` in ``timings`` is the read with its body, and
        ``parse`` this backend's parse and validation of it."""
        record = timings if timings is not None else {}
        # A sandbox deployment selects nothing: its whole state is read, and selected here.
        project = select if select and await self.runtime.on_sandbox() else None
        with phase(record, "mda"):
            async with self.runtime.read_http as client:
                response = await client.get(
                    f"/threads/{thread_id}/state",
                    params={"select": select} if select and project is None else None,
                )
        response.raise_for_status()
        with phase(record, "parse"):
            # The parser produces JSON primitives; only verify the top-level object.
            parsed = from_json(response.content, allow_inf_nan=False, cache_strings="keys")
            if not isinstance(parsed, dict):
                raise ValueError(
                    f"Expected JSON object from thread state, got {type(parsed).__name__}"
                )
            return _selected_state(parsed, project) if project else parsed

    async def has_active_run(self, thread_id: str) -> bool:
        for status in ("pending", "running"):
            async with self.runtime.read_http as client:
                response = await client.get(
                    f"/threads/{thread_id}/runs", params={"status": status, "limit": 1}
                )
            response.raise_for_status()
            if response.json():
                return True
        return False


def _selected_state(state: dict[str, JsonValue], select: list[str]) -> dict[str, JsonValue]:
    """``state`` cut to ``select`` as the Agent Server's state read cuts it: top-level
    fields by name, and ``values.<key>`` for one key of the values."""
    selected = {key: value for key, value in state.items() if key in select}
    values = state.get("values")
    value_keys = [field.removeprefix("values.") for field in select if field.startswith("values.")]
    if "values" not in select and value_keys and isinstance(values, dict):
        selected["values"] = {key: values[key] for key in value_keys if key in values}
    return selected


class Runtimes:
    """This deployment's Agent Server, and the MDA deployments: the one at
    ``MDA_RUNTIME_URL``, and the poorwill one at ``MDA_POORWILL_RUNTIME_URL`` that some
    people's dashboard threads run on (``MDA_DEPLOYMENT_KEY``)."""

    def __init__(self) -> None:
        self._mda: MdaRuntime | None = None
        self._poorwill: MdaRuntime | None = None

    @property
    def local(self) -> _SdkThreads:
        # Past the thread router, straight to the Agent Server's own routes.
        return _SdkThreads(get_client(headers={LOCAL_HEADER: "1"}))

    @property
    def mda_runtime(self) -> MdaRuntime:
        url = mda_runtime_url()
        if self._mda is None or self._mda.url != url:
            self._mda = MdaRuntime(url)
        return self._mda

    @property
    def mda(self) -> _MdaThreads:
        """The deployment at ``MDA_RUNTIME_URL``, where MDA's channels make their threads."""
        return _MdaThreads(self.mda_runtime)

    @property
    def poorwill_runtime(self) -> MdaRuntime | None:
        """The deployment at ``MDA_POORWILL_RUNTIME_URL``; ``None`` while it is unset."""
        url = poorwill_runtime_url()
        if url is None:
            return None
        if self._poorwill is None or self._poorwill.url != url:
            self._poorwill = MdaRuntime(url, api_key=poorwill_runtime_api_key())
        return self._poorwill

    def mda_runtime_for(self, metadata: Mapping[str, JsonValue]) -> MdaRuntime:
        """The MDA deployment the thread with ``metadata`` runs on.

        A thread made on the poorwill deployment stays there. If ``MDA_POORWILL_RUNTIME_URL``
        is unset meanwhile, it can't be reached, and a call for it fails as for a thread
        that deployment lacks.
        """
        if metadata.get(MDA_DEPLOYMENT_KEY) == POORWILL:
            runtime = self.poorwill_runtime
            if runtime is None:
                raise RemoteRuntimeConfigurationError(
                    "The thread runs on the poorwill deployment, and MDA_POORWILL_RUNTIME_URL "
                    "is unset"
                )
            return runtime
        return self.mda_runtime

    def mda_for(self, metadata: Mapping[str, JsonValue]) -> _MdaThreads:
        if metadata.get(MDA_DEPLOYMENT_KEY) == POORWILL:
            return _MdaThreads(self.mda_runtime_for(metadata))
        return self.mda

    async def mda_runtime_of(self, thread_id: str) -> MdaRuntime:
        """The MDA deployment ``thread_id`` runs on, from the index; the one at
        ``MDA_RUNTIME_URL`` for a thread the index lacks, or while there is no poorwill
        deployment."""
        if not poorwill_runtime_configured():
            return self.mda_runtime
        thread = await index.get(thread_id)
        return self.mda_runtime_for(thread.metadata if thread is not None else {})

    async def puts_on_poorwill(self, login: str) -> bool:
        """Whether ``login``'s new dashboard thread goes on the poorwill deployment: they
        turned on ``poorwill_runtime``, and this backend has one."""
        if not poorwill_runtime_configured():
            return False
        from openswe.dashboard.user_preferences import get_user_preferences

        return bool((await get_user_preferences(login))["poorwill_runtime"])

    async def dashboard_runtime(self, login: str) -> MdaRuntime:
        """The MDA deployment ``login``'s new dashboard thread runs on."""
        if await self.puts_on_poorwill(login) and (poorwill := self.poorwill_runtime):
            return poorwill
        return self.mda_runtime

    async def mda_of(self, thread_id: str) -> _MdaThreads:
        if not poorwill_runtime_configured():
            return self.mda
        thread = await index.get(thread_id)
        return self.mda_for(thread.metadata if thread is not None else {})

    def runs_on(self, runtime: Runtime, metadata: Mapping[str, JsonValue]) -> _SdkThreads:
        """Where a thread with ``runtime`` and ``metadata`` (its index entry's) runs."""
        return self.mda_for(metadata) if runtime == "mda" else self.local


RUNTIMES: Final = Runtimes()
