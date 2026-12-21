"""What starting a run works out for it: its tools, models, subagents and loop rules.

The model loop runs on Managed Deep Agents, which builds a tool for each of the
run's tools and calls the backend to run it (``openswe.agent_api``).
"""

import hashlib
import weakref
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final, Literal, cast
from uuid import uuid4

from langchain_core.messages import AIMessage, AnyMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langchain_core.tools import tool as as_tool
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.typing import StateT
from pydantic import BaseModel, JsonValue, TypeAdapter
from pydantic_core import to_json
from runtime_api.catalog import BrowserSpec, FileCheck, InboxSpec, LoopRules, McpServerSpec
from runtime_api.models import OpenAIReasoning, ProviderModelOptions

from openswe.mcp.models import MCPToolProvenance
from openswe.middleware.dynamic_tools import DynamicToolMiddleware
from openswe.sandboxes.tool_models import ToolDescription

_json = TypeAdapter(JsonValue)


def _parameters(tool: BaseTool) -> dict[str, JsonValue]:
    schema = tool.tool_call_schema
    if isinstance(schema, dict):
        return schema
    if issubclass(schema, BaseModel):
        return schema.model_json_schema()
    return schema.schema()


# Each tool's parameters by the tool's identity, while it lives: a tool's schema never
# changes, and working it out again builds a model of it for every call. Read only.
_parameters_of: dict[int, tuple[weakref.ref[BaseTool], dict[str, JsonValue]]] = {}


def tool_parameters(tool: BaseTool) -> dict[str, JsonValue]:
    """The JSON schema of ``tool``'s arguments, worked out once per tool."""
    key = id(tool)
    kept = _parameters_of.get(key)
    if kept is not None and kept[0]() is tool:
        return kept[1]
    parameters = _parameters(tool)
    _parameters_of[key] = (
        weakref.ref(tool, lambda _gone: _parameters_of.pop(key, None)),
        parameters,
    )
    return parameters


# Each tool's description as last built, least recently used first, by everything it is
# built from. Building one checks every value of the tool's schema, which for the several
# hundred integration tools of one run start held the event loop for tens of
# milliseconds, and every start lists those tools as new objects, so nothing kept by a
# tool's identity is found again. A description says nothing of whose tool it is, so
# people whose integrations list the same tool share one. One with a 12 KB schema takes
# about 35 KB of memory, so this holds about 140 MB at most.
_DESCRIBED: Final[OrderedDict[tuple[object, ...], ToolDescription]] = OrderedDict()
_DESCRIBED_LIMIT: Final = 4096


def _described(
    name: str,
    description: str,
    parameters: dict[str, JsonValue],
    provenance: MCPToolProvenance | None,
    provenance_key: str | None,
) -> ToolDescription:
    """The description of one tool, read by every caller and changed by none."""
    try:
        # As JSON text: equal Python values can differ there (``1``, ``true``).
        schema = hashlib.blake2b(to_json(parameters), digest_size=16).digest()
    except ValueError:
        # Not JSON: building the description says what is wrong with it.
        return ToolDescription(
            name=name, description=description, parameters=parameters, mcp_provenance=provenance
        )
    key = (name, description, provenance_key, schema)
    kept = _DESCRIBED.get(key)
    if kept is not None:
        _DESCRIBED.move_to_end(key)
        return kept
    built = _DESCRIBED[key] = ToolDescription(
        name=name, description=description, parameters=parameters, mcp_provenance=provenance
    )
    while len(_DESCRIBED) > _DESCRIBED_LIMIT:
        _DESCRIBED.popitem(last=False)
    return built


# The file and shell tools deepagents' FilesystemMiddleware gives every deep agent.
FILESYSTEM_TOOL_NAMES: tuple[str, ...] = (
    "ls",
    "read_file",
    "write_file",
    "edit_file",
    "glob",
    "grep",
    "execute",
)


@dataclass(frozen=True)
class ModelChoice:
    model_id: str
    kwargs: Mapping[str, object]
    reasoning_effort: str | None = None

    @classmethod
    def for_effort(
        cls,
        model_id: str,
        effort: str | None,
        *,
        openai_reasoning_default: OpenAIReasoning | None = None,
    ) -> ModelChoice:
        options = ProviderModelOptions.build(
            model_id, effort, openai_reasoning_default=openai_reasoning_default
        )
        return cls(model_id, dict(options.kwargs), options.reasoning_effort)


@dataclass(frozen=True)
class SurfaceModels:
    """The models a graph factory picked, for a runtime that builds its own."""

    main: ModelChoice
    subagent: ModelChoice

    # Model routes the agent's model selection picks between, by route name.
    routes: Mapping[str, ModelChoice] = field(default_factory=dict)
    # What a text-only model's call goes to once the conversation holds an image.
    vision: ModelChoice | None = None
    # Whether a call that fails transiently retries on its provider's backup model.
    falls_back: bool = True
    # Whether a model a person asks for during the run falls back (``RunModels``).
    requested_falls_back: bool = True


@dataclass(frozen=True)
class SurfaceSubagent:
    name: str
    description: str
    system_prompt: str
    # None gives the subagent every tool its parent has.
    tools: tuple[str, ...] | None = None


type PlannedTool = BaseTool | Callable[..., object] | dict[str, object]


@dataclass
class ToolSurface:
    """A run as starting it works it out, for its catalog."""

    base_tools: Sequence[PlannedTool] = ()
    dynamic: DynamicToolMiddleware | None = None
    excluded: frozenset[str] = frozenset()
    tools: dict[str, BaseTool] = field(default_factory=dict)
    integration_names: list[str] = field(default_factory=list)
    # Whether the run discovers MCP tools, which it finds with ``search_tools``.
    mcp_search: bool = False
    # MCP servers whose credential is an MDA connection, which the MDA run connects to itself.
    mcp_servers: Sequence[McpServerSpec] = ()
    # A review's browser; None gives a review none. The coding agent always has its own.
    browser: BrowserSpec | None = None
    # Whether a review offers the browser's tools and instructions even in a run without
    # ``browser``, which refuses them, so its prompt stays the same from run to run.
    browser_offered: bool = False
    models: SurfaceModels | None = None
    subagents: Sequence[SurfaceSubagent] = ()
    # Where the run's skills are in the thread's files, a later source's skill taking the
    # place of an earlier one's of the same name.
    skill_sources: tuple[str, ...] = ()
    # The checks on what the run's ``read_file`` calls return.
    file_checks: tuple[FileCheck, ...] = ()
    # Whether the graph's core tools it seldom needs belong in a runtime's code mode.
    code_mode: bool = False
    # The thread's arm of the tool-mode experiment. `default` runs the tools of a thread
    # that was never split, tagged so the two arms can be compared.
    tool_mode: Literal["code", "default", "traditional"] | None = None
    # How the run reads what is sent to its thread while it runs, before each model call.
    inbox: InboxSpec | None = None
    # What MDA's middleware does around each model call.
    loop: LoopRules = field(default_factory=LoopRules)
    # The most model calls the run makes; None leaves it to the runtime.
    model_call_limit: int | None = None
    # Whether the thread coordinates a task through workers rather than synchronous subagents.
    delegates: bool = False
    # Tools offered to the model in every run of its kind, so its tool list stays the same
    # from run to run; a run that may not use one is offered it disabled.
    always_offered: Mapping[str, BaseTool] = field(default_factory=dict)

    def disabled(self) -> frozenset[str]:
        """The tools offered to the model that this run may not use."""
        return frozenset(self.always_offered.keys() - self.tools.keys())

    def catalog(self) -> list[ToolDescription]:
        """Every tool the run offers, the disabled ones too, by name."""
        return self.describe(
            {**{name: self.always_offered[name] for name in self.disabled()}, **self.tools}
        )

    @staticmethod
    def describe(offered: Mapping[str, BaseTool]) -> list[ToolDescription]:
        notes: dict[str, str] = {}
        catalog: list[ToolDescription] = []
        for name, tool in sorted(offered.items()):
            provenance = (tool.metadata or {}).get("mcp_provenance")
            description = tool.description
            key: str | None = None
            if isinstance(provenance, MCPToolProvenance):
                key = provenance.model_dump_json()
                note = notes.get(key)
                if note is None:
                    note = notes[key] = provenance.note()
                description = f"{description}\n\n{note}"
            else:
                provenance = None
            catalog.append(_described(name, description, tool_parameters(tool), provenance, key))
        return catalog

    async def prepare(self) -> None:
        tools = {
            tool.name: tool
            for tool in (
                item if isinstance(item, BaseTool) else as_tool(item)
                for item in self.base_tools
                if not isinstance(item, dict)
            )
        }
        if self.dynamic:
            integrations = await self.dynamic.catalog_tools()
            self.integration_names = [tool.name for tool in integrations]
            tools.update({tool.name: tool for tool in integrations})
        self.tools = {name: tool for name, tool in tools.items() if name not in self.excluded}


@dataclass(frozen=True)
class ToolNodeResult:
    """One tool call's outcome: its result message and every other state update it made."""

    message: ToolMessage
    # Other messages the call added, such as a Command's extra messages.
    messages: Sequence[AnyMessage]
    update: Mapping[str, object]
    # What the call streamed through ``get_stream_writer``.
    events: Sequence[object]

    @property
    def content(self) -> JsonValue:
        return _json.validate_python(self.message.content)


def _merge_update(update: dict[str, object], values: object) -> None:
    for value in values if isinstance(values, list) else [values]:
        if not isinstance(value, dict):
            continue
        for key, item in value.items():
            if key == "messages":
                existing = update.get("messages")
                prior = existing if isinstance(existing, list) else []
                update["messages"] = [*prior, *(item if isinstance(item, list) else [item])]
            else:
                update[key] = item


async def run_tool_node(
    node: ToolNode,
    state_schema: type[StateT],
    state: Mapping[str, object],
    config: RunnableConfig,
    name: str,
    arguments: Mapping[str, JsonValue],
    *,
    call_id: str | None = None,
) -> ToolNodeResult:
    """Run one tool call through ``node`` as the agent's own tools node would.

    Injected state and the runnable config resolve exactly as in a graph
    run, and the node's tool-call middleware wraps the call.
    """
    builder = StateGraph(state_schema)
    builder.add_node("tools", node)
    builder.add_edge(START, "tools")
    builder.add_edge("tools", END)
    executor = builder.compile()
    call_id = call_id or f"sandbox-{uuid4().hex}"
    call = AIMessage(
        content="", tool_calls=[{"name": name, "args": dict(arguments), "id": call_id}]
    )
    messages = state.get("messages", [])
    input_state = {
        **state,
        "messages": [*(messages if isinstance(messages, list) else []), call],
    }
    update: dict[str, object] = {}
    events: list[object] = []
    async for mode, chunk in executor.astream(
        cast(StateT, input_state), config, stream_mode=["updates", "custom"]
    ):
        if mode == "custom":
            events.append(chunk)
        elif isinstance(chunk, dict):
            _merge_update(update, chunk.get("tools"))
    results = update.pop("messages", [])
    added = results if isinstance(results, list) else []
    result = next(
        (
            message
            for message in added
            if isinstance(message, ToolMessage) and message.tool_call_id == call_id
        ),
        None,
    )
    if result is None:
        raise RuntimeError("Tool did not return a result")
    return ToolNodeResult(
        message=result,
        messages=[message for message in added if message is not result],
        update=update,
        events=events,
    )


async def invoke_tool_node(
    node: ToolNode,
    state_schema: type[StateT],
    state: Mapping[str, object],
    config: RunnableConfig,
    name: str,
    arguments: Mapping[str, JsonValue],
) -> dict[str, JsonValue]:
    """Run one tool call through ``node`` and return its status and content."""
    result = await run_tool_node(node, state_schema, state, config, name, arguments)
    return {"status": result.message.status, "content": result.content}
