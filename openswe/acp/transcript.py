"""A thread's conversation as the Agent Server's transcript API serves it: its turns, read
whole (``/threads/{id}/transcript``), and their changes as they happen (the thread's
``transcript`` stream).

A turn's id is the run that started it; its items are messages, tool calls and
interrupts, each kept by id, so a reader replaces what it has by id. Records of a kind
this reader doesn't know are skipped.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Annotated, Final, Literal

import httpx2
from fastapi import HTTPException
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    ValidationError,
)
from pydantic_core import from_json

from openswe.threads.runs_api import ThreadOnRuntime

logger = logging.getLogger(__name__)

# Turns per page read; the API's own maximum.
_PAGE_TURNS: Final = 100
# Pages read for a session's history: the newest turns of a very long thread.
_HISTORY_PAGES: Final = 20
_RECONNECT_FIRST_S: Final = 0.5
_RECONNECT_MAX_S: Final = 10.0

TurnStatus = Literal["running", "paused", "completed", "error", "cancelled"]
EndReason = Literal["end_turn", "tool_use", "max_tokens", "refusal", "other"]


class _Record(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    @staticmethod
    def known(kinds: frozenset[str]) -> BeforeValidator:
        """A list's records of ``kinds`` only, the rest skipped."""
        return BeforeValidator(
            lambda value: (
                [
                    record
                    for record in value
                    if isinstance(record, dict) and record.get("type") in kinds
                ]
                if isinstance(value, list)
                else value
            )
        )


class TextBlock(_Record):
    type: Literal["text", "reasoning"]
    text: str


class DataBlock(_Record):
    type: Literal["image", "audio", "video", "file"]
    url: str | None = None
    base64: str | None = None
    mime_type: str | None = None
    filename: str | None = None


_KNOWN_BLOCKS: Final = frozenset({"text", "reasoning", "image", "audio", "video", "file"})


type ContentBlock = Annotated[TextBlock | DataBlock, Field(discriminator="type")]
type Content = Annotated[list[ContentBlock], _Record.known(_KNOWN_BLOCKS)]


class MessageItem(_Record):
    type: Literal["message"]
    id: str | None
    # ``user``, ``assistant``, ``tool``, ``system``, or another LangChain message type.
    role: str
    status: Literal["in_progress", "completed", "incomplete", "discarded"]
    content: Content
    end_reason: EndReason | None = None


class Subagent(_Record):
    name: str | None
    status: Literal["pending", "completed", "error"]


class ToolCallItem(_Record):
    type: Literal["tool_call"]
    id: str | None
    name: str | None
    # The arguments' JSON text while they stream, then the arguments.
    args: JsonValue
    status: Literal[
        "in_progress",
        "running",
        "awaiting_approval",
        "completed",
        "error",
        "incomplete",
        "discarded",
    ]
    output: Content | None = None
    subagent: Subagent | None = None


class InterruptItem(_Record):
    type: Literal["interrupt"]
    id: str | None
    tool_call_id: str | None = None
    value: JsonValue = None
    status: Literal["pending", "resolved", "discarded"]


type Item = Annotated[MessageItem | ToolCallItem | InterruptItem, Field(discriminator="type")]
_KNOWN_ITEMS: Final = frozenset({"message", "tool_call", "interrupt"})


class TurnHeader(_Record):
    id: str
    status: TurnStatus
    run_ids: list[str]
    inputs: list[MessageItem]


class Turn(TurnHeader):
    items: Annotated[list[Item], _Record.known(_KNOWN_ITEMS)]


class TranscriptPage(_Record):
    # Newest first.
    turns: list[Turn]
    next_cursor: str | None = None
    # Where the stream picks up after this page.
    position: str | None = None


class TurnEvent(_Record):
    event: Literal["turn"] = "turn"
    turn: TurnHeader


class ItemEvent(_Record):
    event: Literal["item"] = "item"
    turn_id: str
    item: Item


class DeltaEvent(_Record):
    """``text`` appended to block ``index`` of an item's ``part`` after ``offset`` UTF-16
    code units."""

    event: Literal["delta"] = "delta"
    turn_id: str
    item_id: str
    part: Literal["text", "reasoning", "args"]
    index: int
    offset: int
    text: str


class CustomEvent(_Record):
    event: Literal["custom"] = "custom"
    turn_id: str
    data: JsonValue


class TurnDroppedEvent(_Record):
    event: Literal["turn_dropped"] = "turn_dropped"
    turn_id: str


type TranscriptEvent = Annotated[
    TurnEvent | ItemEvent | DeltaEvent | CustomEvent | TurnDroppedEvent,
    Field(discriminator="event"),
]


_CHANGE: Final = TypeAdapter[TranscriptEvent](TranscriptEvent)


class TranscriptUnavailable(Exception):
    """The runtime refused the thread's transcript, as for a thread since deleted."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"{status}: {detail}")
        self.status = status

    @property
    def recoverable(self) -> bool:
        """Whether asking again later may succeed, as after a runtime's restart."""
        return self.status in (408, 429) or self.status >= 500


class _ServerSentEvent:
    """One server-sent event as its lines arrive."""

    def __init__(self) -> None:
        self.name = "message"
        self.id: str | None = None
        self.data: list[str] = []

    def take(self, line: str) -> bool:
        """Read one line; True when it ends the event."""
        if not line:
            return True
        if line.startswith(":"):
            return False
        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "event":
            self.name = value
        elif field == "data":
            self.data.append(value)
        elif field == "id":
            self.id = value
        return False


class ThreadTranscript:
    """One thread's transcript, read on its runtime for a reader allowed to read it."""

    def __init__(self, thread: ThreadOnRuntime) -> None:
        self.thread = thread
        self.thread_id = thread.thread.thread_id

    async def page(self, cursor: str | None = None) -> TranscriptPage:
        query = httpx2.QueryParams({"format": "items", "limit": str(_PAGE_TURNS)})
        if cursor is not None:
            query = query.set("cursor", cursor)
        try:
            response = await self.thread.get(f"/threads/{self.thread_id}/transcript", query)
        except HTTPException as exc:
            raise TranscriptUnavailable(exc.status_code, str(exc.detail)) from exc
        if response.is_error:
            raise TranscriptUnavailable(response.status_code, response.text)
        return TranscriptPage.model_validate_json(response.content)

    async def history(self) -> TranscriptPage:
        """The thread's turns, newest first, up to :data:`_HISTORY_PAGES` pages of them, and
        the position of the newest page."""
        first = await self.page()
        turns = list(first.turns)
        cursor = first.next_cursor
        for _ in range(_HISTORY_PAGES - 1):
            if cursor is None:
                break
            older = await self.page(cursor)
            turns.extend(older.turns)
            cursor = older.next_cursor
        return TranscriptPage(turns=turns, next_cursor=cursor, position=first.position)

    async def follow(self, position: str | None) -> AsyncIterator[TranscriptEvent | TranscriptPage]:
        """The transcript's changes after ``position``, for as long as the reader reads.

        A dropped stream, or one the runtime fails for now, is opened again where it left
        off. When the runtime can no longer replay from there, the history is read again
        and handed over whole, and the changes go on from it. A refusal that asking again
        won't change, such as the thread's deletion, ends the changes.
        """
        delay = _RECONNECT_FIRST_S
        while True:
            try:
                async for change in self._stream(position):
                    delay = _RECONNECT_FIRST_S
                    if isinstance(change, str):
                        position = change
                        continue
                    if isinstance(change, TranscriptPage):
                        position = change.position
                    yield change
            except httpx2.TransportError as exc:
                logger.info(
                    "Transcript stream dropped",
                    extra={"thread_id": self.thread_id, "error_type": type(exc).__name__},
                )
            except TranscriptUnavailable as exc:
                if not exc.recoverable:
                    raise
                logger.warning(
                    "Transcript stream failed; opening it again",
                    extra={"thread_id": self.thread_id, "status": exc.status},
                )
            await asyncio.sleep(delay)
            delay = min(delay * 2, _RECONNECT_MAX_S)

    async def _stream(
        self, position: str | None
    ) -> AsyncIterator[TranscriptEvent | TranscriptPage | str]:
        """One stream's changes, each change's position after it (as a ``str``), and
        the history read again in place of a ``reset``, which ends the stream."""
        query = httpx2.QueryParams({"stream_modes": "transcript"})
        try:
            held = self.thread.held(
                f"/threads/{self.thread_id}/stream", query=query, last_event_id=position
            )
            async with held as response:
                if response.is_error:
                    raise TranscriptUnavailable(
                        response.status_code, (await response.aread()).decode(errors="replace")
                    )
                event = _ServerSentEvent()
                async for line in response.aiter_lines():
                    if not event.take(line):
                        continue
                    finished, event = event, _ServerSentEvent()
                    if finished.name == "reset":
                        logger.info(
                            "Transcript stream reset",
                            extra={"thread_id": self.thread_id, "reason": "".join(finished.data)},
                        )
                        yield await self.history()
                        return
                    if change := self._change(finished):
                        yield change
                    if finished.id:
                        yield finished.id
        except HTTPException as exc:
            raise TranscriptUnavailable(exc.status_code, str(exc.detail)) from exc

    def _change(self, event: _ServerSentEvent) -> TranscriptEvent | None:
        if event.name not in {"turn", "item", "delta", "custom", "turn_dropped"}:
            return None
        try:
            payload = from_json("\n".join(event.data))
            if not isinstance(payload, dict):
                raise ValueError("not an object")
            item = payload.get("item")
            if isinstance(item, dict) and item.get("type") not in _KNOWN_ITEMS:
                return None
            return _CHANGE.validate_python({**payload, "event": event.name})
        except ValueError, ValidationError:
            logger.warning(
                "Unreadable transcript event",
                extra={"thread_id": self.thread_id, "event": event.name},
            )
            return None
