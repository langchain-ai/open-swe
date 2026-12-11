"""One read of a thread, shared by the lookups a run makes while it starts up.

A run's factory and its prepare step each consult the same thread several times
(credential scope, task coordination, tool access, participants, token scope,
the sandbox's tool proxy, ...), and every read is a round trip through the
thread API. The share lasts one request, never longer.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import cast

from langgraph_sdk.schema import Thread

from openswe.threads.index import IndexedThread
from openswe.threads.store import THREADS

_SHARED: ContextVar[dict[str, asyncio.Future[Thread]] | None] = ContextVar(
    "shared_thread_reads", default=None
)
_SHARED_INDEXED: ContextVar[dict[str, IndexedThread] | None] = ContextVar(
    "shared_indexed_threads", default=None
)


def cached_indexed_thread(thread_id: str) -> IndexedThread | None:
    """An already-loaded :class:`IndexedThread` in the active :func:`shared_thread_reads` scope."""
    indexed = _SHARED_INDEXED.get()
    return None if indexed is None else indexed.get(thread_id)


def seed_thread_read(thread: IndexedThread) -> None:
    """Record an already-loaded ``thread`` in the active :func:`shared_thread_reads` scope."""
    indexed = _SHARED_INDEXED.get()
    if indexed is not None:
        indexed[thread.thread_id] = thread
    shared = _SHARED.get()
    if shared is None:
        return
    future: asyncio.Future[Thread] = asyncio.get_running_loop().create_future()
    future.set_result(cast("Thread", thread.as_langgraph()))
    shared[thread.thread_id] = future


@asynccontextmanager
async def shared_thread_reads(seed: IndexedThread | None = None) -> AsyncIterator[None]:
    """Let ``read_thread`` and ``THREADS.get`` calls in this block share one read per thread.

    Only lookups of fields the block does not itself write (ownership,
    visibility, participants) use it; anything that needs the live record keeps
    reading through ``THREADS`` directly. A block inside another shares the outer one's reads.
    """
    if _SHARED.get() is not None:
        if seed is not None:
            seed_thread_read(seed)
        yield
        return
    token = _SHARED.set({})
    indexed_token = _SHARED_INDEXED.set({})
    try:
        if seed is not None:
            seed_thread_read(seed)
        yield
    finally:
        _SHARED.reset(token)
        _SHARED_INDEXED.reset(indexed_token)


async def read_thread(thread_id: str) -> Thread:
    async def fetch() -> Thread:
        indexed = await THREADS.get(thread_id)
        if indexed is None:
            raise LookupError(f"Thread {thread_id} is not indexed")
        return cast("Thread", indexed.as_langgraph())

    shared = _SHARED.get()
    if shared is None:
        return await fetch()
    read = shared.get(thread_id)
    if read is None:
        read = shared[thread_id] = asyncio.ensure_future(fetch())
    try:
        return await asyncio.shield(read)
    except Exception:
        # A failed read is not shared: the next lookup tries again, as before.
        if shared.get(thread_id) is read:
            del shared[thread_id]
        raise
