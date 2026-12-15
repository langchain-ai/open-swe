"""Threads as the backend reads and changes them: the PostgreSQL index and its runtimes.

The index answers every thread read; the runtime a thread runs on holds a copy of
its metadata for its runs and traces, and runs its state and commands. Backend
code calls this directly; the thread router serves the Agent Server's thread API
from it for every other client. A thread an MDA channel owns is read there as
LangSmith Studio reads it, and changed only as the backend acting in its
conversation: its metadata stays in the index, and a command that adds to it
reaches MDA through MDA's trusted-backend ingress.
"""

import asyncio
import base64
import json
import logging
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, MutableMapping, Sequence
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Final, Literal, NamedTuple

import httpx
import httpx2
from pydantic import JsonValue, TypeAdapter
from sqlalchemy.ext.asyncio import AsyncConnection

from openswe.agent_api.client import (
    MDA_GRAPH_ID,
    MDA_RUNTIME,
    RUNTIME_METADATA_KEY,
    mda_graph_for,
)
from openswe.database.postgres import transaction
from openswe.dispatch import channel_of
from openswe.sandboxes.this_mac import MacSandbox
from openswe.tasks.store import sidebar_memberships
from openswe.threads import index
from openswe.threads.attachments import InlineImage, ThreadAttachments
from openswe.threads.index import MDA_DEPLOYMENT_KEY, MDA_TENANT_KEY, IndexedThread, ThreadStatus
from openswe.threads.runtimes import (
    MDA_BLOB_CONNECTIONS,
    RUNTIMES,
    ChannelThreadError,
    ChannelWrite,
    MdaRun,
    MdaRuntime,
    now_ms,
)
from openswe.threads.start_request import RunRefused, StartRequest
from openswe.trace_metadata import TRACE_PROJECT_KEY
from openswe.utils.startup_trace import apm_span
from openswe.utils.thread_pr_state import agent_thread_pr_state_lock
from openswe.utils.timing import phase

logger = logging.getLogger(__name__)

# How long a trace link reuses a thread's trace project, as its latest run recorded it.
# Links may trail a routing change by this long; in exchange the dashboard thread list stops
# asking the runtime for every thread's latest run on every load.
_TRACE_PROJECT_TTL_SECONDS: Final = 300.0
_TRACE_PROJECT_CACHE_SIZE: Final = 10_000

BLOB_REF_KEY: Final = "deepagents_blob"
"""Where an image block MDA moved out of thread state keeps its digest: under the block's
``extras``, or on the block itself for stubs deepagents wrote before 0.7.45."""

_object = TypeAdapter(dict[str, JsonValue])
# Commands that add to a thread rather than read or stop it.
POSTING_COMMANDS: Final = frozenset({"run.start", "input.respond", "input.inject", "state.fork"})
# Protocol v2 commands that only watch a thread; ``run.start`` and ``input.respond`` act.
READ_COMMANDS: Final = frozenset(
    {
        "agent.getTree",
        "subscription.subscribe",
        "subscription.unsubscribe",
        "subscription.reconnect",
    }
)
READ_ONLY: Final = (
    "This thread predates Managed Deep Agents and is read-only. Start a new thread to continue."
)
MAC_THREAD: Final = (
    "This Mac threads are no longer supported. Start a new cloud thread to continue."
)
SANDBOX_DELETED: Final = (
    "This thread's sandbox was deleted, so it can't run again. Start a new thread to continue."
)
# What a provider has the model's next call send back verbatim, by the content block that
# carries it: OpenAI's encrypted reasoning, Anthropic's thinking signature and redacted
# thinking. Each sits on the block as the provider returned it, or under the ``extras`` of
# LangChain's standard ``reasoning`` block.
_REPLAY_ONLY: Final[Mapping[str, tuple[str, ...]]] = {
    "reasoning": ("encrypted_content", "signature"),
    "thinking": ("signature",),
    "redacted_thinking": ("data",),
}


# Index-only bookkeeping fields MDA never reads from its copy of thread metadata.
_BACKEND_ONLY_MDA_KEYS: Final[frozenset[str]] = frozenset(
    {
        MDA_TENANT_KEY,
        MDA_DEPLOYMENT_KEY,
        "relayed_thread",
        "user_mount_scope",
        "user_files_owner",
        "agent_settings",
        "dashboard_started_runs",
        "final_message",
        "final_message_at",
        "injected_dynamic_context_hashes",
        "latest_run_id",
        "latest_run_status",
        "recent_message_ids",
        "sandbox_federated_rules",
        "updated_at_ms",
    }
)


@dataclass
class PostRunMetadata:
    """Metadata merged into ``index.set_status(..., 'busy')``, tracking whether the write landed."""

    build: Callable[[str], Mapping[str, JsonValue]]
    applied: bool = False


_POST_RUN_METADATA: ContextVar[PostRunMetadata | None] = ContextVar(
    "post_run_metadata", default=None
)


@contextmanager
def with_post_run_metadata(
    builder: Callable[[str], Mapping[str, JsonValue]] | None,
) -> Iterator[PostRunMetadata | None]:
    """Attach metadata merged into ``index.set_status(..., 'busy')`` when a run starts."""
    state = PostRunMetadata(builder) if builder is not None else None
    token = _POST_RUN_METADATA.set(state)
    try:
        yield state
    finally:
        _POST_RUN_METADATA.reset(token)


def for_mda(metadata: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    """Metadata as MDA keeps it: there every Open SWE graph is ``open-swe``, and the
    thread's tenant is MDA's own ``ls_mda_tenant_id``."""
    copied = {key: value for key, value in metadata.items() if key not in _BACKEND_ONLY_MDA_KEYS}
    if "graph_id" in copied:
        copied["graph_id"] = MDA_GRAPH_ID
    return copied


def channel_write_refusal(thread: IndexedThread) -> str | None:
    """Why a write to ``thread`` is refused, or ``None`` when no MDA channel owns it."""
    channel = channel_of(thread.metadata)
    if channel is None:
        return None
    return (
        f"Thread {thread.thread_id} belongs to the {channel} channel, which starts "
        f"its runs: continue the conversation in {channel.capitalize()}."
    )


class CommandReply(NamedTuple):
    status: int
    content: bytes
    media_type: str | None

    @classmethod
    def json(cls, status: int, payload: object) -> CommandReply:
        return cls(status, json.dumps(payload).encode(), "application/json")


class _MetadataCopies:
    """Copies of thread metadata to the runtime each thread runs on, made in the background.

    Reads come from the index and a runtime's copy only feeds its traces, so a write
    answers without waiting on the runtimes; one thread's copies still land in order.
    """

    def __init__(self) -> None:
        self._latest: dict[str, asyncio.Task[None]] = {}

    def start(self, thread: IndexedThread, patch: Mapping[str, JsonValue]) -> None:
        thread_id = thread.thread_id
        task = asyncio.create_task(self._copy(self._latest.get(thread_id), thread, patch))
        self._latest[thread_id] = task
        task.add_done_callback(lambda done: self._forget(thread_id, done))

    async def settled(self, thread_id: str) -> None:
        """Wait for the copies started so far of the thread's metadata."""
        if (latest := self._latest.get(thread_id)) is not None:
            await asyncio.wait([latest])

    def _forget(self, thread_id: str, task: asyncio.Task[None]) -> None:
        if self._latest.get(thread_id) is task:
            del self._latest[thread_id]

    @staticmethod
    async def _copy(
        after: asyncio.Task[None] | None, thread: IndexedThread, patch: Mapping[str, JsonValue]
    ) -> None:
        if after is not None:
            await asyncio.wait([after])
        # A channel's thread on MDA is the channel's; the backend writes nothing there.
        if channel_of(thread.metadata) is not None:
            return
        try:
            if thread.runtime == "mda":
                await RUNTIMES.mda_for(thread.metadata).update(thread.thread_id, for_mda(patch))
            else:
                await RUNTIMES.local.update(thread.thread_id, patch)
        except Exception:
            logger.warning(
                "Copying thread metadata to its runtime failed",
                extra={"thread_id": thread.thread_id},
                exc_info=True,
            )


class ThreadStore:
    """The thread index, with each change copied to the runtimes that keep the thread."""

    def __init__(self) -> None:
        self.copies = _MetadataCopies()
        # Thread id to (expiry on the monotonic clock, trace project), oldest first.
        self._trace_projects: dict[str, tuple[float, str]] = {}

    async def search(
        self, query: index.ThreadSearch, *, conn: AsyncConnection | None = None
    ) -> list[IndexedThread]:
        return await query.run(conn=conn)

    async def get_many(self, thread_ids: Sequence[str]) -> dict[str, IndexedThread]:
        """Indexed threads by id, importing any unindexed legacy threads on first read."""
        unique = list(dict.fromkeys(thread_ids))
        if not unique:
            return {}
        found = {
            thread.thread_id: thread
            for thread in await self.search(index.ThreadSearch(ids=unique, limit=len(unique)))
        }
        missing = [thread_id for thread_id in unique if thread_id not in found]
        if missing:
            loaded = await asyncio.gather(
                *(self.get(thread_id) for thread_id in missing), return_exceptions=True
            )
            for thread_id, item in zip(missing, loaded, strict=True):
                if isinstance(item, BaseException):
                    logger.warning(
                        "Could not read thread from store",
                        exc_info=item,
                        extra={"agent_thread_id": thread_id},
                    )
                elif item is not None:
                    found[thread_id] = item
        return found

    async def get(self, thread_id: str, *, fresh: bool = False) -> IndexedThread | None:
        """The indexed thread; one only the Agent Server knows is indexed on first use.
        ``fresh`` reads past any read this request shares, to see another's writes."""
        from openswe.utils.thread_reads import cached_indexed_thread, seed_thread_read

        if not fresh and (cached := cached_indexed_thread(thread_id)) is not None:
            return cached
        indexed = await index.get(thread_id, fresh=fresh)
        if indexed is not None:
            seed_thread_read(indexed)
            return indexed
        local = await RUNTIMES.local.indexed(thread_id)
        if local is None:
            return None
        logger.warning(
            "Indexed a thread only the Agent Server knew",
            extra={
                "thread_id": thread_id,
                "thread_runtime": local.runtime,
                "thread_status": local.status,
                "thread_created_at": local.created_at.isoformat(),
                "thread_updated_at": local.updated_at.isoformat(),
                "graph_id": local.metadata.get("graph_id"),
            },
        )
        created = await index.create(
            thread_id,
            runtime=local.runtime,
            metadata=local.metadata,
            if_exists="do_nothing",
            status=local.status,
            created_at=local.created_at,
            updated_at=local.updated_at,
        )
        seed_thread_read(created)
        return created

    async def create(
        self,
        thread_id: str,
        *,
        title: str,
        metadata: Mapping[str, JsonValue],
        if_exists: Literal["raise", "do_nothing"] = "do_nothing",
        poorwill: bool = False,
    ) -> IndexedThread:
        """A titled thread of the backend's own on MDA, unless ``thread_id`` is one already,
        which keeps its metadata when ``if_exists`` is ``do_nothing``. ``poorwill`` makes it
        on the poorwill deployment, where it then stays."""
        from openswe.tasks.schemas import ThreadMetadata

        if if_exists == "do_nothing" and (known := await self.get(thread_id)) is not None:
            return known
        metadata = await MdaRuntime.new_thread_metadata(
            await ThreadMetadata.for_new_thread(metadata), poorwill=poorwill
        )
        thread = await index.create(
            thread_id,
            runtime="mda",
            metadata={**metadata, "title": title, RUNTIME_METADATA_KEY: MDA_RUNTIME},
            if_exists=if_exists,
        )
        await RUNTIMES.mda_for(thread.metadata).create(thread_id, for_mda(thread.metadata))
        return thread

    async def update(
        self,
        thread_id: str,
        metadata: Mapping[str, JsonValue],
        *,
        previous: Mapping[str, object] | None = None,
    ) -> IndexedThread | None:
        from openswe.utils.thread_reads import seed_thread_read

        updated = await index.update(thread_id, metadata)
        if updated is not None:
            seed_thread_read(updated)
            if metadata:
                if updated.runtime != "mda":
                    self.copies.start(updated, metadata)
                else:
                    mda_patch = for_mda(metadata)
                    if previous is not None:
                        mda_patch = {
                            key: value
                            for key, value in mda_patch.items()
                            if previous.get(key) != value
                        }
                    if mda_patch:
                        self.copies.start(updated, mda_patch)
        return updated

    async def run_payload(
        self,
        thread_id: str,
        payload: dict[str, JsonValue],
        *,
        thread_metadata: Mapping[str, JsonValue],
        graph_id: str,
        thread: IndexedThread | None = None,
    ) -> dict[str, JsonValue]:
        """``payload`` rewritten for the thread's MDA graph, once its metadata copies landed.

        Working out the run can write the thread's metadata, such as its settings, and
        MDA's run create waits only about a second for the thread's row a copy holds.
        """
        from openswe.utils.thread_reads import shared_thread_reads

        async with shared_thread_reads(seed=thread):
            rewritten = await RUNTIMES.mda_runtime.run_payload(
                thread_id, payload, thread_metadata=thread_metadata, graph_id=graph_id
            )
        with apm_span("start_run.copies_settled", {"thread_id": thread_id}):
            await self.copies.settled(thread_id)
        return rewritten

    async def record_started_run(
        self,
        thread_id: str,
        run_id: str,
        *,
        thread_metadata: Mapping[str, JsonValue],
        update: Mapping[str, JsonValue],
    ) -> None:
        """Record a run another service started on MDA, as :meth:`start_run` records its own.

        smith-go creates its threads on MDA directly, so the first run indexes the thread,
        from the metadata smith-go read. The index row names no ``mda_tenant``: smith-go
        writes those threads with Robin's key, and so do the metadata copies.
        """
        await index.create(
            thread_id,
            runtime="mda",
            metadata={**thread_metadata, RUNTIME_METADATA_KEY: MDA_RUNTIME},
            if_exists="do_nothing",
        )
        await self.update(thread_id, update)
        # Its completion webhook and the reconcile job settle the status, as for a run
        # the backend starts.
        await index.set_status(
            thread_id,
            "busy",
            metadata={"latest_run_id": run_id, "latest_run_status": "pending"},
        )

    async def archive_task_workers(
        self,
        coordinator_thread_id: str,
        metadata: Mapping[str, JsonValue],
        *,
        check: Callable[[str], Awaitable[object]] | None = None,
    ) -> None:
        """Apply a coordinator's archive ``metadata`` to its task workers that ``check`` allows."""
        try:
            workers = await sidebar_memberships([coordinator_thread_id], workers_of=True)
        except Exception:
            logger.exception(
                "Could not list task workers during archive",
                extra={"thread_id": coordinator_thread_id},
            )
            return
        for worker_id in workers:
            try:
                async with agent_thread_pr_state_lock(worker_id):
                    if check is not None:
                        await check(worker_id)
                    await self.update(worker_id, metadata)
            except Exception:
                logger.exception(
                    "Could not archive task worker",
                    extra={"thread_id": worker_id, "coordinator_thread_id": coordinator_thread_id},
                )

    async def unarchive(self, thread_id: str) -> None:
        """Bring back an archived thread, since something in it is now unread."""
        async with agent_thread_pr_state_lock(thread_id):
            thread = await self.get(thread_id, fresh=True)
            if thread is not None and thread.metadata.get("resolved") is True:
                await self.update(thread_id, {"resolved": False, "resolved_at_ms": None})

    async def retitle(self, thread_id: str, title: str) -> None:
        """Give the thread a title of the system's choosing, unless a person renamed it."""
        metadata: dict[str, JsonValue] = {"title": title, "title_seed": None}
        updated = await index.update(thread_id, metadata, unless_title_locked=True)
        if updated is None:
            return
        self.copies.start(updated, metadata)

    async def update_if_current(
        self,
        thread: IndexedThread,
        *,
        metadata: Mapping[str, JsonValue],
        status: ThreadStatus,
    ) -> IndexedThread | None:
        """Merge a runtime observation without replacing a concurrent writer's newer state."""
        updated = await thread.update_if_current(metadata, status)
        if updated is not None and metadata:
            self.copies.start(updated, metadata)
        return updated

    async def delete(self, thread: IndexedThread) -> None:
        """Delete the thread, and with it the sandbox it owns, which LangSmith keeps until then."""
        from openswe.sandboxes.thread_sandbox import ThreadSandbox
        from openswe.tasks.messages import TaskMessage

        await self.copies.settled(thread.thread_id)
        await RUNTIMES.runs_on(thread.runtime, thread.metadata).delete(thread.thread_id)
        if thread.runtime == "mda":
            # MDA threads made before the Agent Server was sealed kept a copy here too.
            await RUNTIMES.local.delete(thread.thread_id)
        sandbox = ThreadSandbox.owned_by(thread.thread_id, thread.metadata)
        # Nothing else deletes the sandbox, so its deletion commits with the index row's.
        async with transaction() as conn:
            await index.delete(thread.thread_id, conn=conn)
            if sandbox is not None:
                await sandbox.schedule_delete(conn=conn)
        await TaskMessage.forget(thread.thread_id)
        await ThreadAttachments.forget(thread.thread_id)

    async def state(
        self, thread_id: str, *, select: list[str] | None = None
    ) -> dict[str, JsonValue] | None:
        """The thread's state as its runtime keeps it, or ``None`` for an unknown thread."""
        thread = await self.get(thread_id)
        if thread is None:
            return None
        return await self.state_of(thread, select=select)

    async def state_of(
        self,
        thread: IndexedThread,
        *,
        select: list[str] | None = None,
        timings: dict[str, float] | None = None,
    ) -> dict[str, JsonValue]:
        """The state of a thread already read from the index, as its runtime keeps it.

        ``select`` names the fields to return, as the Agent Server takes them; the runtime
        validates them. ``timings`` gets the phases of the runtime's read, which add up over
        both reads of a thread it recreates.
        """
        runtime = RUNTIMES.runs_on(thread.runtime, thread.metadata)
        try:
            return await runtime.state(thread.thread_id, select=select, timings=timings)
        except (httpx.HTTPStatusError, httpx2.HTTPStatusError) as error:
            # Indexed with no copy on MDA: creating it there failed, or MDA swept it. A
            # channel makes its own threads there, so the backend makes only its own again.
            if (
                error.response.status_code != httpx.codes.NOT_FOUND
                or thread.runtime != "mda"
                or channel_of(thread.metadata) is not None
            ):
                raise
            logger.warning(
                "Making an indexed thread MDA has no copy of", extra={"thread_id": thread.thread_id}
            )
        await runtime.create(thread.thread_id, for_mda(thread.metadata))
        return await runtime.state(thread.thread_id, select=select, timings=timings)

    async def transcript_of(self, thread: IndexedThread) -> list[JsonValue]:
        """Every message of the thread, oldest first.

        A runtime whose state holds only the newest messages says so in
        ``values.messages_window``; the rest are then read from its messages route.
        """
        values = (await self.state_of(thread, select=["values"])).get("values")
        values = values if isinstance(values, dict) else {}
        window = values.get("messages_window")
        if thread.runtime == "mda" and isinstance(window, dict) and window.get("has_more"):
            return await RUNTIMES.mda_for(thread.metadata).messages(thread.thread_id)
        messages = values.get("messages")
        return messages if isinstance(messages, list) else []

    async def client_state_of(
        self,
        thread: IndexedThread,
        *,
        select: list[str] | None = None,
        timings: dict[str, float] | None = None,
    ) -> dict[str, JsonValue]:
        """:meth:`state_of` as a client reads it. What a provider has the model's next call
        send back verbatim (:data:`_REPLAY_ONLY`) is left out, since no client reads it, and
        an image a copy is kept of is a link to that copy, which a client loads when it
        shows the image. On a long thread each is megabytes gzip can't shrink; the thread's
        own state keeps both."""
        state = await self.state_of(thread, select=select, timings=timings)
        values = state.get("values")
        messages = values.get("messages") if isinstance(values, dict) else None
        for message in messages if isinstance(messages, list) else []:
            content = message.get("content") if isinstance(message, dict) else None
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict) or not isinstance(kind := block.get("type"), str):
                    continue
                extras = block.get("extras")
                for key in _REPLAY_ONLY.get(kind, ()):
                    block.pop(key, None)
                    if isinstance(extras, dict):
                        extras.pop(key, None)
        if isinstance(messages, list) and any(
            isinstance(message, dict) and message.get("type") == "human" for message in messages
        ):
            with phase(timings if timings is not None else {}, "media_links"):
                stored = await ThreadAttachments.of(thread.thread_id)
                stored.link(InlineImage.all_in(messages))
                stored.show_files(messages)
        return state

    async def blob_of(self, thread: IndexedThread, digest: str) -> tuple[bytes, str] | None:
        """An image MDA offloaded from the thread's state, which names it by ``digest``, with
        its type; ``None`` when there is none. Only MDA threads offload images."""
        if thread.runtime != "mda":
            return None
        if await RUNTIMES.mda_runtime_for(thread.metadata).on_sandbox():
            return (await self.sandbox_blobs(thread, [digest])).get(digest)
        return await RUNTIMES.mda_for(thread.metadata).blob(thread.thread_id, digest)

    async def sandbox_blobs(
        self, thread: IndexedThread, digests: list[str]
    ) -> dict[str, tuple[bytes, str]]:
        """The images MDA offloaded from ``thread``'s state on a sandbox deployment, which
        serves no blobs, read from the sandbox Robin bound the thread to when its run opened
        it (``bind_sandbox``); none for a thread with no sandbox, or one on its owner's Mac."""
        sandbox_id = thread.metadata.get("sandbox_id")
        if not isinstance(sandbox_id, str) or not sandbox_id or thread.on_a_mac:
            return {}
        try:
            return await RUNTIMES.mda.sandbox_blobs(sandbox_id, digests)
        except httpx2.TimeoutException:
            raise
        except Exception:  # noqa: BLE001 -- an image the sandbox can't give is one it lacks
            logger.warning(
                "Could not read offloaded images from the thread's sandbox",
                extra={"thread_id": thread.thread_id},
                exc_info=True,
            )
            return {}

    async def inline_blobs(
        self, thread: IndexedThread, messages: Sequence[MutableMapping[str, object]]
    ) -> None:
        """Put the bytes of each image MDA offloaded back into ``messages``, which come from
        ``thread``'s state, so a copy of them on another thread doesn't need ``thread``'s
        sandbox. An image MDA can't serve keeps its digest."""
        offloaded: list[tuple[list[object], int, dict[str, object], str]] = []
        for message in messages:
            content = message.get("content")
            if not isinstance(content, list):
                continue
            blocks: list[object] = content
            for position, block in enumerate(blocks):
                if isinstance(block, dict) and (digest := self._blob_digest(block)) is not None:
                    offloaded.append((blocks, position, block, digest))
        blobs = await self._blobs_to_copy(
            thread, list(dict.fromkeys(digest for *_, digest in offloaded))
        )
        for blocks, position, block, digest in offloaded:
            if (blob := blobs.get(digest)) is None:
                continue
            blocks[position] = {
                **self._without_blob_ref(block),
                "base64": base64.b64encode(blob[0]).decode("ascii"),
            }

    @staticmethod
    def _blob_digest(block: Mapping[str, object]) -> str | None:
        """The digest an image block MDA offloaded is named by, if it is one."""
        extras = block.get("extras")
        digest = (
            extras.get(BLOB_REF_KEY)
            if isinstance(extras, dict) and BLOB_REF_KEY in extras
            else block.get(BLOB_REF_KEY)
        )
        return digest if isinstance(digest, str) else None

    @staticmethod
    def _without_blob_ref(block: Mapping[str, object]) -> dict[str, object]:
        """``block`` without its digest, dropping ``extras`` once nothing else is in it."""
        inlined = {key: value for key, value in block.items() if key != BLOB_REF_KEY}
        if isinstance(extras := inlined.pop("extras", None), dict):
            if rest := {key: value for key, value in extras.items() if key != BLOB_REF_KEY}:
                inlined["extras"] = rest
        elif extras is not None:
            inlined["extras"] = extras
        return inlined

    async def _blobs_to_copy(
        self, thread: IndexedThread, digests: list[str]
    ) -> Mapping[str, tuple[bytes, str] | None]:
        """The images ``digests`` name in ``thread``'s state, for a copy; one MDA can't serve
        is missing or ``None``.

        On a sandbox deployment they are all read from the thread's sandbox at once
        (:meth:`sandbox_blobs`). Otherwise each is read on its own, concurrently, as many at
        once as the blob pool has connections. Once a read times out
        the sandbox isn't answering, so reads not yet started are skipped rather than each
        waiting out the timeout."""
        if not digests:
            return {}
        if thread.runtime == "mda" and await RUNTIMES.mda_runtime_for(thread.metadata).on_sandbox():
            try:
                return await self.sandbox_blobs(thread, digests)
            except httpx2.TimeoutException:  # the copy keeps the digests of the images it lacks
                logger.warning(
                    "Could not read offloaded images to copy",
                    extra={"thread_id": thread.thread_id},
                    exc_info=True,
                )
                return {}
        slots = asyncio.Semaphore(MDA_BLOB_CONNECTIONS)
        unanswered = asyncio.Event()

        async def read(digest: str) -> tuple[bytes, str] | None:
            async with slots:
                return (
                    None
                    if unanswered.is_set()
                    else await self._blob_to_copy(thread, digest, unanswered)
                )

        return dict(zip(digests, await asyncio.gather(*map(read, digests)), strict=True))

    async def _blob_to_copy(
        self, thread: IndexedThread, digest: str, unanswered: asyncio.Event
    ) -> tuple[bytes, str] | None:
        try:
            return await self.blob_of(thread, digest)
        except Exception as exc:  # noqa: BLE001 -- the copy keeps the digest for the image it lacks
            if isinstance(exc, httpx2.TimeoutException):
                unanswered.set()
            logger.warning(
                "Could not read an offloaded image to copy",
                extra={"thread_id": thread.thread_id, "digest": digest},
                exc_info=True,
            )
            return None

    async def with_current_run(self, thread: IndexedThread) -> IndexedThread:
        """The thread with its latest run's status as its runtime has it, when the index's is stale.

        A send records ``pending`` in the metadata, and only a reader refreshes it from the
        runtime; the run-complete webhook updates the index's own status, not that. So a thread
        nobody has opened since its run (a machine's, a schedule's) still reads as running, which
        refuses a machine's next message, since a machine cannot queue one.
        """
        if thread.status != "busy" and thread.latest_run_live:
            return await self.with_latest_run(thread)
        return thread

    async def trace_project(
        self,
        thread_id: str,
        *,
        reuse: bool = False,
    ) -> str:
        """The project the thread's latest run traced into, as its start recorded it, so
        links follow a routed thread even after its owner's groups or the routing change.

        With ``reuse``, for a best-effort link, an answer read from a run is reused for
        ``_TRACE_PROJECT_TTL_SECONDS``. Without it, as for writes such as feedback, it is
        read afresh. A failed read, or a thread with no run yet, is never reused.
        """
        cached = self._trace_projects.get(thread_id) if reuse else None
        if cached is not None and time.monotonic() < cached[0]:
            return cached[1]
        try:
            thread = await self.get(thread_id)
            run = (
                await RUNTIMES.runs_on(thread.runtime, thread.metadata).latest_run(thread_id)
                if thread is not None
                else None
            )
        except Exception:  # noqa: BLE001
            logger.debug("Could not read the latest trace project", exc_info=True)
            return self.trace_project_of(None)
        project = self.trace_project_of(run)
        if run is None:
            return project
        self._remember_trace_project(thread_id, project)
        return project

    def _remember_trace_project(self, thread_id: str, project: str) -> None:
        self._trace_projects.pop(thread_id, None)
        if len(self._trace_projects) >= _TRACE_PROJECT_CACHE_SIZE:
            del self._trace_projects[next(iter(self._trace_projects))]
        self._trace_projects[thread_id] = (time.monotonic() + _TRACE_PROJECT_TTL_SECONDS, project)

    @staticmethod
    def trace_project_of(run: MdaRun | None) -> str:
        from openswe.utils.tracing import default_trace_project

        project = run.metadata.get(TRACE_PROJECT_KEY) if run is not None else None
        return project if isinstance(project, str) and project else default_trace_project()

    async def with_latest_run(self, thread: IndexedThread) -> IndexedThread:
        refreshed, _ = await self.read_latest_run(thread)
        return refreshed

    async def read_latest_run(self, thread: IndexedThread) -> tuple[IndexedThread, MdaRun | None]:
        """Read the latest run and record its id and status in the thread index."""
        try:
            run = await RUNTIMES.runs_on(thread.runtime, thread.metadata).latest_run(
                thread.thread_id
            )
        except Exception:
            logger.warning(
                "Could not read a thread's latest run",
                extra={"thread_id": thread.thread_id},
                exc_info=True,
            )
            return thread, None
        if run is None:
            return thread, None
        self._remember_trace_project(thread.thread_id, self.trace_project_of(run))
        latest: dict[str, JsonValue] = {
            "latest_run_id": run.run_id,
            "latest_run_status": run.status,
        }
        if all(thread.metadata.get(key) == value for key, value in latest.items()):
            return thread, run
        try:
            await self.update(thread.thread_id, latest)
        except Exception:
            # The run read still decides how the thread reads.
            logger.warning(
                "Could not record a thread's latest run",
                extra={"thread_id": thread.thread_id},
                exc_info=True,
            )
        return thread.model_copy(update={"metadata": {**thread.metadata, **latest}}), run

    async def command(self, thread_id: str, body: bytes) -> CommandReply:
        """Answer one of protocol v2's other commands as the thread's runtime does: neither
        a run's start nor an answer, which :meth:`start_run` starts.

        On a thread an MDA channel owns, it reads as Studio reads, and a write is refused.
        """
        try:
            command = _object.validate_json(body)
        except ValueError:
            command = {}
        method = command.get("method")
        thread = await self.get(thread_id)
        if thread is not None and thread.runtime == "local":
            # Only threads made before every new one started on MDA are still ``local``.
            logger.warning(
                "Served a command on a thread that is not on Managed Deep Agents",
                extra={"thread_id": thread_id, "command_method": method},
            )
            if method in POSTING_COMMANDS:
                # Not 409, which callers read as "a run is already going" and retry or skip.
                return CommandReply.json(410, {"detail": READ_ONLY})
        refusal = channel_write_refusal(thread) if thread is not None else None
        if refusal is not None and method not in READ_COMMANDS:
            return CommandReply.json(409, {"detail": refusal})
        write = ChannelWrite()
        if thread is not None and thread.runtime == "mda":
            mda = RUNTIMES.mda_runtime_for(thread.metadata)
            if refusal is None:
                try:
                    await mda.ensure_remote_thread(thread_id)
                    write = await mda.backend_write(thread_id, metadata=thread.metadata)
                except ChannelThreadError:
                    logger.warning(
                        "Can't write a thread on MDA", extra={"thread_id": thread_id}, exc_info=True
                    )
                    return CommandReply.json(503, {"detail": "The thread can't be written on MDA"})
            # A channel's thread: read as Studio reads it.
            http = mda.read_http if refusal is not None else mda.http
        else:
            http = RUNTIMES.local.client.http.client
        async with http if isinstance(http, httpx2.AsyncClient) else nullcontext(http):
            response = await http.post(
                f"/threads/{thread_id}/commands",
                content=body,
                headers={"Content-Type": "application/json", **write.headers},
            )
        return CommandReply(
            response.status_code, response.content, response.headers.get("content-type")
        )

    async def move_off_mac(self, thread: IndexedThread) -> IndexedThread:
        """Move a This Mac thread to a new cloud sandbox, where its run starts instead.

        Raises :class:`RunRefused` for a task worker, whose sandbox was its coordinator's.
        """
        if thread.metadata.get("task_id") is not None:
            raise RunRefused(410, MAC_THREAD)
        moved = await self.update(thread.thread_id, MacSandbox.move_update())
        logger.info("Moved a This Mac thread to the cloud", extra={"thread_id": thread.thread_id})
        return moved or thread

    async def start_run(
        self,
        thread_id: str,
        start: StartRequest,
        *,
        user_id: str | None = None,
        trace_headers: Mapping[str, str] | None = None,
    ) -> str:
        """Start ``start`` on the thread's runtime, and return its run's id.

        ``user_id`` is the Open SWE user who sent it, which a run on a channel's thread or
        a tenant-scoped one acts as; without one it is for no person. ``trace_headers`` name
        a LangSmith trace the run nests in. A run that can't start raises
        :class:`RunRefused`.
        """
        thread = await self.get(thread_id)
        if thread is None:
            raise RunRefused(404, "thread not found")
        if thread.runtime == "local":
            # Only threads made before every new one started on MDA are still ``local``.
            logger.warning(
                "Served a command on a thread that is not on Managed Deep Agents",
                extra={"thread_id": thread_id, "command_method": "run.start"},
            )
            # Not 409, which callers read as "a run is already going" and retry or skip.
            raise RunRefused(410, READ_ONLY)
        if thread.on_a_mac:
            thread = await self.move_off_mac(thread)
        mda = RUNTIMES.mda_runtime_for(thread.metadata)
        # As its sender: in a channel's conversation, or in the thread's tenant.
        try:
            write = await mda.write_for(thread_id, thread.metadata, user_id=user_id)
        except ChannelThreadError, httpx2.HTTPError:
            logger.warning(
                "Can't write a thread on MDA", extra={"thread_id": thread_id}, exc_info=True
            )
            # Protocol v2 refused a start with its error, and an answer with a status.
            code = None if start.command is not None else "invalid_argument"
            if (refusal := channel_write_refusal(thread)) is not None:
                raise RunRefused(409, refusal, code=code) from None
            raise RunRefused(503, "the thread can't be written on MDA", code=code) from None
        starting_ms = now_ms()
        run = await self.run_payload(
            thread_id,
            mda.run_body(thread_id, start, write=write),
            thread_metadata=thread.metadata,
            graph_id=mda_graph_for(thread.metadata),
            thread=thread,
        )
        run_id = await mda.create_run(
            thread_id,
            run,
            starting_ms=starting_ms,
            write=write,
            thread_metadata=thread.metadata,
            trace_headers=trace_headers,
        )
        post_metadata = _POST_RUN_METADATA.get()
        try:
            await index.set_status(
                thread_id,
                "busy",
                metadata=post_metadata.build(run_id) if post_metadata is not None else None,
            )
            if post_metadata is not None:
                post_metadata.applied = True
        except Exception:
            # The run exists; its completion webhook and the reconcile job settle the status.
            logger.warning(
                "Marking a thread busy after starting its run failed",
                extra={"thread_id": thread_id},
                exc_info=True,
            )
        return run_id


THREADS: Final = ThreadStore()
