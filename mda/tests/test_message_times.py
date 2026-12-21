from datetime import datetime

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware.types import AgentState
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.runtime import Runtime
from rt.message_times import MessageTimesMiddleware


@tool
def look() -> str:
    """Look around."""
    return "a room"


class _StampsBeforeModel(MessageTimesMiddleware):
    """Stamps from a node of its own; the runtime's graph stamps from one it already runs."""

    async def abefore_model(self, state: AgentState, runtime: Runtime) -> dict[str, object] | None:
        del runtime
        return await self.stamp_before_model(state)


def _times(messages: list[BaseMessage]) -> dict[str, object]:
    return {str(m.id): m.response_metadata.get("created_at") for m in messages}


async def test_every_message_carries_when_it_was_sent_and_keeps_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(GenericFakeChatModel, "bind_tools", lambda self, *args, **kwargs: self)
    model = GenericFakeChatModel(
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[{"name": "look", "args": {}, "id": "call-1"}],
                    # A provider's own time is an epoch number no client reads.
                    response_metadata={"created_at": 1_700_000_000},
                ),
                AIMessage(content="It's a room."),
                AIMessage(content="Still a room."),
            ]
        )
    )
    agent = create_agent(
        model, tools=[look], middleware=[_StampsBeforeModel()], checkpointer=InMemorySaver()
    )
    config: RunnableConfig = {"configurable": {"thread_id": "t"}}

    first = await agent.ainvoke({"messages": [HumanMessage("where am I?", id="h1")]}, config)
    times = _times(first["messages"])
    assert [type(m).__name__ for m in first["messages"]] == [
        "HumanMessage",
        "AIMessage",
        "ToolMessage",
        "AIMessage",
    ]
    for value in times.values():
        assert isinstance(value, str)
        datetime.fromisoformat(value)

    second = await agent.ainvoke({"messages": [HumanMessage("and now?", id="h2")]}, config)
    later = _times(second["messages"])
    # What was timed keeps its time; only what is new is timed.
    assert {key: later[key] for key in times} == times
    asked, answered_later = times["h1"], later["h2"]
    assert isinstance(asked, str) and isinstance(answered_later, str)
    assert answered_later >= asked
