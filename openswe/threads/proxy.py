"""Pass-through endpoints between the dashboard and the LangGraph HTTP API."""

import asyncio
import json
import logging
import uuid
from collections.abc import Mapping
from contextlib import nullcontext

import httpx
import httpx2
from fastapi import HTTPException
from pydantic import JsonValue

from openswe.agent_api.client import mda_graph_for
from openswe.agent_api.connections import acting_user
from openswe.config import ENV
from openswe.dashboard.ttft import DashboardClient, DashboardRunTimeline, DashboardSendTrace
from openswe.dispatch import channel_of, prepare_durable_run
from openswe.plugins.records import PluginChat
from openswe.sandboxes.errors import SandboxDeletedError
from openswe.sandboxes.this_mac import MacSandbox
from openswe.threads import index
from openswe.threads.access import (
    _authorized_thread_metadata,
    _ensure_dashboard_github_token,
    _readable_thread,
    agent_version_metadata,
)
from openswe.threads.identity import ThreadIdentity
from openswe.threads.mentions import ThreadMentions
from openswe.threads.principals import Principal
from openswe.threads.runs import (
    _ASSISTANT_ID,
    QUEUED_BY_KEY,
    ThreadHistory,
    _build_dashboard_configurable,
    _command_message_content,
    _command_message_id,
    _command_prompt_text,
    _enrich_run_start_command,
    _enrich_system_run_start_command,
    _SlackWebHandoff,
    offload_requested,
)
from openswe.threads.runtimes import RUNTIMES, ChannelWrite
from openswe.threads.start_request import RunRefused, SentRun, StartRequest
from openswe.threads.store import (
    MAC_THREAD,
    POSTING_COMMANDS,
    SANDBOX_DELETED,
    THREADS,
    CommandReply,
)
from openswe.threads.summary import (
    DASHBOARD_SOURCE,
    SESSION_UPLOAD_PENDING_KEY,
    _assert_thread_postable,
    _assert_thread_promptable,
    _now_ms,
    chats_beside_plugin,
    thread_is_bot_triggered,
)
from openswe.trace_metadata import RunOrigin
from openswe.users import User
from openswe.users.shared_reads import SharedUserReads
from openswe.utils.dashboard_handoff import RELAYED_FROM_KEY
from openswe.utils.http_pool import pooled_transport
from openswe.utils.thread_ops import langgraph_client, langgraph_url
from openswe.utils.timing import phase

logger = logging.getLogger(__name__)

_PROXY_REQUEST_TIMEOUT = httpx2.Timeout(30.0, connect=5.0)
_DISCOVERY_HISTORY_LIMIT = 5


def require_json_content_type(content_type: str) -> None:
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise HTTPException(415, "Content-Type must be application/json")


def langgraph_proxy_headers(*, content_type: str = "application/json") -> dict[str, str]:
    headers = {"Content-Type": content_type}
    api_key = ENV.LANGSMITH_API_KEY.optional()
    if api_key:
        headers["X-API-Key"] = api_key
    return headers


async def proxy_dashboard_thread_commands(
    thread_id: str,
    login: str,
    body: bytes,
    *,
    email: str | None = None,
    content_type: str = "application/json",
    principal: Principal | None = None,
    relayed_from: str | None = None,
    relayed_origin: RunOrigin | None = None,
    client: DashboardClient = DashboardClient.OTHER,
    submitted_at: str | None = None,
) -> tuple[int, bytes, str | None]:
    """Answer one command, enriched for whoever sent it.

    ``run.start`` and ``input.respond`` start an old-format run through
    :class:`ThreadSend`; the rest are forwarded to the thread's runtime.

    ``principal`` is how a machine gets in. Without one the sender is the person
    named by ``login``, which is what the dashboard and the agent's own tools pass.
    ``relayed_from`` names the agent thread that sent it on that person's behalf.
    ``client`` and ``submitted_at``, the client's own send time, only time the run.
    """
    received_at_ms = _now_ms()
    principal = principal or Principal.of_login(login, email)
    require_json_content_type(content_type)
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(400, "command body must be a JSON object") from exc
    if not isinstance(parsed, dict):
        raise HTTPException(400, "command body must be a JSON object")

    method = parsed.get("method")
    raw_params = parsed.get("params")
    params: dict[str, JsonValue] = raw_params if isinstance(raw_params, dict) else {}
    if method != "run.start":
        # Input commands on admin threads require an admin; other threads keep
        # unattributed commands owner-only. Checked before anything is read off them.
        thread = await THREADS.get(thread_id)
        if thread is None:
            raise HTTPException(404, "thread not found")
        metadata = dict(thread.metadata)
        post_command = method in POSTING_COMMANDS
        if post_command:
            await principal.assert_can_post(metadata)
        else:
            principal.assert_can_read(metadata)
        if not (post_command and metadata.get("admin_thread") is True):
            principal.assert_can_read(metadata)
        if principal.machine:
            raise HTTPException(403, "a machine principal may only start runs")

    if method in {"run.start", "input.respond"}:
        command_id = parsed.get("id", 0)
        try:
            start = (
                StartRequest.of_command(params)
                if method == "run.start"
                else StartRequest.answering(params)
            )
            sent = await ThreadSend(
                thread_id,
                principal,
                start,
                relayed_from=relayed_from,
                relayed_origin=relayed_origin,
                client=client,
                received_at_ms=received_at_ms,
                submitted_at=submitted_at,
            ).send()
        except RunRefused as refused:
            if refused.code is None:
                return CommandReply.json(refused.status_code, {"detail": refused.detail})
            return CommandReply.json(
                200,
                {
                    "type": "error",
                    "id": command_id,
                    "error": refused.code,
                    "message": refused.detail,
                },
            )
        return CommandReply.json(
            200,
            {
                "id": command_id,
                "type": "success",
                "result": sent.reply() if method == "run.start" else {},
            },
        )

    # Only a ``run.start`` takes these.
    params.pop(RELAYED_FROM_KEY, None)
    params.pop("multitask_strategy", None)
    try:
        return await THREADS.command(thread_id, json.dumps(parsed).encode())
    except Exception as exc:
        logger.exception(
            "Delivering a thread command failed",
            extra={
                "thread_id": thread_id,
                "command_method": method,
                "error_type": type(exc).__name__,
            },
        )
        return CommandReply.json(500, {"detail": "the command could not be delivered"})


class ThreadSend:
    """One send to a thread: a message that starts a run or waits behind the live one as
    a queued run, which the live run may take into its conversation, or an answer to the
    thread's interrupt.

    ``/commands``, the runs routes and the backend's own senders start every run here, so
    who may post, enrichment and attribution, steering and queueing and the run's
    bookkeeping can't drift apart between them. Each run is old-format, in
    the stream ``request`` asks for (:class:`StartRequest`). A thread the client minted the id
    of is created by its first message, unless ``creates`` is off, which leaves a missing
    thread a 404.

    ``principal`` is who sent it: a person, or a machine. ``relayed_from`` names the
    agent thread that sent the message on a person's behalf. ``client``,
    ``received_at_ms`` and ``submitted_at``, the client's own send time, only time the run.
    """

    def __init__(
        self,
        thread_id: str,
        principal: Principal,
        request: StartRequest,
        *,
        creates: bool = True,
        relayed_from: str | None = None,
        relayed_origin: RunOrigin | None = None,
        client: DashboardClient = DashboardClient.OTHER,
        received_at_ms: int | None = None,
        submitted_at: str | None = None,
    ) -> None:
        self.thread_id = thread_id
        self.principal = principal
        # A machine has no login; the enrichment that would need one is the person's.
        self.login = principal.login or ""
        self.email = principal.email
        self.request = request
        self.creates = creates
        self.relayed_from = relayed_from
        self.relayed_origin = relayed_origin
        self.client = client
        self.received_at_ms = _now_ms() if received_at_ms is None else received_at_ms
        self.submitted_at_ms = DashboardRunTimeline.client_submitted_at(
            submitted_at, self.received_at_ms
        )

    async def send(self) -> SentRun:
        """Send it, and say which run it ended up in. A run that can't start raises
        :class:`RunRefused`."""
        # Building and starting the run look the sender and the thread up many times,
        # each in its own round trip; within one send they share the first read.
        async with SharedUserReads.scope(), index.SHARED_READS.scope():
            if self.request.command is not None:
                return await self._answer(self.request.command)
            return await self._start()

    async def prepare_run_payload(
        self,
        thread_metadata: dict[str, JsonValue],
        *,
        tenant_id: uuid.UUID,
        ls_user_id: uuid.UUID,
    ) -> dict[str, JsonValue]:
        """The run smith-go submits to MDA for ``ls_user_id``'s message, and the thread
        metadata update to report back with its run id (``/v1/langsmith/runs-started``).

        smith-go found the thread in ``tenant_id``; who may post on it is still Robin's
        rule, with its owner the LangSmith user smith-go stamped (``owner_ls_user_id``).
        Nothing is saved here.
        """
        if thread_metadata.get("tenant_id") != str(tenant_id):
            raise HTTPException(404, "thread not found")
        owned = thread_metadata.get("owner_ls_user_id") == str(ls_user_id)
        _assert_thread_promptable(
            {**thread_metadata, "owner_login": self.login if owned else None}, self.login
        )
        if (
            thread_metadata.get("admin_thread")
            or thread_metadata.get("curator")
            or thread_is_bot_triggered(thread_metadata)
        ):
            raise HTTPException(403, "this thread cannot start a run through LangSmith")
        if thread_metadata.get(SESSION_UPLOAD_PENDING_KEY) is True:
            raise HTTPException(409, "this thread is waiting for its session upload")
        if MacSandbox.names(thread_metadata.get("sandbox_id")):
            raise HTTPException(410, MAC_THREAD)
        if channel := channel_of(thread_metadata):
            raise HTTPException(409, f"Continue the conversation in {channel.capitalize()}")

        message = self.request.as_command()
        params = message["params"]
        assert isinstance(params, dict)
        run_input = params.get("input")
        messages = run_input.get("messages") if isinstance(run_input, dict) else None
        content = _command_message_content(params)
        if (
            not isinstance(messages, list)
            or not _command_prompt_text(content)
            or offload_requested(params)
            or (
                isinstance(content, list)
                and any(
                    not isinstance(block, dict)
                    or block.get("type") != "text"
                    or not isinstance(block.get("text"), str)
                    for block in content
                )
            )
        ):
            raise HTTPException(422, "provide a text message to start the run")
        params["input"] = {"messages": [messages[-1]]}
        update: dict[str, JsonValue] = {}
        built = await self._build(
            message, None, thread_metadata, creating=False, deferred_update=update
        )
        # As a dashboard send records its message once its run starts, so the next
        # turn's deduplication knows it without reading the thread's state.
        recent_ids = ThreadHistory.with_message_id({**thread_metadata, **update}, built.message_id)
        if recent_ids is not None:
            update[ThreadHistory.RECENT_IDS_KEY] = recent_ids
        body = RUNTIMES.mda_runtime.run_body(self.thread_id, built, write=ChannelWrite())
        body["if_not_exists"] = "reject"
        run = await THREADS.run_payload(
            self.thread_id,
            body,
            thread_metadata=thread_metadata,
            graph_id=mda_graph_for(thread_metadata),
        )
        return {"run": run, "thread_metadata_update": update}

    async def _start(self) -> SentRun:
        # The dashboard mints the thread id client-side and submits straight away,
        # so the very first message may target a thread that doesn't exist yet. It
        # lazily creates + stamps + owns the thread (in ``_enrich_run_start_command``).
        # On an existing thread, posting is open to any allowed user and attributed
        # in ``_enrich_run_start_command``.
        thread = await THREADS.get(self.thread_id)
        creating = thread is None
        if thread is None:
            if not self.creates:
                raise HTTPException(404, "thread not found")
            metadata: dict[str, JsonValue] = {}
            thread_busy = False
        else:
            await self.principal.assert_can_post(dict(thread.metadata))
            # Only once the sender may post: the refresh writes the run it reads to the index.
            thread = await THREADS.with_current_run(thread)
            metadata = dict(thread.metadata)
            thread_busy = thread.status == "busy" or thread.latest_run_live

        message = self.request.as_command(relayed_from=self.relayed_from)
        params = message["params"]
        assert isinstance(params, dict)
        mentions = ThreadMentions(
            self.thread_id,
            self.login,
            self.request.promoted_message_id or _command_message_id(params) or str(uuid.uuid7()),
            _command_prompt_text(_command_message_content(params))
            if not self.principal.machine and not self.relayed_from
            else "",
        )
        offloading = offload_requested(params)
        # A fork replaces a turn, so it never joins the live run's conversation: it stops
        # that run when its client asked to, and is refused otherwise.
        forking = self.request.checkpoint_id is not None
        if thread_busy and not forking:
            sent = await self._follow_up(
                message,
                metadata,
                enqueue=self.request.multitask_strategy == "enqueue",
                offloading=offloading,
            )
            mentions.dispatch()
            return sent
        # A start that loses the thread to another run is queued as it was sent.
        requeueable = not creating and not self.principal.machine and not offloading and not forking

        DashboardRunTimeline.count_send(self.client)
        run_input = params.get("input")
        send_trace = await DashboardSendTrace.open(
            thread_id=self.thread_id,
            client=self.client,
            started_at_ms=self.submitted_at_ms or self.received_at_ms,
            received_at_ms=self.received_at_ms,
            inputs=run_input if isinstance(run_input, dict) else {},
            origin=(
                RunOrigin.API
                if self.principal.machine
                else RunOrigin.resolve(self.relayed_origin)
                if self.relayed_from
                else RunOrigin.DASHBOARD
            ),
            sender_login=None if self.principal.machine or self.relayed_from else self.login,
        )
        sender_task = asyncio.create_task(self._sender())
        from runtime_api.route_questions import TaskDecision

        preclassify: asyncio.Task[TaskDecision | None] | None = None
        client_config = params.get("config")
        client_configurable = (
            client_config.get("configurable") if isinstance(client_config, dict) else None
        )
        explicit_choice = isinstance(client_configurable, dict) and (
            client_configurable.get("model_selection") == "explicit"
            or bool(client_configurable.get("agent_model_id"))
        )
        prompt_text = (
            _command_prompt_text(_command_message_content(params))
            if creating and not self.principal.machine and not explicit_choice and not offloading
            else ""
        )
        if prompt_text:
            from openswe.agent_api.client import StartedRun
            from openswe.agent_api.connections import SENDER_USER_KEY
            from openswe.dashboard.settings_cache import cached_settings

            async def _early_preclassify() -> TaskDecision | None:
                defaults, resolved_sender = await asyncio.gather(cached_settings(), sender_task)
                if not defaults.model_routing_enabled or defaults.model_routing_split:
                    return None
                meta: dict[str, JsonValue] = (
                    {SENDER_USER_KEY: resolved_sender}
                    if isinstance(resolved_sender, str) and not self.relayed_from
                    else {}
                )
                return await StartedRun.preclassify_route(prompt_text, {}, meta)

            preclassify = asyncio.create_task(_early_preclassify())
        try:
            built = await self._build(message, send_trace, metadata, creating=creating)
            sender = await sender_task
            from openswe.agent_api.client import with_preclassify_future
            from openswe.threads.store import with_post_run_metadata

            recent_ids = ThreadHistory.with_message_id(metadata, built.message_id)

            def _post_run_metadata(started_run_id: str) -> Mapping[str, JsonValue]:
                return {
                    "latest_run_id": started_run_id,
                    # Later runs inherit the send's run metadata; its timing is this run's.
                    DashboardRunTimeline.STARTED_RUNS_KEY: DashboardRunTimeline.started(
                        metadata, received_at_ms=self.received_at_ms, run_id=started_run_id
                    ),
                    "latest_run_status": "pending",
                    "updated_at_ms": _now_ms(),
                    **(
                        {ThreadHistory.RECENT_IDS_KEY: recent_ids} if recent_ids is not None else {}
                    ),
                }

            try:
                with (
                    with_preclassify_future(preclassify),
                    with_post_run_metadata(_post_run_metadata) as post_state,
                ):
                    run_id = await self._deliver(built, send_trace, sender=sender)
            except RunRefused as refused:
                if preclassify is not None:
                    preclassify.cancel()
                if send_trace is not None:
                    send_trace.fail(f"The run did not start (HTTP {refused.status_code})")
                if requeueable:
                    requeued = await self._queue_if_thread_turned_busy()
                    if requeued is not None:
                        logger.info(
                            "Queued a start refused for a run begun since the busy check",
                            extra={"thread_id": self.thread_id, "status_code": refused.status_code},
                        )
                        mentions.dispatch()
                        return requeued
                logger.warning(
                    "Dashboard run start failed",
                    extra={"thread_id": self.thread_id, "status_code": refused.status_code},
                )
                raise
        except BaseException:
            sender_task.cancel()
            if preclassify is not None:
                preclassify.cancel()
            raise
        if send_trace is not None:
            send_trace.end_commands()

        if not self.principal.machine and chats_beside_plugin(metadata):
            user = await User.for_person(ThreadIdentity(self.login).person)
            if user:
                await PluginChat.deliver_input(self.thread_id, user.id, built.input)
        if not creating and not self.relayed_from:
            await _SlackWebHandoff(self.thread_id, metadata).notify()
        mentions.dispatch()
        if post_state is None or not post_state.applied:
            try:
                await THREADS.update(self.thread_id, _post_run_metadata(run_id))
            except Exception:
                logger.warning(
                    "Failed to persist a started dashboard run",
                    exc_info=True,
                    extra={"thread_id": self.thread_id, "run_id": run_id},
                )
        return SentRun(run_id=run_id)

    async def _answer(self, command: dict[str, JsonValue]) -> SentRun:
        """Answer the thread's interrupt with a run's ``command``.

        The same people may answer as may post. The run that resumes the thread is its sender's, made for them as a message's would be.
        """
        thread = await THREADS.get(self.thread_id)
        if thread is None:
            raise HTTPException(404, "thread not found")
        metadata = dict(thread.metadata)
        await self.principal.assert_can_post(metadata)
        if metadata.get("admin_thread") is not True:
            self.principal.assert_can_read(metadata)
        if self.principal.machine:
            raise HTTPException(403, "a machine principal may only start runs")
        await _ensure_dashboard_github_token(self.login)
        configurable = await _build_dashboard_configurable(self.thread_id, self.login, metadata)
        config = await prepare_durable_run(
            _ASSISTANT_ID,
            {"configurable": configurable},
            agent_version_metadata(),
            source=DASHBOARD_SOURCE,
            as_sender=True,
        )
        run_id = await THREADS.start_run(
            self.thread_id,
            StartRequest(
                configurable=config["configurable"],
                metadata=config["metadata"],
                command=command,
                run_format=self.request.run_format,
            ),
            user_id=await self._sender(),
        )
        return SentRun(run_id=run_id)

    async def _live_run_takes(self, metadata: Mapping[str, object]) -> bool:
        """Whether MDA's steering may take this send's follow-up into the live run: it takes
        only a run started as the same principal. Every run the backend starts with its
        key is the backend's; on a channel's or a tenant-scoped thread a run is its
        person's, or for no person (a relay, a run the backend started itself)."""
        mda = await RUNTIMES.mda_of(self.thread_id)
        if channel_of(metadata) is None and await mda.runtime.tenant_of(self.thread_id) is None:
            return True
        live = await mda.latest_run(self.thread_id)
        if live is None or not live.active:
            return False
        return acting_user(live.metadata) == await self._sender()

    async def _sender(self) -> str | None:
        """The Open SWE user the send acts as: none when relayed."""
        if self.relayed_from:
            return None
        return await _sender_user_id(self.principal, self.login)

    async def _follow_up(
        self,
        message: dict[str, JsonValue],
        metadata: dict[str, JsonValue],
        *,
        enqueue: bool,
        offloading: bool,
    ) -> SentRun:
        """Queue a message sent while a run is live as a run of its own behind it.

        Unless its sender asked it to wait for the live run to end (``enqueue``), the
        live run takes it into its next model call, or once it has answered: MDA's
        steering takes a queued run the same principal started. One it doesn't take,
        such as a teammate's on a channel's thread, runs next on its own.
        """
        if offloading:
            raise HTTPException(409, "offloading requires an idle conversation")
        # A follow-up is attributed to a person, which a machine has none of; it retries
        # instead.
        if self.principal.machine:
            raise HTTPException(409, "thread is already running")
        # One the live run could never take waits for a run of its own.
        takes = not enqueue and await self._live_run_takes(metadata)
        built = await self._build(message, None, metadata, creating=False)
        built.follow_up = "steer" if takes else "wait"
        # Only its sender may withdraw it (``proxy_dashboard_thread_run_cancel``).
        built.metadata[QUEUED_BY_KEY] = self.login
        from openswe.threads.store import with_post_run_metadata

        recent_ids = ThreadHistory.with_message_id(metadata, built.message_id)
        with with_post_run_metadata(
            (lambda _rid: {ThreadHistory.RECENT_IDS_KEY: recent_ids})
            if recent_ids is not None
            else None
        ):
            run_id = await self._deliver(built, None, sender=await self._sender())
        if chats_beside_plugin(metadata):
            user = await User.for_person(ThreadIdentity(self.login).person)
            if user:
                await PluginChat.deliver_input(self.thread_id, user.id, built.input)
        if not self.relayed_from:
            await _SlackWebHandoff(self.thread_id, metadata).notify()
        return SentRun(
            thread_id=self.thread_id,
            run_id=run_id,
            message_id=built.message_id,
            steered=built.takeable,
            queued=not built.takeable,
        )

    async def _build(
        self,
        message: dict[str, JsonValue],
        send_trace: DashboardSendTrace | None,
        metadata: dict[str, JsonValue],
        *,
        creating: bool,
        deferred_update: dict[str, JsonValue] | None = None,
    ) -> StartRequest:
        """The run built for whoever sent the message, with what times the send."""
        try:
            with send_trace.stage("build_run") if send_trace is not None else nullcontext():
                if self.principal.machine:
                    enriched = await _enrich_system_run_start_command(
                        self.thread_id,
                        self.principal,
                        message,
                        metadata=metadata,
                        creating=creating,
                    )
                else:
                    enriched = await _enrich_run_start_command(
                        self.thread_id,
                        self.login,
                        message,
                        metadata=metadata,
                        creating=creating,
                        email=self.email,
                        relayed_origin=self.relayed_origin,
                        tenant_id=self.principal.tenant_id,
                        deferred_update=deferred_update,
                    )
        except BaseException as exc:
            if send_trace is not None:
                send_trace.fail(f"The run could not be built ({type(exc).__name__})")
            raise
        built = self.request.built_from(enriched)
        # The run's completion times the send from these (``DashboardRunTimeline``).
        built.metadata[DashboardRunTimeline.RECEIVED_AT_KEY] = self.received_at_ms
        built.metadata[DashboardRunTimeline.CLIENT_KEY] = self.client.value
        if self.submitted_at_ms is not None:
            built.metadata[DashboardRunTimeline.SUBMITTED_AT_KEY] = self.submitted_at_ms
        if send_trace is not None:
            invocation_id = built.metadata.get("invocation_id")
            await send_trace.adopt(
                thread_id=self.thread_id,
                invocation_id=invocation_id if isinstance(invocation_id, str) else None,
            )
            built.metadata.update(send_trace.run_metadata())
        return built

    async def _deliver(
        self, built: StartRequest, send_trace: DashboardSendTrace | None, *, sender: str | None
    ) -> str:
        try:
            with send_trace.stage("start_run") if send_trace is not None else nullcontext():
                return await THREADS.start_run(
                    self.thread_id,
                    built,
                    user_id=sender,
                    trace_headers=send_trace.headers() if send_trace is not None else None,
                )
        except RunRefused:
            raise
        except SandboxDeletedError as exc:
            raise RunRefused(410, SANDBOX_DELETED) from exc
        except Exception as exc:
            logger.exception(
                "Delivering a thread command failed",
                extra={
                    "thread_id": self.thread_id,
                    "command_method": "run.start",
                    "error_type": type(exc).__name__,
                },
            )
            raise RunRefused(
                500,
                "No connection was available to start the message. Try sending it again."
                if isinstance(exc, (httpx.PoolTimeout, httpx2.PoolTimeout))
                else "the command could not be delivered",
            ) from exc

    async def _queue_if_thread_turned_busy(self) -> SentRun | None:
        """Send a start that a run begun after the busy check made MDA refuse as a
        follow-up of that run, such as a queued one that started as the live one ended."""
        try:
            # The run that made it busy is another request's, unseen by this one's shared reads.
            thread = await THREADS.get(self.thread_id, fresh=True)
        except Exception:
            logger.warning(
                "Could not re-read a thread after a refused start",
                exc_info=True,
                extra={"start": {"thread_id": self.thread_id}},
            )
            return None
        if thread is None or thread.status != "busy":
            return None
        return await self._follow_up(
            self.request.as_command(relayed_from=self.relayed_from),
            dict(thread.metadata),
            enqueue=self.request.multitask_strategy == "enqueue",
            offloading=False,
        )


async def _sender_user_id(principal: Principal, login: str) -> str | None:
    """The Open SWE user a person's own command acts as, on a thread whose runs act as
    a person: a channel's thread, or one scoped to a tenant (``MdaRuntime.write_for``).

    The one ``_run_user_metadata`` attributes the person's dashboard runs to, so a
    follow-up has the principal their channel runs have. ``None`` for a machine, which
    is no person. An agent's relayed message is not the person's own, so its caller
    asks for none.
    """
    if principal.machine:
        return None
    user = await ThreadIdentity(login).user()
    return None if user is None else str(user.id)


async def proxy_dashboard_thread_history(
    thread_id: str,
    login: str,
    body: bytes,
    *,
    email: str | None = None,
    content_type: str = "application/json",
    timings: dict[str, float] | None = None,
) -> tuple[int, bytes, str | None]:
    record = timings if timings is not None else {}
    require_json_content_type(content_type)
    with phase(record, "thread_get"):
        thread = await _readable_thread(thread_id, login=login, email=email)
    try:
        payload = json.loads(body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(400, "history body must be a JSON object") from exc
    if not isinstance(payload, dict):
        raise HTTPException(400, "history body must be a JSON object")
    limit = payload.get("limit", _DISCOVERY_HISTORY_LIMIT)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise HTTPException(400, "history limit must be a positive integer")
    if not any(payload.get(key) for key in ("before", "checkpoint", "metadata")):
        payload["limit"] = min(limit, _DISCOVERY_HISTORY_LIMIT)
    with phase(record, "history"):
        if thread.runtime == "mda":
            mda = RUNTIMES.mda_runtime_for(thread.metadata)
            if channel_of(thread.metadata) is None:
                # The channel created its threads there; the backend's own may need it.
                await mda.ensure_remote_thread(thread_id)
            async with mda.read_http as client:
                # MDA's read pool never times a read out, so this one gives up as the loopback did.
                response = await client.post(
                    f"/threads/{thread_id}/history", json=payload, timeout=_PROXY_REQUEST_TIMEOUT
                )
        else:
            url = f"{langgraph_url().rstrip('/')}/threads/{thread_id}/history"
            headers = langgraph_proxy_headers(content_type=content_type)
            async with httpx2.AsyncClient(
                transport=pooled_transport(), timeout=_PROXY_REQUEST_TIMEOUT
            ) as client:
                response = await client.post(url, json=payload, headers=headers)
    media_type = response.headers.get("content-type")
    return response.status_code, response.content, media_type


async def proxy_dashboard_thread_run_cancel(
    thread_id: str,
    run_id: str,
    login: str,
    *,
    wait: str = "0",
    action: str = "interrupt",
    reason: str | None = None,
    email: str | None = None,
    pending_only: bool = False,
) -> tuple[int, bytes, str | None]:
    """Cancel a run; ``pending_only`` withdraws a queued follow-up only while it has not started."""
    metadata = await _authorized_thread_metadata(thread_id, login, email=email)
    await _assert_thread_postable(metadata, login, email)
    try:
        run = await langgraph_client().runs.get(thread_id, run_id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(404, "run not found") from exc
    queued_by = (run.get("metadata") or {}).get(QUEUED_BY_KEY)
    if isinstance(queued_by, str) and login not in {queued_by, metadata.get("owner_login")}:
        raise HTTPException(403, "only its sender can withdraw a queued follow-up")
    if pending_only and run.get("status") != "pending":
        raise HTTPException(409, "the queued follow-up has already started")
    url = f"{langgraph_url().rstrip('/')}/threads/{thread_id}/runs/{run_id}/cancel"
    headers = langgraph_proxy_headers()
    async with httpx2.AsyncClient(
        transport=pooled_transport(), timeout=_PROXY_REQUEST_TIMEOUT
    ) as client:
        response = await client.post(
            url,
            headers=headers,
            params={
                "wait": wait,
                "action": action,
                **({"reason": reason} if reason is not None else {}),
            },
        )
    if response.status_code in {200, 202, 204}:
        # Cancelling a queued run leaves the live one untouched, so the thread
        # only reads as interrupted when nothing else is still running.
        try:
            still_running = [
                run
                for run in await langgraph_client().runs.list(thread_id, status="running", limit=5)
                if run.get("run_id") != run_id
            ]
            if not still_running:
                await langgraph_client().threads.update(
                    thread_id=thread_id,
                    metadata={
                        "latest_run_status": "interrupted",
                        "updated_at_ms": _now_ms(),
                    },
                )
        except Exception:
            logger.debug(
                "Could not update thread metadata after run cancel for %s",
                thread_id,
                exc_info=True,
            )
    media_type = response.headers.get("content-type")
    return response.status_code, response.content, media_type
