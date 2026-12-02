import pytest

from openswe.message_queue import QueuedMessage
from openswe.ui_invalidations import Topic, outbox
from openswe.utils import thread_ops


@pytest.mark.asyncio
async def test_queued_messages_show_who_sent_what_and_refresh_their_thread(registry_db) -> None:
    dashboard = {"id": "github:alice", "github_login": "alice", "platform": "github"}
    slack = {"id": "slack:U1", "display_name": "<@U1>", "platform": "slack"}
    await thread_ops.queue_message_for_thread("thread-1", [{"type": "text", "text": "Use main"}])
    await thread_ops.queue_message_for_thread("thread-1", {"text": "Ping", "sender": dashboard})
    await thread_ops.queue_message_for_thread("thread-1", {"text": "DB is down", "sender": slack})

    previews = [await message.preview() for message in await QueuedMessage.for_thread("thread-1")]

    assert [(preview.text, preview.sender) for preview in previews] == [
        ("Use main", None),
        ("Ping", "alice"),
        ("DB is down", None),
    ]
    topic = Topic.THREAD_QUEUES.keyed("thread-1")
    assert await outbox.invalidated_since({topic: 5}) == {topic}
