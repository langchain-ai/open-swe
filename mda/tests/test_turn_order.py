import asyncio
from unittest.mock import MagicMock

from langchain_core.messages import AIMessage, ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from rt.turn_order import TurnOrder


async def test_a_last_call_runs_after_its_turns_other_calls() -> None:
    turn = AIMessage(
        content="",
        tool_calls=[
            {"name": "publish_review", "args": {}, "id": "publish"},
            {"name": "update_finding", "args": {}, "id": "update"},
        ],
    )
    order = TurnOrder()
    finished: list[str] = []

    async def call(request: ToolCallRequest) -> ToolMessage:
        if request.tool_call["id"] == "update":
            await asyncio.sleep(0.05)
        finished.append(request.tool_call["id"] or "")
        return ToolMessage(content="", tool_call_id=request.tool_call["id"])

    def request(index: int) -> ToolCallRequest:
        return ToolCallRequest(
            tool_call=turn.tool_calls[index],
            tool=None,
            state={"messages": [turn]},
            runtime=MagicMock(),
        )

    await asyncio.gather(
        order.run(request(0), call, frozenset({"publish_review"})),
        order.run(request(1), call, frozenset({"publish_review"})),
    )

    assert finished == ["update", "publish"]
