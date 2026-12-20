"""One ACP session: one of the person's Robin threads, open on one client."""

import asyncio
import contextlib
import logging
import posixpath
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Final, Literal

from fastapi import HTTPException
from pydantic import JsonValue

from acp import RequestError
from acp.agent.connection import AgentSideConnection
from acp.schema import (
    AudioContentBlock,
    BlobResourceContents,
    ConfigOptionUpdate,
    EmbeddedResourceContentBlock,
    ImageContentBlock,
    PromptResponse,
    ResourceContentBlock,
    SessionConfigOptionSelect,
    SessionInfoUpdate,
    SessionUpdateNotice,
    TextContentBlock,
)
from openswe.acp.options import SessionChoices, SessionOptions
from openswe.acp.projection import SessionUpdate, TranscriptProjection
from openswe.acp.transcript import (
    CustomEvent,
    DeltaEvent,
    ItemEvent,
    MessageItem,
    ThreadTranscript,
    TranscriptPage,
    TranscriptUnavailable,
    Turn,
    TurnDroppedEvent,
    TurnEvent,
    TurnHeader,
)
from openswe.dashboard.ttft import DashboardClient
from openswe.threads.handlers import cancel_dashboard_thread
from openswe.threads.principals import Principal
from openswe.threads.proxy import ThreadSend
from openswe.threads.runs_api import ThreadOnRuntime
from openswe.threads.start_request import StartRequest
from openswe.threads.store import THREADS
from openswe.utils.dashboard_links import dashboard_thread_url

logger = logging.getLogger(__name__)

type PromptBlock = (
    TextContentBlock
    | ImageContentBlock
    | AudioContentBlock
    | ResourceContentBlock
    | EmbeddedResourceContentBlock
)
type StopReason = Literal["end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled"]

# How long a thread its first message created may take to be found.
_NEW_THREAD_ATTEMPTS: Final = 10
_NEW_THREAD_WAIT_S: Final = 0.2


@dataclass
class _PromptWait:
    """A prompt waiting for the turn its message ends up in to end."""

    message_ids: set[str]
    answer: asyncio.Future[PromptResponse]
    run_id: str | None = None
    turn_id: str | None = None


@dataclass
class _TurnSeen:
    header: TurnHeader
    messages: set[str] = field(default_factory=set)
    end_reason: str | None = None


class AcpSession:
    """One of a person's threads, shown to one client and sent its prompts.

    The thread's transcript is followed for as long as the session is open; every change
    to it reaches the client as session updates, whoever made it. A prompt sends a message
    and answers once the turn it ends up in ends: its own, or the live one, which takes
    it in as a steer.
    """

    def __init__(
        self,
        conn: AgentSideConnection,
        principal: Principal,
        thread_id: str,
        options: SessionOptions,
        choices: SessionChoices,
        *,
        started: bool,
        compaction: bool,
    ) -> None:
        self.conn = conn
        self.principal = principal
        self.thread_id = thread_id
        self.options = options
        self.choices = choices
        self.started = started
        self.projection = TranscriptProjection(compaction=compaction)
        self._turns: dict[str, _TurnSeen] = {}
        self._waits: list[_PromptWait] = []
        self._follower: asyncio.Task[None] | None = None
        self._title: str | None = None
        self._cancelled = False
        self._sending = asyncio.Lock()
        # Why the thread can no longer be followed, which refuses further prompts until
        # the client opens the session again.
        self._lost: RequestError | None = None

    @property
    def config_options(self) -> list[SessionConfigOptionSelect]:
        return self.options.config_options(self.choices, started=self.started)

    async def open(self, *, replay: bool) -> None:
        """Start following the thread, which exists; ``replay`` shows the client its
        history first, as loading a session does."""
        thread = await ThreadOnRuntime.readable(self.thread_id, self.principal)
        title = thread.thread.metadata.get("title")
        self._title = title if isinstance(title, str) else None
        await self._follow(ThreadTranscript(thread), replay=replay)

    async def prompt(self, blocks: list[PromptBlock], message_id: str | None) -> PromptResponse:
        """Send ``blocks`` as a message, with the id the client gave it, if any."""
        if self._lost is not None:
            raise self._lost
        content = self._human_content(blocks)
        message_id = message_id or str(uuid.uuid7())
        self.projection.own_messages.add(message_id)
        wait = _PromptWait({message_id}, asyncio.get_running_loop().create_future())
        async with self._sending:
            self._cancelled = False
            first = not self.started
            request = StartRequest(
                input={"messages": [{"type": "human", "id": message_id, "content": content}]},
                configurable=SessionOptions.configurable(self.choices, first=first),
            )
            self._waits.append(wait)
            try:
                sent = await ThreadSend(
                    self.thread_id, self.principal, request, client=DashboardClient.ACP
                ).send()
                if sent.message_id:
                    wait.message_ids.add(sent.message_id)
                    self.projection.own_messages.add(sent.message_id)
                wait.run_id = sent.run_id
                self.choices = replace(self.choices, model_changed=False)
                if first:
                    self.started = True
                    await self._open_created()
                    await self._send(ConfigOptionUpdate(config_options=self.config_options))
                await self._bind_waits()
            except HTTPException as exc:
                self._forget(wait)
                raise AcpSession.refusal(exc) from exc
            except BaseException:
                self._forget(wait)
                raise
        return await wait.answer

    async def choose(self, config_id: str, value: str) -> list[SessionConfigOptionSelect]:
        self.choices = self.options.chosen(self.choices, config_id, value, started=self.started)
        return self.config_options

    async def cancel(self) -> None:
        """Stop the thread's live run and this client's messages queued behind it."""
        self._cancelled = True
        if not self.started:
            return
        try:
            await cancel_dashboard_thread(
                self.thread_id, self.principal.person, email=self.principal.email
            )
        except HTTPException:
            logger.warning(
                "Could not cancel an ACP session's thread",
                extra={"thread_id": self.thread_id},
                exc_info=True,
            )
            return
        # Queued messages were cancelled before any turn of theirs began.
        for wait in [wait for wait in self._waits if wait.turn_id is None]:
            self._answer(wait, "cancelled")

    async def close(self) -> None:
        if self._follower is not None:
            self._follower.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._follower
            self._follower = None
        for wait in list(self._waits):
            self._answer(wait, "cancelled")

    @staticmethod
    def refusal(exc: HTTPException) -> RequestError:
        """A backend refusal as the ACP error a client shows."""
        detail = str(exc.detail)
        if exc.status_code == 404:
            return RequestError.resource_not_found(detail)
        if exc.status_code in (401, 403):
            return RequestError(-32000, detail)
        if exc.status_code in (400, 409, 422):
            return RequestError.invalid_request({"message": detail})
        return RequestError.internal_error({"message": detail})

    @classmethod
    def _human_content(cls, blocks: Iterable[PromptBlock]) -> list[JsonValue]:
        """An ACP prompt as the content of the human message it sends."""
        content: list[JsonValue] = []
        for block in blocks:
            if isinstance(block, TextContentBlock):
                content.append({"type": "text", "text": block.text})
            elif isinstance(block, ImageContentBlock):
                content.append(
                    {
                        "type": "image",
                        "base64": block.data,
                        "mime_type": block.mime_type,
                        "file_name": cls._file_name(block.uri, "image"),
                    }
                )
            elif isinstance(block, ResourceContentBlock):
                content.append({"type": "text", "text": f"[{block.name}]({block.uri})"})
            elif isinstance(block, EmbeddedResourceContentBlock):
                resource = block.resource
                if isinstance(resource, BlobResourceContents):
                    content.append(
                        {
                            "type": "file",
                            "base64": resource.blob,
                            "mime_type": resource.mime_type or "application/octet-stream",
                            "file_name": cls._file_name(resource.uri, "attachment"),
                        }
                    )
                else:
                    content.append(
                        {"type": "text", "text": f"{resource.uri}\n```\n{resource.text}\n```"}
                    )
            else:
                raise RequestError.invalid_params({"message": "Robin doesn't take audio"})
        if not content:
            raise RequestError.invalid_params({"message": "The prompt is empty"})
        return content

    @staticmethod
    def _file_name(uri: str | None, fallback: str) -> str:
        name = posixpath.basename(uri.split("?", 1)[0]) if uri else ""
        return name or fallback

    async def _open_created(self) -> None:
        """Follow a thread its first message just created, once the backend finds it."""
        for attempt in range(_NEW_THREAD_ATTEMPTS):
            try:
                # Replayed: the run may have said something before the thread was found.
                # The client's own message is left out, as it shows that itself.
                await self.open(replay=True)
                break
            except HTTPException as exc:
                if exc.status_code != 404 or attempt == _NEW_THREAD_ATTEMPTS - 1:
                    raise
                await asyncio.sleep(_NEW_THREAD_WAIT_S)
        if self._title:
            await self._send(SessionInfoUpdate(title=self._title))

    async def _follow(self, transcript: ThreadTranscript, *, replay: bool) -> None:
        try:
            history = await transcript.history()
        except TranscriptUnavailable as exc:
            raise RequestError.internal_error({"message": str(exc)}) from exc
        await self._reread(history, send=replay)
        self._follower = asyncio.create_task(self._changes(transcript, history.position))

    async def _changes(self, transcript: ThreadTranscript, position: str | None) -> None:
        try:
            async for change in transcript.follow(position):
                if isinstance(change, TranscriptPage):
                    await self._reread(change, send=True)
                elif isinstance(change, TurnEvent):
                    await self._turn(change.turn)
                elif isinstance(change, ItemEvent):
                    await self._item(change)
                elif isinstance(change, DeltaEvent):
                    await self._send_all(self.projection.delta(change))
                elif isinstance(change, CustomEvent):
                    await self._send_all(self.projection.custom(change))
                elif isinstance(change, TurnDroppedEvent):
                    self._dropped(change.turn_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception(
                "ACP session stopped following its thread", extra={"thread_id": self.thread_id}
            )
            error = (
                RequestError.resource_not_found(self.thread_id)
                if isinstance(exc, TranscriptUnavailable) and exc.status == 404
                else RequestError.internal_error({"message": "Lost the thread's transcript"})
            )
            self._lost = error
            for wait in list(self._waits):
                self._waits.remove(wait)
                if not wait.answer.done():
                    wait.answer.set_exception(error)

    async def _reread(self, page: TranscriptPage, *, send: bool) -> None:
        """Take in the thread's turns as read whole, showing the client what they add when
        ``send``; otherwise only noting them as shown."""
        turns: list[Turn] = list(reversed(page.turns))
        updates = list(self.projection.history(turns))
        for turn in turns:
            seen = self._seen(turn)
            for item in turn.items:
                self._note_item(seen, item)
        if send:
            await self._send_all(updates)
        for turn in turns:
            await self._turn(turn, show=False)

    async def _turn(self, header: TurnHeader, *, show: bool = True) -> None:
        seen = self._seen(header)
        seen.header = header
        if show:
            await self._send_all(self.projection.turn(header))
        await self._bind_waits()
        if header.status != "running":
            await self._turn_ended(seen)

    async def _item(self, change: ItemEvent) -> None:
        seen = self._turns.get(change.turn_id)
        if seen is not None:
            self._note_item(seen, change.item)
        await self._send_all(self.projection.item(change.item))
        await self._bind_waits()

    def _seen(self, header: TurnHeader) -> _TurnSeen:
        seen = self._turns.get(header.id)
        if seen is None:
            seen = self._turns[header.id] = _TurnSeen(header)
        seen.messages.update(message.id for message in header.inputs if message.id)
        return seen

    @staticmethod
    def _note_item(seen: _TurnSeen, item: object) -> None:
        if not isinstance(item, MessageItem) or item.id is None:
            return
        if item.role == "user":
            seen.messages.add(item.id)
        elif item.role == "assistant" and item.end_reason is not None:
            seen.end_reason = item.end_reason

    async def _bind_waits(self) -> None:
        """Match each waiting prompt to the turn its message is in, once the transcript
        shows it; one matched to a turn that already ended is answered now."""
        ended: list[_TurnSeen] = []
        for wait in self._waits:
            if wait.turn_id is not None:
                continue
            for turn_id, seen in self._turns.items():
                if (
                    not wait.message_ids.isdisjoint(seen.messages)
                    or wait.run_id == turn_id
                    or (wait.run_id is not None and wait.run_id in seen.header.run_ids)
                ):
                    wait.turn_id = turn_id
                    if seen.header.status != "running" and seen not in ended:
                        ended.append(seen)
                    break
        for seen in ended:
            await self._turn_ended(seen)

    async def _turn_ended(self, seen: _TurnSeen) -> None:
        header = seen.header
        ending = [wait for wait in self._waits if wait.turn_id == header.id]
        if not ending:
            return
        if header.status == "error":
            url = dashboard_thread_url(self.thread_id)
            error = RequestError.internal_error(
                {"message": "Robin's run failed", **({"url": url} if url else {})}
            )
            for wait in ending:
                self._waits.remove(wait)
                if not wait.answer.done():
                    wait.answer.set_exception(error)
            return
        if header.status == "paused":
            await self._send(
                SessionUpdateNotice(
                    severity="warning",
                    title="Robin is waiting for an answer",
                    description=dashboard_thread_url(self.thread_id),
                )
            )
        reason: StopReason = "end_turn"
        if header.status == "cancelled":
            reason = "cancelled"
        elif seen.end_reason == "max_tokens":
            reason = "max_tokens"
        elif seen.end_reason == "refusal":
            reason = "refusal"
        for wait in ending:
            self._answer(wait, reason)
        await self._refresh_title()

    def _dropped(self, turn_id: str) -> None:
        self._turns.pop(turn_id, None)
        for wait in [wait for wait in self._waits if wait.turn_id == turn_id]:
            self._answer(wait, "cancelled")

    def _forget(self, wait: _PromptWait) -> None:
        if wait in self._waits:
            self._waits.remove(wait)

    def _answer(self, wait: _PromptWait, reason: StopReason) -> None:
        self._forget(wait)
        if not wait.answer.done():
            wait.answer.set_result(
                PromptResponse(stop_reason="cancelled" if self._cancelled else reason)
            )

    async def _refresh_title(self) -> None:
        thread = await THREADS.get(self.thread_id, fresh=True)
        title = thread.metadata.get("title") if thread is not None else None
        if isinstance(title, str) and title and title != self._title:
            self._title = title
            await self._send(SessionInfoUpdate(title=title))

    async def _send_all(self, updates: Iterable[SessionUpdate]) -> None:
        for update in updates:
            await self._send(update)

    async def _send(
        self, update: SessionUpdate | ConfigOptionUpdate | SessionInfoUpdate | SessionUpdateNotice
    ) -> None:
        await self.conn.session_update(self.thread_id, update)
