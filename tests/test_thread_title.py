import asyncio
import contextvars
import json
import uuid
from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import AsyncMock

import httpx2
import pytest
from anthropic.types import Message, TextBlock, Usage
from langchain_anthropic import ChatAnthropic
from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.runnables import RunnableConfig
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from openswe.input_messages import InputMessageContext, human_input
from openswe.thread_title import (
    MAX_TITLE_INPUT_CHARS,
    _ThreadTitle,
    _title_input,
    generate_and_store_thread_title,
    schedule_thread_title_generation,
)
from openswe.users import User, UserPreferences

# Stands in for LangGraph's stream writer, which travels in a contextvar. A title
# call that sees a non-default value here is running inside the agent run, and
# would stream its tokens into the thread the user is watching.
_RUN_STREAM: contextvars.ContextVar[str] = contextvars.ContextVar("run_stream", default="none")


class _StructuredModel:
    def __init__(self, recorder: dict[str, Any] | None = None) -> None:
        self._recorder = recorder if recorder is not None else {}

    async def ainvoke(
        self, messages: list[BaseMessage], config: RunnableConfig | None = None
    ) -> dict[str, object]:
        self._recorder["stream"] = _RUN_STREAM.get()
        self._recorder["config"] = config
        self._recorder["messages"] = messages
        return {
            "raw": AIMessage(content='{"title":"Review thread title generation"}'),
            "parsed": _ThreadTitle(title="Review thread title generation"),
            "parsing_error": None,
        }


class _Model:
    def __init__(self, recorder: dict[str, Any] | None = None) -> None:
        self._recorder = recorder if recorder is not None else {}

    def with_structured_output(
        self, schema: type[_ThreadTitle], *, include_raw: bool = False
    ) -> _StructuredModel:
        assert schema is _ThreadTitle
        return _StructuredModel(self._recorder)


class _Threads:
    def __init__(self, metadata: dict[str, Any]) -> None:
        self.metadata = metadata

    async def get(self, *, thread_id: str) -> dict[str, Any]:
        assert thread_id == "thread-123"
        return {"metadata": dict(self.metadata)}

    async def update(self, *, thread_id: str, metadata: dict[str, Any]) -> None:
        assert thread_id == "thread-123"
        self.metadata.update(metadata)


def test_breakout_title_prioritizes_new_request_over_inherited_transcript() -> None:
    request = "Find new open bugs against langchain.mcp namespace"
    context: InputMessageContext = {
        "sender_id": "person:requester",
        "surface": "slack",
        "kind": "human",
    }
    inherited = human_input("Which beta APIs should graduate? " * MAX_TITLE_INPUT_CHARS, context)[
        "content"
    ]
    opening = human_input(request, context)["content"]
    assert isinstance(inherited, str) and isinstance(opening, str)
    messages = [HumanMessage(content=inherited), HumanMessage(content=opening)]

    conversation = _title_input(messages)

    assert conversation is not None
    assert conversation.startswith(f"{request}\n\nWhich beta APIs should graduate?")
    assert len(conversation) == MAX_TITLE_INPUT_CHARS


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        (
            {
                "source": "slack",
                "title": "please review title generation",
                "title_seed": "please review title generation",
            },
            {
                "source": "slack",
                "title": "Review thread title generation",
                "title_seed": None,
            },
        ),
        (
            {"source": "github", "title": "PR #1947", "title_seed": "PR #1947"},
            {"source": "github", "title": "PR #1947", "title_seed": "PR #1947"},
        ),
    ],
)
@pytest.mark.asyncio
async def test_generate_and_store_thread_title_only_replaces_explicit_seed(
    metadata: dict[str, Any], expected: dict[str, Any]
) -> None:
    threads = _Threads(dict(metadata))
    client = type("Client", (), {"threads": threads})()

    await generate_and_store_thread_title(
        thread_id="thread-123",
        conversation="please review title generation",
        model=cast(BaseChatModel, _Model()),
        client=client,
    )

    assert threads.metadata == expected


@pytest.mark.parametrize("instructions", ["", "Prefix titles with research:, review: or pr:"])
async def test_title_follows_the_thread_starters_instructions(
    monkeypatch: pytest.MonkeyPatch, instructions: str
) -> None:
    starter = uuid.uuid7()
    preferences = UserPreferences(thread_title_instructions=instructions)
    load = AsyncMock(return_value=SimpleNamespace(typed_preferences=preferences))
    monkeypatch.setattr(User, "get", load)
    threads = _Threads({"source": "dashboard", "title": "fix it", "title_seed": "fix it"})
    recorder: dict[str, Any] = {}

    await generate_and_store_thread_title(
        thread_id="thread-123",
        conversation="fix it",
        model=cast(BaseChatModel, _Model(recorder)),
        client=SimpleNamespace(threads=threads),
        user_id=starter,
    )

    load.assert_awaited_once_with(starter)
    system_prompt = recorder["messages"][0].content
    assert ("<title-instructions>" in system_prompt) is bool(instructions)
    assert instructions in system_prompt


@pytest.mark.parametrize("failure", ["error", "timeout"])
async def test_title_persistence_failure_is_bounded_and_logged(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: Literal["error", "timeout"],
) -> None:
    threads = _Threads({"source": "dashboard", "title": "Fix the bug", "title_seed": "Fix the bug"})
    cancelled = asyncio.Event()

    async def fail_update(*, thread_id: str, metadata: dict[str, object]) -> None:
        if failure == "error":
            raise OSError("Title storage unavailable")
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(threads, "update", fail_update)
    monkeypatch.setattr("openswe.thread_title.TITLE_PERSISTENCE_TIMEOUT_SECONDS", 0.01)
    await asyncio.wait_for(
        generate_and_store_thread_title(
            thread_id="thread-123",
            conversation="Fix the bug",
            model=cast(BaseChatModel, _Model()),
            client=SimpleNamespace(threads=threads),
        ),
        timeout=1,
    )

    assert threads.metadata["title"] == "Fix the bug"
    assert threads.metadata["title_seed"] == "Fix the bug"
    assert cancelled.is_set() is (failure == "timeout")
    record = next(r for r in caplog.records if r.message == "Thread title persistence failed")
    assert record.__dict__["thread_id"] == "thread-123"
    assert record.exc_info is not None
    assert isinstance(record.exc_info[1], TimeoutError if failure == "timeout" else OSError)


@pytest.mark.parametrize("suffix", [None, "", " · <https://slack/source|(source)> · <@U1>"])
async def test_generated_title_updates_only_manual_breakout_roots(
    monkeypatch: pytest.MonkeyPatch, suffix: str | None
) -> None:
    threads = _Threads(
        {
            "source": "slack",
            "title": "fix it",
            "title_seed": "fix it",
            "source_context": {
                "slack_thread": {
                    "channel_id": "C1",
                    "thread_ts": "200.0",
                    "breakout_root_suffix": suffix,
                }
            },
        }
    )
    update = AsyncMock(return_value=None)
    monkeypatch.setattr("openswe.thread_title.update_slack_message", update)
    monkeypatch.setattr(
        "openswe.thread_title.dashboard_thread_url",
        lambda thread_id: f"https://openswe.langchain.dev/agents/{thread_id}",
    )
    recorder: dict[str, Any] = {}

    await generate_and_store_thread_title(
        thread_id="thread-123",
        conversation="fix it\n\n@Robin /breakout replace baby-sit with PR goals",
        model=cast(BaseChatModel, _Model(recorder)),
        client=SimpleNamespace(threads=threads),
    )

    title_input = recorder["messages"][1].content
    if suffix is None:
        assert "Request to title:" not in title_input
        update.assert_not_awaited()
    else:
        assert "Request to title:\nfix it\n\nEarlier messages" in title_input
        update.assert_awaited_once_with(
            "C1",
            "200.0",
            f"`/breakout`: Review thread title generation{suffix} "
            "<https://openswe.langchain.dev/agents/thread-123|Open in Robin>",
            blocks=[
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": f"`/breakout`: Review thread title generation{suffix}",
                    },
                },
                {
                    "type": "context",
                    "elements": [
                        {
                            "type": "mrkdwn",
                            "text": "<https://openswe.langchain.dev/agents/thread-123|Open in Robin>",
                        }
                    ],
                },
            ],
            unfurl_links=False,
            unfurl_media=False,
        )


@pytest.mark.asyncio
async def test_title_generation_never_inherits_the_runs_context() -> None:
    """The background task must not run inside the caller's context.

    An inherited context carries the run's stream writer, so the structured
    output is emitted into the run's message stream: it renders as a bogus
    `{"title": ...}` assistant message and derails the client's assembly of every
    chunk after it, freezing the transcript until the page is reloaded.
    """
    recorder: dict[str, Any] = {}
    threads = _Threads(
        {
            "source": "dashboard",
            "title": "please review title generation",
            "title_seed": "please review title generation",
        }
    )
    client = type("Client", (), {"threads": threads})()

    token = _RUN_STREAM.set("agent-run-stream")
    try:
        schedule_thread_title_generation(
            thread_id="thread-123",
            messages=[HumanMessage(content="please review title generation")],
            model=cast(BaseChatModel, _Model(recorder)),
            client=client,
        )
        for _ in range(50):
            await asyncio.sleep(0)
            if "stream" in recorder:
                break
    finally:
        _RUN_STREAM.reset(token)

    assert recorder["stream"] == "none"
    assert threads.metadata["title"] == "Review thread title generation"


async def test_title_extraction_retries_once_and_preserves_seed_on_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    threads = _Threads({"source": "dashboard", "title": "fix it", "title_seed": "fix it"})
    structured = SimpleNamespace(
        ainvoke=AsyncMock(
            side_effect=OutputParserException("Forced tool calling is unsupported with thinking")
        )
    )
    completion = AsyncMock(side_effect=OutputParserException("Retry failed"))
    model = SimpleNamespace(
        with_structured_output=lambda schema, **_: structured, ainvoke=completion
    )

    schedule_thread_title_generation(
        thread_id="thread-123",
        messages=[HumanMessage(content="fix it")],
        model=cast(BaseChatModel, model),
        client=SimpleNamespace(threads=threads),
    )
    from openswe.thread_title import _background_tasks

    await asyncio.gather(*tuple(_background_tasks))

    assert completion.await_count == 1
    assert threads.metadata == {
        "source": "dashboard",
        "title": "fix it",
        "title_seed": "fix it",
    }
    assert "Thread title generation failed" in caplog.text


@pytest.mark.parametrize("fallback_exhausts_budget", [False, True])
async def test_openai_title_token_exhaustion(fallback_exhausts_budget: bool) -> None:
    seed = "please fix title generation"
    threads = _Threads({"source": "dashboard", "title": seed, "title_seed": seed})
    title = "Fix title generation"

    def respond(request: httpx2.Request) -> httpx2.Response:
        structured = b'"json_schema"' in request.content
        exhausted = structured or fallback_exhausts_budget
        return httpx2.Response(
            200,
            json={
                "id": "resp_test",
                "object": "response",
                "created_at": 0,
                "model": "gpt-6-luna",
                "status": "incomplete" if exhausted else "completed",
                "incomplete_details": {"reason": "max_output_tokens"} if exhausted else None,
                "output": (
                    [{"id": "rs_test", "type": "reasoning", "summary": []}]
                    if structured
                    else [
                        {
                            "id": "msg_test",
                            "type": "message",
                            "role": "assistant",
                            "status": "incomplete" if exhausted else "completed",
                            "content": [{"type": "output_text", "text": title, "annotations": []}],
                        }
                    ]
                ),
                "usage": {"input_tokens": 10, "output_tokens": 256, "total_tokens": 266},
            },
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http_client:
        model = ChatOpenAI(
            model="gpt-6-luna",
            api_key=SecretStr("test"),
            use_responses_api=True,
            http_async_client=http_client,
        )
        await generate_and_store_thread_title(
            thread_id="thread-123",
            conversation=seed,
            model=model,
            client=SimpleNamespace(threads=threads),
        )

    assert threads.metadata["title"] == (seed if fallback_exhausts_budget else title)
    assert threads.metadata["title_seed"] == (seed if fallback_exhausts_budget else None)


@pytest.mark.parametrize("invalid_json_title", [False, True])
async def test_haiku_uses_json_schema_for_thread_titles(
    monkeypatch: pytest.MonkeyPatch, invalid_json_title: bool
) -> None:
    threads = _Threads({"source": "dashboard", "title": "fix it", "title_seed": "fix it"})
    title = "Preserve complete generated thread titles without cutting off the subject of the conversation"
    model = ChatAnthropic(model="claude-haiku-5-5", api_key="test", effort="high", max_tokens=1024)
    payloads: list[dict[str, Any]] = []

    async def create(self: ChatAnthropic, payload: dict[str, Any]) -> object:
        payloads.append(payload)
        if len(payloads) == 1:
            text = "{}" if invalid_json_title else json.dumps({"title": title})
        else:
            text = f' "{title.replace(" ", "   ")}." '
        response = Message(
            id="message-1",
            type="message",
            role="assistant",
            model="claude-haiku-5-5",
            content=[TextBlock(type="text", text=text)],
            stop_reason="end_turn",
            usage=Usage(input_tokens=10, output_tokens=10),
        )
        return SimpleNamespace(parse=lambda: response)

    monkeypatch.setattr(ChatAnthropic, "_acreate", create)
    await generate_and_store_thread_title(
        thread_id="thread-123",
        conversation="fix it",
        model=model,
        client=SimpleNamespace(threads=threads),
    )
    assert len(payloads) == (2 if invalid_json_title else 1)
    structured = payloads[0]
    assert structured["output_config"]["format"]["type"] == "json_schema"
    assert structured["output_config"]["effort"] == "high"
    assert "tool_choice" not in structured
    assert "tools" not in structured
    if invalid_json_title:
        assert "format" not in payloads[1]["output_config"]
    assert threads.metadata["title"] == title
    assert threads.metadata["title_seed"] is None
