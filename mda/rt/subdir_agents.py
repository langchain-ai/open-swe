"""Auto-load applicable ``AGENTS.md`` files, or ``CLAUDE.md`` where a folder has none, after
file reads, from the sandbox the read ran in."""

import asyncio
import logging
import posixpath
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any, Final

from deepagents.backends.protocol import BackendProtocol
from deepagents.middleware.filesystem import DEFAULT_READ_LIMIT, DEFAULT_READ_OFFSET
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import AgentState
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command
from pydantic import TypeAdapter, ValidationError
from runtime_api.agent_docs import AGENT_DOC_FILENAMES

from rt.loop import visible_messages
from rt.tracing import MIDDLEWARE_TRACE_POLICY

logger = logging.getLogger(__name__)

_READ_FILE = "read_file"
_MAX_AGENTS_LINES = 1_000
_MAX_AGENTS_BYTES = 64 * 1024
_DELIVERED_AGENTS = "robin_loaded_agents"
_ABSENT_AGENTS = "robin_absent_agents"
# Steps whose shared instruction lookups and claims are remembered; a step's parallel reads finish together.
_MAX_CLAIMED_STEPS = 256
_MISSING_FILE = re.compile(r"(?::\s*file_not_found|^File '.*' not found)$")
_READ_BOUND: Final = TypeAdapter(int)

type _Lookup = asyncio.Future[tuple[str, str] | None]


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


def _instruction_files_above(file_path: str) -> dict[str, list[str]]:
    """The files that may hold each enclosing folder's instructions, outermost folder first."""
    folders: list[str] = []
    current = posixpath.dirname(file_path)
    while current and current != "/":
        folders.append(current)
        parent = posixpath.dirname(current)
        if parent == current:
            break
        current = parent
    return {
        folder: [posixpath.join(folder, name) for name in AGENT_DOC_FILENAMES]
        for folder in reversed(folders)
    }


def _extract_text(result: Any) -> str | None:
    """The instructions a read found, ``""`` when the file has none to give, or ``None`` when
    there is no such file. Raises ``ValueError`` when the read failed."""
    error = getattr(result, "error", None)
    if error:
        if isinstance(error, str) and _MISSING_FILE.search(error):
            return None
        raise ValueError(f"The read failed: {error}")

    file_data = getattr(result, "file_data", None)
    if file_data is None:
        raise ValueError("The read returned no file")

    if isinstance(file_data, Mapping):
        encoding = file_data.get("encoding")
        content = file_data.get("content")
    else:
        encoding = getattr(file_data, "encoding", None)
        content = getattr(file_data, "content", None)

    if encoding is not None and encoding != "utf-8":
        raise ValueError(f"The file is not UTF-8 text: {encoding}")
    if not isinstance(content, str):
        raise ValueError("The read returned no text")
    if not content.strip():
        return ""

    encoded = content.encode("utf-8")
    if len(encoded) <= _MAX_AGENTS_BYTES:
        return content
    return encoded[:_MAX_AGENTS_BYTES].decode("utf-8", errors="ignore") + "\n\n[truncated]"


async def _read_instructions(backend: BackendProtocol, files: list[str]) -> tuple[str, str] | None:
    """The first of a folder's ``files`` that exists and its instructions, or ``None`` when the
    folder has none to give. Raises when a read the answer depends on failed."""
    # Read together: most folders have neither file, so reading CLAUDE.md only once AGENTS.md
    # is found missing would add a round trip to the file read.
    reads = await asyncio.gather(
        *(backend.aread(file, offset=0, limit=_MAX_AGENTS_LINES) for file in files),
        return_exceptions=True,
    )
    for file, read in zip(files, reads, strict=True):
        if isinstance(read, BaseException):
            raise read
        text = _extract_text(read)
        if text is not None:
            return (file, text) if text else None
    return None


def _system_reminder(file_path: str, loaded: Iterable[tuple[str, str]]) -> str:
    sections = [f"Instructions from: {path}\n{content.rstrip()}" for path, content in loaded]
    body = "\n\n".join(sections)
    return (
        "<system-reminder>\n"
        f"Loaded applicable AGENTS.md / CLAUDE.md instructions for `{file_path}`. "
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


def _start_lookup(backend: BackendProtocol, files: list[str]) -> _Lookup:
    lookup = asyncio.ensure_future(_read_instructions(backend, files))
    lookup.add_done_callback(lambda task: task.cancelled() or task.exception())
    return lookup


def _cancel(lookups: Iterable[_Lookup]) -> None:
    for lookup in lookups:
        lookup.cancel()


class _Step:
    """One model step's parallel reads: the lookups any of them started, shared so each
    folder's instruction files are read once, and the folders a successful read claimed to deliver."""

    def __init__(self) -> None:
        self.claimed: set[str] = set()
        self.lookups: dict[str, _Lookup] = {}

    def lookup(self, backend: BackendProtocol, folder: str, files: list[str]) -> _Lookup:
        lookup = self.lookups.get(folder)
        if lookup is None:
            lookup = self.lookups[folder] = _start_lookup(backend, files)
        return lookup


class SubdirAgentsReadMiddleware(AgentMiddleware):
    """Append the instructions of the folders above a file to its ``read_file`` result."""

    trace_policy = MIDDLEWARE_TRACE_POLICY

    state_schema = AgentState

    def __init__(self) -> None:
        super().__init__()
        # Parallel reads in one step all see the state from before it, so none sees what a
        # sibling delivered. Each step shares its lookups, and the folders a read delivered.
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
    def _settled_files(request: ToolCallRequest) -> tuple[set[str], set[str]]:
        """Instruction files the visible conversation delivered, and those it found without instructions."""
        delivered: set[str] = set()
        absent: set[str] = set()
        for message in visible_messages(request.state):
            if not isinstance(message, ToolMessage) or message.status == "error":
                continue
            for key, paths in ((_DELIVERED_AGENTS, delivered), (_ABSENT_AGENTS, absent)):
                recorded = message.additional_kwargs.get(key)
                if isinstance(recorded, list):
                    paths.update(path for path in recorded if isinstance(path, str))
        return delivered, absent

    @staticmethod
    def _shows_whole_file(request: ToolCallRequest) -> bool:
        """Whether the read shows every line a reminder would carry, so a read of an
        instruction file can stand in for its reminder. Its bounds count as ``read_file``
        reads them: coerced to integers, with a negative offset starting at the top."""
        args = _tool_args(request)
        try:
            offset = _READ_BOUND.validate_python(args.get("offset", DEFAULT_READ_OFFSET))
            limit = _READ_BOUND.validate_python(args.get("limit", DEFAULT_READ_LIMIT))
        except ValidationError:
            return False
        return offset <= 0 and limit >= _MAX_AGENTS_LINES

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
        folders = _instruction_files_above(file_path) if file_path is not None else {}
        # The instruction files are looked for while the file is read, not after. A step's
        # reads share their lookups, and a read claims folders for the step only once it
        # succeeds, so a read that fails leaves them to a sibling.
        lookups: dict[str, _Lookup] = {}
        if backend is not None and folders:
            delivered, absent = self._settled_files(request)
            claimed = step.claimed if step else set()
            for folder, files in folders.items():
                if (
                    folder in claimed
                    or any(file in delivered for file in files)
                    or all(file in absent for file in files)
                ):
                    continue
                lookups[folder] = (
                    step.lookup(backend, folder, files) if step else _start_lookup(backend, files)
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
        claims = [folder for folder in lookups if step is None or folder not in step.claimed]
        if step is not None:
            step.claimed.update(claims)
        try:
            found = await asyncio.gather(
                *(asyncio.shield(lookups[folder]) for folder in claims), return_exceptions=True
            )
        except BaseException:
            if step is not None:
                step.claimed.difference_update(claims)
            raise
        loaded: list[tuple[str, str]] = []
        delivered_now: list[str] = []
        absent_now: list[str] = []
        for folder, instructions in zip(claims, found, strict=True):
            if isinstance(instructions, BaseException):
                logger.debug(
                    "Reading a folder's instructions failed",
                    extra={"folder": folder},
                    exc_info=instructions,
                )
            elif instructions is None:
                absent_now.extend(folders[folder])
            else:
                path, text = instructions
                delivered_now.append(path)
                if path != file_path or not self._shows_whole_file(request):
                    loaded.append((path, text))
        recorded = {
            key: paths
            for key, paths in ((_DELIVERED_AGENTS, delivered_now), (_ABSENT_AGENTS, absent_now))
            if paths
        }
        if not recorded:
            return result
        content = result.content
        if loaded:
            content = f"{content}\n\n{_system_reminder(file_path, loaded)}"
        return result.model_copy(
            update={
                "content": content,
                "additional_kwargs": {**result.additional_kwargs, **recorded},
            }
        )
