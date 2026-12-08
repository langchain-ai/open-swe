"""Responses held open until their body ends, their reader leaves, or the server starts to exit.

On SIGINT or SIGTERM uvicorn stops accepting connections, then waits for every
open one to close before it shuts the app down. ``langgraph dev`` sets no limit
on that wait, so one endless stream, such as a dashboard tab's invalidation
stream, holds a reload (and a deploy's shutdown) forever. A :class:`HeldStream`
ends its response cleanly once :data:`SERVER_EXIT` hears either signal; its
reader reconnects to whichever server comes up next.
"""

import asyncio
import signal
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from types import FrameType
from typing import Final

from starlette.responses import StreamingResponse
from starlette.types import Message, Send

_EXIT_SIGNALS: Final = (signal.SIGINT, signal.SIGTERM)

type _Handler = Callable[[int, FrameType | None], object]


class ServerExit:
    """Whether this process has been told to exit, as uvicorn's own signal handlers are."""

    def __init__(self) -> None:
        self._exiting: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._chained: dict[int, _Handler] = {}

    @contextmanager
    def watch(self) -> Generator[None]:
        """Hear the exit signals the running server already handles, passing each on to it.

        Signals reach only the main thread; elsewhere, and for a signal nothing in
        Python handles, nothing is watched and :meth:`wait` never returns.
        """
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        self._loop = asyncio.get_running_loop()
        self._exiting = asyncio.Event()
        for sig in _EXIT_SIGNALS:
            handler = signal.getsignal(sig)
            if callable(handler):
                self._chained[sig] = handler
                signal.signal(sig, self._on_signal)
        try:
            yield
        finally:
            for sig, handler in self._chained.items():
                signal.signal(sig, handler)
            self._chained.clear()
            self._exiting = None
            self._loop = None

    async def wait(self) -> None:
        if self._exiting is None:
            await asyncio.get_running_loop().create_future()
        else:
            await self._exiting.wait()

    def _on_signal(self, sig: int, frame: FrameType | None) -> None:
        if self._loop is not None and self._exiting is not None:
            self._loop.call_soon_threadsafe(self._exiting.set)
        self._chained[sig](sig, frame)


SERVER_EXIT: Final = ServerExit()


class HeldStream(StreamingResponse):
    """A streaming response that also ends, completing the response, once the server starts to exit.

    Only for readers that take a cleanly ended stream as a cue to reconnect,
    such as an ``EventSource``.
    """

    _send: Send
    _started: bool
    _complete: bool

    async def stream_response(self, send: Send) -> None:
        self._send = send
        self._started = self._complete = False
        body = asyncio.ensure_future(super().stream_response(self._send_tracked))
        exiting = asyncio.ensure_future(SERVER_EXIT.wait())
        try:
            await asyncio.wait({body, exiting}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            exiting.cancel()
            if not body.done():
                body.cancel()
        try:
            await body
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
        if not self._started:
            await send(
                {
                    "type": "http.response.start",
                    "status": self.status_code,
                    "headers": self.raw_headers,
                }
            )
        if not self._complete:
            await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def _send_tracked(self, message: Message) -> None:
        await self._send(message)
        if message["type"] == "http.response.start":
            self._started = True
        elif message["type"] == "http.response.body" and not message.get("more_body", False):
            self._complete = True
