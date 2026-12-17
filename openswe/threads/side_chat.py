"""Side chats: a thread that asks about another while that one keeps running.

A side chat starts with a reference to the other thread and a transcript of its
conversation so far, attached as a file its agent can read and search, so it answers from
what that thread already knows without adding anything to it. It is its owner's private
thread and stays out of thread lists; the desktop opens it in a split pane beside the
thread it asks about.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from fastapi import HTTPException
from pydantic import JsonValue
from runtime_api.provenance import Provenance

from openswe.input_messages import SystemIdentity
from openswe.prompts import prompt
from openswe.threads.index import IndexedThread
from openswe.threads.store import THREADS
from openswe.threads.summary import thread_is_promptable

SIDE_OF_KEY: Final = "side_of"
SYSTEM: Final[SystemIdentity] = {
    "id": "system:side-chat",
    "display_name": "Side chat",
    "platform": "open-swe",
}
_MAX_TRANSCRIPT_BYTES: Final = 9 * 1024 * 1024
_MAX_TOOL_RESULT_CHARS: Final = 20_000


@dataclass(frozen=True)
class SideChat:
    """The thread a new side chat asks about, and its conversation as the chat started."""

    parent: IndexedThread
    transcript: bytes

    @classmethod
    async def requested(
        cls,
        configurable: Mapping[str, object],
        profile: Mapping[str, object],
        *,
        login: str,
    ) -> SideChat | None:
        """The side chat a new thread's first run asks for, if any, refused unless the
        sender turned side chats on and may post in the thread it asks about."""
        parent_id = configurable.get(SIDE_OF_KEY)
        if parent_id is None:
            return None
        if profile.get("experimental_side_chat") is not True:
            raise HTTPException(403, "Side chats are not turned on")
        if not isinstance(parent_id, str) or not parent_id:
            raise HTTPException(422, "side_of must be a thread id")
        parent = await THREADS.get(parent_id)
        if parent is None or not thread_is_promptable(parent.metadata, login):
            raise HTTPException(404, "Thread not found")
        state = await THREADS.state_of(parent, select=["values.messages"])
        values = state.get("values")
        messages = values.get("messages") if isinstance(values, dict) else None
        held = messages if isinstance(messages, list) else []
        text = "\n\n".join(entry for message in held if (entry := cls._entry(message)))
        return cls(parent, text.encode()[-_MAX_TRANSCRIPT_BYTES:])

    @staticmethod
    def _entry(message: JsonValue) -> str | None:
        """One message of the transcript, or None for guidance only its runs needed."""
        if not isinstance(message, dict):
            return None
        provenance = Provenance.of(message)
        if provenance is not None and provenance.kind == "context":
            return None
        kind = message.get("type")
        text = SideChat._text(message.get("content"))
        if kind == "tool":
            cut = len(text) - _MAX_TOOL_RESULT_CHARS
            clipped = f"\n[{cut} more characters cut]" if cut > 0 else ""
            return (
                f"## tool result: {message.get('name')}\n{text[:_MAX_TOOL_RESULT_CHARS]}{clipped}"
            )
        calls = message.get("tool_calls")
        called = [
            f"→ {call.get('name')}({json.dumps(call.get('args'))})"
            for call in (calls if isinstance(calls, list) else [])
            if isinstance(call, dict)
        ]
        return f"## {kind}\n" + "\n".join([text, *called]).strip()

    @staticmethod
    def _text(content: JsonValue) -> str:
        if isinstance(content, str):
            return content
        if not isinstance(content, list):
            return ""
        return "\n".join(SideChat._block_text(block) for block in content)

    @staticmethod
    def _block_text(block: JsonValue) -> str:
        if isinstance(block, str):
            return block
        if not isinstance(block, dict):
            return ""
        if block.get("type") == "text":
            return str(block.get("text", ""))
        return f"[{block.get('type')}]"

    @staticmethod
    def keeps_unlisted(metadata: Mapping[str, object]) -> bool:
        """Whether a thread stays out of thread lists however long it is continued."""
        return bool(metadata.get(SIDE_OF_KEY))

    @property
    def transcript_name(self) -> str:
        return f"thread-{self.parent.thread_id}.md"

    def metadata(self) -> dict[str, JsonValue]:
        return {SIDE_OF_KEY: self.parent.thread_id, "unlisted": True}

    def notice(self) -> tuple[SystemIdentity, str]:
        return SYSTEM, prompt(
            "runs/side-chat",
            thread_id=self.parent.thread_id,
            transcript=self.transcript_name,
        )
