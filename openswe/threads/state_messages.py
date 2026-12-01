"""What people and the agent wrote in a thread, read from the thread's state.

A thread's state is the only copy of its conversation. Its root ``messages`` hold
what the harness tells the model too (``context`` provenance) and every tool call;
a :class:`WrittenMessage` is one a person or the agent wrote, with text.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Self
from xml.etree import ElementTree

from pydantic import JsonValue
from runtime_api.provenance import Provenance

from openswe.input_messages import input_message_text
from openswe.threads.store import THREADS


@dataclass(frozen=True, kw_only=True)
class WrittenMessage:
    """A person's or the agent's message of a thread's state."""

    id: str
    role: Literal["user", "assistant"]
    text: str
    # Who sent a user message: a GitHub login, ``user:…``, ``slack:…``, ``system:…``; None for
    # the agent's.
    sender_id: str | None
    # The sender's display name, as the conversation introduced them.
    sender_name: str | None = None
    # When it was sent, for a message the runtime timed.
    sent_at: datetime | None

    @classmethod
    def of(
        cls, message: Mapping[str, JsonValue], names: Mapping[str, str] | None = None
    ) -> Self | None:
        """``message`` when a person or the agent wrote it, with text; else ``None``. ``names``
        are the display names the conversation introduced, by sender id."""
        match message.get("type"):
            case "human":
                role: Literal["user", "assistant"] = "user"
            case "ai":
                role = "assistant"
            case _:
                return None
        provenance = Provenance.of(message)
        if provenance is not None and provenance.kind == "context":
            return None
        message_id, text = message.get("id"), cls._text(message.get("content"))
        if not isinstance(message_id, str) or not text.strip():
            return None
        sender = provenance.sender if provenance is not None and role == "user" else None
        return cls(
            id=message_id,
            role=role,
            text=text,
            # A GitHub sender reads as its login, as the plugin API has always named them.
            sender_id=sender.removeprefix("github:") if sender is not None else None,
            sender_name=(names or {}).get(sender) if sender is not None else None,
            sent_at=cls._sent_at(message.get("response_metadata")),
        )

    @classmethod
    def all_in(cls, messages: Sequence[JsonValue]) -> list[Self]:
        """Those of ``messages`` a person or the agent wrote, in order."""
        names = cls._introduced_names(messages)
        return [
            written
            for message in messages
            if isinstance(message, dict) and (written := cls.of(message, names)) is not None
        ]

    @classmethod
    async def of_thread(cls, thread_id: str) -> list[Self]:
        """What people and the agent wrote in the thread, oldest first; none for an
        unknown thread."""
        state = await THREADS.state(thread_id, select=["values.messages"])
        values = state.get("values") if state is not None else None
        messages = values.get("messages") if isinstance(values, dict) else None
        return cls.all_in(messages if isinstance(messages, list) else [])

    @staticmethod
    def _introduced_names(messages: Sequence[JsonValue]) -> dict[str, str]:
        """The display name of each person and system the harness introduced, by id; a later
        introduction of the same id wins.

        Only an introduction the harness stamped as itself (``context`` provenance naming
        the entity) counts, never text a tool returned. A field starts a line; an indented
        line continues the field before it, so a multiline value never reads as a field.
        Older introductions held each field as a child element.
        """
        names: dict[str, str] = {}
        for message in messages:
            if not isinstance(message, dict) or message.get("type") != "human":
                continue
            provenance = Provenance.of(message)
            if provenance is None or provenance.kind != "context":
                continue
            content = message.get("content")
            for block in content if isinstance(content, list) else [content]:
                text = block.get("text") if isinstance(block, dict) else block
                if not isinstance(text, str) or not text.startswith("<dynamic-context"):
                    continue
                try:
                    root = ElementTree.fromstring(text)
                except ElementTree.ParseError:
                    continue
                entity = root.get("id")
                if root.get("kind") not in ("person", "system") or entity != provenance.sender:
                    continue
                name = next(
                    (
                        value.strip()
                        for line in (root.text or "").splitlines()
                        if not line[:1].isspace()
                        for field, _, value in [line.partition(":")]
                        if field == "display_name" and value.strip()
                    ),
                    (root.findtext("display_name") or "").strip() or None,
                )
                if name:
                    names[entity] = name
        return names

    @staticmethod
    def _text(content: JsonValue) -> str:
        """What the message says: an input envelope's authored text, else its text blocks."""
        if authored := input_message_text(content):
            return authored
        if isinstance(content, str):
            return content
        blocks = content if isinstance(content, list) else []
        return "".join(
            text
            for block in blocks
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(text := block.get("text"), str)
        )

    @staticmethod
    def _sent_at(metadata: JsonValue) -> datetime | None:
        stamped = metadata.get("created_at") if isinstance(metadata, dict) else None
        try:
            return datetime.fromisoformat(stamped) if isinstance(stamped, str) else None
        except ValueError:
            return None
