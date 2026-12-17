from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from langchain_core.tools import BaseTool, StructuredTool
from managed_deepagents import ScheduleNotFoundError
from tools.schedules import cancel_schedule, list_schedules, schedule

PERSON = SimpleNamespace(kind="person", id="alice")
AGENT = SimpleNamespace(kind="agent", id="robin")


@pytest.mark.parametrize(
    ("principal", "kwargs", "want_owner", "want_create", "want_reply"),
    [
        pytest.param(
            PERSON,
            {"in_minutes": 30},
            {"type": "user"},
            {"new_thread": False},
            "Scheduled s1.",
            id="person follows up in this thread",
        ),
        pytest.param(
            PERSON,
            {"cron": "0 9 * * 1", "tz": "America/Los_Angeles"},
            {"type": "user"},
            {"cron": "0 9 * * 1", "timezone": "America/Los_Angeles", "new_thread": False},
            "Scheduled s1.",
            id="person repeats a task in this thread",
        ),
        pytest.param(
            AGENT,
            {"in_minutes": 5},
            {"type": "agent"},
            {"new_thread": False},
            "Scheduled s1.",
            id="run with no person schedules as the agent",
        ),
        pytest.param(
            PERSON,
            {},
            None,
            None,
            "Give exactly one of in_minutes or cron.",
            id="neither time is refused",
        ),
        pytest.param(
            PERSON,
            {"in_minutes": 5, "cron": "0 9 * * *"},
            None,
            None,
            "Give exactly one of in_minutes or cron.",
            id="both times are refused",
        ),
    ],
)
async def test_schedule(principal, kwargs, want_owner, want_create, want_reply) -> None:
    runtime = _runtime(principal)
    before = datetime.now(UTC)
    reply = await _call(schedule, "Check the deploy", runtime, **kwargs)
    assert reply == want_reply
    if want_create is None:
        runtime.schedules.create.assert_not_awaited()
        return
    created = runtime.schedules.create.await_args.kwargs
    assert created["owner"] == want_owner
    assert created["prompt"] == "Check the deploy"
    assert {key: created[key] for key in want_create} == want_create
    if "in_minutes" in kwargs:
        assert created["at"] >= before + timedelta(minutes=kwargs["in_minutes"])


async def test_list_schedules_shows_each_schedule_or_none() -> None:
    runtime = _runtime(PERSON)
    runtime.schedules.list.return_value = {
        "items": [{"id": "s1", "cron": "0 9 * * 1", "paused": True, "prompt": "Weekly digest"}]
    }
    assert await _call(list_schedules, runtime) == "s1 0 9 * * 1 (paused): Weekly digest"
    runtime.schedules.list.return_value = {"items": []}
    assert await _call(list_schedules, runtime) == "No schedules."


async def test_cancel_schedule_reports_a_missing_schedule() -> None:
    runtime = _runtime(PERSON)
    assert await _call(cancel_schedule, "s1", runtime) == "Cancelled s1."
    runtime.schedules.delete.side_effect = ScheduleNotFoundError()
    assert await _call(cancel_schedule, "s2", runtime) == "No schedule s2 of yours."


def _runtime(principal: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(
        server_info=SimpleNamespace(principal=principal),
        schedules=SimpleNamespace(
            create=AsyncMock(return_value={"id": "s1"}),
            list=AsyncMock(),
            delete=AsyncMock(),
        ),
    )


async def _call(tool: BaseTool, *args: object, **kwargs: object) -> Any:
    assert isinstance(tool, StructuredTool)
    assert tool.coroutine is not None
    return await tool.coroutine(*args, **kwargs)
