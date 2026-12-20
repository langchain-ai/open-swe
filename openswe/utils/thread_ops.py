"""Shared LangGraph thread helpers.

The webhook triggers (Slack / Linear / GitHub) dispatch through
``openswe.dispatch.dispatch_agent_run`` with ``multitask_strategy="interrupt"``,
so they no longer need a busy-check or an in-process lock. The message queue
(``openswe.message_queue``) holds the notes Slack and background work leave for a
run already in flight.
"""

import logging
from urllib.parse import urlsplit, urlunsplit

from fastapi import HTTPException
from langgraph_sdk import get_client

from openswe.config import ENV
from openswe.input_messages import system_input
from openswe.message_queue import QueuedContent, QueuedMessage

logger = logging.getLogger(__name__)


def langgraph_url() -> str:
    return ENV.LANGGRAPH_URL.get()


class LangGraphOrigin:
    """The LangGraph server's own origin.

    WebSocket clients connect here directly: the dashboard's public origin can be a
    proxy that forwards only plain HTTP.
    """

    @staticmethod
    def websocket_url(path: str) -> str:
        """``path``, already quoted, under the LangGraph URL's base path, as ``ws`` or ``wss``."""
        parsed = urlsplit(langgraph_url())
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise HTTPException(500, "invalid LANGGRAPH_URL for WebSockets")
        scheme = "wss" if parsed.scheme == "https" else "ws"
        return urlunsplit((scheme, parsed.netloc, f"{parsed.path.rstrip('/')}{path}", "", ""))


def langgraph_client():
    return get_client()


async def queue_system_note_for_thread(thread_id: str, note: str) -> bool:
    """Queue internal context without exposing it as a person's pending message."""
    message = system_input(
        note, {"sender_id": "system:slack-note", "surface": "automation", "kind": "system"}
    )
    return await queue_message_for_thread(thread_id, dict(message))


async def queue_message_for_thread(thread_id: str, message_content: QueuedContent) -> bool:
    """Queue a message, as its writer built it, for a busy thread's next model call."""
    try:
        await QueuedMessage.put(thread_id, message_content)
        logger.info("Queued message for thread %s", thread_id)
        return True
    except Exception:
        logger.exception("Failed to queue message for thread %s", thread_id)
        return False
