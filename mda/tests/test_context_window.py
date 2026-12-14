from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest
from deepagents.backends import FilesystemBackend
from deepagents.middleware.summarization import create_summarization_middleware
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage
from rt.context_window import (
    RoutedContextOverflowError,
    RoutedWindowMiddleware,
    check_routed_fits,
    routing_from,
)
from runtime_api.model_errors import classify_exception

# About 800 tokens to `count_tokens_approximately`.
_LONG = "word " * 640


def _model(max_input_tokens: int | None, responses: list[str] | None = None) -> FakeListChatModel:
    profile = None if max_input_tokens is None else {"max_input_tokens": max_input_tokens}
    return FakeListChatModel(responses=responses or ["done"], profile=profile)


def _conversation(turns: int) -> list[AnyMessage]:
    messages: list[AnyMessage] = []
    for turn in range(turns):
        messages += [
            HumanMessage(content=f"Question {turn}: {_LONG}", id=f"human-{turn}"),
            AIMessage(content=f"Answer {turn}: {_LONG}", id=f"ai-{turn}"),
        ]
    return [*messages, HumanMessage(content="What next?", id="last")]


def _request(model: FakeListChatModel, messages: list[AnyMessage]) -> ModelRequest:
    return ModelRequest(model=model, messages=messages, tools=[], state={"messages": messages})


def test_a_routed_call_over_its_smaller_window_is_not_sent() -> None:
    with pytest.raises(RoutedContextOverflowError):
        check_routed_fits(_request(_model(2_000), _conversation(3)), _model(1_000_000))


@pytest.mark.parametrize(
    ("routed", "graph", "turns"),
    [
        # Fits the smaller window.
        (100_000, 1_000_000, 3),
        # The summarization already compacts for this window.
        (1_000_000, 1_000_000, 3),
        (2_000, 1_000, 3),
        # No window to go by.
        (None, 1_000_000, 3),
        (2_000, None, 3),
    ],
)
def test_a_call_the_summarization_covers_is_sent(
    routed: int | None, graph: int | None, turns: int
) -> None:
    check_routed_fits(_request(_model(routed), _conversation(turns)), _model(graph))


def test_a_routed_call_that_never_fits_reports_its_context_was_too_long() -> None:
    assert classify_exception(RoutedContextOverflowError("too long")) == "context_too_long"


class _Routing(AgentMiddleware):
    """Routes each call to a smaller model inside the summarization, as Robin's does."""

    def __init__(self, routed: FakeListChatModel) -> None:
        self.routed = routed

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        with routing_from(request.model):
            return await handler(request.override(model=self.routed))


class _Prompt(AgentMiddleware):
    """Adds the run's prompt after routing, as Robin's prompt middleware does."""

    def __init__(self, prompt: str) -> None:
        self.prompt = prompt

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        return await handler(request.override(system_message=SystemMessage(content=self.prompt)))


class _Sent(AgentMiddleware):
    """Records what reaches the model."""

    def __init__(self) -> None:
        self.sent: list[list[AnyMessage]] = []

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        self.sent.append(request.messages)
        return await handler(request)


@pytest.mark.parametrize(
    ("turns", "prompt"),
    [
        (3, ""),
        # Fits until the prompt added after routing is counted.
        (1, _LONG * 2),
    ],
)
async def test_the_summarization_compacts_a_routed_call_before_sending_it(
    tmp_path: Path, turns: int, prompt: str
) -> None:
    # Keeps a tenth of its window, about one message, once it compacts.
    graph_model = _model(10_000, ["A summary of the earlier questions."])
    sent = _Sent()
    summarization = create_summarization_middleware(
        graph_model, FilesystemBackend(root_dir=str(tmp_path), virtual_mode=True)
    )
    agent = create_agent(
        model=graph_model,
        middleware=[
            summarization,
            _Routing(_model(3_000)),
            _Prompt(prompt),
            RoutedWindowMiddleware(),
            sent,
        ],
    )

    result = await agent.ainvoke({"messages": _conversation(turns)})

    # One call, sent once compacted: the oversized request never reached the model.
    assert len(sent.sent) == 1
    assert "A summary of the earlier questions." in str(sent.sent[0][0].content)
    assert sent.sent[0][-1].id == "last"
    assert result["messages"][-1].content == "done"


async def test_a_call_outside_routing_is_not_checked() -> None:
    sent = _Sent()
    agent = create_agent(model=_model(2_000), middleware=[RoutedWindowMiddleware(), sent])

    await agent.ainvoke({"messages": _conversation(3)})

    assert len(sent.sent) == 1
