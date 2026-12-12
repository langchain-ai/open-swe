"""Rows read once per block, for requests that look the same row up many times.

Starting a run looks its thread and its people up many times over, from helpers that
each need them, and each lookup is its own round trip. Within ``scope()`` each lookup
runs once and later ones share its result. A write to the rows forgets every shared
read, so a lookup after it reads the database again.
"""

import asyncio
import functools
from collections.abc import AsyncGenerator, Awaitable, Callable, Hashable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import cast


class _Block:
    """One scope's shared reads. A task started in the block copies the context and keeps
    the block, and may outlive it; once the block ends it shares nothing."""

    def __init__(self) -> None:
        self.reads: dict[Hashable, asyncio.Future[object]] = {}
        self.open = True
        # How many times a write forgot the reads; a read that began before one is stale.
        self.forgotten = 0


class SharedReads:
    """The lookups of one kind of row that a block shares, keyed by what was looked up."""

    def __init__(self, name: str) -> None:
        self._block: ContextVar[_Block | None] = ContextVar(name, default=None)

    @asynccontextmanager
    async def scope(self) -> AsyncGenerator[None]:
        """Share lookups for the block; a block inside another shares the outer one's."""
        if self._shared() is not None:
            yield
            return
        block = _Block()
        token = self._block.set(block)
        try:
            yield
        finally:
            self._block.reset(token)
            block.open = False
            block.reads.clear()

    async def read[T](self, key: Hashable, fetch: Callable[[], Awaitable[T]]) -> T:
        """``fetch()``'s result, fetched once per ``key`` within a scope."""
        reads = self._shared()
        if reads is None:
            return await fetch()
        reading = reads.get(key)
        if reading is None:
            reading = reads[key] = asyncio.ensure_future(fetch())
        try:
            return cast("T", await asyncio.shield(reading))
        except Exception:
            # A failed read is not shared: the next lookup tries again.
            if reads.get(key) is reading:
                del reads[key]
            raise

    def version(self) -> int:
        """Where the block's writes stand; pass it to :meth:`seed` for a read begun now."""
        block = self._block.get()
        return block.forgotten if block is not None else 0

    def seed(self, key: Hashable, value: object, *, read_at: int) -> None:
        """Share ``value`` as what ``key`` reads, unless a read of ``key`` is already shared
        or a write forgot the reads since ``read_at`` (a :meth:`version`)."""
        reads = self._shared()
        if reads is None or key in reads or self.version() != read_at:
            return
        known: asyncio.Future[object] = asyncio.get_running_loop().create_future()
        known.set_result(value)
        reads[key] = known

    def forget(self) -> None:
        """Drop every shared read, so the next lookup sees what was just written."""
        if (reads := self._shared()) is not None:
            reads.clear()
            block = self._block.get()
            if block is not None:
                block.forgotten += 1

    def forgets[**P, R](self, write: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
        """Decorate a write to the rows: shared reads are forgotten once it ends."""

        @functools.wraps(write)
        async def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
            try:
                return await write(*args, **kwargs)
            finally:
                self.forget()

        return wrapped

    def _shared(self) -> dict[Hashable, asyncio.Future[object]] | None:
        block = self._block.get()
        return block.reads if block is not None and block.open else None
