"""Cloud terminal and sandbox service credentials for a thread's sandbox."""

import asyncio
import hashlib
import json
import logging
import posixpath
import re
import secrets
import shlex
from collections.abc import AsyncIterator
from typing import Any, Literal, Self
from urllib.parse import quote, urlsplit, urlunsplit

from fastapi import APIRouter, HTTPException, Response, WebSocket, WebSocketDisconnect
from langsmith.sandbox import AsyncCommandHandle, AsyncSandbox, SandboxOperationError
from pydantic import BaseModel, ConfigDict, Field, field_validator

from openswe.audit_logs.middleware import audit_endpoint
from openswe.dashboard.deps import SESSION_DEP
from openswe.dashboard.oauth import decode_terminal_ticket, issue_terminal_ticket
from openswe.threads.handlers import get_dashboard_terminal_sandbox
from openswe.utils.thread_ops import langgraph_url

logger = logging.getLogger(__name__)

router = APIRouter(tags=["threads"])

_CLOUD_TERMINAL_SLOTS = asyncio.Semaphore(20)
_CLOUD_TERMINAL_SUBPROTOCOL = "open-swe-terminal"
TERMINAL_COMMAND_LIMIT = 4096
_PLAY_SHELL_IDLE_TIMEOUT = 30 * 60
# The browser renderer is xterm-compatible with 24-bit color, so the shell is told so
# instead of inheriting the PTY's `linux` default. `force_color_prompt` is the switch
# Debian's stock .bashrc reads before giving up on a color prompt for anything but
# `xterm-color`. Appending history at every prompt keeps commands from being lost
# when a terminal is closed and makes them available to the other tabs.
_CLOUD_TERMINAL_SHELL = (
    "export TERM=xterm-256color COLORTERM=truecolor force_color_prompt=yes"
    ' PROMPT_COMMAND="history -a; history -n${PROMPT_COMMAND:+; $PROMPT_COMMAND}";'
    " exec ${SHELL:-/bin/bash} -l"
)


class TerminalCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["command"]
    command: str = Field(min_length=1, max_length=TERMINAL_COMMAND_LIMIT)

    @field_validator("command")
    @classmethod
    def visible_single_line(cls, value: str) -> str:
        if not value.strip() or not value.isprintable():
            raise ValueError("Command must be a single printable line")
        return value

    @classmethod
    async def receive(cls, websocket: WebSocket) -> Self:
        async with asyncio.timeout(30):
            message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            raise WebSocketDisconnect(message.get("code", 1000))
        data = message.get("text")
        if not isinstance(data, str) or len(data) > 8 * TERMINAL_COMMAND_LIMIT:
            raise ValueError("Expected a bounded text command frame")
        return cls.model_validate_json(data)

    @property
    def shell(self) -> str:
        return f"TERM=xterm-256color COLORTERM=truecolor exec /bin/bash -lc {shlex.quote(self.command)}"

    def interactive_shell(self, marker: str) -> str:
        """Run the command in a child so even `exit` or `exec` leaves the PTY's shell alive."""
        startup = (
            "if [ -r ~/.bashrc ]; then . ~/.bashrc; fi\n"
            "trap ':' INT\n"
            f"if /bin/bash -lc {shlex.quote(self.command)}; "
            "then __robin_status=0; else __robin_status=$?; fi\n"
            "__robin_drain=0\n"
            "{ __robin_tty=$(stty -g) && stty raw -echo; } || __robin_drain=$?\n"
            f"printf '\\036{marker}%03d\\037' \"$__robin_status\"\n"
            'if [ "$__robin_drain" != 0 ]; then exit 1; fi\n'
            "while :; do\n"
            "  IFS= read -r -t 10 -d $'\\037' __robin_input || exit 1\n"
            f"  [[ $__robin_input == *$'\\036'{marker} ]] && break\n"
            "done\n"
            'stty "$__robin_tty" || exit 1\n'
            f"printf '\\036{marker}ready\\037'\n"
            "trap - INT\n"
            "unset __robin_status __robin_tty __robin_input __robin_drain\n"
            "__robin_prompt() {\n"
            "  local stat state parent group session tty foreground rest\n"
            f"  [[ ${{PS0-}} == *$'\\036{marker}busy\\037' ]] || return 0\n"
            '  [[ -t 0 && -t 1 ]] && IFS= read -r stat < "/proc/$BASHPID/stat" || return 0\n'
            '  read -r state parent group session tty foreground rest <<< "${stat##*) }"\n'
            f"  if [[ $group == \"$foreground\" ]]; then printf '\\036{marker}prompt\\037'; fi\n"
            "}\n"
            "__robin_install_prompt() {\n"
            f"  PS0+=$'\\036{marker}busy\\037'\n"
            "  if (( BASH_VERSINFO[0] > 5 || (BASH_VERSINFO[0] == 5 && BASH_VERSINFO[1] >= 1) )); then\n"
            "    PROMPT_COMMAND+=(__robin_prompt)\n"
            "  else\n"
            "    PROMPT_COMMAND=\"${PROMPT_COMMAND:+$PROMPT_COMMAND$'\\n'}__robin_prompt\"\n"
            "  fi\n"
            "  export -n PROMPT_COMMAND PS0\n"
            "}\n"
            "__robin_install_bash() {\n"
            "  declare -F bash >/dev/null && return 0\n"
            "  function bash {\n"
            "    if [[ -t 0 && -t 2 ]]; then\n"
            '      case "$#:${1-}:${2-}" in\n'
            "        0::|1:-i:)\n"
            "          (unset PROMPT_COMMAND PS0; exec bash --rcfile <(printf '%s\\n' "
            "'[ ! -r ~/.bashrc ] || . ~/.bashrc' '__robin_install_prompt' '__robin_install_bash') -i); return ;;\n"
            "        1:--norc:|2:--norc:-i)\n"
            "          PROMPT_COMMAND='unset PROMPT_COMMAND; __robin_install_prompt; "
            "__robin_install_bash; __robin_prompt' "
            'command bash "$@"; return ;;\n'
            "      esac\n"
            "    fi\n"
            '    command bash "$@"\n'
            "  }\n"
            "}\n"
            "export -f __robin_prompt __robin_install_prompt __robin_install_bash\n"
            "__robin_install_prompt\n"
            "__robin_install_bash\n"
        )
        launch = f"exec /bin/bash --rcfile <(printf %s {shlex.quote(startup)}) -i"
        return (
            "TERM=xterm-256color COLORTERM=truecolor force_color_prompt=yes "
            f"exec /bin/bash -c {shlex.quote(launch)}"
        )


def _cloud_terminal_websocket_url(thread_id: str) -> str:
    parsed = urlsplit(langgraph_url())
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise HTTPException(500, "invalid LangGraph URL for cloud terminal")
    path = f"{parsed.path.rstrip('/')}/dashboard/api/threads/{quote(thread_id, safe='')}/terminal"
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return urlunsplit((scheme, parsed.netloc, path, "", ""))


def _cloud_terminal_session(websocket: WebSocket, thread_id: str) -> dict[str, Any]:
    offered = [
        value.strip()
        for value in websocket.headers.get("sec-websocket-protocol", "").split(",")
        if value.strip()
    ]
    if len(offered) != 2 or offered[0] != _CLOUD_TERMINAL_SUBPROTOCOL:
        raise HTTPException(401, "invalid terminal ticket")
    return decode_terminal_ticket(offered[1], thread_id=thread_id)


@router.post("/threads/{thread_id}/terminal/connect")
@audit_endpoint
async def api_thread_terminal_connection(
    thread_id: str,
    response: Response,
    session: dict[str, Any] = SESSION_DEP,
) -> dict[str, str]:
    await get_dashboard_terminal_sandbox(thread_id, session["sub"], email=session.get("email"))
    response.headers["Cache-Control"] = "no-store"
    return {
        "url": _cloud_terminal_websocket_url(thread_id),
        "protocol": _CLOUD_TERMINAL_SUBPROTOCOL,
        "ticket": issue_terminal_ticket(
            login=session["sub"], email=session.get("email"), thread_id=thread_id
        ),
    }


class _TerminalHistoryLost(Exception):
    """The kept shell is alive, but the output the tab is missing is no longer retained."""


class _TerminalShell:
    """A dashboard terminal tab's shell in its thread's sandbox.

    A tab that sends a session key keeps one shell, under a command ID derived from the
    thread, the person and that key, which outlives dropped websockets and backend restarts
    until nobody has attached to it for `_IDLE_TIMEOUT`. Reattaching resumes its output
    from the byte offset the tab already holds, so the tab picks up where it stopped.
    A tab without a key gets a shell that ends with its websocket.
    """

    _IDLE_TIMEOUT = 30 * 60
    _PID_DIR = "/tmp/robin-terminal"
    _MAX_SESSION_KEY = 128
    _MAX_OFFSET = 2**53 - 1
    # Reattaching can't resume these sessions: the shell is gone or the tab's offset is
    # past its output. The shell is then started, or replayed from its start.
    _RESTARTABLE = frozenset({"CommandNotFound", "SessionExpired", "InvalidOffset"})

    def __init__(
        self,
        sandbox: AsyncSandbox,
        cwd: str,
        command_id: str | None,
        *,
        command: TerminalCommand | None = None,
        keep_shell: bool = False,
    ) -> None:
        self.sandbox = sandbox
        self.cwd = cwd
        self.command_id = command_id
        self.command = command
        self.command_marker = secrets.token_hex(16) if command and keep_shell else None
        self.command_exited = False
        self.prompt_ready = False
        self.input_lock = asyncio.Lock()
        self.handle: AsyncCommandHandle | None = None
        # Set while `handle` is the shell's live stream; input and resizes wait for it.
        self.attached = asyncio.Event()
        self.kill_requested = False

    @classmethod
    def requested(cls, websocket: WebSocket) -> tuple[str | None, int | None]:
        """The tab's session key and the stdout offset it already holds, if it sent them."""
        session_key = websocket.query_params.get("session") or None
        if session_key is not None and (
            len(session_key) > cls._MAX_SESSION_KEY
            or not session_key.isascii()
            or not session_key.replace("-", "").isalnum()
        ):
            session_key = None
        raw_offset = websocket.query_params.get("offset")
        offset = None
        if (
            raw_offset is not None
            and 0 < len(raw_offset) <= 16
            and raw_offset.isascii()
            and raw_offset.isdigit()
        ):
            offset = int(raw_offset)
            if offset > cls._MAX_OFFSET:
                offset = None
        return session_key, offset

    @staticmethod
    def command_id_for(thread_id: str, login: str, session_key: str | None) -> str | None:
        if not session_key:
            return None
        digest = hashlib.sha256("\0".join((thread_id, login, session_key)).encode()).hexdigest()
        return f"robin-terminal-{digest[:32]}"

    def _pid_file(self) -> str:
        return posixpath.join(self._PID_DIR, f"{self.command_id}.pid")

    def _command(self) -> str:
        if self.command is not None:
            if self.command_marker is not None:
                return self.command.interactive_shell(self.command_marker)
            return self.command.shell
        if self.command_id is None:
            return _CLOUD_TERMINAL_SHELL
        # A reattached handle has no pid, so the shell records its own for resizing.
        return (
            f"mkdir -p {self._PID_DIR} && echo $$ > {shlex.quote(self._pid_file())}; "
            f"{_CLOUD_TERMINAL_SHELL}"
        )

    async def _attach(self, handle: AsyncCommandHandle) -> None:
        self.handle = handle
        self.attached.set()
        if self.kill_requested:
            await handle.kill()

    async def _detach(self) -> None:
        self.attached.clear()
        handle, self.handle = self.handle, None
        if handle is not None:
            try:
                await handle.aclose()
            except Exception:  # noqa: BLE001
                logger.debug("Cloud terminal failed to close a stale stream", exc_info=True)

    async def messages(self, offset: int | None) -> AsyncIterator[dict[str, object]]:
        """The tab's messages: where its output resumes, then the output and the exit.

        `attached` names the stdout offset the output that follows starts at; a tab whose
        own offset differs drops what it holds first.
        """
        if self.command_id is not None and offset is not None:
            try:
                await self._attach(
                    await self.sandbox.reconnect(self.command_id, stdout_offset=offset, pty=True)
                )
                yield {"type": "attached", "offset": offset}
                async for message in self._output():
                    yield message
                return
            except SandboxOperationError as exc:
                if exc.error_type == "ReadOffsetUnavailable":
                    # Replaying from the start would fail the same way, and starting
                    # over would end a shell that is still running.
                    raise _TerminalHistoryLost from exc
                if exc.error_type not in self._RESTARTABLE:
                    raise
                logger.info(
                    "Cloud terminal could not resume its shell",
                    extra={"command_id": self.command_id, "error_type": exc.error_type},
                )
            await self._detach()
        # With a command ID this starts the shell or, if it is still alive, replays it.
        await self._attach(
            await self.sandbox.run(
                self._command(),
                cwd=self.cwd,
                timeout=0,
                command_id=self.command_id,
                idle_timeout=-1 if self.command_id is None else self._IDLE_TIMEOUT,
                kill_on_disconnect=self.command_id is None,
                pty=True,
                wait=False,
            )
        )
        yield {"type": "attached", "offset": 0}
        async for message in self._output():
            yield message

    async def _output(self) -> AsyncIterator[dict[str, object]]:
        handle = self.handle
        assert handle is not None
        if self.command_marker is not None:
            async for message in self._command_output(handle, self.command_marker):
                yield message
        else:
            async for chunk in handle:
                end = chunk.offset + len(chunk.data.encode())
                yield {"type": "output", "data": chunk.data, "offset": end}
        result = await handle.result
        yield {"type": "exit", "exitCode": result.exit_code}

    async def _command_output(
        self, handle: AsyncCommandHandle, marker: str
    ) -> AsyncIterator[dict[str, object]]:
        """Strip terminal state markers from PTY output, even across chunks."""
        prefix = f"\x1e{marker}"
        state = re.compile(re.escape(prefix) + r"([0-9]{3}|ready|prompt|busy)\x1f")
        pending = ""
        async for chunk in handle:
            data = pending + chunk.data
            start = 0
            for match in state.finditer(data):
                if start < match.start():
                    yield {"type": "output", "data": data[start : match.start()]}
                start = match.end()
                value = match[1]
                if not self.command_exited and value.isdigit():
                    self.command_exited = True
                    yield {"type": "command_exit", "exitCode": int(value)}
                    async with self.input_lock:
                        await handle.send_input(f"{prefix}\x1f")
                elif self.command_exited and not self.prompt_ready and value == "ready":
                    self.prompt_ready = True
                    yield {"type": "shell_ready"}
                elif self.prompt_ready and value in ("prompt", "busy"):
                    yield {"type": "shell_prompt", "waiting": value == "prompt"}
            data = data[start:]
            pending = ""
            start = data.rfind("\x1e", max(0, len(data) - len(prefix) - len("prompt")))
            if start != -1:
                tail = data[start:]
                if prefix.startswith(tail) or tail.startswith(prefix):
                    pending, data = tail, data[:start]
            if data:
                yield {"type": "output", "data": data}
        if pending:
            yield {"type": "output", "data": pending}

    async def send_input(self, data: str, *, shell_input: bool = False) -> None:
        await self.attached.wait()
        async with self.input_lock:
            if (shell_input and not self.prompt_ready) or (not shell_input and self.command_exited):
                return
            handle = self.handle
            assert handle is not None
            try:
                await handle.send_input(data)
            except Exception:
                # A resumed stream can turn out to be dead and be replaced; keystrokes sent
                # to it are lost, but the terminal carries on with the new stream.
                if handle is self.handle:
                    raise
                logger.debug("Cloud terminal dropped input for a replaced stream", exc_info=True)

    async def resize(self, cols: int, rows: int) -> None:
        await self.attached.wait()
        handle = self.handle
        assert handle is not None
        if self.command_id is not None:
            # A shell that has just started may not have recorded its pid yet.
            pid_file = shlex.quote(self._pid_file())
            await self.sandbox.run(
                f"for _ in $(seq 50); do [ -s {pid_file} ] && break; sleep 0.1; done; "
                f'pid=$(cat {pid_file}) && stty cols {cols} rows {rows} < "/proc/$pid/fd/0"'
            )
        elif handle.pid is not None:
            await self.sandbox.run(f"stty cols {cols} rows {rows} < /proc/{handle.pid}/fd/0")

    async def kill(self) -> None:
        if self.kill_requested:
            return
        self.kill_requested = True
        if self.handle is not None:
            await self.handle.kill()

    async def release(self) -> None:
        """Detach from a kept shell, or end any other one."""
        handle = self.handle
        if handle is None:
            return
        if self.command_id is None:
            await handle.kill()
            return
        try:
            await handle.aclose()
        except Exception:  # noqa: BLE001
            logger.warning(
                "Cloud terminal failed to detach from its shell",
                exc_info=True,
                extra={"command_id": self.command_id},
            )


async def _cloud_terminal(websocket: WebSocket, thread_id: str, session: dict[str, Any]) -> None:
    try:
        sandbox_id, repo_name = await get_dashboard_terminal_sandbox(
            thread_id, session["sub"], email=session.get("email")
        )
    except HTTPException as exc:
        await websocket.close(code=1008, reason=str(exc.detail)[:123])
        return

    await websocket.accept(subprotocol=_CLOUD_TERMINAL_SUBPROTOCOL)
    client = shell = None
    # Pending command handshakes count toward the same limit as running terminals.
    try:
        await asyncio.wait_for(_CLOUD_TERMINAL_SLOTS.acquire(), timeout=0.01)
    except TimeoutError:
        await websocket.close(code=1013, reason="Cloud terminal capacity reached")
        return
    try:
        command = None
        command_mode = websocket.query_params.get("mode") == "command"
        keep_shell = command_mode and websocket.query_params.get("keepShell") == "1"
        if command_mode:
            # Do not start a sandbox process before receiving the command frame.
            try:
                ready: dict[str, object] = {"type": "ready"}
                if keep_shell:
                    ready["keepShell"] = True
                await websocket.send_json(ready)
                command = await TerminalCommand.receive(websocket)
            except WebSocketDisconnect:
                logger.debug("Terminal closed before a command was submitted")
                return
            except (TimeoutError, ValueError) as exc:
                logger.debug(
                    "Terminal command not accepted", extra={"error_type": type(exc).__name__}
                )
                await websocket.close(code=1008, reason="Expected a single terminal command")
                return

        from openswe.sandboxes.providers.langsmith import connect_async_langsmith_sandbox

        session_key, offset = (None, None) if command_mode else _TerminalShell.requested(websocket)
        client, sandbox = await connect_async_langsmith_sandbox(sandbox_id)
        cwd = posixpath.join("/workspace", repo_name) if repo_name else "/workspace"
        if not (await sandbox.run(f"test -d {shlex.quote(cwd)}")).success:
            cwd = "/workspace"
        shell = _TerminalShell(
            sandbox,
            cwd,
            _TerminalShell.command_id_for(thread_id, session["sub"], session_key),
            command=command,
            keep_shell=keep_shell,
        )

        idle = asyncio.timeout(None)
        loop = asyncio.get_running_loop()

        async def output() -> None:
            assert shell is not None
            async for message in shell.messages(offset):
                if message["type"] == "shell_prompt":
                    idle.reschedule(
                        loop.time() + _PLAY_SHELL_IDLE_TIMEOUT if message["waiting"] else None
                    )
                    continue
                if idle.when() is not None and message["type"] == "output":
                    idle.reschedule(loop.time() + _PLAY_SHELL_IDLE_TIMEOUT)
                await websocket.send_text(json.dumps(message))

        async def input_() -> None:
            assert shell is not None
            while True:
                message = await websocket.receive_json()
                if not isinstance(message, dict):
                    continue
                if message.get("type") in ("input", "shell_input") and isinstance(
                    message.get("data"), str
                ):
                    data = message["data"]
                    if len(data.encode()) <= 64 * 1024:
                        shell_input = message["type"] == "shell_input"
                        if shell_input and shell.prompt_ready and idle.when() is not None:
                            idle.reschedule(loop.time() + _PLAY_SHELL_IDLE_TIMEOUT)
                        await shell.send_input(data, shell_input=shell_input)
                elif message.get("type") == "kill":
                    await shell.kill()
                elif message.get("type") == "resize":
                    cols, rows = message.get("cols"), message.get("rows")
                    if (
                        isinstance(cols, int)
                        and not isinstance(cols, bool)
                        and 1 <= cols <= 500
                        and isinstance(rows, int)
                        and not isinstance(rows, bool)
                        and 1 <= rows <= 500
                    ):
                        await shell.resize(cols, rows)

        try:
            async with idle:
                output_task = asyncio.create_task(output())
                input_task = asyncio.create_task(input_())
                tasks = {output_task, input_task}
                try:
                    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                    if command_mode and output_task in done:
                        await websocket.close()
                finally:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except TimeoutError:
            if not idle.expired():
                raise
            await websocket.close(code=1000, reason="Cloud terminal closed after inactivity")
    except WebSocketDisconnect:
        pass
    except _TerminalHistoryLost:
        # Retrying would fail the same way: the tab has to restart its terminal.
        try:
            await websocket.close(
                code=1000,
                reason="Earlier terminal output is no longer available; restart the terminal",
            )
        except Exception:  # noqa: BLE001
            pass
    except Exception as exc:  # noqa: BLE001
        logger.warning("Cloud terminal failed for thread %s: %s", thread_id, type(exc).__name__)
        try:
            await websocket.send_text(
                json.dumps({"type": "error", "message": "Cloud terminal disconnected"})
            )
        except Exception:  # noqa: BLE001
            pass
    finally:
        try:
            if shell is not None:
                await shell.release()
        finally:
            try:
                if client is not None:
                    await client.aclose()
            finally:
                _CLOUD_TERMINAL_SLOTS.release()


@router.websocket("/threads/{thread_id}/terminal")
async def api_thread_terminal(websocket: WebSocket, thread_id: str) -> None:
    try:
        session = _cloud_terminal_session(websocket, thread_id)
    except HTTPException as exc:
        await websocket.close(code=1008, reason=str(exc.detail)[:123])
        return
    await _cloud_terminal(websocket, thread_id, session)
