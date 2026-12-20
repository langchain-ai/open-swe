import asyncio
import importlib
import os
import pty
import select
import shlex
import subprocess
import threading
import time
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI, HTTPException, Response, WebSocket, WebSocketDisconnect
from fastapi.testclient import TestClient
from langsmith.sandbox import AsyncSandbox, OutputChunk, SandboxOperationError

from openswe.dashboard import oauth
from openswe.sandboxes.providers import langsmith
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
    original_aclose = shell_handle.aclose

    async def close_and_signal() -> None:
        await original_aclose()
        released.set()

    monkeypatch.setattr(shell_handle, "aclose", close_and_signal)
    monkeypatch.setattr(
        terminal,
        "get_dashboard_terminal_sandbox",
        AsyncMock(return_value=("sandbox-1", None)),
    )
    monkeypatch.setattr(
        "openswe.sandboxes.providers.langsmith.connect_async_langsmith_sandbox",
        AsyncMock(return_value=sandbox),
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


@pytest.mark.parametrize("array_hook", [False, True])
def test_play_prompt_hooks_in_nested_bash(tmp_path, monkeypatch, array_hook: bool) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TERM", "dumb")
    monkeypatch.delenv("PROMPT_COMMAND", raising=False)
    assignment = "(update_prompt :)" if array_hook else "update_prompt"
    (tmp_path / ".bashrc").write_text(
        "PS1='play$ '\n"
        'update_prompt() { printf "existing:%s\\n" "${PIPESTATUS[*]}"; }\n'
        f"PROMPT_COMMAND={assignment}\n"
    )
    script = tmp_path / "check.sh"
    script.write_text("printf 'script ran\\n'\nexit 7\n")
    command = f"bash {shlex.quote(str(script))}"
    shell = terminal.TerminalCommand(type="command", command=command).interactive_shell("test")
    prompt = b"\x1etestprompt\x1f"
    busy = b"\x1etestbusy\x1f"
    master, slave = pty.openpty()
    pending = b""

    def read_through(token: bytes) -> bytes:
        nonlocal pending
        deadline = time.monotonic() + 5
        while token not in pending:
            remaining = deadline - time.monotonic()
            assert remaining > 0 and select.select([master], [], [], remaining)[0], pending
            pending += os.read(master, 4096)
        before, _, pending = pending.partition(token)
        return before

    with subprocess.Popen(
        ["setsid", "--ctty", "/bin/bash", "-c", shell], stdin=slave, stdout=slave, stderr=slave
    ) as process:
        os.close(slave)
        try:
            assert read_through(b"\x1etest007\x1f").count(b"script ran") == 1
            os.write(master, b"\x1etest\x1f")
            assert b"existing:0" in read_through(prompt)
            os.write(master, b"bash\n")
            read_through(busy)
            assert b"existing:0" in read_through(prompt)
            os.write(master, b"sleep 0.3; false | true\n")
            read_through(busy)
            assert b"existing:1 0" in read_through(prompt)
            os.write(master, b"bash --norc\n")
            read_through(busy)
            output = read_through(prompt)
            assert b"update_prompt" not in output and b"existing:" not in output
            os.write(master, b"true\n")
            read_through(busy)
            output = read_through(prompt)
            assert b"update_prompt" not in output and b"existing:" not in output
            for _ in range(2):
                os.write(master, b"exit\n")
                read_through(busy)
                assert b"existing:0" in read_through(prompt)
            os.write(master, b"exit 0\n")
            assert process.wait(timeout=5) == 0
        finally:
            os.close(master)
            if process.poll() is None:
                process.kill()


@pytest.mark.parametrize(
    ("command", "keep_shell", "follow_up"),
    [
        (None, True, None),
        ("printf '\\nquoted text\\n'", False, None),
        ("exit 7", True, "echo continued\r"),
        ("exit 7", True, None),
        ("exit 7", True, "quiet-job\r"),
    ],
)
def test_command_terminal_starts_only_after_a_command_frame(
    monkeypatch, command: str | None, keep_shell: bool, follow_up: str | None
) -> None:
    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "test-secret-with-at-least-32-bytes")
    slots = asyncio.Semaphore(1)
    monkeypatch.setattr(terminal, "_CLOUD_TERMINAL_SLOTS", slots)
    ticket = oauth.issue_terminal_ticket(login="alice", email=None, thread_id="thread-1")
    monkeypatch.setattr(
        terminal, "get_dashboard_terminal_sandbox", AsyncMock(return_value=("sandbox-1", "repo"))
    )

    marker = "12345678901234567890123456789012"
    monkeypatch.setattr(terminal.secrets, "token_hex", lambda _: marker)
    idle_timeout = 0.25
    if follow_up != "echo continued\r":
        monkeypatch.setattr(terminal, "_PLAY_SHELL_IDLE_TIMEOUT", idle_timeout)

    class Handle:
        def __init__(self) -> None:
            self.inputs: list[str] = []
            self.killed = threading.Event()
            self.handoff = asyncio.Event()
            self.shell_input = asyncio.Event()

        async def __aiter__(self):
            if not keep_shell:
                yield OutputChunk(stream="stdout", data="output\r\n", offset=0)
                return
            first = f"output\r\n\x1e{marker[:7]}"
            yield OutputChunk(stream="stdout", data=first, offset=0)
            yield OutputChunk(stream="stdout", data=f"{marker[7:]}007\x1f", offset=len(first))
            await self.handoff.wait()
            yield OutputChunk(
                stream="stdout", data=f"\x1e{marker}ready\x1f\x1e{marker}pro", offset=0
            )
            yield OutputChunk(stream="stdout", data="mpt\x1f$ ", offset=0)
            await self.shell_input.wait()
            if follow_up == "quiet-job\r":
                yield OutputChunk(stream="stdout", data=f"\x1e{marker}busy\x1f", offset=0)
                await asyncio.sleep(idle_timeout * 2)
                yield OutputChunk(stream="stdout", data=f"\x1e{marker}prompt\x1f$ ", offset=0)
                await asyncio.Future()
            else:
                yield OutputChunk(stream="stdout", data="continued\r\n", offset=0)

        async def send_input(self, data: str) -> None:
            if data == f"\x1e{marker}\x1f":
                self.handoff.set()
                return
            self.inputs.append(data)
            if data == follow_up:
                self.shell_input.set()

        @property
        async def result(self):
            return SimpleNamespace(exit_code=0 if keep_shell else 7)

        async def kill(self):
            self.killed.set()

    handle = Handle()
    sandbox = SimpleNamespace(run=AsyncMock(side_effect=[SimpleNamespace(success=True), handle]))
    connect = AsyncMock(return_value=sandbox)
    monkeypatch.setattr(langsmith, "connect_async_langsmith_sandbox", connect)
    app = FastAPI()
    app.include_router(terminal.router, prefix="/dashboard/api")

    with TestClient(app).websocket_connect(
        f"/dashboard/api/threads/thread-1/terminal?mode=command&session=ignored&offset=10"
        f"&keepShell={int(keep_shell)}",
        subprotocols=["open-swe-terminal", ticket],
    ) as websocket:
        assert websocket.receive_json() == (
            {"type": "ready", "keepShell": True} if keep_shell else {"type": "ready"}
        )
        assert slots.locked()
        connect.assert_not_called()
        if command is None:
            websocket.send_json({"type": "command", "command": "echo first\necho second"})
            with pytest.raises(WebSocketDisconnect) as exc_info:
                websocket.receive_json()
            assert exc_info.value.code == 1008
            connect.assert_not_called()
        else:
            websocket.send_json({"type": "command", "command": command})
            assert websocket.receive_json() == {"type": "attached", "offset": 0}
            if keep_shell:
                assert websocket.receive_json() == {"type": "output", "data": "output\r\n"}
                assert websocket.receive_json() == {"type": "command_exit", "exitCode": 7}
                assert websocket.receive_json() == {"type": "shell_ready"}
                assert websocket.receive_json() == {"type": "output", "data": "$ "}
                if follow_up is not None:
                    websocket.send_json({"type": "input", "data": "leftover"})
                    websocket.send_json({"type": "shell_input", "data": follow_up})
                if follow_up == "echo continued\r":
                    assert websocket.receive_json() == {"type": "output", "data": "continued\r\n"}
                    assert websocket.receive_json() == {"type": "exit", "exitCode": 0}
                else:
                    if follow_up is not None:
                        assert websocket.receive_json() == {"type": "output", "data": "$ "}
                    with pytest.raises(WebSocketDisconnect) as exc_info:
                        websocket.receive_json()
                    assert exc_info.value.reason == "Cloud terminal closed after inactivity"
                    assert handle.killed.wait(timeout=5)
                assert handle.inputs == ([follow_up] if follow_up is not None else [])
            else:
                assert websocket.receive_json() == {
                    "type": "output",
                    "data": "output\r\n",
                    "offset": 8,
                }
                assert websocket.receive_json() == {"type": "exit", "exitCode": 7}
                assert shlex.split(sandbox.run.await_args.args[0])[-3:] == [
                    "/bin/bash",
                    "-lc",
                    command,
                ]
            assert sandbox.run.await_count == 2
            executed = sandbox.run.await_args
            assert executed.kwargs["cwd"] == "/workspace/repo"
            assert executed.kwargs["pty"] is True
            assert executed.kwargs["kill_on_disconnect"] is True
            assert executed.kwargs["command_id"] is None

    assert not slots.locked()


@pytest.mark.parametrize("allowed", [True, False])
async def test_slack_terminal_handoff_links_only_to_the_authorized_request(monkeypatch, allowed):
    tool = importlib.import_module("openswe.tools.request_terminal_command")
    monkeypatch.setattr(
        tool.RunConfig,
        "from_runtime",
        lambda: SimpleNamespace(
            thread_id="thread-1", source="slack", user_email=None, unattended=False
        ),
    )
    monkeypatch.setattr(
        tool.RunAuth,
        "from_config",
        lambda: SimpleNamespace(person=SimpleNamespace(subject="alice")),
    )
    monkeypatch.setattr(
        tool, "dashboard_thread_url", lambda _: "https://robin.example/agents/thread-1"
    )
    get_sandbox = AsyncMock(return_value=("sandbox-1", None))
    if not allowed:
        get_sandbox.side_effect = HTTPException(404, "not found")
    monkeypatch.setattr(tool, "get_dashboard_terminal_sandbox", get_sandbox)
    send = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(tool, "send_slack_reply", send)

    result = await tool.request_terminal_command(
        "example-cli login", "Complete the interactive login", {"reply_surface": "slack"}, "call+1"
    )

    get_sandbox.assert_awaited_once_with("thread-1", "alice", email=None)
    assert result["success"] is allowed
    if not allowed:
        send.assert_not_awaited()
        return
    assert result["request_id"] == "call+1"
    message, response_type = send.call_args.args
    url = urlsplit(message.split("(", 1)[1].split(")", 1)[0])
    assert response_type == "final"
    assert url.path == "/agents/thread-1"
    assert parse_qs(url.query) == {"terminal": ["call+1"]}
    assert "example-cli" not in message
