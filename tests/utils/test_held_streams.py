import asyncio
import signal
from collections.abc import AsyncIterator
from types import FrameType

from starlette.types import Message

from openswe.utils.held_streams import SERVER_EXIT, HeldStream


async def _endless() -> AsyncIterator[str]:
    yield "event: hello\n\n"
    while True:
        await asyncio.sleep(3600)
        yield "event: alive\n\n"


async def test_held_stream_completes_its_response_when_the_server_starts_to_exit() -> None:
    sent: list[Message] = []
    first_frame = asyncio.Event()
    heard: list[int] = []

    async def send(message: Message) -> None:
        sent.append(message)
        if message["type"] == "http.response.body":
            first_frame.set()

    async def receive() -> Message:
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    def server_handler(sig: int, _frame: FrameType | None) -> None:
        heard.append(sig)

    previous = signal.signal(signal.SIGTERM, server_handler)
    try:
        with SERVER_EXIT.watch():
            response = HeldStream(_endless(), media_type="text/event-stream")
            serving = asyncio.ensure_future(response({"type": "http"}, receive, send))
            await first_frame.wait()
            signal.raise_signal(signal.SIGTERM)
            await asyncio.wait_for(serving, timeout=5)
        assert signal.getsignal(signal.SIGTERM) is server_handler
    finally:
        signal.signal(signal.SIGTERM, previous)

    assert heard == [signal.SIGTERM]
    assert sent[-1] == {"type": "http.response.body", "body": b"", "more_body": False}
    assert [m["type"] for m in sent].count("http.response.start") == 1
