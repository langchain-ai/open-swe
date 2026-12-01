"""The files a person attaches to a thread's messages, kept in ``thread_attachment``.

A dashboard message's images and files are stored as it is sent, under the message's id
and each one's position among them. The run reads a file back by its ``attachment_id``
to put it in the sandbox (``openswe.slack.staged_files``), and a thread's state, which
still carries each image inline, is read by a client with a link to the stored copy in
its place (:class:`ThreadAttachments`), served by ``openswe.threads.routes``.
"""

import base64
import logging
import re
from collections import defaultdict
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Final, Self
from urllib.parse import quote
from uuid import NAMESPACE_URL, UUID, uuid5

from langchain_core.messages import BaseMessage, HumanMessage, ToolMessage
from pydantic import JsonValue
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from openswe.database import postgres

logger = logging.getLogger(__name__)

_UNSAFE_FILE_NAME: Final = re.compile(r"[^A-Za-z0-9._-]")

MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
"""Matches the per-attachment cap the dashboard command path already enforces."""

LINKED_MIN_CHARS: Final = 4 * 1024
"""Inline base64 shorter than this stays in a client's state: a request for it costs more."""

_DATA_URL: Final = re.compile(r"data:([\w.+-]+/[\w.+-]+);base64,(.*)", re.DOTALL)

ALLOWED_MIME_TYPES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "application/octet-stream",
        "application/pdf",
        "text/plain",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    }
)
"""The bytes are served back with their stored type, so the list is exact."""


class UnsupportedAttachment(ValueError):
    """The attachment is not an allowed type, or is larger than the cap."""


@dataclass(frozen=True, kw_only=True)
class PendingAttachment:
    """Bytes to store alongside the command that references them."""

    attachment_id: UUID
    message_id: str
    position: int
    mime_type: str
    file_name: str | None
    data: bytes

    def __post_init__(self) -> None:
        if self.mime_type not in ALLOWED_MIME_TYPES:
            raise UnsupportedAttachment(f"unsupported attachment type: {self.mime_type}")
        if len(self.data) > MAX_ATTACHMENT_BYTES:
            raise UnsupportedAttachment("attachment exceeds the 10MB limit")

    @staticmethod
    async def store(thread_id: str, attachments: Sequence[PendingAttachment]) -> None:
        """Keep ``attachments`` for ``thread_id``; storing one again is a no-op, so a retried
        send stores each once."""
        if not attachments:
            return
        async with postgres.transaction() as conn:
            await write(conn, thread_id, attachments)


@dataclass(frozen=True, kw_only=True)
class EncodedImage:
    """The bytes a standard image block carries inline, still base64: its ``base64``, or a data URL."""

    mime_type: str
    encoded: str

    @classmethod
    def of(cls, block: Mapping[str, object]) -> Self | None:
        mime_type = block.get("mime_type")
        encoded = block.get("base64")
        url = block.get("url")
        if not isinstance(encoded, str) and isinstance(url, str):
            if match := _DATA_URL.fullmatch(url):
                mime_type, encoded = match[1], match[2]
        if not isinstance(mime_type, str) or not isinstance(encoded, str):
            return None
        return cls(mime_type=mime_type, encoded=encoded)

    @property
    def size(self) -> int | None:
        """The decoded length, worked out from the encoded one; ``None`` if that isn't base64's."""
        if len(self.encoded) % 4:
            return None
        padding = 2 if self.encoded.endswith("==") else 1 if self.encoded.endswith("=") else 0
        return len(self.encoded) // 4 * 3 - padding

    @property
    def storable(self) -> bool:
        """Whether a copy can be kept: :class:`PendingAttachment` refuses the rest."""
        size = self.size
        return (
            size is not None
            and size <= MAX_ATTACHMENT_BYTES
            and self.mime_type in ALLOWED_MIME_TYPES
        )


@dataclass(frozen=True, kw_only=True)
class StoredAttachment:
    mime_type: str
    file_name: str | None
    data: bytes

    @property
    def content_disposition(self) -> str:
        """The file name reduced to characters no header can misread; opaque bytes only download."""
        disposition = "attachment" if self.mime_type == "application/octet-stream" else "inline"
        safe = _UNSAFE_FILE_NAME.sub("_", self.file_name or "").strip("._-")[:100]
        return f'{disposition}; filename="{safe}"' if safe else disposition


@asynccontextmanager
async def _reading(conn: AsyncConnection | None) -> AsyncIterator[AsyncConnection]:
    """``conn`` when a caller already holds one, else a fresh snapshot."""
    if conn is not None:
        yield conn
        return
    async with postgres.snapshot_transaction() as fresh:
        yield fresh


async def write(
    conn: AsyncConnection, thread_id: str, attachments: Sequence[PendingAttachment]
) -> None:
    """Insert ``attachments`` for ``thread_id`` in the caller's transaction, unless the
    thread is gone.

    The thread's index row is held for share until the transaction ends, so a deletion
    either waits for these rows and then deletes them with the thread
    (:meth:`ThreadAttachments.forget`), or comes first and leaves nothing to write for.
    """
    indexed = await conn.scalar(
        text("SELECT 1 FROM thread_index WHERE thread_id = :thread_id FOR SHARE"),
        {"thread_id": thread_id},
    )
    if indexed is None:
        return
    for attachment in attachments:
        await conn.execute(
            text(
                """
                INSERT INTO thread_attachment (
                    attachment_id, thread_id, message_id, position, mime_type, file_name, data
                )
                VALUES (
                    :attachment_id, :thread_id, :message_id, :position, :mime_type,
                    :file_name, :data
                )
                ON CONFLICT (attachment_id) DO NOTHING
                """
            ),
            {
                "attachment_id": attachment.attachment_id,
                "thread_id": thread_id,
                "message_id": attachment.message_id,
                "position": attachment.position,
                "mime_type": attachment.mime_type,
                "file_name": attachment.file_name,
                "data": attachment.data,
            },
        )


async def load(
    thread_id: str, attachment_id: UUID, *, conn: AsyncConnection | None = None
) -> StoredAttachment | None:
    """One attachment, addressed by the thread that owns it as well as its id."""
    async with _reading(conn) as conn:
        row = (
            (
                await conn.execute(
                    text(
                        """
                        SELECT mime_type, file_name, data FROM thread_attachment
                        WHERE thread_id = :thread_id AND attachment_id = :attachment_id
                        """
                    ),
                    {"thread_id": thread_id, "attachment_id": attachment_id},
                )
            )
            .mappings()
            .one_or_none()
        )
    if row is None:
        return None
    return StoredAttachment(
        mime_type=row["mime_type"],
        file_name=row["file_name"],
        data=bytes(row["data"]),
    )


@dataclass(frozen=True, kw_only=True)
class InlineImage:
    """An image a message of a thread's state carries inline, where its copy may be stored.

    A person's images are stored under their message's id, each at its position among the
    message's images in ``content_blocks`` order: every image a copy was kept of counts, and
    so, for a person's message, does every remote image it only links to. A tool's images
    are matched under its call's id, where earlier versions stored them.
    """

    content: list[JsonValue]
    index: int
    message_id: str
    position: int
    image: EncodedImage
    file_name: str | None

    @classmethod
    def all_in(cls, messages: Iterable[JsonValue]) -> list[Self]:
        """Those of :data:`LINKED_MIN_CHARS` or more in ``messages``."""
        return [
            image for message in messages if isinstance(message, dict) for image in cls._in(message)
        ]

    @classmethod
    def _in(cls, message: dict[str, JsonValue]) -> Iterator[Self]:
        content = message.get("content")
        if not isinstance(content, list):
            return
        items = [item for item in content if isinstance(item, str | dict)]
        if len(items) < len(content) or not any(
            isinstance(item, dict) and item.get("type") in ("image", "image_url") for item in items
        ):
            return
        parsed: BaseMessage
        try:
            match message.get("type"), message.get("id"), message.get("tool_call_id"):
                case "human", str(message_id), _:
                    parsed, keep_remote = HumanMessage(content=items), True
                case "tool", _, str(message_id):
                    parsed = ToolMessage(content=items, tool_call_id=message_id)
                    keep_remote = False
                case _:
                    return
            blocks = parsed.content_blocks
        except Exception:
            logger.debug("Could not read content blocks for state images", exc_info=True)
            return
        position = 0
        for index, block in enumerate(blocks):
            if block.get("type") != "image":
                continue
            image = EncodedImage.of(block)
            if image is None:
                url = block.get("url")
                if keep_remote and isinstance(url, str) and url and not url.startswith("data:"):
                    position += 1
                continue
            if not image.storable:
                continue
            if len(image.encoded) >= LINKED_MIN_CHARS:
                file_name = block.get("file_name")
                yield cls(
                    content=content,
                    index=index,
                    message_id=message_id,
                    position=position,
                    image=image,
                    file_name=file_name if isinstance(file_name, str) else None,
                )
            position += 1

    def stored_copy(self, thread_id: str) -> PendingAttachment:
        """The row that keeps this image for :meth:`ThreadAttachments.link`; its id is the same
        every time, so storing it again stores nothing."""
        return PendingAttachment(
            attachment_id=uuid5(
                NAMESPACE_URL, f"thread-attachment:{thread_id}:{self.message_id}:{self.position}"
            ),
            message_id=self.message_id,
            position=self.position,
            mime_type=self.image.mime_type,
            file_name=self.file_name,
            data=base64.b64decode(self.image.encoded),
        )

    def link(self, url: str) -> None:
        """Put ``url`` in place of the bytes, keeping the image's type, mime type and file name."""
        block: dict[str, JsonValue] = {
            "type": "image",
            "url": url,
            "mime_type": self.image.mime_type,
        }
        if self.file_name:
            block["file_name"] = self.file_name
        self.content[self.index] = block


@dataclass(frozen=True, kw_only=True)
class ListedAttachment:
    """A stored attachment without its bytes."""

    attachment_id: UUID
    mime_type: str
    size: int
    file_name: str | None = None

    @property
    def is_file(self) -> bool:
        """Whether it is a file rather than an image: the run reads it from the sandbox, and
        its message in the thread's state holds no block for it."""
        return not self.mime_type.startswith("image/")


class ThreadAttachments:
    """A thread's stored attachments without their bytes, by the message and position of each."""

    def __init__(
        self, thread_id: str, listed: Mapping[tuple[str, int], Sequence[ListedAttachment]]
    ) -> None:
        self.thread_id = thread_id
        self.listed = listed

    @classmethod
    async def of(cls, thread_id: str, *, conn: AsyncConnection | None = None) -> Self:
        """One read of the thread's rows, where ``octet_length`` takes each length from the
        stored value's header rather than its bytes."""
        async with _reading(conn) as conn:
            rows = (
                (
                    await conn.execute(
                        text(
                            """
                            SELECT attachment_id, message_id, position, mime_type, file_name,
                                octet_length(data) AS size
                            FROM thread_attachment WHERE thread_id = :thread_id
                            """
                        ),
                        {"thread_id": thread_id},
                    )
                )
                .mappings()
                .all()
            )
        listed: defaultdict[tuple[str, int], list[ListedAttachment]] = defaultdict(list)
        for row in rows:
            listed[row["message_id"], row["position"]].append(
                ListedAttachment(
                    attachment_id=row["attachment_id"],
                    mime_type=row["mime_type"],
                    size=row["size"],
                    file_name=row["file_name"],
                )
            )
        return cls(thread_id, listed)

    @staticmethod
    async def forget(thread_id: str) -> None:
        """Delete every attachment of a thread being deleted."""
        async with postgres.transaction() as conn:
            await conn.execute(
                text("DELETE FROM thread_attachment WHERE thread_id = :thread_id"),
                {"thread_id": thread_id},
            )

    def link(self, images: Iterable[InlineImage]) -> None:
        """Link each image to the copy stored for its message and position, when that copy is
        the same type and length; any other keeps its bytes."""
        for image in images:
            stored = next(
                (
                    candidate
                    for candidate in self.listed.get((image.message_id, image.position), ())
                    if candidate.mime_type == image.image.mime_type
                    and candidate.size == image.image.size
                ),
                None,
            )
            if stored is not None:
                image.link(self.url(stored.attachment_id))

    def show_files(self, messages: Iterable[JsonValue]) -> None:
        """Give each person's message a link to every file stored with it, in its stored
        order: a file reaches the run through the sandbox, so the message itself holds none."""
        for message in messages:
            if not isinstance(message, dict) or message.get("type") != "human":
                continue
            message_id = message.get("id")
            files = [
                (position, listed)
                for (stored_for, position), stored in self.listed.items()
                if stored_for == message_id
                for listed in stored
                if listed.is_file
            ]
            if not files:
                continue
            content = message.get("content")
            blocks: list[JsonValue] = (
                list(content)
                if isinstance(content, list)
                else [{"type": "text", "text": content}]
                if isinstance(content, str) and content
                else []
            )
            for _, listed in sorted(files, key=lambda file: file[0]):
                block: dict[str, JsonValue] = {
                    "type": "file",
                    "url": self.url(listed.attachment_id),
                    "mime_type": listed.mime_type,
                }
                if listed.file_name:
                    block["file_name"] = listed.file_name
                blocks.append(block)
            message["content"] = blocks

    def url(self, attachment_id: UUID) -> str:
        """Where the dashboard serves the attachment, after the same read check as the
        thread's (``openswe.threads.routes.api_get_thread_attachment``)."""
        thread_id = quote(self.thread_id, safe="")
        return f"/dashboard/api/threads/{thread_id}/attachments/{attachment_id}"
