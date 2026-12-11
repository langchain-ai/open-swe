from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from openswe.threads import final_message, index

_ENDED = "2026-12-11T20:00:00+00:00"


async def test_a_settled_run_records_its_last_reply_for_listings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run-complete webhook's state names the outcome, cut to what a listing shows."""
    update = AsyncMock()
    monkeypatch.setattr(final_message.index, "update_unless_newer", update)
    reply = "Opened the backport. " * 40
    await final_message.record(
        "thread-1",
        {
            "messages": [
                {"type": "human", "content": "backport it"},
                {"type": "ai", "content": reply},
                {"type": "ai", "content": "", "tool_calls": [{"name": "read_file"}]},
                {"type": "tool", "content": "tool output"},
            ]
        },
        _ENDED,
    )
    update.assert_awaited_once_with(
        "thread-1",
        {"final_message": reply.strip()[:500]},
        stamp_key="final_message_at",
        stamp=datetime.fromisoformat(_ENDED),
    )


@pytest.mark.parametrize(
    ("state", "ended_at"),
    [
        (None, _ENDED),
        ({}, _ENDED),
        ({"messages": []}, _ENDED),
        ({"messages": [{"type": "human", "content": "hi"}]}, _ENDED),
        ({"messages": [{"type": "ai", "content": "done"}]}, None),
        ({"messages": [{"type": "ai", "content": "done"}]}, "not a time"),
        ({"messages": [{"type": "ai", "content": "done"}]}, "2026-12-11T20:00:00"),
    ],
)
async def test_a_run_without_a_reply_or_end_time_keeps_the_last_recorded_one(
    monkeypatch: pytest.MonkeyPatch, state: object, ended_at: object
) -> None:
    update = AsyncMock()
    monkeypatch.setattr(final_message.index, "update_unless_newer", update)
    await final_message.record("thread-1", state, ended_at)
    update.assert_not_awaited()


@pytest.mark.usefixtures("registry_db")
async def test_an_older_runs_late_completion_keeps_the_newer_reply() -> None:
    """Webhooks can arrive out of order; the listing keeps the reply of the run that ended last."""
    await index.create("thread-late", runtime="mda", metadata={"owner_login": "ada"})

    def settled(text: str) -> dict[str, object]:
        return {"messages": [{"type": "ai", "content": text}]}

    await final_message.record("thread-late", settled("Backport merged."), "2026-12-11T20:05:00Z")
    await final_message.record("thread-late", settled("Backport opened."), "2026-12-11T20:00:00Z")
    thread = await index.get("thread-late")
    assert thread is not None
    assert thread.metadata["final_message"] == "Backport merged."

    await final_message.record("thread-late", settled("Backport released."), "2026-12-11T20:10:00Z")
    thread = await index.get("thread-late")
    assert thread is not None
    assert thread.metadata["final_message"] == "Backport released."
