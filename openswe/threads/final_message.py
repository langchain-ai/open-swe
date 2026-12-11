"""The last thing a thread's agent said, kept in its index entry.

Listing threads shows each one's outcome. Read from the thread's state, that costs its
whole message history, which on a long thread is megabytes, so the run-complete webhook,
which carries the state anyway, records the outcome as the run settles. Webhooks can
arrive out of order, so each outcome keeps the end time of its run and an older run's
never replaces a newer one's.
"""

import logging
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from openswe.input_messages import input_message_text
from openswe.threads import index

logger = logging.getLogger(__name__)

KEY: Final = "final_message"
# When the run that left it ended.
AT_KEY: Final = "final_message_at"
# What a listing shows of it.
LIMIT: Final = 500


def value(record: Any, key: str) -> Any:
    return record.get(key) if isinstance(record, Mapping) else getattr(record, key, None)


def message_content(message: Any) -> Any:
    return value(message, "content")


def message_kind(message: Any) -> str:
    kind = value(message, "type") or value(message, "role")
    return kind.lower() if isinstance(kind, str) else ""


def plain_message_text(content: Any) -> str | None:
    structured = input_message_text(content)
    if structured:
        return structured
    values = content if isinstance(content, list) else [content]
    texts: list[str] = []
    for item in values:
        if isinstance(item, Mapping):
            block_type = item.get("type")
            if block_type not in {None, "text"}:
                continue
            text = item.get("text")
        else:
            text = item
        if not isinstance(text, str):
            continue
        stripped = text.strip()
        if not stripped or stripped.startswith(("<dynamic-context", "<system-instructions")):
            continue
        if stripped.startswith("<input-message"):
            continue
        texts.append(stripped)
    combined = "\n\n".join(texts).strip()
    return combined or None


def of(messages: Sequence[object]) -> str | None:
    """The text of the last assistant message that calls no tools."""
    for message in reversed(messages):
        if message_kind(message) in {"ai", "assistant"} and not value(message, "tool_calls"):
            if text := plain_message_text(message_content(message)):
                return text
    return None


async def record(thread_id: str, state: object, run_ended_at: object) -> None:
    """Keep the outcome of the run that left ``state`` and ended at ``run_ended_at``; a state
    without one, or a run that ended before the recorded one, keeps the last."""
    messages = value(state, "messages") if state is not None else None
    if not isinstance(messages, list) or (outcome := of(messages)) is None:
        return
    try:
        ended_at = datetime.fromisoformat(run_ended_at) if isinstance(run_ended_at, str) else None
    except ValueError:
        ended_at = None
    if ended_at is None or ended_at.tzinfo is None:
        logger.debug("A run completion without its end time records no outcome")
        return
    try:
        await index.update_unless_newer(
            thread_id, {KEY: outcome[:LIMIT]}, stamp_key=AT_KEY, stamp=ended_at
        )
    except Exception:
        logger.warning(
            "Could not record the thread's final message",
            extra={"thread_id": thread_id},
            exc_info=True,
        )
