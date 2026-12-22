from collections.abc import Generator
from contextlib import contextmanager
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
from langchain.agents.middleware import AgentState
from langchain_core.tracers.langchain import LangChainTracer
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from typing_extensions import TypedDict

from openswe.middleware.prepare_run import BasePrepareRunMiddleware
from openswe.utils import startup_trace
from openswe.utils.startup_trace import aphase, flush_phases


class _FakeClient:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.updated: list[dict[str, Any]] = []

    def create_run(self, **kwargs: Any) -> None:
        self.created.append(kwargs)

    def update_run(self, run_id: Any, **kwargs: Any) -> None:
        del run_id
        self.updated.append(kwargs)


class _State(TypedDict):
    done: bool


async def _flush_in_traced_node(thread_id: str) -> _FakeClient:
    async def node(state: Any) -> Any:
        del state
        flush_phases(thread_id)
        return {"done": True}

    graph = StateGraph(_State)
    graph.add_node("node", node)
    graph.add_edge(START, "node")
    graph.add_edge("node", END)
    client = _FakeClient()
    tracer = LangChainTracer(client=cast(Any, client), project_name="test")
    await graph.compile().ainvoke({"done": False}, config=cast(Any, {"callbacks": [tracer]}))
    return client


@pytest.fixture(autouse=True)
def _clean_phases() -> Any:
    startup_trace._PHASES.clear()
    yield
    startup_trace._PHASES.clear()


async def test_failed_phase_is_replayed_with_its_error() -> None:
    with pytest.raises(RuntimeError):
        async with aphase("thread-2", "sandbox.boot"):
            raise RuntimeError("boom")

    client = await _flush_in_traced_node("thread-2")

    boot = next(run for run in client.updated if run["name"] == "sandbox.boot")
    assert boot["error"] == "RuntimeError: boom"


async def test_a_phase_is_replayed_with_what_its_block_learned() -> None:
    async with aphase("thread-6", "factory.mcp_tools", lookup="startup") as learned:
        learned.update(listing_open_ms=12.5, tools_listed=630, connectable_ms=None)

    client = await _flush_in_traced_node("thread-6")

    step = next(run for run in client.created if run["name"] == "factory.mcp_tools")
    # Beside what it opened with, and nothing for what it never found out.
    assert step["inputs"]["lookup"] == "startup"
    assert step["inputs"]["listing_open_ms"] == 12.5
    assert step["inputs"]["tools_listed"] == 630
    assert "connectable_ms" not in step["inputs"]


async def test_a_phase_tags_its_apm_span_with_what_its_block_learned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spans: list[tuple[str, dict[str, Any]]] = []

    @contextmanager
    def span(name: str, tags: dict[str, Any]) -> Generator[None]:
        try:
            yield
        finally:
            # As the real span does: tags are read again as the block ends.
            spans.append((name, dict(tags)))

    monkeypatch.setattr(startup_trace, "apm_span", span)

    with pytest.raises(RuntimeError):
        async with aphase("thread-7", "factory.mcp_tools") as learned:
            learned["listing_read_ms"] = 30.0
            raise RuntimeError("boom")

    # A step that fails still says what it had found by then.
    assert spans == [
        (
            "agent.startup.factory.mcp_tools",
            {"startup.thread_id": "thread-7", "startup.listing_read_ms": 30.0},
        )
    ]


async def test_a_phase_with_no_thread_still_hands_its_block_a_dict() -> None:
    async with aphase(None, "factory.mcp_tools") as learned:
        learned["tools_listed"] = 1

    assert startup_trace._PHASES == {}


async def test_unfinished_phase_is_kept_for_the_next_flush() -> None:
    phase = startup_trace._open("thread-5", "sandbox.boot", {})
    assert phase is not None

    client = await _flush_in_traced_node("thread-5")

    assert [run["name"] for run in client.created] == ["LangGraph", "node"]
    startup_trace._close(phase, None)
    client = await _flush_in_traced_node("thread-5")
    assert [run["name"] for run in client.created] == [
        "LangGraph",
        "node",
        "startup",
        "sandbox.boot",
    ]


async def test_prepare_middleware_flushes_phases_even_when_prepare_fails() -> None:
    class _Failing(BasePrepareRunMiddleware):
        _thread_id = "thread-4"

        async def _prepare(self, state: Any, runtime: Any) -> dict[str, Any]:
            del state, runtime
            raise RuntimeError("no sandbox")

    async with aphase("thread-4", "sandbox.boot"):
        pass

    with pytest.raises(RuntimeError):
        await _Failing().abefore_agent(
            cast(AgentState, {"messages": []}), cast(Runtime[None], MagicMock())
        )

    assert "thread-4" not in startup_trace._PHASES
