"""The work an MDA run's tools ask the backend to do, one operation each.

An operation is one of the tools the run's planner offers, run as a plain call:
its arguments, the run state it reads and the request's id. There is no tools node
and no tool-call middleware: the tool call around it, with its result message,
errors, transcript and checks, is the MDA run's.
"""

import functools
import weakref
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from types import CodeType
from typing import Annotated, cast, get_args, get_origin, get_type_hints

from langchain.tools import ToolRuntime
from langchain_core.messages import ToolCall, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool
from langgraph.config import get_config, get_stream_writer
from langgraph.errors import NodeCancelledError
from langgraph.prebuilt import InjectedState
from langgraph.runtime import Runtime
from langgraph.types import Command
from pydantic import JsonValue, TypeAdapter
from runtime_api.mcp_secrets import HELD_SESSIONS, Sessions
from runtime_api.operations import OperationResult, RunOperation
from runtime_api.tool_messages import MessageView

from openswe.agent_api.connections import carrying
from openswe.agent_api.failures import OperationFailure
from openswe.agent_api.git_metadata import collect_pr_targets
from openswe.agent_api.run_state import json_state, jsonable
from openswe.agent_api.runs import in_graph_context
from openswe.agent_api.shell_guards import ShellGuards
from openswe.agent_api.tool_state import StateKeys
from openswe.bridge.local_access_policy import LocalReviews
from openswe.middleware.client_tools import ClientToolsMiddleware
from openswe.sandboxes.tool_runtime import tool_parameters

# A tool message's content: text, or a list of content blocks.
_content = TypeAdapter(str | list[JsonValue])


def _marker[T](annotation: object, kind: type[T]) -> T | type[T] | None:
    """``kind``, or the instance of it, ``annotation`` is marked with."""
    if isinstance(annotation, kind):
        return annotation
    if isinstance(annotation, type) and issubclass(annotation, kind):
        return annotation
    origin = get_origin(annotation)
    if origin is Annotated or get_args(annotation):
        for argument in get_args(annotation):
            if (found := _marker(argument, kind)) is not None:
                return found
    if isinstance(origin, type) and issubclass(origin, kind):
        return origin
    return None


@dataclass(frozen=True)
class Injections:
    """What a tool's own signature asks to be handed besides its arguments."""

    # A string injects a single value. StateKeys and None inject a dict.
    state: Mapping[str, str | StateKeys | None]
    # The argument that takes the tool runtime, if any.
    runtime: str | None = None

    @staticmethod
    def _function(tool: BaseTool) -> Callable[..., object] | None:
        return getattr(tool, "coroutine", None) or getattr(tool, "func", None)

    @classmethod
    def code(cls, tool: BaseTool) -> CodeType | None:
        """The compiled code of the function whose signature ``of`` reads, if it has any:
        tools built by one definition share it, and with it their arguments' names and
        the annotations as written."""
        code = getattr(cls._function(tool), "__code__", None)
        return code if isinstance(code, CodeType) else None

    @classmethod
    def of(cls, tool: BaseTool) -> Injections:
        function = cls._function(tool)
        if function is None:
            return cls({})
        # Every run's start reads every tool's, and resolving type hints is slow enough
        # that hundreds of tools held the event loop for seconds; a signature never changes.
        try:
            return _INJECTIONS[function]
        except KeyError:
            pass
        except TypeError:
            # Not weakly referenceable: worked out on every call.
            return cls._of(function)
        injections = _INJECTIONS[function] = cls._of(function)
        return injections

    @classmethod
    def _of(cls, function: Callable[..., object]) -> Injections:
        hints = get_type_hints(function, include_extras=True)
        state: dict[str, str | StateKeys | None] = {}
        runtime: str | None = None
        for name, hint in hints.items():
            marker = _marker(hint, InjectedState)
            if isinstance(marker, StateKeys):
                state[name] = marker
            elif marker is not None:
                state[name] = marker.field if isinstance(marker, InjectedState) else None
            elif _marker(hint, ToolRuntime) is not None:
                runtime = name
        return cls(state, runtime)

    @property
    def reads_all(self) -> bool:
        return self.runtime is not None or any(key is None for key in self.state.values())

    @property
    def reads(self) -> list[str]:
        keys: set[str] = set()
        for read in self.state.values():
            if isinstance(read, StateKeys):
                keys.update(read.keys)
            elif isinstance(read, str):
                keys.add(read)
        return sorted(keys)

    @property
    def message_view(self) -> MessageView | None:
        if self.reads_all or "messages" in self.state.values():
            return None
        views = {
            read.messages
            for read in self.state.values()
            if isinstance(read, StateKeys) and "messages" in read.keys
        }
        return views.pop() if len(views) == 1 else None


# Each function's injections, dropped with the function: an integration's tools are
# built per run.
_INJECTIONS: weakref.WeakKeyDictionary[Callable[..., object], Injections] = (
    weakref.WeakKeyDictionary()
)


class ToolReturn:
    """What a tool's own function returned on one call, before LangChain made it a message.

    A tool called with a tool call has a ``dict`` or ``list`` it returns turned into JSON
    text as the message's content, which reads the same as text the tool returned itself.
    """

    def __init__(self, tool: BaseTool) -> None:
        self.value: object = None
        self.tool = self._watching(tool)

    def _watching(self, tool: BaseTool) -> BaseTool:
        """``tool``, keeping what its function returns; any other kind of tool as it is."""
        if not isinstance(tool, StructuredTool) or tool.coroutine is None:
            return tool
        coroutine = tool.coroutine

        @functools.wraps(coroutine)
        async def watched(*args: object, **kwargs: object) -> object:
            self.value = await coroutine(*args, **kwargs)
            return self.value

        return tool.model_copy(update={"coroutine": watched})

    def made_json(self, message: ToolMessage) -> bool:
        """Whether ``message``'s content is the JSON text LangChain made of what the tool returned."""
        return isinstance(self.value, dict | list) and isinstance(message.content, str)


async def invoke(
    tool: BaseTool,
    arguments: Mapping[str, JsonValue],
    state: Mapping[str, object],
    request_id: str,
) -> tuple[ToolMessage | Command, bool]:
    """Run ``tool`` once with ``arguments``, handing it what its signature injects, and say
    whether its result's content is JSON text LangChain made of a dict or list it returned.

    Runs inside the run's graph context, which ``get_config`` and the stream writer
    read from.
    """
    injections = Injections.of(tool)
    supplied: dict[str, object] = dict(arguments)
    for name, key in injections.state.items():
        supplied[name] = state.get(key) if isinstance(key, str) else dict(state)
    if injections.runtime is not None:
        supplied[injections.runtime] = ToolRuntime(
            state=dict(state),
            context=None,
            config=get_config(),
            stream_writer=get_stream_writer(),
            tool_call_id=request_id,
            store=None,
        )
    call = ToolCall(name=tool.name, args=supplied, id=request_id, type="tool_call")
    returned = ToolReturn(tool)
    result = await returned.tool.ainvoke(call)
    if isinstance(result, Command):
        return result, False
    if isinstance(result, ToolMessage):
        return result, returned.made_json(result)
    return ToolMessage(content=cast(str, result), tool_call_id=request_id, name=tool.name), False


class Operation:
    """One call of a run's tool, ``tool``, as ``request`` asks: its arguments in, its result out."""

    def __init__(self, tool: BaseTool | None, request: RunOperation) -> None:
        self.tool = tool
        self.request = request

    def rejection(self, tool: BaseTool) -> str | None:
        """Why the call's arguments don't fit ``tool``'s schema, naming what it accepts instead."""
        schema = tool_parameters(tool)
        additional = schema.get("additionalProperties")
        if additional is True or isinstance(additional, Mapping):
            return None
        raw_properties = schema.get("properties")
        properties = sorted(raw_properties) if isinstance(raw_properties, Mapping) else []
        unexpected = sorted(set(self.request.arguments) - set(properties))
        if not unexpected:
            return None
        raw_required = schema.get("required")
        required = set(raw_required) if isinstance(raw_required, list) else set()
        accepted = ", ".join(f"{key}{'*' if key in required else ''}" for key in properties)
        return (
            f"Unexpected arguments for {self.request.name}: {', '.join(unexpected)}. "
            f"Accepted parameters: {accepted or '(none)'} (* = required)"
        )

    def _result(
        self, outcome: ToolMessage | Command, json_content: bool = False
    ) -> OperationResult:
        """What the tool's own result says, as the operation's result."""
        request_id = self.request.request_id
        state: Mapping[str, object] = {}
        message = outcome
        if isinstance(outcome, Command):
            update = outcome.update if isinstance(outcome.update, Mapping) else {}
            messages = update.get("messages")
            message = next(
                (
                    m
                    for m in (messages if isinstance(messages, list) else [])
                    if isinstance(m, ToolMessage) and m.tool_call_id == request_id
                ),
                ToolMessage(content="", tool_call_id=request_id),
            )
            state = {key: value for key, value in update.items() if key != "messages"}
        if not isinstance(message, ToolMessage):
            raise TypeError("An operation answered with no result")
        return OperationResult(
            content=_content.validate_python(message.content),
            status=message.status,
            artifact=jsonable(message.artifact),
            message_id=message.id,
            state=json_state(state),
            json_content=json_content,
        )

    async def run(
        self,
        *,
        config: RunnableConfig,
        state: dict[str, object],
        guards: ShellGuards,
        client: ClientToolsMiddleware | None,
        ready: Callable[[Runtime], Awaitable[None]],
        notify: bool,
    ) -> OperationResult:
        """Do the call as the run ``config`` names, once ``ready``; ``notify`` tells the person
        of a failure that needs them."""
        request = self.request
        tool = self.tool
        if tool is None:
            return OperationResult(
                content=f"{request.name} is not one of this run's operations", status="error"
            )
        if rejection := self.rejection(tool):
            return OperationResult(content=rejection, status="error")
        if client is not None and (
            pending := await client.pending_result(
                request.name, request.request_id, request.arguments
            )
        ):
            return self._result(pending)
        events: list[object] = []

        async def run(runtime: Runtime) -> OperationResult:
            await ready(runtime)
            decision = await guards.decide(request.name, request.arguments)
            if decision.arguments is None:
                return OperationResult(content=decision.refusal or "", status="error")
            with (
                collect_pr_targets() as pull_requests,
                carrying(request.credentials),
                LocalReviews.carrying(request.local_review),
            ):
                try:
                    outcome, json_content = await invoke(
                        tool, decision.arguments, state, request.request_id
                    )
                except NodeCancelledError:
                    # The run is being cancelled: that ends the call, not just its result.
                    raise
                except Exception as exc:
                    failure = await OperationFailure.of(
                        exc, operation=request.name, config=config, notify=notify
                    )
                    return OperationResult(
                        content=failure.content,
                        status="error",
                        sandbox_unreachable=failure.sandbox_unreachable,
                    )
            result = self._result(outcome, json_content)
            return result.model_copy(update={"pull_requests": pull_requests})

        held: Sessions = {}
        token = HELD_SESSIONS.set(held)
        try:
            result = await in_graph_context(
                {**config, "run_name": request.name}, run, events=events
            )
        finally:
            HELD_SESSIONS.reset(token)
        return result.model_copy(update={"events": [jsonable(e) for e in events], "sessions": held})
