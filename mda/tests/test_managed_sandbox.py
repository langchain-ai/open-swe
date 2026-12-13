"""Which tool calls wait for the thread's sandbox to be bound and booted, and which run at once."""

import asyncio
from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock

import agent
import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool, StructuredTool
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command
from langsmith._httpx import httpx
from langsmith.sandbox import (
    ResourceTimeoutError,
    SandboxAPIError,
    SandboxClientError,
    SandboxConnectionError,
    SandboxNotReadyError,
)
from managed_deepagents.sandbox import SandboxMissingError
from mcp.types import Tool
from rt import managed_sandbox
from rt.local_tools import LocalTool
from rt.managed_sandbox import ManagedSandboxMiddleware, OpenedSandbox
from rt.mcp import McpServer
from rt.sandbox_binding import SandboxBinding
from rt.sandbox_setup import SandboxUnavailableError
from rt.sandbox_use import TOOL_RESULT_INLINE_CHARS, SandboxUse
from rt.search_tools import RunToolSearch
from rt.tool_errors import SandboxUnreachableError
from rt.tools import operation_tool
from runtime_api.catalog import McpServerSpec, ToolSpec
from runtime_api.connections import ConnectionRef
from runtime_api.loop import SANDBOX_UNREACHABLE

Handler = Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]]


def _spec(name: str, *, runtime_runs: bool = False) -> ToolSpec:
    return ToolSpec(name=name, description="A tool.", parameters={}, runtime_runs=runtime_runs)


def _graph_tool(name: str) -> BaseTool:
    """A tool the graph registers itself, marked by no one."""
    return StructuredTool.from_function(lambda: "x", name=name, description="A graph tool.")


def _search_tools() -> BaseTool:
    return RunToolSearch(MagicMock(), AsyncMock(return_value=frozenset())).tool


def _backend_operation() -> BaseTool:
    """A tool whose operation the backend runs, maybe in the sandbox."""
    return operation_tool(_spec("web_search"), MagicMock())


class _Sandbox:
    """The thread's sandbox as the gate sees it: its binding and its boot, each held until
    released, or failed."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.bound: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.booted: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self.opens = 0
        self.failed: list[asyncio.Future[None] | asyncio.Future[str]] = []
        self.run = MagicMock()
        binding = MagicMock(spec=SandboxBinding)
        binding.usable = self._usable
        monkeypatch.setattr(managed_sandbox, "_planned", lambda _runtime: (self.run, MagicMock()))
        monkeypatch.setattr(managed_sandbox, "run_id", lambda: "run-1")
        monkeypatch.setattr(managed_sandbox, "OPEN_BACKOFF_SECONDS", (0.0, 0.0))
        monkeypatch.setattr(SandboxBinding, "of", lambda _run: binding)
        monkeypatch.setattr(OpenedSandbox, "open", self._open)

    async def _usable(self) -> None:
        await self.bound

    async def _open(self, _backend: object, *, wait: bool = True) -> str:  # noqa: ARG002
        self.opens += 1
        return await self.booted

    def ready(self) -> None:
        self.bound.set_result(None)
        self.booted.set_result("sandbox-1")


def _request(name: str, tool: BaseTool | None = None) -> ToolCallRequest:
    return ToolCallRequest(
        tool_call={"name": name, "args": {}, "id": "call-1", "type": "tool_call"},
        tool=tool,
        state={"messages": []},
        runtime=MagicMock(),
    )


def _gate(*tools: BaseTool) -> ManagedSandboxMiddleware:
    """The gate over a run whose own tools are ``tools``."""
    by_name = {tool.name: tool for tool in tools}
    return ManagedSandboxMiddleware(by_name.get)


def _handler() -> AsyncMock:
    return AsyncMock(
        side_effect=lambda request: ToolMessage(
            content="ran", tool_call_id=request.tool_call["id"], name=request.tool_call["name"]
        )
    )


async def test_a_sandbox_free_tool_runs_while_the_sandbox_is_still_booting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``search_tools`` answers at once, though the thread is neither bound nor booted yet."""
    sandbox = _Sandbox(monkeypatch)
    handler = _handler()

    result = await asyncio.wait_for(
        _gate(_search_tools()).awrap_tool_call(_request("search_tools"), handler), timeout=1
    )

    assert isinstance(result, ToolMessage) and result.text == "ran"
    assert sandbox.opens == 0
    assert not sandbox.bound.done()


@pytest.mark.parametrize("failure", ["bind", "boot"])
async def test_a_sandbox_free_tool_runs_though_the_sandbox_failed(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """A sandbox that could not be bound or booted leaves a sandbox-free call to run, and
    the backend hears nothing of the failure from it."""
    sandbox = _Sandbox(monkeypatch)
    if failure == "bind":
        sandbox.bound.set_exception(SandboxUnavailableError("no sandbox"))
        sandbox.failed = [sandbox.bound]
    else:
        sandbox.bound.set_result(None)
        sandbox.booted.set_exception(ResourceTimeoutError("not ready after 120s"))
        sandbox.failed = [sandbox.booted]
    handler = _handler()

    await _gate(_search_tools()).awrap_tool_call(_request("search_tools"), handler)

    handler.assert_awaited_once()
    sandbox.run.outbox.notify.assert_not_called()
    # Nothing waited for the failure: only a call that needs the sandbox would.
    assert all(future.exception() is not None for future in sandbox.failed)


async def test_a_tool_that_may_reach_the_sandbox_waits_for_its_binding_and_boot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = _Sandbox(monkeypatch)
    handler = _handler()
    gate = _gate(_backend_operation())

    call = asyncio.ensure_future(gate.awrap_tool_call(_request("web_search"), handler))
    await asyncio.sleep(0.01)
    assert not call.done()
    handler.assert_not_awaited()

    sandbox.ready()
    await asyncio.wait_for(call, timeout=1)
    handler.assert_awaited_once()
    assert sandbox.opens == 1


@pytest.mark.parametrize(
    "name,tool,own",
    [
        # A name the run has no tool for, such as one ``call_tool`` or the backend resolves.
        ("strict_lookup", None, None),
        # A graph tool no one marked, such as one added later.
        ("new_tool", _graph_tool("new_tool"), None),
        # Code mode runs its calls past this gate, so ``eval`` waits for them all.
        ("eval", _graph_tool("eval"), None),
        # A tool MDA runs itself that may write to the sandbox.
        (
            "http_request",
            None,
            operation_tool(_spec("http_request", runtime_runs=True), MagicMock()),
        ),
    ],
)
async def test_an_unmarked_or_unknown_tool_waits(
    monkeypatch: pytest.MonkeyPatch, name: str, tool: BaseTool | None, own: BaseTool | None
) -> None:
    sandbox = _Sandbox(monkeypatch)
    handler = _handler()
    gate = _gate(*([own] if own is not None else []))

    call = asyncio.ensure_future(gate.awrap_tool_call(_request(name, tool), handler))
    await asyncio.sleep(0.01)
    assert not call.done()

    sandbox.ready()
    await asyncio.wait_for(call, timeout=1)
    handler.assert_awaited_once()


async def test_task_waits_for_nothing_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    """``task``'s subagent runs its own calls through the gate (``agent._parts``)."""
    sandbox = _Sandbox(monkeypatch)
    handler = _handler()
    task = _graph_tool("task")

    await asyncio.wait_for(
        ManagedSandboxMiddleware().awrap_tool_call(_request("task", task), handler), timeout=1
    )

    handler.assert_awaited_once()
    assert sandbox.opens == 0


def _returning(content: str | list[str | dict]) -> AsyncMock:
    return AsyncMock(
        side_effect=lambda request: ToolMessage(
            content=content, tool_call_id=request.tool_call["id"], name=request.tool_call["name"]
        )
    )


_LONG = "x" * (TOOL_RESULT_INLINE_CHARS + 1)
_IMAGE: list[str | dict] = [{"type": "image", "base64": "aGk=", "mime_type": "image/png"}]


@pytest.mark.parametrize(
    "result",
    [
        pytest.param(ToolMessage(content=_LONG, tool_call_id="c"), id="long-text"),
        pytest.param(ToolMessage(content=_IMAGE, tool_call_id="c"), id="image"),
        pytest.param(
            Command(update={"messages": [ToolMessage(content=_LONG, tool_call_id="c")]}),
            id="command",
        ),
    ],
)
async def test_a_free_tool_whose_result_goes_to_the_sandbox_waits_for_it_after_running(
    monkeypatch: pytest.MonkeyPatch, result: ToolMessage | Command
) -> None:
    """The agent's FilesystemMiddleware writes a long result (or a block it may store as a
    file) to the sandbox, so the call returns it only once the sandbox has booted."""
    sandbox = _Sandbox(monkeypatch)
    handler = AsyncMock(return_value=result)

    call = asyncio.ensure_future(
        _gate(_search_tools()).awrap_tool_call(_request("search_tools"), handler)
    )
    await asyncio.sleep(0.01)
    handler.assert_awaited_once()
    assert not call.done()

    sandbox.ready()
    assert await asyncio.wait_for(call, timeout=1) is result
    assert sandbox.opens == 1


async def test_a_free_tool_whose_result_stays_inline_does_not_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A result as long as the agent keeps in the conversation returns while the sandbox boots."""
    sandbox = _Sandbox(monkeypatch)
    handler = _returning("x" * TOOL_RESULT_INLINE_CHARS)

    await asyncio.wait_for(
        _gate(_search_tools()).awrap_tool_call(_request("search_tools"), handler), timeout=1
    )

    assert sandbox.opens == 0
    assert not sandbox.bound.done()
    assert not SandboxUse.offloads(Command(update={"other": 1}))


@pytest.mark.parametrize(
    "failure,error",
    [
        (ResourceTimeoutError("not ready after 120s"), SandboxUnavailableError),
        (SandboxConnectionError("connection refused"), SandboxUnreachableError),
    ],
)
async def test_a_free_tool_whose_result_goes_to_the_sandbox_ends_the_run_if_it_cannot_boot(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, error: type[Exception]
) -> None:
    sandbox = _Sandbox(monkeypatch)
    sandbox.bound.set_result(None)
    sandbox.booted.set_exception(failure)
    handler = _returning(_LONG)

    with pytest.raises(error):
        await _gate(_search_tools()).awrap_tool_call(_request("search_tools"), handler)

    handler.assert_awaited_once()


async def test_a_free_tool_whose_result_goes_to_the_sandbox_ends_the_run_if_left_unbound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = _Sandbox(monkeypatch)
    sandbox.bound.set_exception(SandboxUnavailableError("no sandbox to work in"))

    with pytest.raises(SandboxUnavailableError, match="no sandbox to work in"):
        await _gate(_search_tools()).awrap_tool_call(_request("search_tools"), _returning(_LONG))

    assert sandbox.opens == 0
    (endpoint, _gone), _ = sandbox.run.outbox.notify.call_args
    assert endpoint is SANDBOX_UNREACHABLE


def test_every_subagent_runs_its_calls_through_the_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPEN_SWE_BACKEND_URL", "https://backend.invalid")
    for graph in ("agent", "reviewer", "review-scout"):
        for subagent in agent._parts(graph).subagents:  # noqa: SLF001
            assert any(
                isinstance(middleware, ManagedSandboxMiddleware)
                for middleware in subagent["middleware"]
            )


async def test_a_sandbox_that_cannot_boot_ends_the_run_at_the_tool_that_needed_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = _Sandbox(monkeypatch)
    sandbox.bound.set_result(None)
    sandbox.booted.set_exception(ResourceTimeoutError("not ready after 120s (provisioning)"))
    handler = _handler()

    with pytest.raises(SandboxUnavailableError, match="not ready after 120s"):
        await _gate(_backend_operation()).awrap_tool_call(_request("web_search"), handler)

    handler.assert_not_awaited()


async def test_a_sandbox_that_stopped_answering_keeps_its_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = _Sandbox(monkeypatch)
    sandbox.bound.set_result(None)
    sandbox.booted.set_exception(SandboxConnectionError("connection refused"))
    handler = _handler()

    with pytest.raises(SandboxUnreachableError):
        await _gate(_backend_operation()).awrap_tool_call(_request("web_search"), handler)

    handler.assert_not_awaited()


@pytest.mark.parametrize(
    "first_failure,advance_seconds",
    [
        (ResourceTimeoutError("not ready after 120s (last_status: stopped)"), 125.0),
        (SandboxNotReadyError("Sandbox 'sandbox-1' is stopped"), 1.0),
        (RuntimeError("Could not start stopped sandbox 'sandbox-1'"), 5.0),
    ],
    ids=["timeout-after-deadline", "stopped-status", "wrapped-start-500"],
)
async def test_a_transient_boot_failure_is_retried_before_running_the_tool(
    monkeypatch: pytest.MonkeyPatch, first_failure: Exception, advance_seconds: float
) -> None:
    """A transient boot failure retries the same sandbox (even once past the elapsed budget
    after a long timeout) and runs the tool once it boots."""
    if isinstance(first_failure, RuntimeError):
        first_failure.__cause__ = SandboxAPIError("Internal Server Error")
    sandbox = _Sandbox(monkeypatch)
    sandbox.bound.set_result(None)
    now = [1000.0]
    monkeypatch.setattr(managed_sandbox.time, "monotonic", lambda: now[0])

    async def flaky_open(_backend: object, *, wait: bool = True) -> str:  # noqa: ARG001
        sandbox.opens += 1
        if sandbox.opens == 1:
            now[0] += advance_seconds
            raise first_failure
        return "sandbox-1"

    monkeypatch.setattr(OpenedSandbox, "open", flaky_open)
    handler = _handler()

    result = await _gate(_backend_operation()).awrap_tool_call(_request("web_search"), handler)

    assert isinstance(result, ToolMessage) and result.text == "ran"
    assert sandbox.opens == 2
    handler.assert_awaited_once()


def _http_client_error(status: int) -> SandboxClientError:
    request = httpx.Request("POST", "https://sandbox.invalid/boxes/sandbox-1/start")
    response = httpx.Response(status, request=request)
    err = SandboxClientError(f"HTTP {status}")
    err.__cause__ = httpx.HTTPStatusError(str(status), request=request, response=response)
    return err


@pytest.mark.parametrize(
    "failure",
    [SandboxMissingError("sandbox deleted"), _http_client_error(409)],
    ids=["missing-sandbox", "non-write-409"],
)
async def test_a_permanent_boot_failure_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """A deleted bound sandbox or non-write 409 ends the run on the first attempt without retry."""
    sandbox = _Sandbox(monkeypatch)
    sandbox.bound.set_result(None)
    sandbox.booted.set_exception(failure)
    handler = _handler()

    with pytest.raises(SandboxUnavailableError):
        await _gate(_backend_operation()).awrap_tool_call(_request("web_search"), handler)

    assert sandbox.opens == 1
    handler.assert_not_awaited()


async def test_a_thread_left_unbound_ends_the_run_and_tells_the_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sandbox = _Sandbox(monkeypatch)
    sandbox.bound.set_exception(SandboxUnavailableError("no sandbox to work in"))
    handler = _handler()

    with pytest.raises(SandboxUnavailableError, match="no sandbox to work in"):
        await _gate(_backend_operation()).awrap_tool_call(_request("web_search"), handler)

    handler.assert_not_awaited()
    assert sandbox.opens == 0
    (endpoint, _gone), _ = sandbox.run.outbox.notify.call_args
    assert endpoint is SANDBOX_UNREACHABLE


@pytest.mark.parametrize(
    "spec,free",
    [
        (_spec("fetch_url", runtime_runs=True), True),
        (_spec("record_human_input", runtime_runs=True), True),
        (_spec("slack_no_reply_needed", runtime_runs=True), True),
        (_spec("note_on_diff", runtime_runs=True), True),
        # The backend runs it unless it marks the tool for this runtime.
        (_spec("fetch_url"), False),
        (_spec("http_request", runtime_runs=True), False),
        (_spec("web_search", runtime_runs=True), False),
    ],
)
def test_only_tools_this_runtime_runs_without_the_sandbox_are_marked_free(
    spec: ToolSpec, free: bool
) -> None:
    assert LocalTool.sandbox_free(spec) is free
    assert SandboxUse.waits(operation_tool(spec, MagicMock())) is not free


def test_search_tools_and_mcp_server_tools_are_marked_free() -> None:
    server = McpServer(
        McpServerSpec(
            name="linear",
            url="https://mcp.example.com/mcp",
            transport="streamable_http",
            tools={"list_issues": "mcp_linear_list_issues"},
            connection=ConnectionRef(slug="linear", owner="user"),
        )
    )
    mcp_tool = server.tool(Tool(name="list_issues", input_schema={"type": "object"}), MagicMock())

    assert not SandboxUse.waits(_search_tools())
    assert not SandboxUse.waits(mcp_tool)
    assert SandboxUse.waits(None)
