"""Shared LangGraph thread helpers.

The webhook triggers (Slack / Linear / GitHub) dispatch through
``openswe.dispatch.dispatch_agent_run`` with ``multitask_strategy="interrupt"``,
so they no longer need a busy-check or an in-process lock. The message queue
(``openswe.message_queue``) holds the notes Slack and background work leave for a
run already in flight.
"""

import logging

from langgraph_sdk import get_client

from openswe.config import ENV
from openswe.input_messages import system_input
from openswe.message_queue import QueuedContent, QueuedMessage

logger = logging.getLogger(__name__)


def langgraph_url() -> str:
    return ENV.LANGGRAPH_URL.get()


def langgraph_client():
    return get_client(url=langgraph_url())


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
