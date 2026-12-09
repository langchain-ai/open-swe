from collections.abc import Sequence
from datetime import timedelta
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
from pydantic import JsonValue
from runtime_api.catalog import InboxSpec
from runtime_api.provenance import Provenance
from sqlalchemy import event, func, update

from openswe.input_messages import RunMessage
from openswe.message_queue import QueuedMessage
from openswe.tasks.messages import TaskMessage
from openswe.threads.inbox import Taken, ThreadInbox
from openswe.utils.thread_ops import queue_system_note_for_thread
from openswe.webhooks.event_matches import EventMatch


def _envelope(message: RunMessage) -> str:
    """The message's envelope text, whether its content is a string or blocks."""
    content = message["content"]
    if isinstance(content, str):
        return content
    return "".join(block["text"] for block in content if block.get("type") == "text")


async def _read() -> Taken:
    return await ThreadInbox("thread-1").read(InboxSpec(surface="web"))


async def _seed_every_part(thread_id: str) -> None:
    """Two rows in each part of the inbox, and one in each that the read must leave."""
    from openswe.database import postgres
    from openswe.tasks.store import Task

    task, _ = await Task.reserve_worker(
        "coordinator",
        thread_id,
        title="Repair login",
        instructions="Fix login",
        model="openai:gpt-5.5",
        effort="high",
    )
    async with postgres.session() as session:
        for n in (1, 2):
            await TaskMessage(
                task_id=task.id,
                thread_id=thread_id,
                delivery_id=f"follow-up:{n}",
                content=f"task message {n}",
                run_config={},
            ).record(session)
            await EventMatch(
                thread_id=thread_id,
                source="sandbox",
                delivery_id=f"m:{n}",
                content=f"match {n}",
                run_config={},
            ).record(session)
        await TaskMessage(
            task_id=task.id,
            thread_id="other-thread",
            delivery_id="elsewhere",
            content="another thread's",
            run_config={},
        ).record(session)
    for n in (1, 2):
        await queue_system_note_for_thread(thread_id, f"note {n}")
    await queue_system_note_for_thread("other-thread", "another thread's note")


@pytest.mark.asyncio
async def test_inbox_read_is_one_statement(registry_db: None) -> None:
    from openswe.database import postgres

    await _seed_every_part("thread-1")
    await TaskMessage.owed("thread-1")  # The pool holds a warm connection, as in a live run.
    seen: list[str] = []

    def began(conn: object) -> None:
        seen.append("BEGIN")

    def committed(conn: object) -> None:
        seen.append("COMMIT")

    def executed(conn: object, cursor: object, statement: str, *args: object) -> None:
        seen.append(statement.split(maxsplit=1)[0])

    def checked_out(*args: object) -> None:
        seen.append("checkout")

    engine = postgres.engine().sync_engine
    listeners = (
        (engine, "begin", began),
        (engine, "commit", committed),
        (engine, "before_cursor_execute", executed),
        (engine, "checkout", checked_out),
    )
    for target, name, listener in listeners:
        event.listen(target, name, listener)
    try:
        taken = await ThreadInbox("thread-1").read(InboxSpec(events=True, surface="web"))
    finally:
        for target, name, listener in listeners:
            event.remove(target, name, listener)

    assert seen == ["checkout", "BEGIN", "SELECT", "COMMIT"]
    assert len(taken.queued) == 2
    assert len(taken.events) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("events", [True, False])
async def test_inbox_reads_what_each_part_reads_on_its_own(registry_db: None, events: bool) -> None:
    from openswe.database import postgres

    await _seed_every_part("thread-1")
    async with postgres.session() as session:
        # Delivered or out of the retention window: neither is read.
        await session.execute(
            update(TaskMessage)
            .where(TaskMessage.delivery_id == "follow-up:1")
            .values(delivered_at=func.now())
        )
        await session.execute(
            update(EventMatch)
            .where(EventMatch.delivery_id == "m:1")
            .values(matched_at=func.now() - timedelta(days=365))
        )

    rows = await ThreadInbox("thread-1")._rows(InboxSpec(events=events, surface="web"))

    def ids(models: Sequence[TaskMessage | EventMatch]) -> list[UUID]:
        return [model.id for model in models]

    messages, pending, queued = rows
    if events:
        assert ids(messages) == ids(await TaskMessage.owed("thread-1"))
        assert ids(pending) == ids(await EventMatch.owed("thread-1"))
        assert [message.content for message in messages] == ["task message 2"]
        assert [match.content for match in pending] == ["match 2"]
    else:
        assert (messages, pending) == ([], [])
    expected = await QueuedMessage.for_thread("thread-1")
    assert [message.seq for message in queued] == [message.seq for message in expected]
    assert [message.content for message in queued] == [message.content for message in expected]
    assert len(queued) == 2


@pytest.mark.asyncio
async def test_a_failed_inbox_read_takes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ThreadInbox, "_rows", AsyncMock(side_effect=RuntimeError("lost")))

    taken = await ThreadInbox("thread-1").read(InboxSpec(events=True, surface="web"))

    assert taken == Taken()


@pytest.mark.asyncio
async def test_system_notes_reach_the_agent_without_waiting_in_the_dashboard(
    registry_db: None,
) -> None:
    from openswe.threads.handlers import get_dashboard_thread_queued_messages

    await queue_system_note_for_thread("thread-1", "Review accepted")

    with patch("openswe.threads.handlers._authorized_thread", AsyncMock()):
        assert await get_dashboard_thread_queued_messages("thread-1", "octocat") == []
    taken = await _read()
    envelope = _envelope(taken.messages[0])
    assert envelope.startswith(
        '<input-message sender="system:slack-note" surface="automation" kind="system">'
    )
    assert envelope.count("<input-message") == 1
    assert "Review accepted" in envelope


@pytest.mark.asyncio
async def test_a_follow_up_queued_in_the_old_format_still_reaches_the_agent(
    registry_db: None,
) -> None:
    # As a person's dashboard follow-up was queued before each became a run of its own.
    await QueuedMessage.put(
        "thread-1",
        {
            "text": "Check logout too",
            "sender": {"id": "github:octocat", "platform": "github", "github_login": "octocat"},
            "queue_id": "8a60896d-65ca-4e40-8a2d-1fbe81777004",
            "surface": "web",
        },
    )

    [message] = (await _read()).messages

    assert "Check logout too" in _envelope(message)
    # The id the transcript recorded it by when it was sent.
    assert message.get("id") == "8a60896d-65ca-4e40-8a2d-1fbe81777004"
    provenance = Provenance.of(message)
    assert provenance is not None and provenance.human
    assert (provenance.sender, provenance.surface) == ("github:octocat", "web")


@pytest.mark.asyncio
async def test_inbox_receives_only_the_messages_it_read(registry_db: None) -> None:
    await queue_system_note_for_thread("thread-1", "first")
    taken = await _read()
    await queue_system_note_for_thread("thread-1", "queued after the read")

    await ThreadInbox("thread-1").receive(taken.queued)

    [left] = await QueuedMessage.for_thread("thread-1")
    assert left.run_message is not None
    assert "queued after the read" in _envelope(left.run_message)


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
    monkeypatch.setattr(ThreadInbox, "_rows", AsyncMock(return_value=([], matches, [])))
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
