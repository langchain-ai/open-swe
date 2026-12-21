"""Serve the Agent Server's thread API from the PostgreSQL thread index.

``ThreadRouter`` sits in front of the core ``/threads`` and ``/runs`` routes, so
the backend's calls (including its in-process SDK) do not use the native
conversation routes:

- Creating, reading, updating, deleting, searching and counting threads is
  answered from the index; each change is copied, in the background, to the
  runtime the thread runs on, so its runs and traces see it.
- A new thread is created on Managed Deep Agents (``mda``) only; this deployment's
  Agent Server never gets a copy, and refuses every create
  (``openswe.threads.local_writes``). State, history, runs and streams go only
  to MDA. Pre-MDA records are kept for successor routing but are no longer
  served. The v3 protocol's ``/commands`` is refused for every thread. A run
  started on MDA marks the thread busy; the webhook and reconcile job settle it.
- Reads reach MDA as LangSmith Studio's, which may read every thread; writes stay
  scoped to the threads the backend owns. A thread an MDA channel owns (its index
  metadata names the ``channel``) stays its conversation's: a run, an answer to an
  interrupt or a cancel there reaches MDA as the backend acting in that conversation,
  through MDA's trusted-backend ingress, so a conversation started in Slack, Linear
  or GitHub continues here on the same thread. A copy or a cron there is refused
  with 409, as is every write without the secret it takes. A thread MDA scopes to a
  tenant is written through the same ingress, naming its tenant and, for a run, the
  person it acts as.
- A thread the index does not know yet is looked up by metadata on the Agent
  Server. Only MDA threads are served from the index.
"""

import asyncio
import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Final, Literal
from urllib.parse import parse_qs

import httpx2
from langgraph_sdk.errors import NotFoundError
from pydantic import JsonValue, TypeAdapter, ValidationError
from starlette.datastructures import Headers
from starlette.routing import get_route_path
from starlette.types import ASGIApp, Receive, Scope, Send

from openswe.agent_api.asgi import (
    NotFoundHeld,
    StatusRecorder,
    forward,
    json_body,
    read_body,
    send_json,
)
from openswe.agent_api.client import (
    MDA_RUNTIME,
    RUNTIME_METADATA_KEY,
    mda_graph_for,
)
from openswe.agent_api.connections import ACTING_USER_KEY, SENDER_USER_KEY, acting_user
from openswe.api.agent_server_auth import backend_call
from openswe.dispatch import CHANNEL_METADATA_KEY, channel_of
from openswe.sandboxes.errors import SandboxDeletedError
from openswe.threads import index
from openswe.threads.index import (
    MDA_DEPLOYMENT_KEY,
    MDA_TENANT_KEY,
    IndexedThread,
    SandboxAlreadyBoundError,
    ThreadExistsError,
    ThreadSearch,
)
from openswe.threads.runtimes import (
    LOCAL_HEADER,
    RUNTIMES,
    ChannelThreadError,
    ChannelWrite,
    MdaRuntime,
    now_ms,
)
from openswe.threads.start_request import RunRefused
from openswe.threads.store import (
    RETIRED,
    SANDBOX_DELETED,
    THREADS,
    channel_write_refusal,
    for_mda,
)
from openswe.threads.succession import RUN_KEYS

logger = logging.getLogger(__name__)

_object = TypeAdapter(dict[str, JsonValue])

_THREADS: Final = re.compile(r"^/threads/?$")
_SEARCH: Final = re.compile(r"^/threads/search$")
_COUNT: Final = re.compile(r"^/threads/count$")
_THREAD: Final = re.compile(r"^/threads/(?P<thread_id>[0-9a-fA-F-]{36})(?P<rest>/.*)?$")
_CANCEL_MANY: Final = re.compile(r"^/runs/cancel$")
_RUN_IDS: Final = TypeAdapter(list[str])
_CREATE_RUN: Final = re.compile(r"^/runs(?:/stream|/wait)?$")
_CANCEL_RUN: Final = re.compile(r"^/runs/[^/]+/cancel$")
_CREATE_CRON: Final = "/runs/crons"


def _routed(scope: Scope) -> bool:
    path: str = scope["path"]
    if _THREAD.match(path):
        return True
    if scope["method"] != "POST":
        return False
    return bool(
        _THREADS.match(path)
        or _SEARCH.match(path)
        or _COUNT.match(path)
        or _CANCEL_MANY.match(path)
    )


def _started(
    mda: MdaRuntime, thread_id: str, starting_ms: int
) -> Callable[[Headers], Awaitable[None]]:
    """Mark the thread busy once MDA has its run, and stop the run if the thread was meanwhile."""

    async def started(headers: Headers) -> None:
        await index.set_status(thread_id, "busy")
        # MDA names the run it made as ``/threads/{thread_id}/runs/{run_id}``.
        if location := headers.get("content-location"):
            await mda.interrupt_if_stopped(
                thread_id, location.rsplit("/", 1)[-1], starting_ms=starting_ms
            )

    return started


# Thread routes that read though they are POSTs.
_POST_READS: Final = frozenset({"/history", "/state/checkpoint"})
# Reads held open until a run ends or the caller leaves.
_HELD_READS: Final = re.compile(r"^/(?:stream|runs/[^/]+/(?:join|stream))$")


async def adopt_channel_run(
    thread_id: str, channel: str, *, metadata: Mapping[str, JsonValue] | None = None
) -> None:
    """Index an MDA channel's thread for the run the channel is about to start on it.

    Call it before the thread's metadata is written. The channel creates the thread
    on MDA as its conversation's own when it starts the run, so the backend only
    indexes it, and never creates it there, as it does a new thread of its own; it
    marks it the channel's, so it stays read-only here. Mark it busy
    with :func:`channel_run_starting` once the run is ready. ``metadata`` is what a
    new thread starts with until its metadata is written, such as its visibility.
    """
    from openswe.tasks.schemas import ThreadMetadata

    thread = await index.get(thread_id)
    if thread is None:
        metadata = await ThreadMetadata.for_new_thread(metadata or {})
        await index.create(
            thread_id,
            runtime="mda",
            metadata={
                **(metadata or {}),
                RUNTIME_METADATA_KEY: MDA_RUNTIME,
                CHANNEL_METADATA_KEY: channel,
            },
            if_exists="do_nothing",
        )
    elif channel_of(thread.metadata) != channel:
        await index.update(thread_id, {CHANNEL_METADATA_KEY: channel})


async def channel_run_starting(thread_id: str) -> None:
    """Busy once the channel's run is ready to start, so the dashboard shows it.

    Last, so a run that fails to come together never leaves the thread busy. Its
    run-complete webhook settles it, or the reconcile job.
    """
    await index.set_status(thread_id, "busy")


# The run metadata keys MDA takes in a channel endpoint's answer, and among them the ones
# it keeps for itself, the Agent Server and LangSmith. Its ``normalize_run_input`` refuses
# an answer with any other key; these mirror its ``_METADATA_KEY`` and
# ``_RESERVED_METADATA_KEY``.
_CHANNEL_METADATA_KEY: Final = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
_CHANNEL_RESERVED_METADATA_KEY: Final = re.compile(
    r"(mda_|langgraph_|ls_).*|assistant_id|graph_id|run_id|run_attempt|thread_id|session_id"
    r"|conversation_id|user_id|owner|checkpoint_id|checkpoint_ns|constructor|prototype",
    re.IGNORECASE,
)


def channel_run_metadata(metadata: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    """A run's metadata as a channel endpoint answers MDA with it: only the keys MDA takes.

    MDA refuses an answer that sets one of its own keys, or one it can't name, and
    starts nothing. It records who the run is from itself; the attribution the run's
    hooks read, and whom it acts as, ride in its run token.
    """
    return {
        key: value
        for key, value in metadata.items()
        if _CHANNEL_METADATA_KEY.fullmatch(key)
        and not _CHANNEL_RESERVED_METADATA_KEY.fullmatch(key)
        and key not in (ACTING_USER_KEY, SENDER_USER_KEY)
    }


def _reads(method: str, rest: str) -> bool:
    """Whether a call to a thread's runtime only reads it."""
    if method in {"GET", "HEAD"}:
        return True
    if method != "POST":
        return False
    return rest in _POST_READS


def _stops_run(method: str, path: str, rest: str) -> bool:
    """Whether a write stops a thread's runs, the one write besides a run the backend makes
    in a channel's conversation."""
    return method == "POST" and bool(_CANCEL_MANY.match(path) or _CANCEL_RUN.match(rest))


async def _refuse_channel_write(send: Send, thread: IndexedThread) -> bool:
    """Refuse a write to a thread an MDA channel owns; ``False`` when the thread is not one."""
    refusal = channel_write_refusal(thread)
    if refusal is None:
        return False
    await send_json(send, 409, {"detail": refusal})
    return True


async def _write(
    send: Send, thread: IndexedThread, *, user_id: str | None = None
) -> ChannelWrite | None:
    """Who a write on ``thread`` is from (:meth:`MdaRuntime.write_for`) for ``user_id``,
    or ``None`` once the write was refused because that can't be had."""
    try:
        return await RUNTIMES.mda_runtime_for(thread.metadata).write_for(
            thread.thread_id, thread.metadata, user_id=user_id
        )
    except ChannelThreadError, httpx2.HTTPError:
        logger.warning(
            "Can't write a thread on MDA", extra={"thread_id": thread.thread_id}, exc_info=True
        )
        if not await _refuse_channel_write(send, thread):
            await send_json(send, 503, {"detail": "The thread can't be written on MDA"})
        return None


async def _refuse_local(send: Send) -> None:
    await send_json(send, 410, {"detail": RETIRED})


async def _not_found(send: Send, thread_id: str) -> None:
    await send_json(send, 404, {"detail": f"Thread {thread_id} not found"})


async def _ensure_remote_thread(send: Send, mda: MdaRuntime, thread_id: str) -> bool:
    """Make sure MDA has the thread; ``False`` once it answered 404 for one it won't make."""
    try:
        await mda.ensure_remote_thread(thread_id)
    except NotFoundError:
        await _not_found(send, thread_id)
        return False
    return True


class ThreadRouter:
    """ASGI middleware answering thread calls from the index and routing runs by runtime."""

    def __init__(self, app: ASGIApp) -> None:
        from langgraph_api.auth.middleware import auth_middleware

        self.app = app
        # The Agent Server authenticates at its own routes, behind app middleware
        # like this one, so requests handled here pass the same check first.
        self._authenticated: ASGIApp = auth_middleware.cls(
            self._route, *auth_middleware.args, **auth_middleware.kwargs
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        path = get_route_path(scope)
        thread_api = path == "/threads" or path.startswith("/threads/")
        if scope["type"] == "websocket":
            if thread_api or path.startswith("/runs/"):
                await send({"type": "websocket.close", "code": 1008})
            else:
                await self.app(scope, receive, send)
            return
        root_path = scope.get("root_path", "")
        match = _THREAD.fullmatch(path)
        if (
            Headers(scope=scope).get(LOCAL_HEADER)
            and (root_path == "/noauth" or root_path.startswith("/noauth/"))
            and (
                (path == "/threads/search" and scope["method"] == "POST")
                or (match is not None and match["rest"] is None and scope["method"] == "DELETE")
            )
        ):
            await self.app(scope, receive, send)
            return
        routed = dict(scope, path=path)
        if _routed(routed):
            await self._authenticated(routed, receive, send)
        elif thread_api or (path.startswith("/runs/") and path.rstrip("/").endswith("/protocol")):
            await send_json(send, 404, {"detail": "Not found"})
        else:
            await self.app(scope, receive, send)

    async def _route(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not backend_call(scope):
            await send_json(send, 403, {"detail": "Use the dashboard API to access threads"})
            return
        path: str = scope["path"]
        method: str = scope["method"]
        body = await read_body(receive)
        if _SEARCH.match(path):
            await self._search(scope, send, body, count=False)
        elif _COUNT.match(path):
            await self._search(scope, send, body, count=True)
        elif _THREADS.match(path):
            await self._create(send, body)
        elif _CANCEL_MANY.match(path):
            await self._cancel_many(scope, send, body)
        elif (match := _THREAD.match(path)) is not None:
            thread_id, rest = match["thread_id"], match["rest"] or ""
            if rest in {"", "/"}:
                await self._thread_itself(send, body, thread_id, method)
            elif method == "POST" and (_CREATE_RUN.match(rest) or rest == _CREATE_CRON):
                await self._create_run(scope, send, body, thread_id, cron=rest == _CREATE_CRON)
            elif method == "POST" and rest == "/commands":
                # The v3 protocol's commands, which no backend code sends: refused, not
                # forwarded to MDA's.
                await send_json(
                    send, 404, {"detail": f"Start runs with POST /threads/{thread_id}/runs"}
                )
            elif method == "POST" and rest == "/copy":
                await self._copy(send, thread_id)
            else:
                await self._to_runtime(scope, send, body, thread_id)

    async def _create(self, send: Send, body: bytes) -> None:
        payload = json_body(body)
        if payload is None:
            await send_json(send, 422, {"detail": "The body must be a JSON object"})
            return
        given_id = payload.get("thread_id")
        thread_id = given_id if isinstance(given_id, str) and given_id else str(uuid.uuid4())
        given_metadata = payload.get("metadata")
        metadata = given_metadata if isinstance(given_metadata, dict) else {}
        if_exists: Literal["raise", "do_nothing"] = (
            "do_nothing" if payload.get("if_exists") == "do_nothing" else "raise"
        )
        try:
            thread = await self._index_new(thread_id, metadata, if_exists=if_exists)
        except ThreadExistsError:
            await send_json(send, 409, {"detail": f"Thread {thread_id} already exists"})
            return
        except SandboxAlreadyBoundError as exc:
            await send_json(
                send, 409, {"detail": f"Sandbox {exc} is already bound to another thread"}
            )
            return
        except ChannelThreadError:
            logger.warning(
                "Can't create a thread on MDA", extra={"thread_id": thread_id}, exc_info=True
            )
            await send_json(send, 503, {"detail": "The thread can't be created on MDA"})
            return
        if thread.runtime == "local":
            await _refuse_local(send)
            return
        await send_json(send, 200, thread.as_langgraph())

    async def _index_new(
        self,
        thread_id: str,
        metadata: Mapping[str, JsonValue],
        *,
        if_exists: Literal["raise", "do_nothing"],
    ) -> IndexedThread:
        from openswe.tasks.schemas import ThreadMetadata

        if if_exists == "do_nothing" and (known := await THREADS.get(thread_id)) is not None:
            return known
        metadata = await MdaRuntime.new_thread_metadata(
            await ThreadMetadata.for_new_thread(metadata)
        )
        thread = await index.create(
            thread_id,
            runtime="mda",
            metadata={**metadata, RUNTIME_METADATA_KEY: MDA_RUNTIME},
            if_exists=if_exists,
        )
        if thread.runtime == "mda" and channel_of(thread.metadata) is None:
            await RUNTIMES.mda_for(thread.metadata).create(thread_id, for_mda(thread.metadata))
        return thread

    async def _thread_itself(self, send: Send, body: bytes, thread_id: str, method: str) -> None:
        thread = await THREADS.get(thread_id)
        if thread is None:
            await _not_found(send, thread_id)
            return
        if thread.runtime == "local":
            await _refuse_local(send)
            return
        if method == "GET":
            await send_json(send, 200, thread.as_langgraph())
        elif method == "PATCH":
            payload = json_body(body) or {}
            metadata = payload.get("metadata")
            updated = await THREADS.update(
                thread_id, metadata if isinstance(metadata, dict) else {}
            )
            if updated is None:
                await _not_found(send, thread_id)
                return
            await send_json(send, 200, updated.as_langgraph())
        elif method == "DELETE":
            await THREADS.delete(thread)
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})
        else:
            await send_json(send, 405, {"detail": "Method not allowed"})

    async def _search(self, scope: Scope, send: Send, body: bytes, *, count: bool) -> None:
        # The SDK sends only the Agent Server's fields in the body, so ``text`` rides the URL.
        text = parse_qs(scope["query_string"].decode()).get("text", [None])[-1]
        try:
            query = ThreadSearch.model_validate(
                {**(json_body(body) or {}), "text": text, "runtime": "mda"}
            )
        except ValidationError as exc:
            await send_json(send, 422, {"detail": str(exc)})
            return
        if count:
            await send_json(send, 200, await query.count())
            return
        await send_json(
            send, 200, [thread.as_langgraph(query.select) for thread in await query.run()]
        )

    async def _create_run(
        self,
        scope: Scope,
        send: Send,
        body: bytes,
        thread_id: str,
        *,
        cron: bool,
    ) -> None:
        starting_ms = now_ms()
        payload = json_body(body)
        if payload is None:
            await send_json(send, 422, {"detail": "The body must be a JSON object"})
            return
        thread = await THREADS.get(thread_id)
        if thread is None:
            if payload.get("if_not_exists") != "create":
                await _not_found(send, thread_id)
                return
            thread = await self._index_new(thread_id, {}, if_exists="do_nothing")
        # A cron is the backend's own schedule; a channel's conversation has none.
        if cron and await _refuse_channel_write(send, thread):
            return
        if thread.runtime == "local":
            await _refuse_local(send)
            return
        if thread.on_a_mac:
            try:
                thread = await THREADS.move_off_mac(thread)
            except RunRefused as refused:
                await send_json(send, refused.status_code, {"detail": refused.detail})
                return
        # The person the run acts as, which only the backend writes, for a run that
        # person started (``dispatch.prepare_durable_run``); never whom it is attributed
        # to. A run that acts as no one is the channel's, or the backend's, own.
        raw_metadata = payload.get("metadata")
        run_metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
        write = await _write(send, thread, user_id=acting_user(run_metadata))
        if write is None:
            return
        payload["metadata"] = write.acting(run_metadata)
        mda = RUNTIMES.mda_runtime_for(thread.metadata)
        # Busy before the answer reaches the caller, so a run that ends at once
        # is not marked busy after its run-complete webhook settled it.
        recorder = StatusRecorder(
            send, on_success=None if cron else _started(mda, thread_id, starting_ms)
        )
        if cron:
            if not await _ensure_remote_thread(send, mda, thread_id):
                return
        else:
            # The index answered whether the thread exists; MDA makes its own copy if
            # it has none, as when it never got one or swept it, in the same call.
            payload["if_not_exists"] = "create"
        try:
            rewritten = await THREADS.run_payload(
                thread_id,
                payload,
                thread_metadata=thread.metadata,
                graph_id=mda_graph_for(thread.metadata),
            )
        except SandboxDeletedError:
            await send_json(send, 410, {"detail": SANDBOX_DELETED})
            return
        except RunRefused as refused:
            await send_json(send, refused.status_code, {"detail": refused.detail})
            return
        except PermissionError as exc:
            await send_json(send, 403, {"detail": str(exc)})
            return
        try:
            rewritten = await mda.fit_run(thread_id, rewritten, thread_metadata=thread.metadata)
        except NotFoundError:
            await _not_found(send, thread_id)
            return
        async with mda.http as client:
            await forward(
                client, scope, recorder, json.dumps(rewritten).encode(), headers=write.headers
            )

    async def _copy(self, send: Send, thread_id: str) -> None:
        """Copy a thread on its runtime, and index the copy as the source is."""
        thread = await THREADS.get(thread_id)
        if thread is None:
            await _not_found(send, thread_id)
            return
        if await _refuse_channel_write(send, thread):
            return
        if thread.runtime == "local":
            await _refuse_local(send)
            return
        if thread.metadata.get("sandbox_owner") == "external":
            await send_json(
                send, 409, {"detail": "Threads attached to an external sandbox cannot be copied"}
            )
            return
        made = await RUNTIMES.mda_for(thread.metadata).copy(thread_id)
        copy_id = made.get("thread_id")
        if not isinstance(copy_id, str):
            raise RuntimeError("The runtime's thread copy returned no thread id")
        made_metadata = made.get("metadata")
        raw = dict(made_metadata) if isinstance(made_metadata, dict) else dict(thread.metadata)
        metadata = {
            key: value
            for key, value in raw.items()
            if key not in RUN_KEYS and key not in {MDA_TENANT_KEY, MDA_DEPLOYMENT_KEY}
        }
        # MDA made the copy in the source's tenant, through the source's write, on the
        # source's deployment.
        if (tenant := thread.metadata.get(MDA_TENANT_KEY)) is not None:
            metadata[MDA_TENANT_KEY] = tenant
        if (deployment := thread.metadata.get(MDA_DEPLOYMENT_KEY)) is not None:
            metadata[MDA_DEPLOYMENT_KEY] = deployment
        copied = await index.create(
            copy_id, runtime=thread.runtime, metadata=metadata, if_exists="do_nothing"
        )
        await send_json(send, 200, copied.as_langgraph())

    async def _to_runtime(self, scope: Scope, send: Send, body: bytes, thread_id: str) -> None:
        thread = await THREADS.get(thread_id)
        if thread is not None and thread.runtime == "mda":
            match = _THREAD.match(scope["path"])
            rest = (match["rest"] or "") if match else ""
            reads = _reads(scope["method"], rest)
            if reads:
                write: ChannelWrite | None = ChannelWrite()
            elif not _stops_run(scope["method"], scope["path"], rest) and (
                await _refuse_channel_write(send, thread)
            ):
                return
            else:
                write = await _write(send, thread)
            if write is None:
                return
            mda = RUNTIMES.mda_runtime_for(thread.metadata)
            # The channel created its threads there; the backend's own may need it, but a
            # read asks MDA to make it only once MDA has answered that it lacks it.
            made_by_backend = channel_of(thread.metadata) is None
            if (
                not reads
                and made_by_backend
                and not await _ensure_remote_thread(send, mda, thread_id)
            ):
                return
            if not reads:
                http = mda.http
            elif _HELD_READS.match(rest):
                http = mda.stream_http
            else:
                http = mda.read_http
            async with http:
                if reads and made_by_backend:
                    held = NotFoundHeld(send)
                    await forward(http, scope, held, body, headers=write.headers)
                    if not held.not_found:
                        return
                    # MDA may have swept a thread this process remembers making there.
                    mda.forget_thread(thread_id)
                    if not await _ensure_remote_thread(send, mda, thread_id):
                        return
                await forward(http, scope, send, body, headers=write.headers)
            return
        if thread is None:
            await _not_found(send, thread_id)
        else:
            await _refuse_local(send)

    async def _cancel_many(self, scope: Scope, send: Send, body: bytes) -> None:
        payload = json_body(body) or {}
        thread_id = payload.get("thread_id")
        if not isinstance(thread_id, str):
            await send_json(send, 422, {"detail": "A thread_id is required"})
            return
        try:
            run_ids: list[str] | None = _RUN_IDS.validate_python(payload.get("run_ids"))
        except ValidationError:
            run_ids = None
        thread = await THREADS.get(thread_id)
        if (
            thread is None
            or thread.runtime != "mda"
            or payload.get("action", "interrupt") != "interrupt"
            or run_ids is None
        ):
            await self._to_runtime(scope, send, body, thread_id)
            return
        # A sandbox deployment has no bulk cancel, so every MDA deployment is asked per run.
        mda = RUNTIMES.mda_runtime_for(thread.metadata)
        cancelled = await asyncio.gather(*(mda.cancel(thread_id, run_id) for run_id in run_ids))
        if not all(cancelled):
            await send_json(send, 502, {"detail": "MDA did not cancel every run"})
            return
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})
