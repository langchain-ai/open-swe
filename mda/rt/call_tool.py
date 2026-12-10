"""``call_tool``: how traditional mode's model runs a tool ``search_tools`` found.

A provider's prompt cache leads with the tools, so a tool list that changed with each
search would send the whole prompt again on the next call. Traditional mode's model gets
one fixed ``call_tool`` instead, and passes it a found tool's name and arguments.
``CallToolMiddleware`` turns that call into a call of the tool, which the middleware
inside it runs, reports and reviews as any other call.

Gemini writes an untyped object argument in its own function-call syntax, which
mangles keys holding colons (Notion's ``date:Date:start``): the object arrives empty,
as a list of nulls, or as a string, or the call fails as ``MALFORMED_FUNCTION_CALL``.
Gemini's ``call_tool`` takes the arguments as one JSON string instead, which it
writes intact.
"""

import dataclasses
import json
from collections.abc import Awaitable, Callable, Mapping
from typing import Final

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import ToolCall, ToolMessage
from langchain_core.tools import StructuredTool, ToolException
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command
from runtime_api.catalog import SEARCH_TOOLS, ToolSpec

from rt.backend import current_run
from rt.models import calls_google_genai
from rt.run_tools import BackendTools, RunToolsets
from rt.search_tools import McpToolsPendingError
from rt.tracing import MIDDLEWARE_TRACE_POLICY

CALL_TOOL: Final = "call_tool"


def _never_called(name: str, arguments: dict[str, object] | None = None) -> str:  # noqa: ARG001
    raise ToolException(f"`{CALL_TOOL}` runs only through `CallToolMiddleware`.")


def _never_called_with_json(name: str, arguments: str = "{}") -> str:  # noqa: ARG001
    raise ToolException(f"`{CALL_TOOL}` runs only through `CallToolMiddleware`.")


_DISPATCHER: Final = StructuredTool.from_function(
    func=_never_called,
    name=CALL_TOOL,
    description=(
        f"Run a tool `{SEARCH_TOOLS}` found that is not in your tool list. Pass its exact "
        "`name` and its arguments as an object in `arguments`."
    ),
)
_JSON_DISPATCHER: Final = StructuredTool.from_function(
    func=_never_called_with_json,
    name=CALL_TOOL,
    description=(
        f"Run a tool `{SEARCH_TOOLS}` found that is not in your tool list. Pass its exact "
        "`name`, and its arguments as one JSON object encoded as a string in `arguments`, "
        'such as `{"query": "x"}`.'
    ),
)


class CallToolMiddleware(AgentMiddleware):
    """Offer traditional mode's model ``call_tool``, and run each call of it as a call of
    the tool it names.

    Only a tool the backend resolves for the run runs this way; one the model already
    calls by name is refused. The call's answer keeps ``call_tool``'s name, as providers
    that send a tool's name back with its answer expect.
    """

    trace_policy = MIDDLEWARE_TRACE_POLICY

    def __init__(self, toolsets: RunToolsets, backend_tools: BackendTools) -> None:
        self._toolsets = toolsets
        self._backend_tools = backend_tools

    @staticmethod
    def _dispatches() -> bool:
        catalog = current_run().catalog
        return catalog.tool_mode == "traditional" and catalog.search_tools

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse:
        if not self._dispatches():
            return await handler(request)
        dispatcher = _JSON_DISPATCHER if calls_google_genai(request.model) else _DISPATCHER
        return await handler(request.override(tools=[*request.tools, dispatcher]))

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        if request.tool_call["name"] != CALL_TOOL or not self._dispatches():
            return await handler(request)
        named = await self._named(request)
        if isinstance(named, str):
            return ToolMessage(
                content=f"Error: {named}",
                tool_call_id=request.tool_call["id"],
                name=CALL_TOOL,
                status="error",
            )
        return self._answering_call_tool(await handler(named), request.tool_call["id"])

    async def _named(self, request: ToolCallRequest) -> ToolCallRequest | str:
        """The call of the tool ``call_tool`` names, or why there is none."""
        call = request.tool_call
        name, arguments = call["args"].get("name"), self._arguments(call["args"].get("arguments"))
        if not isinstance(name, str) or not name or name == CALL_TOOL:
            return f"pass the exact `name` `{SEARCH_TOOLS}` gave."
        if name in (await self._toolsets.ready(request.state)).called_directly:
            return f"`{name}` is in your tool list: call it directly."
        if not isinstance(arguments, dict):
            if isinstance(call["args"].get("arguments"), str):
                return (
                    "`arguments` must be an object of the tool's arguments, or one JSON object "
                    "encoded as a string; this string does not parse as a JSON object."
                )
            return "`arguments` must be an object of the tool's arguments."
        try:
            spec = await self._backend_tools.resolve(name)
        except McpToolsPendingError as exc:
            return str(exc)
        if spec is None:
            return f"no tool named `{name}` in this run. Use `{SEARCH_TOOLS}` to find one."
        if missing := self._missing(spec, arguments):
            parameters = json.dumps(spec.parameters)
            return f"`{name}` needs {', '.join(missing)}. Its parameters: {parameters}"
        return request.override(
            tool_call=ToolCall(name=name, args=arguments, id=call["id"], type="tool_call"),
            tool=self._backend_tools.tool(name),
        )

    @staticmethod
    def _arguments(arguments: object) -> object:
        """The arguments object, parsed when a model sent it as a JSON string."""
        if arguments is None:
            return {}
        if isinstance(arguments, str):
            try:
                return json.loads(arguments)
            except ValueError:
                return arguments
        return arguments

    @staticmethod
    def _missing(spec: ToolSpec, arguments: Mapping[str, object]) -> list[str]:
        """The arguments ``spec`` requires that ``arguments`` leave out. The backend checks
        the rest but not these, and a search shows most tools without their schema."""
        required = spec.parameters.get("required")
        if not isinstance(required, list):
            return []
        return [key for key in required if isinstance(key, str) and key not in arguments]

    @staticmethod
    def _answering_call_tool(
        result: ToolMessage | Command, tool_call_id: str | None
    ) -> ToolMessage | Command:
        """``result`` with its answer to the call named ``call_tool``, the tool the model called."""
        if isinstance(result, ToolMessage):
            return result.model_copy(update={"name": CALL_TOOL})
        update = result.update
        if not isinstance(update, Mapping) or not isinstance(
            messages := update.get("messages"), list
        ):
            return result
        renamed = [
            message.model_copy(update={"name": CALL_TOOL})
            if isinstance(message, ToolMessage) and message.tool_call_id == tool_call_id
            else message
            for message in messages
        ]
        return dataclasses.replace(result, update={**update, "messages": renamed})
