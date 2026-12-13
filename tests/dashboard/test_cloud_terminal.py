import asyncio
import threading
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException, Response, WebSocket
from fastapi.testclient import TestClient
from langsmith.sandbox import AsyncSandbox, OutputChunk, SandboxOperationError

from openswe.dashboard import oauth
from openswe.threads import terminal


def test_terminal_ticket_is_short_lived_and_thread_bound(monkeypatch) -> None:
    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "test-secret-with-at-least-32-bytes")
    ticket = oauth.issue_terminal_ticket(
        login="alice", email="alice@example.com", thread_id="thread-1"
    )

    assert oauth.decode_terminal_ticket(ticket, thread_id="thread-1") == {
        "sub": "alice",
        "email": "alice@example.com",
    }
    with pytest.raises(HTTPException) as exc_info:
        oauth.decode_terminal_ticket(ticket, thread_id="thread-2")
    assert exc_info.value.status_code == 401


def test_terminal_ticket_rejects_expired_tokens(monkeypatch) -> None:
    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "test-secret-with-at-least-32-bytes")
    monkeypatch.setattr(oauth.time, "time", lambda: 0)
    ticket = oauth.issue_terminal_ticket(login="alice", email=None, thread_id="thread-1")

    with pytest.raises(HTTPException) as exc_info:
        oauth.decode_terminal_ticket(ticket, thread_id="thread-1")
    assert exc_info.value.status_code == 401


def test_cloud_terminal_url_uses_direct_langgraph_origin(monkeypatch) -> None:
    monkeypatch.setenv("LANGGRAPH_URL", "https://agent.example/base")

    assert terminal._cloud_terminal_websocket_url("thread/1") == (
        "wss://agent.example/base/dashboard/api/threads/thread%2F1/terminal"
    )


async def test_terminal_connection_requires_owner_before_issuing_ticket(monkeypatch) -> None:
    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "test-secret-with-at-least-32-bytes")
    monkeypatch.setenv("LANGGRAPH_URL", "https://agent.example")
    get_sandbox = AsyncMock(return_value=("sandbox-1", "repo"))
    monkeypatch.setattr(terminal, "get_dashboard_terminal_sandbox", get_sandbox)
    response = Response()

    connection = await terminal.api_thread_terminal_connection(
        "thread-1",
        response,
        {"sub": "alice", "email": "alice@example.com"},
    )

    get_sandbox.assert_awaited_once_with("thread-1", "alice", email="alice@example.com")
    assert response.headers["cache-control"] == "no-store"
    assert connection["url"] == ("wss://agent.example/dashboard/api/threads/thread-1/terminal")
    assert connection["protocol"] == "open-swe-terminal"
    assert connection["ticket"] not in connection["url"]
    assert (
        oauth.decode_terminal_ticket(connection["ticket"], thread_id="thread-1")["sub"] == "alice"
    )


def test_cloud_terminal_session_reads_ticket_from_subprotocol(monkeypatch) -> None:
    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "test-secret-with-at-least-32-bytes")
    ticket = oauth.issue_terminal_ticket(login="alice", email=None, thread_id="thread-1")
    websocket = cast(
        WebSocket,
        SimpleNamespace(
            headers={
                "sec-websocket-protocol": f"open-swe-terminal, {ticket}",
            }
        ),
    )

    assert terminal._cloud_terminal_session(websocket, "thread-1") == {
        "sub": "alice",
        "email": None,
    }

    invalid_websocket = cast(
        WebSocket,
        SimpleNamespace(headers={"sec-websocket-protocol": ticket}),
    )
    with pytest.raises(HTTPException) as exc_info:
        terminal._cloud_terminal_session(invalid_websocket, "thread-1")
    assert exc_info.value.status_code == 401


def test_cloud_terminal_route_accepts_ticket_without_dashboard_cookie(monkeypatch) -> None:
    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "test-secret-with-at-least-32-bytes")
    ticket = oauth.issue_terminal_ticket(login="alice", email=None, thread_id="thread-1")

    async def fake_cloud_terminal(
        websocket: WebSocket, thread_id: str, session: dict[str, object]
    ) -> None:
        assert thread_id == "thread-1"
        assert session["sub"] == "alice"
        await websocket.accept(subprotocol="open-swe-terminal")
        await websocket.send_json({"type": "ready"})
        await websocket.close()

    monkeypatch.setattr(terminal, "_cloud_terminal", fake_cloud_terminal)
    app = FastAPI()
    app.include_router(terminal.router, prefix="/dashboard/api")

    with TestClient(app).websocket_connect(
        "/dashboard/api/threads/thread-1/terminal",
        subprotocols=["open-swe-terminal", ticket],
    ) as websocket:
        assert websocket.accepted_subprotocol == "open-swe-terminal"
        assert websocket.receive_json() == {"type": "ready"}


class _FakeHandle:
    def __init__(
        self,
        chunks: list[OutputChunk],
        *,
        error: Exception | None = None,
        stays_open: bool = False,
    ) -> None:
        self.chunks = chunks
        self.error = error
        self.stays_open = stays_open
        self.pid = None
        self.closed = False
        self.killed = False
        self.inputs: list[str] = []

    async def __aiter__(self) -> AsyncIterator[OutputChunk]:
        for chunk in self.chunks:
            yield chunk
        if self.error is not None:
            raise self.error
        if self.stays_open:
            await asyncio.Event().wait()

    async def send_input(self, data: str) -> None:
        self.inputs.append(data)

    async def kill(self) -> None:
        self.killed = True

    @property
    async def result(self) -> SimpleNamespace:
        return SimpleNamespace(exit_code=0)

    async def aclose(self) -> None:
        self.closed = True


class _FakeSandbox:
    def __init__(self, reconnected: _FakeHandle, started: _FakeHandle) -> None:
        self.reconnected = reconnected
        self.started = started
        self.reconnects: list[tuple[str, int]] = []
        self.runs: list[dict[str, object]] = []

    async def reconnect(self, command_id: str, *, stdout_offset: int, pty: bool) -> _FakeHandle:
        self.reconnects.append((command_id, stdout_offset))
        return self.reconnected

    async def run(self, command: str, **kwargs: object) -> _FakeHandle:
        self.runs.append(kwargs)
        return self.started


async def _messages(shell: terminal._TerminalShell, offset: int | None) -> list[dict[str, object]]:
    return [message async for message in shell.messages(offset)]


async def test_terminal_shell_resumes_from_the_tabs_offset() -> None:
    command_id = terminal._TerminalShell.command_id_for("thread-1", "alice", "tab-key")
    assert command_id is not None
    assert command_id != terminal._TerminalShell.command_id_for("thread-1", "bob", "tab-key")
    sandbox = _FakeSandbox(
        reconnected=_FakeHandle([OutputChunk(stream="stdout", data="é$ ", offset=10)]),
        started=_FakeHandle([]),
    )
    shell = terminal._TerminalShell(cast(AsyncSandbox, sandbox), "/workspace", command_id)

    assert await _messages(shell, 10) == [
        {"type": "attached", "offset": 10},
        {"type": "output", "data": "é$ ", "offset": 14},
        {"type": "exit", "exitCode": 0},
    ]
    assert sandbox.reconnects == [(command_id, 10)]
    assert sandbox.runs == []


async def test_terminal_shell_restarts_or_replays_a_session_it_cannot_resume() -> None:
    command_id = terminal._TerminalShell.command_id_for("thread-1", "alice", "tab-key")
    reconnected = _FakeHandle([], error=SandboxOperationError("gone", error_type="CommandNotFound"))
    sandbox = _FakeSandbox(
        reconnected=reconnected,
        started=_FakeHandle([OutputChunk(stream="stdout", data="$ ", offset=0)]),
    )
    shell = terminal._TerminalShell(cast(AsyncSandbox, sandbox), "/workspace", command_id)

    assert await _messages(shell, 10) == [
        {"type": "attached", "offset": 10},
        {"type": "attached", "offset": 0},
        {"type": "output", "data": "$ ", "offset": 2},
        {"type": "exit", "exitCode": 0},
    ]
    assert reconnected.closed
    assert sandbox.runs[0]["command_id"] == command_id
    assert sandbox.runs[0]["kill_on_disconnect"] is False
    assert sandbox.runs[0]["idle_timeout"] == terminal._TerminalShell._IDLE_TIMEOUT


async def test_terminal_shell_keeps_a_shell_whose_missed_output_is_gone() -> None:
    command_id = terminal._TerminalShell.command_id_for("thread-1", "alice", "tab-key")
    sandbox = _FakeSandbox(
        reconnected=_FakeHandle(
            [], error=SandboxOperationError("gone", error_type="ReadOffsetUnavailable")
        ),
        started=_FakeHandle([]),
    )
    shell = terminal._TerminalShell(cast(AsyncSandbox, sandbox), "/workspace", command_id)

    with pytest.raises(terminal._TerminalHistoryLost):
        await _messages(shell, 10)
    assert sandbox.runs == []


async def test_terminal_shell_holds_input_and_kill_until_the_shell_is_attached() -> None:
    command_id = terminal._TerminalShell.command_id_for("thread-1", "alice", "tab-key")
    started = _FakeHandle([])
    shell = terminal._TerminalShell(
        cast(AsyncSandbox, _FakeSandbox(reconnected=_FakeHandle([]), started=started)),
        "/workspace",
        command_id,
    )

    typed = asyncio.create_task(shell.send_input("ls\n"))
    await shell.kill()
    await asyncio.sleep(0)
    assert not typed.done()

    await _messages(shell, None)
    await typed
    assert started.inputs == ["ls\n"]
    assert started.killed


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ({"session": "tab-key", "offset": "42"}, ("tab-key", 42)),
        ({"session": "tab key", "offset": "\u0664\u0662"}, (None, None)),
        ({"session": "k" * 129, "offset": str(2**53)}, (None, None)),
        ({}, (None, None)),
    ],
)
def test_terminal_shell_reads_only_well_formed_session_and_offset(
    query: dict[str, str], expected: tuple[str | None, int | None]
) -> None:
    websocket = cast(WebSocket, SimpleNamespace(query_params=query))

    assert terminal._TerminalShell.requested(websocket) == expected


def test_cloud_terminal_keeps_the_shell_when_the_websocket_closes(monkeypatch) -> None:
    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "test-secret-with-at-least-32-bytes")
    ticket = oauth.issue_terminal_ticket(login="alice", email=None, thread_id="thread-1")
    shell_handle = _FakeHandle([OutputChunk(stream="stdout", data="$ ", offset=0)], stays_open=True)

    class _Sandbox(_FakeSandbox):
        async def run(self, command: str, **kwargs: object) -> _FakeHandle:
            if command.startswith("test -d"):
                return cast(_FakeHandle, SimpleNamespace(success=True))
            # The shell takes a moment to start; input sent meanwhile must not be lost.
            await asyncio.sleep(0.05)
            return await super().run(command, **kwargs)

    sandbox = _Sandbox(reconnected=_FakeHandle([]), started=shell_handle)
    # Set once the server has cleaned up, so the test client doesn't cancel it midway.
    released = threading.Event()
    client = SimpleNamespace(aclose=AsyncMock(side_effect=lambda: released.set()))
    monkeypatch.setattr(
        terminal,
        "get_dashboard_terminal_sandbox",
        AsyncMock(return_value=("sandbox-1", None)),
    )
    monkeypatch.setattr(
        "openswe.sandboxes.providers.langsmith.connect_async_langsmith_sandbox",
        AsyncMock(return_value=(client, sandbox)),
    )
    app = FastAPI()
    app.include_router(terminal.router, prefix="/dashboard/api")

    with TestClient(app).websocket_connect(
        "/dashboard/api/threads/thread-1/terminal?session=tab-key",
        subprotocols=["open-swe-terminal", ticket],
    ) as websocket:
        websocket.send_json({"type": "input", "data": "ls\n"})
        assert websocket.receive_json() == {"type": "attached", "offset": 0}
        assert websocket.receive_json() == {"type": "output", "data": "$ ", "offset": 2}
        websocket.close()
        assert released.wait(timeout=5)

    assert shell_handle.inputs == ["ls\n"]
    assert shell_handle.closed
    assert not shell_handle.killed
    assert sandbox.runs[-1]["kill_on_disconnect"] is False
    client.aclose.assert_awaited_once()
