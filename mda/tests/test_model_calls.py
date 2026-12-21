import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import timedelta
from typing import Protocol, cast
from unittest.mock import AsyncMock, MagicMock

import anthropic
import httpx
import httpx2
import openai
import pytest
from deepagents.middleware._utils import append_to_system_message
from google.genai.errors import ClientError
from google.genai.types import Candidate, Content, GenerateContentResponse, Part
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, ModelCallLimitMiddleware
from langchain.agents.middleware.types import (
    AgentState,
    ExtendedModelResponse,
    ModelRequest,
    ModelResponse,
)
from langchain_anthropic import ChatAnthropic
from langchain_anthropic import StreamChunkTimeoutError as AnthropicStreamChunkTimeoutError
from langchain_anthropic.chat_models import AnthropicConnectionError, AnthropicTimeoutError
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun
from langchain_core.exceptions import ModelAPIError, ModelRefusalError
from langchain_core.language_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    AnyMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolCall,
    ToolMessage,
)
from langchain_core.messages.utils import message_chunk_to_message
from langchain_core.outputs import ChatGenerationChunk
from langchain_core.runnables import RunnableBinding
from langchain_core.tools import BaseTool, tool
from langchain_core.utils.function_calling import convert_to_openai_tool
from langchain_fireworks import ChatFireworks
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_google_genai.chat_models import ChatGoogleGenerativeAIError
from langchain_openai import ChatOpenAI
from langchain_openai.chat_models._client_utils import StreamChunkTimeoutError
from langchain_openai.chat_models.base import (
    OpenAIConnectionError,
    OpenAIInvalidRequestError,
    OpenAIStreamServerError,
    OpenAITimeoutError,
)
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.runtime import Runtime
from langsmith.run_trees import RunTree
from managed_deepagents._memory_instructions import append_memory_instructions
from pydantic import SecretStr
from rt.backend import Run, RunContext
from rt.gateway import RUN_GATEWAY, GatewaySignInRequired
from rt.loop import RunLoop
from rt.middleware import BackendRunMiddleware, ModelCall, ReportRepliesMiddleware, RunState
from rt.model_calls import (
    MODEL_OUTAGE_MESSAGE,
    RUNAWAY_WHITESPACE_CHARS,
    MalformedToolCallError,
    MalformedToolCallMiddleware,
    ModelCallTimeoutMiddleware,
    OpenAIAttemptTimeoutMiddleware,
    OutputLimitContinuationMiddleware,
    OutputLimitMiddleware,
    ReplayableHistoryMiddleware,
    _WhitespaceRunaway,
    call_with_fallback,
    is_transient,
    model_call_guards,
)
from rt.model_retries import ModelCallTimeoutError, ModelRetriesMiddleware
from rt.models import ModelSpec, build_model
from rt.run_prompt import RunPromptMiddleware, ThreadPromptMiddleware
from rt.run_tools import RunModelCallLimit, RunToolsMiddleware
from rt.search_tools import RobinToolSearchMiddleware
from rt.tools import STATE_KEY
from rt.tracing import TurnTrace
from runtime_api import model_errors
from runtime_api.catalog import (
    Catalog,
    LoopRules,
    RoutingRules,
    RunModels,
    SandboxCreate,
    SandboxSpec,
)
from runtime_api.loop import RUN_ENDED, GatewayCredential
from runtime_api.model_errors import classify_exception, is_model_failure_reply
from runtime_api.provenance import Provenance

_ANTHROPIC = ChatAnthropic(model_name="claude-opus-5-5", api_key=SecretStr("test"))
_OPENAI = ChatOpenAI(
    model="gpt-6.1-sol",
    api_key=SecretStr("test"),
    use_responses_api=True,
    store=False,
    include=["reasoning.encrypted_content"],
    output_version="responses/v1",
)
_FIREWORKS = ChatFireworks(model="accounts/fireworks/models/kimi-k3", api_key=SecretStr("test"))


class _WrapsModelCalls(Protocol):
    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse: ...


async def _forwarded(
    middleware: _WrapsModelCalls,
    messages: list[AnyMessage],
    model: BaseChatModel,
    state: dict[str, object] | None = None,
) -> ModelRequest:
    request = ModelRequest(
        model=model,
        messages=messages,
        state=cast(AgentState, state or {"messages": messages}),
    )
    handler = AsyncMock(return_value=ModelResponse(result=[AIMessage(content="ok")]))
    await middleware.awrap_model_call(request, handler)
    assert handler.await_args is not None
    return handler.await_args.args[0]


def _calls(*call_ids: str) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {"name": "execute", "args": {"command": "ls"}, "id": call_id, "type": "tool_call"}
            for call_id in call_ids
        ],
    )


def _result(call_id: str) -> ToolMessage:
    return ToolMessage(content=call_id, tool_call_id=call_id, name="execute")


async def test_parallel_results_land_in_tool_call_order(monkeypatch: pytest.MonkeyPatch) -> None:
    @tool
    async def wait(seconds: float) -> str:
        """Wait."""
        await asyncio.sleep(seconds)
        return str(seconds)

    calls: list[ToolCall] = [
        {"name": "wait", "args": {"seconds": seconds}, "id": call_id, "type": "tool_call"}
        for call_id, seconds in (("a", 0.03), ("b", 0.015), ("c", 0.0))
    ]
    monkeypatch.setattr(GenericFakeChatModel, "bind_tools", lambda self, *args, **kwargs: self)
    model = GenericFakeChatModel(
        messages=iter([AIMessage(content="", tool_calls=calls), AIMessage(content="done")])
    )

    state = await create_agent(model, tools=[wait]).ainvoke({"messages": [HumanMessage("go")]})

    results = [m for m in state["messages"] if isinstance(m, ToolMessage)]
    assert [m.tool_call_id for m in results] == ["a", "b", "c"]


@pytest.mark.parametrize("stamped", [True, False])
async def test_personal_context_follows_shared_context_without_crossing_conversation(
    stamped: bool,
) -> None:
    contexts = [
        HumanMessage(
            content=f'<dynamic-context kind="{kind}" id="{key}">{text}</dynamic-context>',
            additional_kwargs=Provenance(kind="context", sender=sender).stamp() if stamped else {},
        )
        for kind, key, text, sender in [
            ("person", "user:ada", "Ada", "user:ada"),
            ("run", "environment", "Sandbox", "run:environment"),
            ("run", "recent-threads", "Recent work", "run:recent-threads"),
            ("person", "user:grace", "Grace", "user:grace"),
            ("run", "source", "Slack", "run:source"),
            ("run", "task-role", "Coordinator", "run:task-role"),
            ("run", "code-tools", "Tools", "run:code-tools"),
        ]
    ]
    person, environment, recent, teammate, source, task, tools = contexts
    human = HumanMessage("Keep this conversation in order")
    reply = AIMessage("Working")
    call = _calls("a", "b")
    a, b = _result("a"), _result("b")
    messages: list[AnyMessage] = [human, *contexts, reply, call, a, b, person, tools, human]
    original = list(messages)

    forwarded = await _forwarded(ReplayableHistoryMiddleware(), messages, _OPENAI)

    assert forwarded.messages == [
        human,
        environment,
        source,
        task,
        tools,
        person,
        recent,
        teammate,
        reply,
        call,
        a,
        b,
        tools,
        person,
        human,
    ]
    assert messages == original
    replayed = await _forwarded(ReplayableHistoryMiddleware(), forwarded.messages, _OPENAI)
    assert replayed.messages == forwarded.messages


async def test_gemini_replays_parallel_results_in_call_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gemini = ChatGoogleGenerativeAI(
        model="gemini-4-neon",
        api_key=SecretStr("test"),
        vertexai=True,
        base_url="https://gw/vertex",
    )
    calls = AIMessage(
        content="",
        tool_calls=[
            {"name": "read_file", "args": {"path": path}, "id": path, "type": "tool_call"}
            for path in ("a.py", "b.py")
        ],
    )
    history: list[AnyMessage] = [
        HumanMessage("Read both files"),
        calls,
        ToolMessage(content="B", name="read_file", tool_call_id="b.py"),
        ToolMessage(content="A", name="read_file", tool_call_id="a.py"),
    ]
    generate = AsyncMock(
        return_value=GenerateContentResponse(
            candidates=[Candidate(content=Content(role="model", parts=[Part(text="Done")]))]
        )
    )
    monkeypatch.setattr(type(gemini.async_client.models), "generate_content", generate)

    forwarded = await _forwarded(ReplayableHistoryMiddleware(), history, gemini)
    await gemini.ainvoke(forwarded.messages)

    parts = [part for content in generate.call_args.kwargs["contents"] for part in content.parts]
    assert [part.function_call.args for part in parts if part.function_call] == [
        {"path": "a.py"},
        {"path": "b.py"},
    ]
    assert [part.function_response.response for part in parts if part.function_response] == [
        {"output": "A"},
        {"output": "B"},
    ]


async def test_vertex_gets_history_without_ai_studio_thought_signatures() -> None:
    vertex = ChatGoogleGenerativeAI(
        model="gemini-4-neon",
        api_key=SecretStr("test"),
        vertexai=True,
        base_url="https://gw/vertex",
    )
    ai_studio = ChatGoogleGenerativeAI(model="gemini-4-neon", api_key=SecretStr("test"))
    old = AIMessage(
        content=[
            {"type": "thinking", "thinking": "", "signature": "E1"},
            {"type": "thinking", "thinking": "kept", "signature": "E2"},
            {"type": "text", "text": "ok", "extras": {"signature": "E3"}},
            {"type": "function_call_signature", "signature": "E4", "index": 0},
        ],
        additional_kwargs={"__gemini_function_call_thought_signatures__": {"a": "E5"}},
        tool_calls=[{"name": "execute", "args": {}, "id": "a", "type": "tool_call"}],
        response_metadata={"model_provider": "google_genai"},
    )
    marked = AIMessage(
        content=[{"type": "text", "text": "ok", "extras": {"signature": "AY"}}],
        response_metadata={"model_provider": "google_genai", "google_backend": "vertex"},
    )
    original = deepcopy(old)

    to_vertex = await _forwarded(ReplayableHistoryMiddleware(), [old, marked], vertex)
    to_ai_studio = await _forwarded(ReplayableHistoryMiddleware(), [old, marked], ai_studio)

    stripped = cast(AIMessage, to_vertex.messages[0])
    assert stripped.content == [
        {"type": "thinking", "thinking": "kept"},
        {"type": "text", "text": "ok", "extras": {}},
    ]
    assert stripped.additional_kwargs == {}
    assert stripped.tool_calls == old.tool_calls
    assert to_vertex.messages[1] is marked
    assert to_ai_studio.messages[0] is old
    assert old == original


async def test_vertex_gemini_replies_are_marked() -> None:
    vertex = ChatGoogleGenerativeAI(
        model="gemini-4-neon",
        api_key=SecretStr("test"),
        vertexai=True,
        base_url="https://gw/vertex",
    )
    reply = AIMessage(content="ok", response_metadata={"model_provider": "google_genai"})
    request = ModelRequest(
        model=vertex, messages=[HumanMessage("hi")], state=cast(AgentState, {"messages": []})
    )

    response = await ReplayableHistoryMiddleware().awrap_model_call(
        request, AsyncMock(return_value=ModelResponse(result=[reply]))
    )

    assert cast(AIMessage, response.result[0]).response_metadata["google_backend"] == "vertex"


async def test_unreplayable_thinking_blocks_are_dropped_only_for_anthropic() -> None:
    gemini = AIMessage(
        content=[
            {"type": "thinking", "thinking": "unsigned thought", "index": 0},
            {"type": "thinking", "thinking": "signed thought", "signature": "g", "index": 1},
            {"type": "text", "text": "ok"},
        ],
        response_metadata={"model_provider": "google_genai"},
    )
    assert (await _forwarded(ReplayableHistoryMiddleware(), [gemini], _ANTHROPIC)).messages[
        0
    ].content == [{"type": "text", "text": "ok"}]
    assert (await _forwarded(ReplayableHistoryMiddleware(), [gemini], _OPENAI)).messages[
        0
    ] is gemini

    reply = AIMessage(
        content=[
            {"type": "thinking", "signature": "s", "thinking": ""},
            {"type": "thinking", "signature": "t", "thinking": "kept"},
            {"type": "text", "text": "ok"},
        ]
    )
    original = deepcopy(reply)

    anthropic = await _forwarded(ReplayableHistoryMiddleware(), [reply], _ANTHROPIC)
    openai = await _forwarded(ReplayableHistoryMiddleware(), [reply], _OPENAI)

    assert anthropic.messages[0].content == [
        {"type": "thinking", "signature": "t", "thinking": "kept"},
        {"type": "text", "text": "ok"},
    ]
    assert openai.messages[0] is reply
    assert reply == original


async def test_stateless_openai_replay_drops_unresolvable_reasoning() -> None:
    messages: list[AnyMessage] = [
        HumanMessage("run pwd"),
        AIMessage(
            content=[
                {
                    "type": "reasoning",
                    "id": "rs_unstored",
                    "summary": [],
                    "encrypted_content": None,
                },
                {"type": "reasoning", "id": "rs_kept", "summary": [], "encrypted_content": "enc"},
                {
                    "type": "function_call",
                    "id": "fc_execute",
                    "call_id": "call_execute",
                    "name": "execute",
                    "arguments": '{"command":"pwd"}',
                },
            ],
            tool_calls=[
                {"name": "execute", "args": {"command": "pwd"}, "id": "call_execute"},
            ],
        ),
        ToolMessage(content="/workspace", tool_call_id="call_execute", name="execute"),
    ]

    forwarded = await _forwarded(ReplayableHistoryMiddleware(), messages, _OPENAI)
    payload = _OPENAI._get_request_payload(forwarded.messages)

    ids = [item.get("id") for item in payload["input"]]
    assert "rs_unstored" not in ids
    assert "rs_kept" in ids
    assert "fc_execute" in ids


async def test_openai_xai_replay_drops_cross_provider_reasoning() -> None:
    xai = ChatOpenAI(
        model="grok-4.7",
        api_key=SecretStr("test"),
        base_url="https://gateway.smith.langchain.com/xai/v1",
        use_responses_api=True,
        output_version="responses/v1",
        store=False,
        include=["reasoning.encrypted_content"],
    )
    gpt_reply = AIMessage(
        content=[
            {"type": "reasoning", "id": "rs_gpt", "summary": [], "encrypted_content": "gpt_enc"},
            {"type": "text", "text": "from gpt"},
        ],
        response_metadata={"model_provider": "openai", "model_name": "gpt-6.2-sol"},
    )
    grok_reply = AIMessage(
        content=[
            {"type": "reasoning", "id": "rs_grok", "summary": [], "encrypted_content": "grok_enc"},
            {"type": "text", "text": "from grok"},
        ],
        response_metadata={"model_provider": "openai", "model_name": "grok-4.7"},
    )
    messages: list[AnyMessage] = [HumanMessage("hi"), gpt_reply, HumanMessage("next"), grok_reply]

    to_xai = await _forwarded(ReplayableHistoryMiddleware(), messages, xai)
    xai_ids = [item.get("id") for item in xai._get_request_payload(to_xai.messages)["input"]]
    assert "rs_gpt" not in xai_ids
    assert "rs_grok" in xai_ids

    to_openai = await _forwarded(ReplayableHistoryMiddleware(), messages, _OPENAI)
    openai_ids = [
        item.get("id") for item in _OPENAI._get_request_payload(to_openai.messages)["input"]
    ]
    assert "rs_grok" not in openai_ids
    assert "rs_gpt" in openai_ids


async def test_fireworks_replay_drops_the_legacy_function_call() -> None:
    # The gateway rejects it: "Extra inputs are not permitted, field: 'messages[N].function_call'".
    reply = AIMessage(
        content="",
        tool_calls=[{"name": "read_file", "args": {"file_path": "/x"}, "id": "tc1"}],
        additional_kwargs={"function_call": {"name": "read_file", "arguments": "{}"}},
    )

    forwarded = await _forwarded(
        ReplayableHistoryMiddleware(), [HumanMessage("hi"), reply], _FIREWORKS
    )
    replayed: list[BaseMessage] = list(forwarded.messages)
    sent, _ = _FIREWORKS._create_message_dicts(replayed, None)

    assert "function_call" not in sent[1]
    assert sent[1]["tool_calls"]
    assert "function_call" in reply.additional_kwargs


async def test_a_hanging_model_call_fails_as_a_timeout() -> None:
    async def hang(_request: ModelRequest) -> ModelResponse:
        await asyncio.sleep(60)
        raise AssertionError("cancelled by the deadline")

    with pytest.raises(ModelCallTimeoutError) as raised:
        await ModelCallTimeoutMiddleware(timeout_seconds=0.01).awrap_model_call(
            cast(ModelRequest, MagicMock()), hang
        )
    assert isinstance(raised.value, TimeoutError)


async def test_a_provider_timeout_is_not_reported_as_budget_exhaustion() -> None:
    error = TimeoutError("provider timed out before the overall deadline")
    handler = AsyncMock(side_effect=error)

    with pytest.raises(TimeoutError) as raised:
        await ModelCallTimeoutMiddleware().awrap_model_call(
            cast(ModelRequest, MagicMock()), handler
        )

    assert raised.value is error


_RETRIED_OPENAI = ChatOpenAI(model="gpt-6.2-sol", api_key=SecretStr("test"), max_retries=0)
_RETRIED_ANTHROPIC = ChatAnthropic(
    model_name="claude-opus-5-5", api_key=SecretStr("test"), max_retries=0
)


@pytest.mark.parametrize(
    ("model", "script", "attempts", "answered"),
    [
        (_RETRIED_OPENAI, ["runaway"], 2, True),
        # A reply that runs away again goes to the fallback rather than a third attempt.
        (_RETRIED_OPENAI, ["runaway"] * 6, 2, False),
        # A stream that stalls after its first chunk is not a deadline: the runaway after
        # it still gets its retry.
        (_RETRIED_OPENAI, ["stall", "runaway"], 3, True),
        (_RETRIED_ANTHROPIC, ["runaway"], 1, True),
        # The integration's `stream_chunk_timeout` firing before any chunk counts as one.
        (_RETRIED_OPENAI, ["silent"], 2, True),
        (_RETRIED_OPENAI, ["silent"] * 6, 2, False),
        (_RETRIED_OPENAI, ["silent", "runaway"], 2, False),
        (_RETRIED_ANTHROPIC, ["silent-anthropic"] * 6, 2, False),
        (
            ChatOpenAI(
                model="grok-4.7",
                api_key=SecretStr("test"),
                base_url="https://gateway.smith.langchain.com/xai/v1",
                max_retries=0,
            ),
            ["silent", "silent"],
            3,
            True,
        ),
    ],
    ids=[
        "openai-recovers",
        "openai-runs-away-again",
        "stall-then-runaway",
        "anthropic-unbounded",
        "silent-then-answers",
        "silent-again",
        "silent-then-runaway",
        "anthropic-silent-again",
        "grok-silent-twice-then-answers",
    ],
)
async def test_model_timeout_retry_policy(
    monkeypatch: pytest.MonkeyPatch,
    model: BaseChatModel,
    script: list[str],
    attempts: int,
    answered: bool,
) -> None:
    monkeypatch.setattr("rt.model_retries.random.uniform", lambda *args: 0.0)
    monkeypatch.setattr("rt.model_retries.get_stream_writer", lambda: lambda event: None)
    models: list[object] = []

    async def provider(request: ModelRequest) -> ModelResponse:
        models.append(request.model)
        step = script[len(models) - 1] if len(models) <= len(script) else "answer"
        if step == "stall":
            raise StreamChunkTimeoutError(120.0, model_name="gpt-6.2-sol", chunks_received=3)
        if step == "silent":
            raise StreamChunkTimeoutError(120.0, model_name="gpt-6.2-sol")
        if step == "silent-anthropic":
            raise AnthropicStreamChunkTimeoutError(
                120.0, model_name="claude-opus-5-5", phase="stream_open"
            )
        if step == "runaway":
            await asyncio.sleep(0.2)
        return ModelResponse(result=[AIMessage(content="answered")])

    attempt = OpenAIAttemptTimeoutMiddleware(timeout_seconds=0.05)
    call = ModelRetriesMiddleware().awrap_model_call(
        ModelRequest(model=model, messages=[HumanMessage(content="go")]),
        lambda request: attempt.awrap_model_call(request, provider),
    )

    if answered:
        assert (await call).result[0].content == "answered"
    else:
        with pytest.raises(TimeoutError):
            await call
    assert models == [model] * attempts


_STREAMED_OPENAI = ChatOpenAI(
    model="gpt-6.2-sol",
    api_key=SecretStr("test"),
    max_retries=0,
    streaming=True,
    use_responses_api=True,
    output_version="responses/v1",
)
_STREAMED: dict[str, AIMessageChunk] = {
    "text": AIMessageChunk(content=[{"type": "text", "text": "more", "index": 0}]),
    "reasoning": AIMessageChunk(
        content=[
            {
                "type": "reasoning",
                "summary": [{"index": 0, "type": "summary_text", "text": "thinking"}],
                "index": 0,
            }
        ]
    ),
    "tool_call": AIMessageChunk(
        content=[],
        tool_call_chunks=[{"name": None, "args": '{"a"', "id": None, "index": 0}],
    ),
    # What a Responses `in_progress` or empty `content_part.added` event becomes.
    "empty": AIMessageChunk(content=[]),
    # What `response.completed` becomes; langchain-openai fails a stream that lacks it.
    "completed": AIMessageChunk(
        content=[],
        response_metadata={"finish_reason": "completed", "normalized_finish_reason": "stop"},
    ),
}


def _streaming(
    monkeypatch: pytest.MonkeyPatch, script: Callable[[int], AsyncIterator[str]]
) -> list[object]:
    """Stream each OpenAI attempt from ``script`` (called with its attempt number); any
    other model answers at once. Returns the models called, in order."""
    models: list[object] = []

    async def stream(
        self: ChatOpenAI,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> AsyncIterator[ChatGenerationChunk]:
        async for kind in script(len(models)):
            yield ChatGenerationChunk(message=_STREAMED[kind].model_copy(deep=True))
        yield ChatGenerationChunk(message=_STREAMED["completed"].model_copy(deep=True))

    monkeypatch.setattr(ChatOpenAI, "_astream", stream)
    monkeypatch.setattr("rt.model_retries.random.uniform", lambda *args: 0.0)
    monkeypatch.setattr("rt.model_retries.get_stream_writer", lambda: lambda event: None)
    return models


def _guarded_call(
    models: list[object], no_output_seconds: float, first_output_seconds: float = 0.6
) -> Awaitable[ModelResponse]:
    attempt = OpenAIAttemptTimeoutMiddleware(
        timeout_seconds=5.0,
        no_output_seconds=no_output_seconds,
        first_output_seconds=first_output_seconds,
    )

    async def provider(request: ModelRequest) -> ModelResponse:
        models.append(request.model)
        if request.model is not _STREAMED_OPENAI:
            return ModelResponse(result=[AIMessage(content="fallback answered")])
        return ModelResponse(result=[await request.model.ainvoke(request.messages)])

    return call_with_fallback(
        ModelRequest(model=_STREAMED_OPENAI, messages=[HumanMessage(content="go")]),
        lambda request: ModelRetriesMiddleware().awrap_model_call(
            request, lambda retried: attempt.awrap_model_call(retried, provider)
        ),
        lambda: _ANTHROPIC,
        backoff_schedule=(0.0,),
    )


def _cuts(caplog: pytest.LogCaptureFixture) -> list[dict[str, object]]:
    """The ``model_attempt_cut`` log fields of every attempt cut, each with its message."""
    return [
        {
            **cast(dict[str, object], record.__dict__["model_attempt_cut"]),
            "message": record.getMessage(),
        }
        for record in caplog.records
        if "model_attempt_cut" in record.__dict__
    ]


@pytest.mark.parametrize("after", ["empty", "quiet"])
async def test_a_stream_that_stops_delivering_output_is_retried_then_falls_back(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, after: str
) -> None:
    async def script(_attempt: int) -> AsyncIterator[str]:
        yield "text"
        while True:
            # Events that keep the integration's chunk timeout from firing, or silence.
            if after == "empty":
                yield "empty"
            await asyncio.sleep(0.02)

    models = _streaming(monkeypatch, script)

    with caplog.at_level("WARNING", logger="rt.model_calls"):
        response = await _guarded_call(models, no_output_seconds=0.15)

    assert response.result[0].content == "fallback answered"
    # Cut once, retried once on the same model, cut again, then the fallback.
    assert models == [_STREAMED_OPENAI, _STREAMED_OPENAI, _ANTHROPIC]
    cuts = _cuts(caplog)
    assert len(cuts) == 2
    for cut in cuts:
        assert cut["reason"] == "no_output"
        callbacks = cast(dict[str, int], cut["callbacks"])
        assert callbacks["start"] == 1
        assert callbacks["text"] == 1
        assert (callbacks.get("empty", 0) > 0) is (after == "empty")
        assert cast(float, cut["seconds_since_output"]) >= 0.1
        message = cast(str, cut["message"])
        assert message.startswith("OpenAI model attempt cut: reason=no_output ")
        assert ("callbacks=empty:" in message) is (after == "empty")
        assert "start:1,text:1 " in message


async def test_the_attempt_deadline_still_cuts_a_stream_that_keeps_delivering(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def script(_attempt: int) -> AsyncIterator[str]:
        while True:
            yield "text"
            await asyncio.sleep(0.02)

    _streaming(monkeypatch, script)
    attempt = OpenAIAttemptTimeoutMiddleware(timeout_seconds=0.2, no_output_seconds=0.15)

    async def provider(request: ModelRequest) -> ModelResponse:
        return ModelResponse(result=[await request.model.ainvoke(request.messages)])

    with caplog.at_level("WARNING", logger="rt.model_calls"), pytest.raises(ModelCallTimeoutError):
        await attempt.awrap_model_call(
            ModelRequest(model=_STREAMED_OPENAI, messages=[HumanMessage(content="go")]), provider
        )
    (cut,) = _cuts(caplog)
    assert cut["reason"] == "deadline"
    texts = cast(dict[str, int], cut["callbacks"])["text"]
    assert texts > 1
    message = cast(str, cut["message"])
    assert message.startswith("OpenAI model attempt cut: reason=deadline ")
    assert f"start:1,text:{texts} " in message
    assert "windows=deadline:0.2s,first_output:" in message


async def test_a_slow_first_output_gets_the_longer_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def script(_attempt: int) -> AsyncIterator[str]:
        # Responses `created`, then prefill and hidden reasoning past the window between
        # outputs but inside the one for the first.
        yield "empty"
        await asyncio.sleep(0.3)
        yield "text"

    models = _streaming(monkeypatch, script)

    response = await _guarded_call(models, no_output_seconds=0.15, first_output_seconds=0.6)

    assert models == [_STREAMED_OPENAI]
    assert response.result[0].text == "more"


async def test_a_stream_that_never_delivers_output_is_cut_at_the_first_output_window(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def script(_attempt: int) -> AsyncIterator[str]:
        while True:
            yield "empty"
            await asyncio.sleep(0.02)

    models = _streaming(monkeypatch, script)

    with caplog.at_level("WARNING", logger="rt.model_calls"):
        response = await _guarded_call(models, no_output_seconds=0.15, first_output_seconds=0.3)

    assert response.result[0].content == "fallback answered"
    assert models == [_STREAMED_OPENAI, _STREAMED_OPENAI, _ANTHROPIC]
    for cut in _cuts(caplog):
        assert cut["reason"] == "no_output"
        assert cut["seconds_since_output"] is None
        assert " since_output=none " in cast(str, cut["message"])
        assert cast(float, cut["seconds_since_chunk"]) < 0.15
        assert cast(float, cut["seconds_elapsed"]) >= 0.25


@pytest.mark.parametrize("kind", ["text", "reasoning", "tool_call"])
async def test_a_slow_stream_that_keeps_delivering_output_is_not_cut(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    async def script(_attempt: int) -> AsyncIterator[str]:
        # Twice the window in all, never a window without output.
        for _ in range(6):
            yield kind
            yield "empty"
            await asyncio.sleep(0.05)

    models = _streaming(monkeypatch, script)

    response = await _guarded_call(models, no_output_seconds=0.15)

    assert models == [_STREAMED_OPENAI]
    reply = response.result[0]
    assert isinstance(reply, AIMessage)
    if kind == "tool_call":
        assert reply.invalid_tool_calls or reply.tool_calls
    elif kind == "text":
        assert reply.text == "more" * 6


_RESPONSE = {"id": "resp_1", "object": "response", "created_at": 0, "status": "in_progress",
             "model": "gpt-test", "output": [], "parallel_tool_calls": True, "tool_choice": "auto",
             "tools": []}  # fmt: skip


def _sse(kind: str, **fields: object) -> bytes:
    return f"event: {kind}\ndata: {json.dumps({'type': kind, **fields})}\n\n".encode()


_USAGE = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2,
          "input_tokens_details": {"cached_tokens": 0},
          "output_tokens_details": {"reasoning_tokens": 0}}  # fmt: skip


def _completed(*output: object) -> bytes:
    return _sse("response.completed",
                response={**_RESPONSE, "status": "completed", "output": list(output), "usage": _USAGE})  # fmt: skip


def _answer(text: str, index: int = 0) -> list[bytes]:
    item = {"id": "msg_1", "type": "message", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}  # fmt: skip
    return [
        _sse("response.output_item.added", output_index=index, item={**item, "content": []}),
        _sse("response.output_text.delta", item_id="msg_1", output_index=index, content_index=0,
             delta=text),
        _completed(item),
    ]  # fmt: skip


def _tool_call(arguments: list[str]) -> list[bytes]:
    item = {"id": "fc_1", "type": "function_call", "call_id": "call_1", "name": "eval",
            "arguments": ""}  # fmt: skip
    done = {**item, "arguments": "".join(arguments), "status": "completed"}
    return [
        _sse("response.output_item.added", output_index=0, item={**item, "status": "in_progress"}),
        *[_sse("response.function_call_arguments.delta", item_id="fc_1", output_index=0,
               delta=part) for part in arguments],
        _sse("response.output_item.done", output_index=0, item=done),
        _completed(done),
    ]  # fmt: skip


_REASONING = [
    _sse("response.output_item.added", output_index=0,
         item={"id": "rs_1", "type": "reasoning", "summary": []}),
    *[_sse("response.reasoning_summary_text.delta", item_id="rs_1", output_index=0,
           summary_index=0, delta="thinking ")] * 8,
]  # fmt: skip
_RUNAWAY = [
    _sse("response.output_item.added", output_index=0,
         item={"id": "msg_1", "type": "message", "role": "assistant", "content": []}),
    *[_sse("response.output_text.delta", item_id="msg_1", output_index=0, content_index=0,
           delta="again ")] * 40,
]  # fmt: skip
# A script that ends its JSON string early with a bare quote, then pads the arguments.
_WHITESPACE_RUNAWAY = ['{"code": "rg -n \'^name = ', '"', *[" \t" * 50] * 20, "}"]
_INDENTED_SCRIPT = "\n".join(f"{'        ' * (i % 4)}console.log({i});" for i in range(200))


@asynccontextmanager
async def _responses_api(first_stream: list[bytes]) -> AsyncIterator[tuple[ChatOpenAI, list[int]]]:
    """A local Responses API: it streams ``first_stream`` to the first request and answers
    every later one with "answered"."""
    served: list[int] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        length = next(
            int(line.split(b":")[1]) for line in head.split(b"\r\n")
            if line.lower().startswith(b"content-length")
        )  # fmt: skip
        await reader.readexactly(length)
        served.append(len(served))
        writer.write(
            b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\nconnection: close\r\n\r\n"
        )
        writer.write(_sse("response.created", response=_RESPONSE))
        try:
            for event in first_stream if len(served) == 1 else _answer("answered"):
                await asyncio.sleep(0.05)
                writer.write(event)
                await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    model = ChatOpenAI(
        model="gpt-test",
        api_key=SecretStr("test"),
        base_url=f"http://127.0.0.1:{port}/openai/v1",
        use_responses_api=True,
        streaming=True,
        stream_chunk_timeout=0.3,
        max_retries=0,
    )
    async with server:
        yield model, served


async def _attempt(model: ChatOpenAI, deadline: float) -> ModelResponse:
    """One main-agent model call through the retry and OpenAI attempt middleware."""

    async def provider(request: ModelRequest) -> ModelResponse:
        return ModelResponse(result=[await request.model.ainvoke(request.messages)])

    attempt = OpenAIAttemptTimeoutMiddleware(timeout_seconds=deadline)
    return await ModelRetriesMiddleware().awrap_model_call(
        ModelRequest(model=model, messages=[HumanMessage(content="go")]),
        lambda request: attempt.awrap_model_call(request, provider),
    )


@pytest.fixture
def instant_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("rt.model_retries.random.uniform", lambda *args: 0.0)
    monkeypatch.setattr("rt.model_retries.get_stream_writer", lambda: lambda event: None)


@pytest.mark.parametrize(
    ("first_stream", "requests"),
    [
        # Output keeps arriving, so `stream_chunk_timeout` never fires; only the attempt
        # deadline ends this reply.
        (_RUNAWAY, 2),
        (_REASONING + _answer("answered", index=1), 1),
    ],
    ids=["runaway-reply-is-retried", "reply-within-deadline-is-not-cut"],
)
@pytest.mark.usefixtures("instant_retries")
async def test_openai_attempt_deadline_ends_a_reply_that_keeps_streaming(
    first_stream: list[bytes], requests: int
) -> None:
    async with _responses_api(first_stream) as (model, served):
        reply = await _attempt(model, deadline=1.0)

    assert reply.result[0].text == "answered"
    assert len(served) == requests


@pytest.mark.usefixtures("instant_retries")
async def test_openai_tool_call_padded_with_whitespace_is_retried_before_the_deadline(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with _responses_api(_tool_call(_WHITESPACE_RUNAWAY)) as (model, served):
        with caplog.at_level("WARNING", logger="rt.model_calls"):
            reply = await _attempt(model, deadline=30.0)

    assert reply.result[0].text == "answered"
    assert len(served) == 2
    (cut,) = _cuts(caplog)
    message = cast(str, cut["message"])
    assert message.startswith(
        "Model tool call arguments ran away into whitespace: reason=whitespace_runaway"
        " whitespace_chars=1"
    )
    assert ",tool_call:" in message
    shape = cast(dict[str, int], cut["tool_args"])
    assert shape["tail_whitespace_pct"] > 90
    assert shape["tail_distinct"] < 20
    assert f" tool_args=chars:{shape['chars']},tail_whitespace_pct:" in message


@pytest.mark.usefixtures("instant_retries")
async def test_a_deadline_cut_logs_the_shape_of_the_tool_call_without_its_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Escaped newlines aren't whitespace in the streamed JSON, so only the deadline cuts
    this call; its log says what the arguments ended in, not what they said."""
    secret = "do-not-log-this"
    runaway = [f'{{"content": "{secret}', *["\\n" * 25] * 60]
    async with _responses_api(_tool_call(runaway)) as (model, served):
        with caplog.at_level("WARNING", logger="rt.model_calls"):
            reply = await _attempt(model, deadline=1.0)

    assert reply.result[0].text == "answered"
    assert len(served) == 2
    (cut,) = _cuts(caplog)
    assert cut["reason"] == "deadline"
    shape = cast(dict[str, int], cut["tool_args"])
    assert shape["chars"] > 500
    assert shape["tail_whitespace_pct"] == 0
    assert shape["tail_escaped_whitespace_pct"] > 90
    assert shape["tail_distinct"] <= len(set(f'{{"content": "{secret}\\n'))
    message = cast(str, cut["message"])
    assert " tool_args=chars:" in message
    assert secret not in message


@pytest.mark.usefixtures("instant_retries")
async def test_openai_tool_call_with_indented_code_is_not_cut() -> None:
    arguments = json.dumps({"code": _INDENTED_SCRIPT})
    parts = [arguments[i : i + 500] for i in range(0, len(arguments), 500)]
    async with _responses_api(_tool_call(parts)) as (model, served):
        reply = await _attempt(model, deadline=30.0)

    message = reply.result[0]
    assert isinstance(message, AIMessage)
    assert [call["args"] for call in message.tool_calls] == [{"code": _INDENTED_SCRIPT}]
    assert len(served) == 1


@pytest.mark.parametrize(
    "metadata",
    [
        {"stop_reason": "max_tokens"},
        {"finish_reason": "length"},
        {"finish_reason": "MAX_TOKENS"},
        {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
    ],
)
@pytest.mark.parametrize("written", ["", "The first half of the answer"])
async def test_a_subagent_reply_cut_off_at_the_output_limit_says_so(
    metadata: dict[str, object], written: str
) -> None:
    reply = AIMessage(content=written, response_metadata=metadata)
    handler = AsyncMock(return_value=ModelResponse(result=[reply]))
    request = cast(ModelRequest, MagicMock())

    subagent = await OutputLimitMiddleware(subagent=True).awrap_model_call(request, handler)
    agent = await OutputLimitMiddleware().awrap_model_call(request, handler)

    answer = subagent.result[-1]
    assert answer.text.startswith(written)
    assert "cut off at the model's output limit" in answer.text
    assert agent.result == [reply]


async def test_a_tool_call_the_provider_could_not_write_fails_the_attempt() -> None:
    malformed = AIMessage(
        content="Saving the row now.",
        response_metadata={
            "finish_reason": "MALFORMED_FUNCTION_CALL",
            "normalized_finish_reason": "error",
        },
    )
    assert classify_exception(MalformedToolCallError("x")) == "model_bad_tool_call"
    finished = AIMessage(content="Done.", response_metadata={"finish_reason": "STOP"})
    request = cast(ModelRequest, MagicMock())

    handler = AsyncMock(
        side_effect=[ModelResponse(result=[malformed]), ModelResponse(result=[finished])]
    )
    retried = await MalformedToolCallMiddleware().awrap_model_call(request, handler)
    assert retried.result == [finished]
    assert handler.await_count == 2

    handler = AsyncMock(return_value=ModelResponse(result=[malformed]))
    with pytest.raises(MalformedToolCallError):
        await MalformedToolCallMiddleware().awrap_model_call(request, handler)
    assert handler.await_count == 2
    subagent = await MalformedToolCallMiddleware(subagent=True).awrap_model_call(request, handler)
    assert subagent.result[-1].text.startswith("Saving the row now.")
    assert "MALFORMED_FUNCTION_CALL" in subagent.result[-1].text


async def test_main_agent_cutoffs_tag_the_turn_once_without_changing_replies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = RunTree(name="turn", run_type="chain", tags=["existing"])
    monkeypatch.setattr(TurnTrace, "current_root", lambda: root)
    reply = AIMessage(content="Partial", response_metadata={"finish_reason": "length"})
    handler = AsyncMock(return_value=ModelResponse(result=[reply]))
    request = ModelRequest(model=_OPENAI, messages=[])
    middleware = OutputLimitMiddleware()

    for _ in range(2):
        assert (await middleware.awrap_model_call(request, handler)).result == [reply]
    assert root.tags == ["existing", "model_output_limit"]
    assert root.metadata["model_output_limit"] == "length"

    monkeypatch.setattr(TurnTrace, "current_root", MagicMock(side_effect=RuntimeError))
    assert (await middleware.awrap_model_call(request, handler)).result == [reply]


async def test_main_agent_cutoff_continues_with_bounded_retries() -> None:
    middleware = OutputLimitContinuationMiddleware(max_continuations=2)
    runtime = cast(Runtime, MagicMock())
    empty = AIMessage(
        id="ai-empty-1",
        content=[],
        response_metadata={"finish_reason": "MAX_TOKENS", "normalized_finish_reason": "length"},
    )
    first = await middleware.aafter_model(
        cast(AgentState, {"messages": [HumanMessage(content="Fix the bug"), empty]}),
        runtime,
    )
    assert first is not None
    assert first["jump_to"] == "model"
    updates = cast(list[AnyMessage], first["messages"])
    assert len(updates) == 1
    nudge1 = updates[0]
    assert isinstance(nudge1, HumanMessage)
    assert (provenance := Provenance.of(nudge1)) is not None
    assert provenance.kind == "context"
    assert provenance.sender == "open-swe:output_limit"

    # A second consecutive empty cutoff still continues; the third stops once exhausted.
    second_empty = AIMessage(
        id="ai-empty-2",
        content=[],
        response_metadata={"finish_reason": "MAX_TOKENS"},
    )
    second = await middleware.aafter_model(
        cast(AgentState, {"messages": [HumanMessage(content="Fix the bug"), nudge1, second_empty]}),
        runtime,
    )
    assert second is not None
    assert second["jump_to"] == "model"
    nudge2 = cast(list[AnyMessage], second["messages"])[-1]
    assert isinstance(nudge2, HumanMessage)

    third_empty = AIMessage(
        id="ai-empty-3",
        content=[],
        response_metadata={"finish_reason": "MAX_TOKENS"},
    )
    exhausted = await middleware.aafter_model(
        cast(
            AgentState,
            {"messages": [HumanMessage(content="Fix the bug"), nudge1, nudge2, third_empty]},
        ),
        runtime,
    )
    assert exhausted is None

    # A normal tool exchange resets the continuation budget.
    after_tool = await middleware.aafter_model(
        cast(
            AgentState,
            {
                "messages": [
                    HumanMessage(content="Fix the bug"),
                    nudge1,
                    nudge2,
                    AIMessage(
                        content="",
                        tool_calls=[{"name": "ls", "args": {}, "id": "call-1"}],
                    ),
                    ToolMessage(content="ok", tool_call_id="call-1", name="ls"),
                    AIMessage(
                        id="ai-empty-4",
                        content=[],
                        response_metadata={"finish_reason": "MAX_TOKENS"},
                    ),
                ]
            },
        ),
        runtime,
    )
    assert after_tool is not None
    assert after_tool["jump_to"] == "model"


@pytest.mark.parametrize("responses", [True, False])
async def test_main_agent_cutoff_keeps_partial_text_and_clears_invalid_tool_calls(
    responses: bool,
) -> None:
    partial = AIMessage(
        id="ai-partial",
        content=[
            {"type": "text", "text": "Halfway through explaining"},
            {
                "type": "function_call",
                "id": "fc-1",
                "call_id": "bad-1",
                "name": "edit_file",
                "arguments": '{"file_path":',
            },
        ],
        invalid_tool_calls=[
            {"name": "edit_file", "args": '{"file_path":', "id": "bad-1", "error": "eof"}
        ],
        additional_kwargs={
            "tool_calls": [
                {
                    "type": "function",
                    "id": "bad-1",
                    "function": {"name": "edit_file", "arguments": '{"file_path":'},
                }
            ]
        },
        usage_metadata={"input_tokens": 50, "output_tokens": 400, "total_tokens": 450},
        response_metadata={
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
        },
    )
    empty_bad = AIMessage(
        id="ai-empty-bad",
        content=[],
        invalid_tool_calls=[
            {"name": "edit_file", "args": '{"file_path":', "id": "bad-2", "error": "eof"}
        ],
        response_metadata={"finish_reason": "MAX_TOKENS"},
    )
    replies = iter([partial, empty_bad, AIMessage(id="ai-done", content="Done")])
    seen: list[list[AnyMessage]] = []

    class _StubModel(AgentMiddleware):
        async def awrap_model_call(
            self,
            request: ModelRequest,
            handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
        ) -> ModelResponse:
            seen.append(list(request.messages))
            return ModelResponse(result=[next(replies)])

    graph = create_agent(
        model=_OPENAI,
        tools=[],
        middleware=cast(
            list[AgentMiddleware],
            [OutputLimitContinuationMiddleware(), OutputLimitMiddleware(), _StubModel()],
        ),
    )
    valid_call = AIMessage(
        id="ai-valid",
        content="",
        tool_calls=[{"name": "ls", "args": {}, "id": "ok-1"}],
    )
    valid_result = ToolMessage(content="a.py", tool_call_id="ok-1", name="ls")
    result = await graph.ainvoke(
        {"messages": [HumanMessage(content="Fix it"), valid_call, valid_result]}
    )

    assert len(seen) == 3
    forwarded = seen[2]
    assert [m.tool_call_id for m in forwarded if isinstance(m, ToolMessage)] == ["ok-1"]
    cleaned = next(m for m in forwarded if isinstance(m, AIMessage) and m.id == "ai-partial")
    assert cleaned.text == partial.text
    assert cleaned.invalid_tool_calls == []
    assert all(m.id != "ai-empty-bad" for m in forwarded)

    model = _OPENAI.model_copy(update={"use_responses_api": responses})
    serialized = json.dumps(model._get_request_payload(forwarded))
    assert "Halfway through explaining" in serialized
    assert "bad-1" not in serialized
    assert "bad-2" not in serialized
    assert "ok-1" in serialized
    # Original state retains the cut-off reply and its usage metadata for run accounting.
    stored = next(
        m for m in result["messages"] if isinstance(m, AIMessage) and m.id == "ai-partial"
    )
    assert stored.invalid_tool_calls
    assert stored.usage_metadata == partial.usage_metadata

    # Three consecutive malformed-call cutoffs exhaust the 2-retry cap even though
    # LangChain commits synthetic error ToolMessages into graph state.
    exhausted_seen: list[list[AnyMessage]] = []
    cutoffs = iter(
        [
            AIMessage(
                id=f"ai-cap-{i}",
                content=[
                    {"type": "text", "text": f"Attempt {i}"},
                    {
                        "type": "function_call",
                        "id": f"fc-cap-{i}",
                        "call_id": f"cap-{i}",
                        "name": "edit_file",
                        "arguments": '{"file_path":',
                    },
                ],
                invalid_tool_calls=[
                    {"name": "edit_file", "args": '{"file_path":', "id": f"cap-{i}", "error": "eof"}
                ],
                response_metadata={
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_output_tokens"},
                },
            )
            for i in range(1, 5)
        ]
    )

    class _AlwaysMalformedCutoff(AgentMiddleware):
        async def awrap_model_call(
            self,
            request: ModelRequest,
            handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
        ) -> ModelResponse:
            exhausted_seen.append(list(request.messages))
            return ModelResponse(result=[next(cutoffs)])

    capped_graph = create_agent(
        model=_OPENAI,
        tools=[],
        middleware=cast(
            list[AgentMiddleware],
            [
                OutputLimitContinuationMiddleware(),
                OutputLimitMiddleware(),
                _AlwaysMalformedCutoff(),
            ],
        ),
    )
    await capped_graph.ainvoke({"messages": [HumanMessage(content="Fix it")]})
    assert len(exhausted_seen) == 3


async def test_output_limit_does_not_nudge_with_tool_calls() -> None:
    with_tool_call = AIMessage(
        content="",
        tool_calls=[{"name": "ls", "args": {}, "id": "call-1"}],
        response_metadata={"finish_reason": "MAX_TOKENS"},
    )
    assert (
        await OutputLimitContinuationMiddleware().aafter_model(
            cast(AgentState, {"messages": [HumanMessage(content="Hi"), with_tool_call]}),
            cast(Runtime, MagicMock()),
        )
        is None
    )


@pytest.mark.parametrize("limit", [1, 2])
async def test_agent_recovers_from_empty_gemini_max_tokens_turn(
    limit: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("rt.loop.run_id", lambda: "run-1")
    replies = iter(
        [
            AIMessage(
                id="ai-cutoff",
                content=[],
                usage_metadata={"input_tokens": 100, "output_tokens": 12000, "total_tokens": 12100},
                response_metadata={"finish_reason": "MAX_TOKENS"},
            ),
            AIMessage(id="ai-final", content="Done fixing the bug."),
        ]
    )
    seen: list[list[AnyMessage]] = []

    class _StubModel(AgentMiddleware):
        async def awrap_model_call(
            self,
            request: ModelRequest,
            handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
        ) -> ModelResponse:
            seen.append(list(request.messages))
            return ModelResponse(result=[next(replies)])

    backend = MagicMock()
    backend.run.catalog.model_call_limit = limit
    backend.run.started_at_ms = 1_767_225_600_000
    backend.invocation_id = "run-1"
    backend.run.catalog.loop = LoopRules()
    graph = create_agent(
        model=_OPENAI,
        tools=[],
        middleware=cast(
            list[AgentMiddleware],
            [
                ReportRepliesMiddleware(backend),
                OutputLimitContinuationMiddleware(),
                RunModelCallLimit(backend, limit),
                *model_call_guards(),
                _StubModel(),
            ],
        ),
    )
    result = await graph.ainvoke({"messages": [HumanMessage(content="Fix the bug")]})

    assert len(seen) == limit
    cutoff = next(m for m in result["messages"] if m.id == "ai-cutoff")
    assert isinstance(cutoff, AIMessage)
    assert cutoff.usage_metadata is not None
    assert cutoff.usage_metadata["output_tokens"] == 12000
    RunLoop(backend).after_agent(result)
    ended = backend.outbox.notify.call_args.args[1]
    assert ended.replies[0]["data"]["usage_metadata"]["output_tokens"] == 12000
    assert ended.model_failure is None
    if limit == 2:
        assert backend.outbox.replied.call_args.args[0].humans == []
        assert all(not isinstance(m, AIMessage) for m in seen[1])
        assert result["messages"][-1].text == "Done fixing the bug."


async def test_output_limit_continuation_respects_model_call_limit() -> None:
    calls = 0

    class _AlwaysCutOff(AgentMiddleware):
        async def awrap_model_call(
            self,
            request: ModelRequest,
            handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
        ) -> ModelResponse:
            nonlocal calls
            calls += 1
            return ModelResponse(
                result=[
                    AIMessage(
                        id=f"ai-cutoff-{calls}",
                        content=[],
                        response_metadata={"finish_reason": "MAX_TOKENS"},
                    )
                ]
            )

    graph = create_agent(
        model=_OPENAI,
        tools=[],
        middleware=cast(
            list[AgentMiddleware],
            [
                OutputLimitContinuationMiddleware(max_continuations=5),
                ModelCallLimitMiddleware(run_limit=2, exit_behavior="end"),
                OutputLimitMiddleware(),
                _AlwaysCutOff(),
            ],
        ),
    )
    result = await graph.ainvoke({"messages": [HumanMessage(content="Fix the bug")]})

    assert calls == 2
    assert "Model call limits exceeded" in result["messages"][-1].text


@pytest.mark.parametrize("with_image", [True, False])
async def test_a_text_only_model_hands_images_to_the_vision_model(
    monkeypatch: pytest.MonkeyPatch, with_image: bool
) -> None:
    built: dict[str, BaseChatModel] = {"fireworks:kimi": _FIREWORKS, "openai:gpt": _OPENAI}
    monkeypatch.setattr("rt.middleware.build_model", lambda spec: built[spec.model_id])
    call = ModelCall(
        system_prompt="prompt",
        model=ModelSpec(model_id="fireworks:kimi", kwargs={}),
        vision=ModelSpec(model_id="openai:gpt", kwargs={}),
        fallback=None,
    )
    image = [{"type": "image", "url": "https://example.com/screenshot.png"}]
    messages: list[AnyMessage] = [
        HumanMessage(content=image if with_image else "no image"),
        HumanMessage(content="explain it"),
    ]

    monkeypatch.setenv("OPEN_SWE_BACKEND_URL", "https://backend.invalid")
    assert call.model is not None
    catalog = Catalog(
        loop=LoopRules(routing=RoutingRules(mode="auto")),
        models=RunModels(
            model=call.model,
            subagent_model=call.model,
            routes={"fast": call.model},
        ),
    )
    run = Run(RunContext.model_validate({"__catalog": catalog.model_dump(mode="json")}))
    run.route = "fast"

    async def handler(request: ModelRequest) -> ModelResponse:
        assert request.model is (_OPENAI if with_image else _FIREWORKS)
        # The vision model Auto hands images to is Auto's choice too.
        assert await RUN_GATEWAY.route() == "auto"
        return ModelResponse(result=[AIMessage(content="ok")])

    await BackendRunMiddleware(run.backend).awrap_model_call(
        ModelRequest(
            model=_ANTHROPIC,
            messages=messages,
            state=cast(
                RunState,
                {"messages": messages, "open_swe_call": call.model_dump(), STATE_KEY: {}},
            ),
        ),
        handler,
    )


class _Skills(AgentMiddleware):
    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        system = append_to_system_message(request.system_message, "Skills")
        return await handler(request.override(system_message=system))


def _through(
    layers: list[AgentMiddleware], handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
) -> Callable[[ModelRequest], Awaitable[ModelResponse]]:
    async def call(request: ModelRequest) -> ModelResponse:
        response = await layers[0].awrap_model_call(request, _through(layers[1:], handler))
        assert isinstance(response, ModelResponse)
        return response

    return call if layers else handler


@tool
def _search(query: str) -> str:
    """Search."""
    return query


@pytest.mark.parametrize("execution_key", ["execution_prompt", "workspace_prompt"])
async def test_the_system_prompt_is_cached_up_to_what_only_the_thread_says(
    monkeypatch: pytest.MonkeyPatch,
    execution_key: str,
) -> None:
    """Anthropic caches through execution and OpenAI through skills, both before thread text."""
    built: dict[str, BaseChatModel] = {"anthropic:opus": _ANTHROPIC, "openai:gpt": _OPENAI}
    monkeypatch.setattr("rt.middleware.build_model", lambda spec: built[spec.model_id])
    monkeypatch.setenv("OPEN_SWE_BACKEND_URL", "https://backend.invalid")
    primary = ModelSpec(model_id="anthropic:opus", kwargs={})
    catalog = Catalog(
        loop=LoopRules(routing=RoutingRules(mode="auto")),
        models=RunModels(
            model=primary,
            subagent_model=primary,
            routes={"fast": primary},
        ),
    )
    run = Run(RunContext.model_validate({"__catalog": catalog.model_dump(mode="json")}))
    run.route = "fast"
    static = SystemMessage(content="The graph's own instructions")
    sent: list[ModelRequest] = []

    async def handler(request: ModelRequest) -> ModelResponse:
        sent.append(request)
        # Retrying on another provider is still Auto's call.
        assert await RUN_GATEWAY.route() == "auto"
        if request.model is _ANTHROPIC:
            raise TimeoutError("overloaded")
        return ModelResponse(result=[AIMessage(content="ok")])

    layers: list[AgentMiddleware] = [
        RunPromptMiddleware(),
        _Skills(),
        ThreadPromptMiddleware(),
        model_call_guards()[-1],
    ]
    for thread in ("First thread's part", "Next thread's part"):
        call = ModelCall.model_validate(
            {
                "system_prompt": "Every thread's prompt",
                execution_key: "Robin-wide execution instructions",
                "thread_prompt": thread,
                "model": ModelSpec(model_id="anthropic:opus", kwargs={}),
                "fallback": ModelSpec(model_id="openai:gpt", kwargs={}),
            }
        )
        messages: list[AnyMessage] = [HumanMessage(content="go")]
        request = ModelRequest(
            model=_ANTHROPIC,
            messages=messages,
            system_message=static,
            tools=[_search],
            state=cast(
                RunState,
                {"messages": messages, "open_swe_call": call.model_dump(), STATE_KEY: {}},
            ),
        )
        await BackendRunMiddleware(run.backend).awrap_model_call(request, _through(layers, handler))

    cached = {"type": "ephemeral", "ttl": "1h"}
    first, first_fallback, second, _ = sent
    assert cast(SystemMessage, first.system_message).content == [
        {"type": "text", "text": "The graph's own instructions"},
        {"type": "text", "text": "Every thread's prompt", "cache_control": cached},
        {"type": "text", "text": "Robin-wide execution instructions", "cache_control": cached},
        {"type": "text", "text": "\n\nSkills"},
        {"type": "text", "text": "First thread's part", "cache_control": cached},
    ]
    assert first.model_settings == {"cache_control": cached}
    assert first.tools == [_search]
    second_blocks = cast(SystemMessage, second.system_message).content
    assert second_blocks[:4] == cast(SystemMessage, first.system_message).content[:4]
    assert second_blocks[4] == {
        "type": "text",
        "text": "Next thread's part",
        "cache_control": cached,
    }
    explicit = {"mode": "explicit"}
    assert cast(SystemMessage, first_fallback.system_message).content == [
        {"type": "text", "text": "The graph's own instructions"},
        {"type": "text", "text": "Every thread's prompt", "prompt_cache_breakpoint": explicit},
        {"type": "text", "text": "Robin-wide execution instructions"},
        {"type": "text", "text": "\n\nSkills", "prompt_cache_breakpoint": explicit},
        {"type": "text", "text": "First thread's part"},
    ]
    assert first_fallback.model_settings == {}
    assert static.content == "The graph's own instructions"


def _status_error(status: int, body: dict[str, object] | None = None) -> openai.APIStatusError:
    request = httpx2.Request("POST", "https://api.openai.com/v1/responses")
    response = httpx2.Response(status, request=request, json=body or {})
    return openai.APIStatusError("provider error", response=response, body=body)


class _Attempts:
    """A provider that fails each attempt with the next error, then answers."""

    def __init__(self, *errors: BaseException) -> None:
        self.errors = list(errors)
        self.models: list[object] = []

    async def __call__(self, request: ModelRequest) -> ModelResponse:
        self.models.append(request.model)
        if self.errors:
            raise self.errors.pop(0)
        return ModelResponse(result=[AIMessage(content="answered")])


def _fallback_call(
    attempts: _Attempts, schedule: tuple[float, ...] = (0.0, 0.0, 0.0)
) -> Awaitable[ModelResponse]:
    return call_with_fallback(
        ModelRequest(model=_ANTHROPIC, messages=[]),
        attempts,
        lambda: _OPENAI,
        backoff_schedule=schedule,
    )


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("stalled"),
        ModelCallTimeoutError("deadline"),
        MalformedToolCallError("MALFORMED_FUNCTION_CALL"),
        _status_error(503),
        _status_error(529),
        httpx2.RemoteProtocolError("peer closed connection (incomplete chunked read)"),
        # A streamed overload carries no status, only its message.
        openai.APIError(
            "Our servers are currently overloaded. Please try again later.",
            request=httpx2.Request("POST", "https://api.openai.com/v1/responses"),
            body=None,
        ),
        # langchain-openai reclassifies a mid-stream `server_error` as retryable.
        OpenAIStreamServerError(
            message="An error occurred while processing your request.",
            request=httpx2.Request("POST", "https://api.openai.com/v1/responses"),
            body={"type": "server_error", "code": None},
        ),
    ],
)
async def test_a_transient_failure_goes_to_the_fallback(error: BaseException) -> None:
    attempts = _Attempts(error)

    response = await _fallback_call(attempts)

    assert response.result[0].content == "answered"
    assert attempts.models == [_ANTHROPIC, _OPENAI]


@pytest.mark.parametrize("gemini_first", [False, True])
async def test_fallback_rebinds_dispatch_schema_and_replays_arguments_for_each_provider(
    gemini_first: bool,
) -> None:
    gemini = ChatGoogleGenerativeAI(
        model="gemini-3.8-flash", api_key=SecretStr("test"), vertexai=False
    )
    primary, fallback = (gemini, _OPENAI) if gemini_first else (_OPENAI, gemini)
    search = RobinToolSearchMiddleware(loading="dispatch")
    arguments = {"date:Date:start": "2026-12-12"}
    history = AIMessage(
        content="",
        tool_calls=[
            ToolCall(
                name="call_tool", args={"name": "lookup", "arguments": arguments}, id="dispatch"
            )
        ],
    )
    request = ModelRequest(
        model=primary,
        messages=[history, ToolMessage(content="ok", name="call_tool", tool_call_id="dispatch")],
        tools=list(search.tools),
    )

    async def answer(attempt: ModelRequest) -> ModelResponse:
        dispatcher = next(t for t in attempt.tools if getattr(t, "name", None) == "call_tool")
        schema = convert_to_openai_tool(dispatcher)["function"]["parameters"]
        assert (schema["properties"]["arguments"].get("type") == "string") == (
            attempt.model is gemini
        )
        replayed = attempt.messages[0]
        assert isinstance(replayed, AIMessage)
        assert replayed.tool_calls[0]["args"]["arguments"] == (
            json.dumps(arguments) if attempt.model is gemini else arguments
        )
        assert replayed.tool_calls[0]["id"] == "dispatch"
        if attempt.model is primary:
            raise _status_error(503)
        return ModelResponse(result=[AIMessage(content="answered")])

    async def attempt(request: ModelRequest) -> ModelResponse:
        response = await search.awrap_model_call(request, answer)
        assert isinstance(response, ModelResponse)
        return response

    response = await call_with_fallback(request, attempt, lambda: fallback, backoff_schedule=(0,))
    assert response.result[0].content == "answered"


async def test_attempts_alternate_between_the_model_and_its_fallback() -> None:
    attempts = _Attempts(_status_error(503), _status_error(502))

    await _fallback_call(attempts)

    assert attempts.models == [_ANTHROPIC, _OPENAI, _ANTHROPIC]


async def test_attempts_wait_out_the_backoff_with_jitter(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr(
        "rt.model_calls.asyncio",
        MagicMock(
            sleep=sleep,
            get_running_loop=asyncio.get_running_loop,
            timeout_at=asyncio.timeout_at,
        ),
    )
    monkeypatch.setattr("rt.model_calls.random.uniform", lambda low, high: high)
    attempts = _Attempts(TimeoutError(), TimeoutError())

    await _fallback_call(attempts, schedule=(0.0, 8.0))

    # The failover is immediate; the next attempt waits its delay and up to a quarter more.
    sleep.assert_awaited_once_with(10.0)


_CYBER_FLAG = (
    "This content was flagged for possible cybersecurity risk. If this seems wrong, try "
    "rephrasing your request. Otherwise, confirm that the access_programs.cyber parameter "
    "is set to the appropriate tier, and note that some cybersecurity requests are still "
    "limited, even when Daybreak is on."
)


def _invalid_request(message: str, body: object = None) -> OpenAIInvalidRequestError:
    request = httpx2.Request("POST", "https://api.openai.com/v1/responses")
    response = httpx2.Response(400, request=request, text=message)
    return OpenAIInvalidRequestError(message, response=response, body=body)


# As production raises them: a 400 for the request, or an error event in a stream it
# accepted; and a block identified by its code alone.
_POLICY_BLOCKS = [
    _invalid_request(f"Error code: 400 - {_CYBER_FLAG}", _CYBER_FLAG),
    openai.APIError(
        _CYBER_FLAG,
        request=httpx2.Request("POST", "https://api.openai.com/v1/responses"),
        body={"message": _CYBER_FLAG},
    ),
    _invalid_request("flagged", {"code": "cyber_policy", "message": "flagged"}),
]


@pytest.mark.parametrize(
    "error",
    [
        ValueError("not transient"),
        _status_error(400),
        _invalid_request("Error code: 400 - Invalid value for 'input'.", {"code": "invalid_value"}),
    ],
)
async def test_an_error_another_attempt_would_repeat_raises_at_once(error: BaseException) -> None:
    attempts = _Attempts(error)

    with pytest.raises(type(error)):
        await _fallback_call(attempts)
    assert attempts.models == [_ANTHROPIC]


async def test_a_lasting_outage_ends_with_a_message_instead_of_failing_the_run() -> None:
    attempts = _Attempts(*[_status_error(503) for _ in range(4)])

    response = await _fallback_call(attempts, schedule=(0.0, 0.0, 0.0))

    assert response.result[0].content == MODEL_OUTAGE_MESSAGE
    assert is_model_failure_reply(response.result[0])
    # Answered outside the model call that times replies, so it carries its own time.
    assert isinstance(response.result[0].response_metadata.get("created_at"), str)
    assert attempts.models == [_ANTHROPIC, _OPENAI, _ANTHROPIC, _OPENAI]


def _refusal(written: str) -> ModelRefusalError:
    return ModelRefusalError(
        "Model refused to produce the requested output",
        raw_message=AIMessage(
            content=[
                *([{"type": "text", "text": written}] if written else []),
                {"type": "refusal", "refusal": "I can't help with that."},
            ]
        ),
    )


@pytest.mark.parametrize("refusal", [_refusal(""), *_POLICY_BLOCKS])
async def test_a_refused_reply_is_not_sent_to_the_fallback(refusal: BaseException) -> None:
    attempts = _Attempts(refusal)

    response = await _fallback_call(attempts)

    reply = response.result[0]
    assert is_model_failure_reply(reply)
    assert reply.text.startswith("The model provider (Anthropic) blocked this reply.")
    assert attempts.models == [_ANTHROPIC]


@pytest.mark.parametrize("fallback", [None, lambda: _OPENAI])
@pytest.mark.parametrize("written", ["", "Here is the first half"])
async def test_a_refused_reply_ends_the_run_saying_so_and_keeps_what_was_written(
    fallback: Callable[[], BaseChatModel] | None, written: str
) -> None:
    attempts = _Attempts(_refusal(written), _refusal(written), _refusal(written))

    answer = await call_with_fallback(
        ModelRequest(model=_ANTHROPIC, messages=[]),
        attempts,
        fallback,
        backoff_schedule=(0.0, 0.0, 0.0),
    )

    reply = answer.result[0]
    assert is_model_failure_reply(reply)
    assert "(Anthropic) blocked" in reply.text
    assert reply.text.startswith(written)
    assert attempts.models == [_ANTHROPIC]


@pytest.mark.parametrize("fallback", [None, lambda: _OPENAI])
@pytest.mark.parametrize(
    ("route", "provider"),
    [
        ("openai", "The model provider (OpenAI)"),
        ("xai", "The model provider"),
        ("baseten", "The model provider"),
    ],
)
async def test_a_blocked_request_ends_the_run_saying_so(
    fallback: Callable[[], BaseChatModel] | None, route: str, provider: str
) -> None:
    attempts = _Attempts(*_POLICY_BLOCKS)
    model = ChatOpenAI(
        model="test-model",
        api_key=SecretStr("test"),
        base_url=f"https://gateway.smith.langchain.com/{route}/v1",
    )
    requested_model = cast(BaseChatModel, model.bind()) if route == "openai" else model

    answer = await call_with_fallback(
        ModelRequest(model=requested_model, messages=[]),
        attempts,
        fallback,
        backoff_schedule=(0.0, 0.0, 0.0),
    )

    reply = answer.result[0]
    assert is_model_failure_reply(reply)
    assert reply.text.startswith(f"{provider} blocked this reply.")
    assert attempts.models == [requested_model]


@pytest.mark.parametrize("error", _POLICY_BLOCKS)
def test_a_policy_block_reports_the_provider_refused(error: BaseException) -> None:
    assert classify_exception(error) == "model_refused"


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (_status_error(400), "provider_unavailable"),
        (_invalid_request("Error code: 400 - Invalid value for 'input'."), None),
        (_status_error(429), "provider_rate_limited"),
    ],
)
def test_other_errors_keep_their_classification(error: BaseException, code: str | None) -> None:
    assert classify_exception(error) == code


async def test_a_fallback_that_refuses_after_a_transient_failure_names_its_provider() -> None:
    attempts = _Attempts(TimeoutError("stalled"), _refusal("Here is the first half"))

    answer = await _fallback_call(attempts)

    reply = answer.result[0]
    assert is_model_failure_reply(reply)
    assert reply.text.startswith("Here is the first half")
    assert "The model provider (OpenAI) blocked the rest of this reply." in reply.text
    assert attempts.models == [_ANTHROPIC, _OPENAI]


async def test_a_model_the_workspace_cannot_use_says_so() -> None:
    body: dict[str, object] = {
        "error": {"code": "model_not_found", "message": "The model does not exist."}
    }
    request = httpx2.Request("POST", "https://api.openai.com/v1/responses")
    response = httpx2.Response(404, request=request, json=body)
    attempts = _Attempts(openai.NotFoundError("not found", response=response, body=body))

    answer = await _fallback_call(attempts)

    content = answer.result[0].content
    assert isinstance(content, str) and "OpenAI returned: The model does not exist." in content
    assert attempts.models == [_ANTHROPIC]
    assert is_model_failure_reply(answer.result[0])


@pytest.mark.parametrize("fallback", [None, lambda: _OPENAI])
@pytest.mark.parametrize("error_type", [openai.APIStatusError, anthropic.APIStatusError])
async def test_a_gateway_spend_limit_ends_with_an_actionable_reply(
    fallback: Callable[[], BaseChatModel] | None,
    error_type: type[openai.APIStatusError] | type[anthropic.APIStatusError],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = {"error": {"message": "request blocked by gateway policies: Team cap"}}
    response = httpx2.Response(
        402, request=httpx2.Request("POST", "https://gateway.example.com"), json=body
    )
    attempts = _Attempts(error_type("request rejected", response=response, body=body))

    answer = await call_with_fallback(
        ModelRequest(model=_ANTHROPIC, messages=[]), attempts, fallback
    )

    content = answer.result[0].text
    assert "spending limit was reached: policy `Team cap`." in content
    assert "admin" in content
    assert is_model_failure_reply(answer.result[0])
    assert attempts.models == [_ANTHROPIC]

    # The run completes on that reply; its end says it was blocked, for a review to retry.
    monkeypatch.setattr("rt.loop.run_id", lambda: "run-1")
    backend = MagicMock(invocation_id="run-1")
    backend.run.catalog.loop = LoopRules(at_end=["finish_scout_plan"])
    RunLoop(backend).after_agent({"messages": [HumanMessage(content="Review"), *answer.result]})
    # A blocked scout leaves its walkthrough unplanned for its retry.
    [(endpoint, ended)] = [c.args for c in backend.outbox.notify.call_args_list]
    assert endpoint is RUN_ENDED
    assert ended.model_failure == "model_access"
    backend.run.trace.update.assert_called_once_with(
        {"robin_end_reason": "model_access", "model_failure": "model_access"}
    )


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        (
            {
                "blocking_policies": [
                    {"id": "pol-1", "name": "Team cap", "policy_type": "spend_cap"},
                    {"id": "pol-2", "name": "Org cap", "policy_type": "spend_cap"},
                ],
                "limit_windows": ["daily", "monthly"],
                "scopes": ["organization", "workspace"],
            },
            "policy `Team cap` (ID pol-1), `Org cap` (ID pol-2); daily, monthly window; "
            "organization, workspace scope. Ask a LangSmith organization admin to review "
            "those policies",
        ),
        ({"limit_windows": ["daily"]}, "policy `Team cap`, `Org cap`; daily window."),
        ("not json", "policy `Team cap`, `Org cap`."),
    ],
)
async def test_a_gateway_spend_limit_names_the_blocking_policies(
    metadata: object, expected: str
) -> None:
    body = {"error": {"message": "request blocked by gateway policies: Team cap, Org cap"}}
    header = metadata if isinstance(metadata, str) else json.dumps(metadata)
    response = httpx2.Response(
        402,
        request=httpx2.Request("POST", "https://gateway.example.com"),
        json=body,
        headers={"X-LangSmith-Gateway-Metadata": header},
    )
    attempts = _Attempts(openai.APIStatusError("request rejected", response=response, body=body))

    answer = await _fallback_call(attempts)

    assert expected in answer.result[0].text
    assert attempts.models == [_ANTHROPIC]


async def test_a_gateway_spend_limit_uses_the_products_own_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(model_errors, "_custom_replies", {"spend_limit_reached": "Ask #help-ai."})
    body = {"error": {"message": "request blocked by gateway policies: Team cap"}}
    response = httpx2.Response(
        402, request=httpx2.Request("POST", "https://gateway.example.com"), json=body
    )
    attempts = _Attempts(openai.APIStatusError("request rejected", response=response, body=body))

    answer = await _fallback_call(attempts)

    assert answer.result[0].text == "Ask #help-ai."


def _gateway_spend_block(
    provider: str,
    *,
    windows: list[str],
    policies: list[dict[str, str]] | None = None,
    scopes: list[str] | None = None,
) -> BaseException:
    policies = policies or [{"id": "pol-1", "name": "user-1", "policy_type": "spend_cap"}]
    metadata = {
        "reason": "spend_limit",
        "blocking_policies": policies,
        "scopes": scopes or ["agent", "user", "custom_header"],
        "limit_source": "policy",
        "limit_windows": windows,
    }
    names = ", ".join(p["name"] for p in policies)
    body = {"error": {"message": f"request blocked by gateway policies: {names}"}}
    response = httpx2.Response(
        402,
        request=httpx2.Request("POST", "https://gateway.example.com"),
        json=body,
        headers={"X-LangSmith-Gateway-Metadata": json.dumps(metadata)},
    )
    if provider == "google":
        error = ChatGoogleGenerativeAIError("Error calling model")
        error.__cause__ = ClientError(402, body, response)
        return error
    return openai.APIStatusError("request rejected", response=response, body=body)


@pytest.mark.parametrize("provider", ["openai", "google"])
@pytest.mark.parametrize(
    "scopes",
    [
        ["agent", "user", "custom_header"],
        # Production's policy also matches the agent's environment.
        ["agent", "agent_environment", "user", "custom_header"],
        # A gateway that reports the route-header matcher by name.
        ["agent", "agent_environment", "user", "model_route"],
    ],
)
@pytest.mark.parametrize(
    ("windows", "expected"),
    [
        (["monthly"], "You've reached your Robin budget for the monthly window, "),
        ([], "You've reached your Robin budget, "),
    ],
)
async def test_a_robin_budget_limit_says_so_and_how_to_keep_going(
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    scopes: list[str],
    windows: list[str],
    expected: str,
) -> None:
    monkeypatch.setenv("OPEN_SWE_BACKEND_URL", "https://backend.invalid")
    catalog = Catalog(loop=LoopRules(routing=RoutingRules(mode="auto")))
    run = Run(RunContext.model_validate({"__catalog": catalog.model_dump(mode="json")}))
    run.requested = False
    attempts = _Attempts(_gateway_spend_block(provider, windows=windows, scopes=scopes))
    call = ModelCall(system_prompt="prompt")

    answer = await BackendRunMiddleware(run.backend)._call_planned(
        ModelRequest(
            model=_ANTHROPIC,
            messages=[],
            state=cast(RunState, {"messages": [], "open_swe_call": call.model_dump()}),
        ),
        attempts,
    )

    text = answer.result[0].text
    assert text.startswith(expected)
    assert "pick a specific model" in text
    # The policy is named after the person's user ID, which means nothing to them.
    assert "user-1" not in text
    assert is_model_failure_reply(answer.result[0])


async def test_a_policy_named_after_a_person_goes_by_its_id() -> None:
    # The gateway names each person's materialized policy after their user id.
    policy = {
        "id": "09d6469d-5709-42b2-ae31-9e546f889ceb",
        "name": "3aadcd97-3355-48c6-a291-d0ae0dcc8904",
        "policy_type": "spend_cap",
    }
    attempts = _Attempts(
        _gateway_spend_block(
            "openai",
            windows=["monthly"],
            policies=[policy],
            scopes=["agent", "agent_environment", "user", "custom_header"],
        )
    )

    answer = await _fallback_call(attempts)

    text = answer.result[0].text
    assert "policy ID 09d6469d-5709-42b2-ae31-9e546f889ceb; monthly window" in text
    assert "3aadcd97" not in text


@pytest.mark.parametrize(
    ("windows", "expected"),
    [
        (["monthly"], "You've reached your own LangSmith model limit for the monthly window, "),
        ([], "You've reached your own LangSmith model limit, "),
    ],
)
@pytest.mark.parametrize("requested", [True, False], ids=["picked-model", "auto"])
async def test_a_persons_own_limit_only_suggests_auto_for_a_picked_model(
    monkeypatch: pytest.MonkeyPatch, windows: list[str], expected: str, requested: bool
) -> None:
    monkeypatch.setenv("OPEN_SWE_BACKEND_URL", "https://backend.invalid")
    catalog = Catalog(loop=LoopRules(routing=RoutingRules(mode="auto")))
    run = Run(RunContext.model_validate({"__catalog": catalog.model_dump(mode="json")}))
    run.requested = requested
    attempts = _Attempts(_gateway_spend_block("openai", windows=windows, scopes=["user"]))
    call = ModelCall(system_prompt="prompt")

    answer = await BackendRunMiddleware(run.backend)._call_planned(
        ModelRequest(
            model=_ANTHROPIC,
            messages=[],
            state=cast(RunState, {"messages": [], "open_swe_call": call.model_dump()}),
        ),
        attempts,
    )

    text = answer.result[0].text
    assert is_model_failure_reply(answer.result[0])
    if requested:
        assert text.startswith(expected)
        assert "switch this thread to Auto" in text
        assert "user-1" not in text
    else:
        assert "switch this thread to Auto" not in text
        assert "Ask a LangSmith organization admin" in text


async def test_a_robin_budget_block_on_a_picked_model_keeps_the_policy_details() -> None:
    # The Robin budget only covers Auto calls, so a call on a picked model with the same
    # scopes was blocked by some other per-person cap.
    attempts = _Attempts(_gateway_spend_block("openai", windows=["monthly"]))

    answer = await _fallback_call(attempts)

    text = answer.result[0].text
    assert "Robin budget" not in text
    assert "spending limit was reached: policy `user-1` (ID pol-1)" in text


@pytest.mark.parametrize(
    ("policies", "scopes"),
    [
        # The Robin budget and the organization's cap together: another model is
        # blocked too.
        (
            [
                {"id": "pol-1", "name": "user-1", "policy_type": "spend_cap"},
                {"id": "pol-2", "name": "Org cap", "policy_type": "spend_cap"},
            ],
            ["organization", "agent", "user", "custom_header"],
        ),
        # Robin's own cap and the person's: neither is the Robin budget.
        (
            [
                {"id": "pol-1", "name": "Robin cap", "policy_type": "spend_cap"},
                {"id": "pol-2", "name": "user-1", "policy_type": "spend_cap"},
            ],
            ["agent", "user"],
        ),
        # A per-person cap on Robin for every model, not only Auto.
        ([{"id": "pol-1", "name": "user-1", "policy_type": "spend_cap"}], ["agent", "user"]),
        # The Robin budget and a model restriction: picking the model is blocked too.
        (
            [
                {"id": "pol-1", "name": "user-1", "policy_type": "spend_cap"},
                {"id": "pol-2", "name": "Allowed models", "policy_type": "model_access"},
            ],
            ["agent", "user", "custom_header"],
        ),
        # The person's own limit and the organization's: Auto is blocked too.
        (
            [
                {"id": "pol-1", "name": "user-1", "policy_type": "spend_cap"},
                {"id": "pol-2", "name": "Org cap", "policy_type": "spend_cap"},
            ],
            ["organization", "user"],
        ),
    ],
)
async def test_other_caps_on_robin_calls_keep_the_policy_details(
    policies: list[dict[str, str]], scopes: list[str]
) -> None:
    attempts = _Attempts(
        _gateway_spend_block("openai", windows=["monthly"], policies=policies, scopes=scopes)
    )

    # On Auto, where the Robin budget applies.
    route = RUN_GATEWAY._route.set("auto")
    try:
        answer = await _fallback_call(attempts)
    finally:
        RUN_GATEWAY._route.reset(route)

    text = answer.result[0].text
    assert "Robin budget" not in text
    assert "spending limit was reached: policy `" in text
    assert "admin" in text


async def test_a_gateway_spend_limit_from_the_openai_client_names_the_policies_cleanly() -> None:
    # The OpenAI client unwraps {"error": {...}} into `body`, unlike Anthropic's.
    response = httpx2.Response(
        402,
        request=httpx2.Request("POST", "https://gateway.example.com"),
        json={"error": {"message": "request blocked by gateway policies: Team cap, Org cap"}},
    )
    error = openai.OpenAI(api_key="test")._make_status_error_from_response(response)
    attempts = _Attempts(error)

    answer = await _fallback_call(attempts)

    assert "policy `Team cap`, `Org cap`." in answer.result[0].text


async def test_a_gateway_rate_limit_still_retries() -> None:
    attempts = _Attempts(
        _status_error(429, {"error": {"message": "request blocked by gateway policies: rate"}})
    )

    answer = await _fallback_call(attempts)

    assert answer.result[0].content == "answered"
    assert attempts.models == [_ANTHROPIC, _OPENAI]


async def test_a_run_whose_login_lapsed_tells_the_person_instead_of_calling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its request's own auth would fail as a connection error the loop retries for the
    whole budget; the run answers why at once instead."""
    monkeypatch.setattr(
        RUN_GATEWAY,
        "credential",
        AsyncMock(return_value=GatewayCredential(unavailable="Sign in to Robin again.")),
    )
    attempts = _Attempts()

    for fallback in (None, lambda: _OPENAI):
        answer = await call_with_fallback(
            ModelRequest(model=_ANTHROPIC, messages=[]), attempts, fallback
        )
        assert answer.result[0].content == "Sign in to Robin again."
        assert is_model_failure_reply(answer.result[0])
    assert attempts.models == []


async def test_without_a_fallback_the_call_is_made_once() -> None:
    attempts = _Attempts(TimeoutError("stalled"))

    with pytest.raises(TimeoutError):
        await call_with_fallback(ModelRequest(model=_ANTHROPIC, messages=[]), attempts, None)
    assert attempts.models == [_ANTHROPIC]


async def test_a_fallback_that_cannot_be_built_leaves_the_retries_to_the_model() -> None:
    attempts = _Attempts(TimeoutError("stalled"), TimeoutError("stalled"))

    def unbuildable() -> BaseChatModel:
        raise ValueError("BASETEN_API_KEY is required when Gateway routing is disabled")

    response = await call_with_fallback(
        ModelRequest(model=_ANTHROPIC, messages=[]),
        attempts,
        unbuildable,
        backoff_schedule=(0.0, 0.0, 0.0),
    )

    assert response.result[0].content == "answered"
    assert attempts.models == [_ANTHROPIC, _ANTHROPIC, _ANTHROPIC]


async def test_the_retries_end_within_the_budget() -> None:
    """However the attempts stall, the call answers before the budget is out, so the
    backend's stalled-run sweep (twice ``MODEL_CALL_BUDGET``) never takes a live run."""

    async def stalled(request: ModelRequest) -> ModelResponse:
        await asyncio.sleep(60)
        raise AssertionError("cut off by the budget")

    clock = asyncio.get_running_loop()
    started = clock.time()
    response = await call_with_fallback(
        ModelRequest(model=_ANTHROPIC, messages=[]),
        stalled,
        lambda: _OPENAI,
        backoff_schedule=(0.0, 0.0),
        budget=timedelta(seconds=0.05),
    )

    assert response.result[0].content == MODEL_OUTAGE_MESSAGE
    assert clock.time() - started < 1


async def test_a_wait_that_would_outlast_the_budget_is_not_waited() -> None:
    attempts = _Attempts(TimeoutError("stalled"))

    response = await call_with_fallback(
        ModelRequest(model=_ANTHROPIC, messages=[]),
        attempts,
        lambda: _OPENAI,
        backoff_schedule=(30.0,),
        budget=timedelta(seconds=5),
    )

    assert response.result[0].content == MODEL_OUTAGE_MESSAGE
    assert attempts.models == [_ANTHROPIC]


@pytest.mark.parametrize("status,expected_attempts", [(429, 3), (401, 1), (503, 6)])
async def test_provider_http_retries_are_owned_by_model_middleware(
    status: int, expected_attempts: int
) -> None:
    attempts = 0

    def respond(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        if status == 429 and attempts == 1:
            return httpx2.Response(
                200,
                json={
                    "id": "chat-tool",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "test",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "completed",
                                        "type": "function",
                                        "function": {"name": "complete", "arguments": "{}"},
                                    }
                                ],
                            },
                        }
                    ],
                },
            )
        if status == 429 and attempts == 3:
            return httpx2.Response(
                200,
                json={
                    "id": "chat-test",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "test",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "recovered"},
                        }
                    ],
                },
            )
        return httpx2.Response(
            status,
            headers={"retry-after": "0"},
            json={"error": {"message": "provider error", "type": "test", "code": None}},
        )

    completed: list[str] = []

    @tool
    async def complete() -> str:
        """Complete one side effect."""
        completed.append("done")
        return "done"

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:
        model = build_model(
            ModelSpec(
                model_id="openai:test",
                kwargs={
                    "api_key": "test",
                    "max_retries": 9,
                },
            ),
        )
        assert isinstance(model, ChatOpenAI)
        assert model.max_retries is not None
        model = model.model_copy(
            update={
                "use_responses_api": False,
                "include": None,
                # The mock answers with whole Chat Completions, not a stream.
                "streaming": False,
                "async_client": openai.AsyncOpenAI(
                    api_key="test", max_retries=model.max_retries, http_client=client
                ).chat.completions,
            }
        )
        graph = create_agent(model=model, tools=[complete], middleware=model_call_guards())
        if status == 429:
            result = await graph.ainvoke({"messages": [HumanMessage(content="go")]})
            assert result["messages"][-1].content == "recovered"
            assert completed == ["done"]
        else:
            with pytest.raises(openai.APIStatusError):
                await graph.ainvoke({"messages": [HumanMessage(content="go")]})
    assert attempts == expected_attempts


@pytest.mark.parametrize(
    "retry_after,budget,expected_attempts", [("61", 60.0, 1), ("0.03", 0.05, 2)]
)
async def test_retry_after_beyond_sleep_budget_is_not_retried_early(
    monkeypatch: pytest.MonkeyPatch, retry_after: str, budget: float, expected_attempts: int
) -> None:
    monkeypatch.setattr("rt.model_retries.MAX_RETRY_SLEEP_SECONDS", budget)
    attempts = 0

    def respond(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        return httpx2.Response(
            429,
            headers={"retry-after": retry_after},
            json={"error": {"message": "wait", "type": "rate_limit", "code": None}},
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:
        sdk = openai.AsyncOpenAI(api_key="test", max_retries=0, http_client=client)
        model = ChatOpenAI(
            model="test", api_key="test", max_retries=0, async_client=sdk.chat.completions
        )
        graph = create_agent(model=model, middleware=model_call_guards())
        with pytest.raises(openai.RateLimitError):
            await graph.ainvoke({"messages": [HumanMessage(content="go")]})
    assert attempts == expected_attempts


@pytest.mark.parametrize("outcome", ["error", "exhausted", "stall", "continues"])
async def test_streamed_partial_output_is_superseded_on_retry_or_fallback(
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    from langchain_core.outputs import ChatGenerationChunk

    attempts = 0
    monkeypatch.setattr("rt.model_retries.random.uniform", lambda *args: 0.0)

    async def partial(
        self: ChatOpenAI,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> AsyncIterator[ChatGenerationChunk]:
        nonlocal attempts
        attempts += 1
        recovered = attempts > (6 if outcome == "exhausted" else 1)
        chunk = ChatGenerationChunk(
            message=AIMessageChunk(
                content="recovered" if recovered else "incomplete",
                id=f"attempt-{attempts}",
                response_metadata={"finish_reason": "stop"} if recovered else {},
            )
        )
        if run_manager is not None:
            await run_manager.on_llm_new_token("incomplete", chunk=chunk)
        yield chunk
        if recovered:
            return
        if outcome == "continues":
            await asyncio.sleep(0.12)
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content="",
                    id=f"attempt-{attempts}",
                    response_metadata={"finish_reason": "stop"},
                )
            )
            return
        if outcome == "stall":
            await asyncio.sleep(60)
        raise httpx.ReadError("stream dropped")

    monkeypatch.setattr(ChatOpenAI, "_astream", partial)
    monkeypatch.setenv("OPEN_SWE_BACKEND_URL", "https://backend.invalid")
    sandbox = SandboxSpec(
        create=SandboxCreate(fs_capacity_bytes=1, idle_ttl_seconds=60, delete_after_stop_seconds=60)
    )
    catalog = Catalog(sandbox=sandbox)
    run = Run(RunContext.model_validate({"__catalog": catalog.model_dump(mode="json")}))
    model = ChatOpenAI(model="test", api_key="test", max_retries=0)
    backend_middleware = BackendRunMiddleware(run.backend)
    monkeypatch.setattr(backend_middleware, "_before_agent", AsyncMock(return_value=(None, False)))
    for name in ("_before_model", "_after_model", "_after_agent"):
        monkeypatch.setattr(backend_middleware, name, AsyncMock(return_value=None))
    graph = create_agent(
        model=model,
        middleware=cast(
            list[AgentMiddleware],
            [
                backend_middleware,
                *model_call_guards(timeout_seconds=2.0 if outcome == "exhausted" else 0.15),
            ],
        ),
    )
    call = ModelCall(
        system_prompt="prompt",
        fallback=ModelSpec(model_id="openai:backup", kwargs={"api_key": "test"}),
    )
    stream = graph.astream(
        {"messages": [HumanMessage(content="go")], "open_swe_call": call.model_dump()},
        stream_mode="messages",
    )
    chunks = cast(list[tuple[BaseMessage, dict[str, object]]], [chunk async for chunk in stream])
    # A stalled stream times out its attempt, and the fallback answers.
    expected = 7 if outcome == "exhausted" else 1 if outcome == "continues" else 2
    assert attempts == expected
    superseded = {
        message.id for message, _ in chunks if message.response_metadata.get("open_swe_superseded")
    }
    assert superseded == {f"attempt-{index}" for index in range(1, expected)}
    if expected > 1:
        assert any(
            message.id == f"attempt-{expected}" and "recovered" in str(message.content)
            for message, _ in chunks
        )
    assert f"attempt-{expected}" not in superseded


@pytest.mark.parametrize(
    "error",
    [
        httpx.ReadError("provider temporarily unavailable"),
        # The integrations re-raise a dropped or timed-out stream as their own subclass.
        OpenAIConnectionError(
            message="Connection error.", request=httpx2.Request("POST", "https://gateway")
        ),
        OpenAITimeoutError(request=httpx2.Request("POST", "https://gateway")),
        AnthropicConnectionError(
            message="Connection error.", request=httpx2.Request("POST", "https://gateway")
        ),
        AnthropicTimeoutError(request=httpx2.Request("POST", "https://gateway")),
        # Streams that keep stalling are retried like any other transient failure.
        StreamChunkTimeoutError(120.0, model_name="gpt-6.2-sol", chunks_received=3),
        # A retryable model error with no HTTP status, like a stream cut off mid-reply.
        ModelAPIError("stream ended without a finish signal"),
    ],
    ids=type,
)
@pytest.mark.parametrize("jitter", ["lower", "upper"])
async def test_retry_backoff_allows_a_temporary_provider_outage_to_recover(
    monkeypatch: pytest.MonkeyPatch, jitter: str, error: Exception
) -> None:
    elapsed = 0.0
    attempts = 0
    events: list[dict[str, object]] = []

    async def sleep(delay: float) -> None:
        nonlocal elapsed
        elapsed += delay

    async def provider(request: ModelRequest) -> ModelResponse:
        nonlocal attempts
        attempts += 1
        if elapsed < 20:
            raise error
        return ModelResponse(result=[AIMessage(content="recovered")])

    monkeypatch.setattr("rt.model_retries.asyncio.sleep", sleep)
    monkeypatch.setattr(
        "rt.model_retries.random.uniform",
        lambda lower, upper: lower if jitter == "lower" else upper,
    )
    monkeypatch.setattr("rt.model_retries.get_stream_writer", lambda: events.append)
    request = ModelRequest(
        model=ChatOpenAI(model="test", api_key="test", max_retries=0),
        messages=[HumanMessage(content="go")],
    )

    response = await ModelRetriesMiddleware().awrap_model_call(request, provider)

    assert response.result[0].content == "recovered"
    assert attempts <= 6
    assert 20 <= elapsed <= 60
    assert len(events) == attempts - 1


async def test_cancelling_retry_backoff_does_not_start_another_model_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backing_off = asyncio.Event()
    monkeypatch.setattr("rt.model_retries.random.uniform", lambda *args: 10.0)
    monkeypatch.setattr(
        "rt.model_retries.get_stream_writer", lambda: lambda event: backing_off.set()
    )
    request = ModelRequest(
        model=ChatOpenAI(model="test", api_key="test", max_retries=0),
        messages=[HumanMessage(content="go")],
    )
    handler = AsyncMock(side_effect=httpx.ReadError("connection dropped"))
    task = asyncio.create_task(ModelRetriesMiddleware().awrap_model_call(request, handler))
    await asyncio.wait_for(backing_off.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert handler.await_count == 1


@pytest.mark.parametrize("status", [401, 402, 403, 424, 503])
@pytest.mark.parametrize("provider", ["openai", "anthropic", "google"])
async def test_credential_and_policy_failures_do_not_retry_models(
    status: int, provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    message = {
        401: "invalid_api_key private-secret",
        402: "request blocked by gateway policies: private-policy",
        403: "access denied private-policy",
        424: 'Required workspace secret "ANTHROPIC_API_KEY" is missing.',
        503: "credential validation failed private-secret",
    }[status]
    body = {"error": {"message": message}}
    response = httpx2.Response(
        status, request=httpx2.Request("POST", "https://gateway.example.com"), json=body
    )
    error: BaseException
    if provider == "google":
        error = ChatGoogleGenerativeAIError("Error calling model")
        error.__cause__ = ClientError(status, body)
    elif provider == "anthropic":
        error = anthropic.APIStatusError(message, response=response, body=body)
    else:
        error = openai.APIStatusError(message, response=response, body=body)
    monkeypatch.setattr("rt.model_retries.middleware_retries", lambda model: True)
    attempts = _Attempts(error)
    guard = ModelRetriesMiddleware()

    answer = await call_with_fallback(
        ModelRequest(model=_ANTHROPIC, messages=[]),
        lambda request: guard.awrap_model_call(request, attempts),
        lambda: _OPENAI,
    )

    assert is_model_failure_reply(answer.result[0])
    assert not is_transient(error)
    assert attempts.models == [_ANTHROPIC]
    text = answer.result[0].text
    assert "admin" in text
    assert "private-secret" not in text
    if status == 402:
        assert "spending limit" in text
        # Spend-cap replies name the blocking policy so people know which cap to raise.
        assert "private-policy" in text
    else:
        assert "private-policy" not in text
    if status == 424:
        assert "ANTHROPIC_API_KEY" in text


@pytest.mark.parametrize(
    ("held", "routed"),
    [
        pytest.param({}, "auto", id="auto-model"),
        pytest.param({"requested_model": "openai:gpt"}, "default", id="named-model"),
        pytest.param(None, "default", id="subagent-without-parent-state"),
    ],
)
async def test_a_resumed_call_counts_as_auto_only_when_the_model_choice_is_known(
    monkeypatch: pytest.MonkeyPatch, held: dict[str, str] | None, routed: str
) -> None:
    monkeypatch.setenv("OPEN_SWE_BACKEND_URL", "https://backend.invalid")
    spec = ModelSpec(model_id="openai:gpt", kwargs={})
    catalog = Catalog(
        loop=LoopRules(routing=RoutingRules(mode="auto")),
        models=RunModels(model=spec, subagent_model=spec, routes={"fast": spec}),
    )
    # A new run object, as after a drain: no hook ran on it.
    run = Run(RunContext.model_validate({"__catalog": catalog.model_dump(mode="json")}))
    seen: list[str] = []

    async def handler(request: ModelRequest) -> ModelResponse:
        seen.append(await RUN_GATEWAY.route())
        return ModelResponse(result=[AIMessage(content="ok")])

    request = ModelRequest(
        model=_OPENAI,
        messages=[HumanMessage("hi")],
        state=cast(
            RunState, {"messages": []} if held is None else {"messages": [], STATE_KEY: held}
        ),
    )
    await RUN_GATEWAY.call(request, handler, run=run)
    assert seen == [routed]


@pytest.mark.parametrize(
    ("held", "routed"),
    [
        pytest.param({}, "auto", id="auto-model"),
        pytest.param({"requested_model": "openai:gpt"}, "default", id="named-model"),
    ],
)
async def test_a_subagent_resumed_on_a_fresh_worker_bills_as_its_parent_chose(
    monkeypatch: pytest.MonkeyPatch, held: dict[str, str], routed: str
) -> None:
    """The parent's ``task`` call carries its model choice to the subagent's calls."""
    monkeypatch.setenv("OPEN_SWE_BACKEND_URL", "https://backend.invalid")
    spec = ModelSpec(model_id="openai:gpt", kwargs={})
    catalog = Catalog(
        loop=LoopRules(routing=RoutingRules(mode="fast")),
        models=RunModels(model=spec, subagent_model=spec, routes={"fast": spec}),
    )
    # A new run object, as after a drain: the parent's model hook has not run on it.
    run = Run(RunContext.model_validate({"__catalog": catalog.model_dump(mode="json")}))
    monkeypatch.setattr("rt.run_tools.current_run", lambda: run)
    toolsets = MagicMock(ready=AsyncMock(return_value=MagicMock(runs_last=frozenset())))
    parent = RunToolsMiddleware(toolsets)
    seen: list[str] = []

    async def handler(request: ModelRequest) -> ModelResponse:
        seen.append(await RUN_GATEWAY.route())
        return ModelResponse(result=[AIMessage(content="ok")])

    async def subagent(request: ToolCallRequest) -> ToolMessage:
        # The subagent's own state holds no model choice.
        call = ModelRequest(
            model=_OPENAI, messages=[HumanMessage("hi")], state=cast(RunState, {"messages": []})
        )
        await RUN_GATEWAY.call(call, handler, run=run)
        return ToolMessage(content="done", tool_call_id="task-1", name="task")

    monkeypatch.setattr(parent, "_call", lambda request, _handler, _tools: subagent(request))
    request = ToolCallRequest(
        tool_call={"name": "task", "args": {}, "id": "task-1", "type": "tool_call"},
        tool=None,
        state={"messages": [], STATE_KEY: held},
        runtime=MagicMock(),
    )
    await parent.awrap_tool_call(request, AsyncMock())
    assert seen == [routed]


@pytest.mark.parametrize("fallback", [None, lambda: _OPENAI])
async def test_a_login_that_lapses_inside_a_request_answers_how_to_sign_in(
    fallback: Callable[[], BaseChatModel] | None,
) -> None:
    """The call's check passed on a kept credential, then a read replaced it with a
    lapsed one before a request's own auth asked for the token."""
    lapsed = anthropic.APIConnectionError(request=httpx2.Request("POST", "https://gateway"))
    lapsed.__cause__ = GatewaySignInRequired("Sign in to Robin again.")
    attempts = _Attempts(lapsed)

    answer = await call_with_fallback(
        ModelRequest(model=_ANTHROPIC, messages=[]),
        attempts,
        fallback,
        backoff_schedule=(0.0, 0.0, 0.0),
    )

    reply = answer.result[0]
    assert is_model_failure_reply(reply)
    assert reply.text == "Sign in to Robin again."
    assert attempts.models == [_ANTHROPIC]


async def _run_guards(
    request: ModelRequest,
    handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
) -> ModelResponse:
    wrapped = handler
    for guard in reversed(model_call_guards()):

        async def next_step(
            req: ModelRequest,
            *,
            mw: AgentMiddleware = guard,
            nxt: Callable[[ModelRequest], Awaitable[ModelResponse]] = wrapped,
        ) -> ModelResponse:
            result = await mw.awrap_model_call(req, nxt)
            assert isinstance(result, ModelResponse)
            return result

        wrapped = next_step
    return await wrapped(request)


def _described_eval_tool(*, described: bool = True) -> BaseTool:
    @tool("eval")
    def eval_tool(code: str) -> str:
        """Execute JavaScript in a sandboxed REPL."""
        return code

    if not described:
        return eval_tool
    return eval_tool.model_copy(
        update={
            "args_schema": {
                "type": "object",
                "properties": {
                    "display_description": {
                        "type": "string",
                        "description": "A few words saying what this call does.",
                    },
                    "code": {"type": "string", "description": "JavaScript code."},
                },
                "required": ["display_description", "code"],
            }
        }
    )


async def test_openai_responses_offers_freeform_eval_and_normalizes_custom_call() -> None:
    eval_tool = _described_eval_tool()
    js = 'const s = "a\\"b";\nconst obj = {"k": "v"};\n({ s, obj });'
    raw_input = f"// Check quotes and JSON\n{js}"
    seen_tools: list[BaseTool] = []

    async def handler(request: ModelRequest) -> ModelResponse:
        seen_tools.extend(t for t in request.tools if isinstance(t, BaseTool))
        return ModelResponse(
            result=[
                AIMessage(
                    content=[
                        {
                            "type": "custom_tool_call",
                            "call_id": "call_eval_1",
                            "id": "ctc_1",
                            "name": "eval",
                            "input": raw_input,
                        }
                    ],
                    tool_calls=[
                        {
                            "name": "eval",
                            "args": {"__arg1": raw_input},
                            "id": "call_eval_1",
                            "type": "tool_call",
                        }
                    ],
                )
            ]
        )

    response = await _run_guards(
        ModelRequest(model=_OPENAI, messages=[HumanMessage("hi")], tools=[eval_tool]),
        handler,
    )

    bound = _OPENAI.bind_tools(seen_tools)
    assert isinstance(bound, RunnableBinding)
    payload = _OPENAI._get_request_payload([HumanMessage("hi")], **bound.kwargs)
    assert payload["tools"] == [
        {
            "type": "custom",
            "name": "eval",
            "description": seen_tools[0].description,
        }
    ]
    assert "// <label>" in seen_tools[0].description

    reply = response.result[0]
    assert isinstance(reply, AIMessage)
    assert reply.tool_calls == [
        {
            "name": "eval",
            "args": {"display_description": "Check quotes and JSON", "code": js},
            "id": "call_eval_1",
            "type": "tool_call",
        }
    ]
    assert any(
        isinstance(b, dict) and b.get("type") == "custom_tool_call" and b.get("input") == raw_input
        for b in reply.content
    )

    # Undescribed eval preserves leading comments verbatim as code.
    undescribed_response = await _run_guards(
        ModelRequest(
            model=_OPENAI,
            messages=[HumanMessage("hi")],
            tools=[_described_eval_tool(described=False)],
        ),
        handler,
    )
    undescribed_reply = undescribed_response.result[0]
    assert isinstance(undescribed_reply, AIMessage)
    assert undescribed_reply.tool_calls == [
        {
            "name": "eval",
            "args": {"code": raw_input},
            "id": "call_eval_1",
            "type": "tool_call",
        }
    ]


async def test_freeform_eval_stays_structured_on_non_openai_and_replays_cleanly() -> None:
    eval_tool = _described_eval_tool()
    js = 'console.log("hi");'
    raw_input = f"// Print greeting\n{js}"
    openai_turn = AIMessage(
        content=[
            {"type": "text", "text": "Running."},
            {
                "type": "custom_tool_call",
                "call_id": "call_1",
                "id": "ctc_1",
                "name": "eval",
                "input": raw_input,
            },
        ],
        tool_calls=[
            {
                "name": "eval",
                "args": {"display_description": "Print greeting", "code": js},
                "id": "call_1",
                "type": "tool_call",
            }
        ],
    )
    tool_result = ToolMessage(content="<result>ok</result>", tool_call_id="call_1", name="eval")
    anthropic_turn = AIMessage(
        content="Checking.",
        tool_calls=[
            {
                "name": "eval",
                "args": {"display_description": "Check state", "code": "1 + 1"},
                "id": "toolu_2",
                "type": "tool_call",
            }
        ],
    )
    anthropic_result = ToolMessage(
        content="<result>2</result>", tool_call_id="toolu_2", name="eval"
    )
    history: list[AnyMessage] = [
        HumanMessage("hi"),
        openai_turn,
        tool_result,
        anthropic_turn,
        anthropic_result,
    ]

    # Replay to OpenAI Responses: custom_tool_call + custom_tool_call_output for both turns.
    seen_openai: list[ModelRequest] = []

    async def capture_openai(req: ModelRequest) -> ModelResponse:
        seen_openai.append(append_memory_instructions(req, shared_memory="Shared"))
        return ModelResponse(result=[AIMessage(content="done")])

    marker = {"prompt_cache_breakpoint": {"mode": "explicit"}}
    system = SystemMessage(
        content=[{"type": "text", "text": t, **marker} for t in ("Base", "Skills")]
    )
    await _run_guards(
        ModelRequest(model=_OPENAI, messages=history, tools=[eval_tool], system_message=system),
        capture_openai,
    )
    bound_openai = _OPENAI.bind_tools(seen_openai[0].tools)
    assert isinstance(bound_openai, RunnableBinding)
    assert seen_openai[0].system_message is not None
    openai_payload = _OPENAI._get_request_payload(
        [seen_openai[0].system_message, *seen_openai[0].messages], **bound_openai.kwargs
    )
    items = openai_payload["input"]
    custom_calls = [item for item in items if item.get("type") == "custom_tool_call"]
    custom_outputs = [item for item in items if item.get("type") == "custom_tool_call_output"]
    assert [c["call_id"] for c in custom_calls] == ["call_1", "toolu_2"]
    assert custom_calls[1]["input"] == "// Check state\n1 + 1"
    assert [o["call_id"] for o in custom_outputs] == ["call_1", "toolu_2"]
    assert json.dumps(items).count('"prompt_cache_breakpoint"') == 3
    assert custom_outputs[0]["output"] == [{"type": "input_text", "text": tool_result.text}]
    assert custom_outputs[1]["output"] == [
        {"type": "input_text", "text": anthropic_result.text, **marker}
    ]
    assert "memory_mounts" in str(items[-1])
    assert not any(item.get("type") == "function_call" for item in items)
    assert not any(item.get("type") == "function_call_output" for item in items)

    # Replay to Anthropic, xAI Responses, and OpenAI Chat Completions: structured tool + no custom_tool_call blocks.
    xai = ChatOpenAI(
        model="grok-4.7",
        api_key=SecretStr("test"),
        base_url="https://gateway.smith.langchain.com/xai/v1",
        use_responses_api=True,
        output_version="responses/v1",
        store=False,
    )
    openai_cc = ChatOpenAI(
        model="gpt-6.1-sol",
        api_key=SecretStr("test"),
        use_responses_api=False,
    )
    for target in (_ANTHROPIC, xai, openai_cc):
        seen: list[ModelRequest] = []

        async def capture(req: ModelRequest, bucket: list[ModelRequest] = seen) -> ModelResponse:
            bucket.append(req)
            return ModelResponse(result=[AIMessage(content="done")])

        await _run_guards(
            ModelRequest(model=target, messages=history, tools=[eval_tool]),
            capture,
        )
        assert seen[0].tools == [eval_tool]
        for msg in seen[0].messages:
            if isinstance(msg.content, list):
                assert not any(
                    isinstance(b, dict)
                    and b.get("type") in {"custom_tool_call", "custom_tool_call_output"}
                    for b in msg.content
                )

    anth_payload = _ANTHROPIC._get_request_payload(seen[0].messages)
    assert anth_payload["messages"]
    assert isinstance(openai_turn.content, list)
    assert any(
        isinstance(b, dict) and b.get("type") == "custom_tool_call" for b in openai_turn.content
    )
    assert tool_result.content == "<result>ok</result>"


async def test_incomplete_freeform_eval_does_not_execute_and_triggers_continuation() -> None:
    eval_tool = _described_eval_tool()
    prefix = '// Apply edits\nawait tools.editFile({ path: "a.py" });\n'
    # Assemble from real AIMessageChunk streaming fragments with an unclosed JSON wrapper:
    # langchain-core's parse_partial_json recovers a runnable tool_call from the fragment.
    streamed = (
        AIMessageChunk(
            content=[
                {"type": "text", "text": "Working on it.", "index": 0},
                {
                    "type": "custom_tool_call",
                    "id": "ctc_cut",
                    "call_id": "call_cut",
                    "name": "eval",
                    "input": "",
                    "index": 1,
                },
            ],
            tool_call_chunks=[
                {
                    "type": "tool_call_chunk",
                    "name": "eval",
                    "args": '{"__arg1": "',
                    "id": "call_cut",
                    "index": 1,
                }
            ],
        )
        + AIMessageChunk(
            content=[{"type": "custom_tool_call", "input": prefix, "index": 1}],
            tool_call_chunks=[
                {
                    "type": "tool_call_chunk",
                    "args": json.dumps(prefix)[1:-1],
                    "index": 1,
                }
            ],
        )
        + AIMessageChunk(
            content=[],
            response_metadata={
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
            },
            chunk_position="last",
        )
    )
    raw_reply = message_chunk_to_message(streamed)
    assert isinstance(raw_reply, AIMessage)
    assert raw_reply.tool_calls == [
        {
            "name": "eval",
            "args": {"__arg1": prefix},
            "id": "call_cut",
            "type": "tool_call",
        }
    ]

    async def return_truncated(_req: ModelRequest) -> ModelResponse:
        return ModelResponse(result=[raw_reply])

    response = await _run_guards(
        ModelRequest(model=_OPENAI, messages=[HumanMessage("hi")], tools=[eval_tool]),
        return_truncated,
    )
    reply = response.result[0]
    assert isinstance(reply, AIMessage)
    assert reply.tool_calls == []
    assert len(reply.invalid_tool_calls) == 1
    assert reply.invalid_tool_calls[0]["id"] == "call_cut"
    assert reply.invalid_tool_calls[0]["name"] == "eval"

    continuation = OutputLimitContinuationMiddleware()
    jump = await continuation.aafter_model(
        cast(AgentState, {"messages": [HumanMessage("hi"), reply]}),
        MagicMock(spec=Runtime),
    )
    assert jump is not None
    assert jump["jump_to"] == "model"

    forwarded_cutoff = await _forwarded(continuation, [HumanMessage("hi"), reply], _OPENAI)
    cleaned = forwarded_cutoff.messages[1]
    assert isinstance(cleaned, AIMessage)
    assert cleaned.content == [{"type": "text", "text": "Working on it.", "index": 0}]
    assert cleaned.invalid_tool_calls == []

    # Mixed incomplete response: completed call executes, truncated call is invalidated.
    mixed_reply = AIMessage(
        content=[
            {
                "type": "custom_tool_call",
                "id": "ctc_done",
                "call_id": "call_done",
                "name": "eval",
                "input": "// Done step\n1 + 1",
                "status": "completed",
            },
            {
                "type": "custom_tool_call",
                "id": "ctc_cut2",
                "call_id": "call_cut2",
                "name": "eval",
                "input": "// Cut step\n2 + 2",
                "status": "incomplete",
            },
        ],
        tool_calls=[
            {
                "name": "eval",
                "args": {"__arg1": "// Done step\n1 + 1"},
                "id": "call_done",
                "type": "tool_call",
            },
            {
                "name": "eval",
                "args": {"__arg1": "// Cut step\n2 + 2"},
                "id": "call_cut2",
                "type": "tool_call",
            },
        ],
        response_metadata={
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
        },
    )

    async def return_mixed(_req: ModelRequest) -> ModelResponse:
        return ModelResponse(result=[mixed_reply])

    mixed_response = await _run_guards(
        ModelRequest(model=_OPENAI, messages=[HumanMessage("hi")], tools=[eval_tool]),
        return_mixed,
    )
    normalized_mixed = mixed_response.result[0]
    assert isinstance(normalized_mixed, AIMessage)
    assert normalized_mixed.tool_calls == [
        {
            "name": "eval",
            "args": {"display_description": "Done step", "code": "1 + 1"},
            "id": "call_done",
            "type": "tool_call",
        }
    ]
    assert len(normalized_mixed.invalid_tool_calls) == 1
    assert normalized_mixed.invalid_tool_calls[0]["id"] == "call_cut2"

    # The agent answers the cut call with an error before the next call; OpenAI needs that
    # answer as the custom call's output, or it rejects the call as unanswered.
    seen: list[ModelRequest] = []

    async def capture(req: ModelRequest) -> ModelResponse:
        seen.append(req)
        return ModelResponse(result=[AIMessage(content="done")])

    await _run_guards(
        ModelRequest(
            model=_OPENAI,
            messages=[
                HumanMessage("hi"),
                normalized_mixed,
                ToolMessage(content="2", tool_call_id="call_done", name="eval"),
                ToolMessage(
                    content="Error: truncated",
                    tool_call_id="call_cut2",
                    name="eval",
                    status="error",
                ),
            ],
            tools=[eval_tool],
        ),
        capture,
    )
    bound = _OPENAI.bind_tools(seen[0].tools)
    assert isinstance(bound, RunnableBinding)
    items = _OPENAI._get_request_payload(seen[0].messages, **bound.kwargs)["input"]
    calls = {
        item["call_id"]: item.get("type")
        for item in items
        if item.get("type") in {"custom_tool_call", "function_call"}
    }
    outputs = {
        item["call_id"]: item.get("type")
        for item in items
        if item.get("type") in {"custom_tool_call_output", "function_call_output"}
    }
    assert calls == {"call_done": "custom_tool_call", "call_cut2": "custom_tool_call"}
    assert outputs == {
        "call_done": "custom_tool_call_output",
        "call_cut2": "custom_tool_call_output",
    }


async def test_whitespace_runaway_catches_raw_newlines_in_custom_tool_call_deltas() -> None:
    guard = _WhitespaceRunaway()
    run_id = uuid.uuid4()
    delta = "\n" * 100
    chunk = ChatGenerationChunk(
        message=AIMessageChunk(
            content=[{"type": "custom_tool_call", "input": delta, "index": 0}],
            tool_call_chunks=[
                {
                    "type": "tool_call_chunk",
                    "args": json.dumps(delta)[1:-1],
                    "index": 0,
                }
            ],
        )
    )
    with pytest.raises(ModelCallTimeoutError, match="ran away into"):
        for _ in range(RUNAWAY_WHITESPACE_CHARS // len(delta) + 1):
            await guard.on_llm_new_token("", chunk=chunk, run_id=run_id)
    assert guard.cut_at == RUNAWAY_WHITESPACE_CHARS
