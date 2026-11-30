from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
from pydantic import JsonValue
from runtime_api.catalog import InboxSpec

from openswe.input_messages import RunMessage
from openswe.message_queue import QueuedMessage
from openswe.middleware.require_user_reply import ReplySurface
from openswe.threads.inbox import Taken, ThreadInbox
from openswe.utils.thread_ops import queue_system_note_for_thread


def _envelope(message: RunMessage) -> str:
    """The message's envelope text, whether its content is a string or blocks."""
    content = message["content"]
    if isinstance(content, str):
        return content
    return "".join(block["text"] for block in content if block.get("type") == "text")


async def _read(surface: ReplySurface = "web") -> Taken:
    return await ThreadInbox("thread-1").read("run-1", InboxSpec(surface=surface))


@pytest.mark.asyncio
async def test_inbox_announces_the_move_to_web_only_once(registry_db: None) -> None:
    await QueuedMessage.put(
        "thread-1",
        {
            "text": "and another thing",
            "source": "dashboard",
            "queue_id": "8a60896d-65ca-4e40-8a2d-1fbe81777002",
            "sender": {
                "id": "github:octocat",
                "platform": "github",
                "github_login": "octocat",
            },
        },
    )

    taken = await _read("web")

    envelopes = [_envelope(message) for message in taken.messages]
    assert not any("system:dashboard-handoff" in envelope for envelope in envelopes)


@pytest.mark.asyncio
async def test_system_notes_reach_the_agent_without_waiting_in_the_dashboard(
    registry_db: None,
) -> None:
    from openswe.threads.handlers import get_dashboard_thread_queued_messages

    await queue_system_note_for_thread("thread-1", "Review accepted")

    with patch("openswe.threads.handlers._authorized_thread", AsyncMock()):
        assert await get_dashboard_thread_queued_messages("thread-1", "octocat") == []
    await QueuedMessage.put("thread-1", {"text": "My follow-up"})
    with patch("openswe.threads.handlers._authorized_thread", AsyncMock()):
        previews = await get_dashboard_thread_queued_messages("thread-1", "octocat")
    assert [preview.text for preview in previews] == ["My follow-up"]
    taken = await _read()
    envelope = _envelope(taken.messages[0])
    assert envelope.startswith(
        '<input-message sender="system:slack-note" surface="automation" kind="system">'
    )
    assert envelope.count("<input-message") == 1
    assert "Review accepted" in envelope
    assert "My follow-up" in _envelope(taken.messages[-1])
    await ThreadInbox("thread-1").receive(taken.queued)
    assert await QueuedMessage.for_thread("thread-1") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("system_note", [False, True])
async def test_inbox_keeps_slack_for_a_message_relayed_by_another_thread(
    registry_db: None, system_note: bool
) -> None:
    await QueuedMessage.put(
        "thread-1",
        {
            "text": "Pushed the fix",
            "relayed_from_thread_id": "worker-thread",
            "queue_id": "8a60896d-65ca-4e40-8a2d-1fbe81777003",
            "sender": {"id": "github:octocat", "platform": "github", "github_login": "octocat"},
        },
    )

    if system_note:
        await queue_system_note_for_thread("thread-1", "Review accepted")

    taken = await _read("slack")

    assert taken.reply_surface is None
    envelopes = "".join(_envelope(message) for message in taken.messages)
    assert "system:dashboard-handoff" not in envelopes
    assert 'surface="automation"' in envelopes
    assert 'relayed_from_thread="worker-thread"' in envelopes
    assert taken.state_update("run-1") == {
        "relayed_from_thread_id": "worker-thread",
        "relay_run_id": "run-1",
    }

    await ThreadInbox("thread-1").receive(taken.queued)
    await queue_system_note_for_thread("thread-1", "Another review accepted")
    notes = await _read("slack")
    assert notes.queued
    assert notes.state_update("run-1") == {}

    await QueuedMessage.put("thread-1", {"text": "My follow-up", "source": "dashboard"})
    direct = await _read("slack")
    assert direct.state_update("run-1") == {
        "reply_surface": "web",
        "relayed_from_thread_id": None,
        "relay_run_id": "run-1",
    }


@pytest.mark.asyncio
async def test_inbox_receives_only_the_follow_ups_it_read(
    registry_db: None,
) -> None:
    await QueuedMessage.put("thread-1", {"text": "first", "image_urls": ["https://img.test/a.png"]})

    async def build_and_queue(payload: dict[str, Any], *, model_id: str | None) -> list:
        await QueuedMessage.put("thread-1", {"text": "queued during the image fetch"})
        return [{"type": "text", "text": payload["text"]}]

    with (
        patch(
            "openswe.threads.inbox._resolve_thread_model_id",
            return_value=None,
        ),
        patch(
            "openswe.threads.inbox._build_blocks_from_payload",
            side_effect=build_and_queue,
        ),
    ):
        taken = await _read()

    assert "first" in _envelope(taken.messages[-1])
    await ThreadInbox("thread-1").receive(taken.queued)
    assert [message.content for message in await QueuedMessage.for_thread("thread-1")] == [
        {"text": "queued during the image fetch"}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requester_id", "background"), [(None, False), (uuid4(), True), (uuid4(), False)]
)
async def test_a_run_holds_the_events_it_was_started_with_once_prepared(
    registry_db: None, requester_id: UUID | None, background: bool
) -> None:
    from runtime_api.loop import InboxItems, InboxRead, InboxReceipt, Prepare

    from openswe.agent_api.run_calls import TokenRun
    from openswe.agent_api.run_kinds import RunKind
    from openswe.agent_api.tokens import AgentTurnSettings, RemoteRun, RunSettings
    from openswe.database import postgres
    from openswe.webhooks.event_matches import EventMatch

    class Parts(RunKind):
        assistant_id = "agent"

    configurable: dict[str, JsonValue] = (
        {"background_requester_id": str(requester_id)} if requester_id else {}
    )
    carried = EventMatch(
        thread_id="thread-1",
        source="sandbox",
        delivery_id="m:1",
        content="ran",
        run_config=configurable,
    )
    pending = EventMatch(
        thread_id="thread-1",
        source="sandbox",
        delivery_id="m:2",
        content="ran",
        run_config=configurable,
    )
    other = EventMatch(
        thread_id="thread-1",
        source="sandbox",
        delivery_id="m:3",
        content="Someone else's command finished",
        run_config={"background_requester_id": str(uuid4())},
    )
    async with postgres.session() as session:
        for match in (carried, pending, other):
            await match.record(session)
    run = RemoteRun(
        thread_id="thread-1",
        assistant_id="agent",
        configurable=configurable if background else {},
        settings=RunSettings(
            agent=AgentTurnSettings(title_model_id="test", profile_user_id=requester_id)
        ),
        metadata={"event_match_ids": [str(carried.id), str(other.id)]},
    )

    # The thread has no sandbox here: MDA opened none for the run.
    asked = Prepare(
        run_id="run-1",
        inbox=InboxRead(run_id="run-1", spec=InboxSpec(events=True, surface="web")),
    )
    prepared = await TokenRun.answer(Parts(), run, "prepare", asked.model_dump(mode="json"))

    assert [match.id for match in await EventMatch.owed("thread-1")] == [pending.id, other.id]
    # The first model call's inbox read comes back with the preparation: it holds what
    # the run was not started with, which stays owed until the run receives it.
    assert isinstance(prepared, dict) and isinstance(inbox := prepared["inbox"], dict)
    assert inbox["items"] == {"queued": [], "events": [str(pending.id)]}
    await TokenRun.answer(
        Parts(),
        run,
        "inbox_received",
        InboxReceipt(items=InboxItems(events=[pending.id, other.id])).model_dump(mode="json"),
    )
    assert [match.id for match in await EventMatch.owed("thread-1")] == [other.id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requester", "background"),
    [("bob", True), ("carol", True), (None, False), ("bob", False), ("carol", False)],
)
async def test_active_run_inbox_keeps_other_background_requesters_owed(
    monkeypatch: pytest.MonkeyPatch, requester: str | None, background: bool
) -> None:
    from runtime_api.loop import InboxRead

    from openswe.agent_api.run_calls import TokenRun
    from openswe.agent_api.run_kinds import RunKind
    from openswe.agent_api.tokens import AgentTurnSettings, RemoteRun, RunSettings
    from openswe.tasks.messages import TaskMessage
    from openswe.webhooks.event_matches import EventMatch

    class Parts(RunKind):
        assistant_id = "agent"

    people = {"bob": uuid4(), "carol": uuid4()}
    matches = [
        EventMatch(
            thread_id="thread-1",
            source="sandbox",
            delivery_id=f"monitor:{person}",
            content="Command finished",
            run_config={"background_requester_id": str(people[person])} if person else {},
        )
        for person in ("bob", "carol", None, "bob")
    ]
    monkeypatch.setattr(EventMatch, "owed", AsyncMock(return_value=matches))
    monkeypatch.setattr(TaskMessage, "owed", AsyncMock(return_value=[]))
    monkeypatch.setattr(QueuedMessage, "for_thread", AsyncMock(return_value=[]))
    run = RemoteRun(
        thread_id="thread-1",
        assistant_id="agent",
        configurable={"background_requester_id": str(people[requester])}
        if background and requester
        else {},
        settings=RunSettings(
            agent=AgentTurnSettings(
                title_model_id="test",
                profile_user_id=people["carol" if requester == "bob" else "bob"]
                if background
                else people.get(requester)
                if requester
                else None,
            )
        ),
    )
    answered = await TokenRun.answer(
        Parts(),
        run,
        "inbox",
        InboxRead(run_id="run-1", spec=InboxSpec(events=True, surface="web")).model_dump(
            mode="json"
        ),
    )
    assert isinstance(answered, dict) and isinstance(items := answered["items"], dict)
    allowed = {people[requester]} if requester else {None}
    if not background:
        allowed.add(None)
    expected = [str(match.id) for match in matches if match.background_requester_id in allowed]
    assert items["events"] == expected
