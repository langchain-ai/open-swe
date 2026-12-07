"""Auto-load applicable ``AGENTS.md`` files after file reads, from the sandbox the read ran in."""

import asyncio
import logging
import posixpath
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any

from deepagents.backends.protocol import BackendProtocol
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import AgentState
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command

from rt.loop import visible_messages
from rt.tracing import MIDDLEWARE_TRACE_POLICY

logger = logging.getLogger(__name__)

_READ_FILE = "read_file"
_AGENTS_MD = "AGENTS.md"
_MAX_AGENTS_LINES = 1_000
_MAX_AGENTS_BYTES = 64 * 1024
_DELIVERED_AGENTS = "robin_loaded_agents"
_ABSENT_AGENTS = "robin_absent_agents"
# Steps whose shared AGENTS.md lookups and claims are remembered; a step's parallel reads finish together.
_MAX_CLAIMED_STEPS = 256
_MISSING_FILE = re.compile(r"(?::\s*file_not_found|^File '.*' not found)$")


def _tool_name(request: ToolCallRequest) -> str | None:
    tool_call = getattr(request, "tool_call", None)
    if isinstance(tool_call, Mapping):
        name = tool_call.get("name")
        return name if isinstance(name, str) and name else None
    return None


def _tool_args(request: ToolCallRequest) -> dict[str, Any]:
    tool_call = getattr(request, "tool_call", None)
    if isinstance(tool_call, Mapping):
        args = tool_call.get("args")
        if isinstance(args, Mapping):
            return dict(args)
    return {}


def _file_path(args: Mapping[str, Any]) -> str | None:
    raw = args.get("file_path")
    if not isinstance(raw, str):
        return None
    path = raw.strip()
    if not path.startswith("/"):
        return None
    return posixpath.normpath(path)


def _candidate_agents_paths(file_path: str) -> list[str]:
    current = posixpath.dirname(file_path)
    candidates: list[str] = []
    while current and current != "/":
        candidates.append(posixpath.join(current, _AGENTS_MD))
        parent = posixpath.dirname(current)
        if parent == current:
            break
        current = parent
    candidates.reverse()
    return [candidate for candidate in candidates if candidate != file_path]


def _extract_text(result: Any) -> str | None:
    error = getattr(result, "error", None)
    if error:
        return "" if isinstance(error, str) and _MISSING_FILE.search(error) else None

    file_data = getattr(result, "file_data", None)
    if file_data is None:
        return None

    if isinstance(file_data, Mapping):
        encoding = file_data.get("encoding")
        content = file_data.get("content")
    else:
        encoding = getattr(file_data, "encoding", None)
        content = getattr(file_data, "content", None)

    if encoding is not None and encoding != "utf-8":
        return None
    if not isinstance(content, str):
        return None
    if not content.strip():
        return ""

    encoded = content.encode("utf-8")
    if len(encoded) <= _MAX_AGENTS_BYTES:
        return content
    return encoded[:_MAX_AGENTS_BYTES].decode("utf-8", errors="ignore") + "\n\n[truncated]"


async def _read_agents_file(backend: BackendProtocol, path: str) -> str | None:
    """The file's instructions, ``""`` when there are none to give, or ``None`` when the read failed."""
    try:
        return _extract_text(await backend.aread(path, offset=0, limit=_MAX_AGENTS_LINES))
    except Exception:
        logger.debug("subdir_agents: aread failed for %s", path, exc_info=True)
        return None


def _system_reminder(file_path: str, loaded: Iterable[tuple[str, str]]) -> str:
    sections = [f"Instructions from: {path}\n{content.rstrip()}" for path, content in loaded]
    body = "\n\n".join(sections)
    return (
        "<system-reminder>\n"
        f"Loaded applicable AGENTS.md instructions for `{file_path}`. "
        "Follow these before editing files under their scopes; more deeply nested "
        "instructions take precedence.\n\n"
        f"{body}\n"
        "</system-reminder>"
    )


def _can_append_reminder(result: ToolMessage | Command) -> bool:
    return (
        isinstance(result, ToolMessage)
        and getattr(result, "status", None) != "error"
        and isinstance(result.content, str)
    )


def _start_lookup(backend: BackendProtocol, path: str) -> asyncio.Future[str | None]:
    lookup = asyncio.ensure_future(_read_agents_file(backend, path))
    lookup.add_done_callback(lambda task: task.cancelled() or task.exception())
    return lookup


def _cancel(lookups: Iterable[asyncio.Future[str | None]]) -> None:
    for lookup in lookups:
        lookup.cancel()


class _Step:
    """One model step's parallel reads: the lookups any of them started, shared so each
    instruction file is read once, and the paths a successful read claimed to deliver."""

    def __init__(self) -> None:
        self.claimed: set[str] = set()
        self.lookups: dict[str, asyncio.Future[str | None]] = {}

    def lookup(self, backend: BackendProtocol, path: str) -> asyncio.Future[str | None]:
        lookup = self.lookups.get(path)
        if lookup is None:
            lookup = self.lookups[path] = _start_lookup(backend, path)
        return lookup


class SubdirAgentsReadMiddleware(AgentMiddleware):
    """Append applicable ancestor ``AGENTS.md`` files to ``read_file`` results."""

    trace_policy = MIDDLEWARE_TRACE_POLICY

    state_schema = AgentState

    def __init__(self) -> None:
        super().__init__()
        # Parallel reads in one step all see the state from before it, so none sees what a
        # sibling delivered. Each step shares its lookups, and the paths a read delivered.
        self._steps: OrderedDict[tuple[str, str], _Step] = OrderedDict()

    def _step(self, request: ToolCallRequest) -> _Step | None:
        """The step this read belongs to, keyed by the issuing AI message."""
        call_id = (getattr(request, "tool_call", None) or {}).get("id")
        messages = (request.state or {}).get("messages") or []
        issuer = next(
            (
                message
                for message in reversed(messages)
                if isinstance(message, AIMessage)
                and any(call.get("id") == call_id for call in message.tool_calls)
            ),
            None,
        )
        if call_id is None or issuer is None or not issuer.id:
            return None
        configurable = (getattr(request.runtime, "config", None) or {}).get("configurable") or {}
        key = (str(configurable.get("thread_id", "")), issuer.id)
        step = self._steps.get(key)
        if step is None:
            step = self._steps[key] = _Step()
            while len(self._steps) > _MAX_CLAIMED_STEPS:
                self._steps.popitem(last=False)
        return step

    def backend(self, request: ToolCallRequest) -> BackendProtocol | None:
        """The thread's files: its sandbox, behind the run's backend."""
        backend = getattr(request.runtime, "backend", None)
        return backend if isinstance(backend, BackendProtocol) else None

    @staticmethod
    def _settled_paths(request: ToolCallRequest) -> set[str]:
        """Paths the visible conversation already delivered or found without instructions."""
        paths: set[str] = set()
        for message in visible_messages(request.state):
            if not isinstance(message, ToolMessage) or message.status == "error":
                continue
            for key in (_DELIVERED_AGENTS, _ABSENT_AGENTS):
                recorded = message.additional_kwargs.get(key)
                if isinstance(recorded, list):
                    paths.update(path for path in recorded if isinstance(path, str))
        return paths

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        if _tool_name(request) != _READ_FILE:
            return await handler(request)
        file_path = _file_path(_tool_args(request))
        backend = self.backend(request)
        step = self._step(request)
        # The instruction files are looked for while the file is read, not after. A step's
        # reads share their lookups, and a read claims files for the step only once it
        # succeeds, so a read that fails leaves them to a sibling.
        lookups: dict[str, asyncio.Future[str | None]] = {}
        if (
            file_path is not None
            and backend is not None
            and posixpath.basename(file_path) != _AGENTS_MD
        ):
            settled = self._settled_paths(request) | (step.claimed if step else set())
            for path in _candidate_agents_paths(file_path):
                if path not in settled:
                    lookups[path] = (
                        step.lookup(backend, path) if step else _start_lookup(backend, path)
                    )
        try:
            result = await handler(request)
        except BaseException:
            if step is None:
                _cancel(lookups.values())
            raise
        if (
            file_path is None
            or not isinstance(result, ToolMessage)
            or not _can_append_reminder(result)
        ):
            if step is None:
                _cancel(lookups.values())
            return result
        content = result.content
        if posixpath.basename(file_path) == _AGENTS_MD:
            recorded = {_DELIVERED_AGENTS: [file_path]}
        else:
            paths = [path for path in lookups if step is None or path not in step.claimed]
            if step is not None:
                step.claimed.update(paths)
            try:
                texts = await asyncio.gather(*(asyncio.shield(lookups[path]) for path in paths))
            except BaseException:
                if step is not None:
                    step.claimed.difference_update(paths)
                raise
            read = list(zip(paths, texts, strict=True))
            loaded = [(path, text) for path, text in read if text]
            absent = [path for path, text in read if text == ""]
            recorded = {
                key: found
                for key, found in (
                    (_DELIVERED_AGENTS, [path for path, _ in loaded]),
                    (_ABSENT_AGENTS, absent),
                )
                if found
            }
            if not recorded:
                return result
            if loaded:
                content = f"{content}\n\n{_system_reminder(file_path, loaded)}"
        return result.model_copy(
            update={
                "content": content,
                "additional_kwargs": {**result.additional_kwargs, **recorded},
            }
        )
