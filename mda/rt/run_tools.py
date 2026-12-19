"""The run's tools and models, from its catalog: offered to each model call, run by name.

MDA builds the graph once and shares it between every run of every thread, so the
graph registers none of the operations a run's catalog names, nor the tools of the
MCP servers it connects to itself (``rt.mcp``). ``RunToolsMiddleware`` offers each
model call the run's own tools and hands LangGraph's tool node the tool a call names;
code mode reaches the same tools (``RunCodeInterpreter``). A subagent's prompt and
model, and the run's limit on model calls, are the run's too.
"""

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Final

from langchain.agents.middleware import (
    AgentMiddleware,
    ModelCallLimitMiddleware,
    ToolSearchMiddleware,
)
from langchain.agents.middleware.tool_search import DISPATCH_TOOL_NAME
from langchain.agents.middleware.types import AgentState, ModelRequest, ModelResponse
from langchain.tools import ToolRuntime
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AnyMessage,
    HumanMessage,
    SystemMessage,
    ToolCall,
    ToolMessage,
)
from langchain_core.tools import BaseTool
from langchain_quickjs import CodeInterpreterMiddleware
from langchain_quickjs._ptc import (  # noqa: PLC2701 - lists code mode tools in a message
    filter_tools_for_ptc,
    is_valid_ptc_tool_name,
    render_ptc_prompt,
    to_camel_case,
)
from langchain_quickjs.middleware import PersistenceMode, REPLState
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.runtime import Runtime
from langgraph.types import Command
from runtime_api.catalog import SEARCH_TOOLS, Catalog, SubagentSpec, ToolSpec
from runtime_api.loop import ModelCall
from runtime_api.provenance import Provenance

from rt.backend import BackendCallError, OpenSweBackend, Run, RunLocal, current_run, harness_message
from rt.file_tools import FILE_TOOLS, FileToolsMiddleware
from rt.gateway import RUN_GATEWAY, model_requested
from rt.loop import latest_with_id, visible_messages
from rt.mcp import McpTools
from rt.models import build_model
from rt.sandbox_use import TOOL_RESULT_INLINE_CHARS
from rt.search_tools import McpToolsPendingError, RunToolSearch, resolve_tool, run_tool_index
from rt.slack_move import MOVE_TOOL, SlackMoveMiddleware
from rt.tools import backend_tool, operation_tool, run_id
from rt.tracing import MIDDLEWARE_TRACE_POLICY
from rt.turn_order import TurnOrder

logger = logging.getLogger(__name__)

_TASK_TOOL: Final = "task"
_EVAL_TOOL: Final = "eval"
# Starts the id of the message listing the tools code mode calls.
_CODE_TOOLS: Final = "code-tools:"
_CODE_TOOLS_CONTEXT: Final = Provenance(kind="context", sender="run:code-tools")
# The agent writes a tool result longer than TOOL_RESULT_INLINE_CHARS, `eval`'s included, to a
# file. That is also the most read_file returns, and read_file pages only by whole lines, so a
# longer line's tail is out of its reach. An eval cuts its result, and separately its console
# output, past this. A fifth of the limit is left for the block's tags, read_file's header and
# the result's XML escaping (`<` and `>` grow by 3 characters, `&` by 4), so one block alone
# stays inline, and a result and console output moved to a file together can each be read back
# whole with read_file.
EVAL_MAX_RESULT_CHARS: Final = TOOL_RESULT_INLINE_CHARS * 4 // 5

# Code tools the listing names with a line on what each does rather than their signatures,
# which ``search_tools`` gives by name: the run's admin, settings and automation tools and
# its rarer review, approval and thread tools. In Robin's production traces for the week to
# 2026-12-08, each was called fewer than 300 times, or fewer than 700 for the approval and
# event tools with the longest signatures, against thousands for the file, thread and pull
# request tools listed whole; together their signatures were over half the listing. A tool
# not named here is listed whole, as is any the run's ``search_tools`` cannot find.
_LISTED_BRIEFLY: Final = frozenset(
    {
        "accept_proactive_offer",
        "add_review_comment",
        "allow_slack_bot",
        "assign_human_reviewer",
        "auto_assign_human_reviewer",
        "bind_repository",
        "bind_slack_channel",
        "bind_slack_channel_prefix",
        "configure_execution_defaults",
        "create_automation",
        "create_project",
        "delete_automation",
        "delete_organization_skill",
        "delete_user_skill",
        "discover_managed_tools",
        "dismiss_human_review_request",
        "expedite_pr_approval",
        "expose_port",
        "list_automations",
        "list_event_types",
        "list_integration_bindings",
        "list_projects",
        "list_slack_bots",
        "listen_events",
        "manage_feature_flags",
        "manage_model_defaults",
        "manage_review_approval_mode",
        "manage_review_apps",
        "manage_review_repos",
        "manage_review_shadow",
        "manage_sandbox_github_budget",
        "merge_expedited_pr",
        "output_iframe",
        "patch_settings",
        "preview_app",
        "propose_pr_review",
        "propose_review_comment",
        "publish_app",
        "publish_execution_image",
        "read_execution_defaults",
        "read_execution_image",
        "read_settings",
        "read_usage",
        "read_user_settings",
        "rebuild_execution_image",
        "recheck_pr_approval",
        "remove_slack_bot",
        "reorder_sidebar_threads",
        "reorder_thread_pins",
        "report_platform_issue",
        "request_human_review",
        "request_pr_review",
        "request_rollout_check",
        "save_organization_skill",
        "save_user_instructions",
        "save_user_settings",
        "send_announcement",
        "share_project",
        "snapshotctl",
        "submit_review_assessment_feedback",
        "submit_thread_feedback",
        "suggest_task",
        "task_status",
        "transcribe_audio",
        "trigger_automation",
        "unbind_repository",
        "unbind_slack_channel",
        "unbind_slack_channel_prefix",
        "unshare_project",
        "update_automation",
        "update_project",
        "upgrade_app_installs",
        "upload_session",
    }
)
# The longest purpose a tool listed briefly is given.
_PURPOSE_CHARS: Final = 60

ToolHandler = Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]]
ModelHandler = Callable[[ModelRequest], Awaitable[ModelResponse]]


def subagent_description(name: str) -> str:
    """What the graph declares as subagent ``name``'s description, which each run's replaces."""
    return f"[[open-swe subagent {name}]]"


def subagent_prompt(name: str) -> str:
    """What the graph declares as subagent ``name``'s system prompt, which each run's replaces."""
    return f"[[open-swe subagent prompt {name}]]"


class RunTools:
    """One run's tools and models, as its catalog names them, and once the run connects to
    its MCP servers (``connect``), their tools too."""

    def __init__(
        self,
        catalog: Catalog,
        backend: OpenSweBackend,
        files: FileToolsMiddleware,
        search: RunToolSearch,
    ) -> None:
        self.catalog = catalog
        self._backend = backend
        self._files = files
        self._search = search
        self._operations = [operation_tool(spec, backend) for spec in catalog.operations]
        self.runs_last = frozenset(spec.name for spec in catalog.operations if spec.runs_last)
        # None until the run connects to the MCP servers its catalog names.
        self._mcp: McpTools | None = None if catalog.mcp_servers else McpTools()
        self._connecting = asyncio.Lock()
        self.excluded = frozenset(catalog.excluded)
        # Offered to every model call, so the list stays the same from run to run, but
        # refused when called: this run may not use them.
        self.disabled = frozenset(catalog.disabled)
        self._offer(McpTools())
        self.subagents = {subagent.name: subagent for subagent in catalog.subagents}
        models = catalog.models
        self.subagent_model: BaseChatModel | None = (
            None if models is None else build_model(models.subagent_model)
        )
        self._chosen_models: dict[str, BaseChatModel] = {}

    def subagent_model_for(self, run: Run) -> BaseChatModel | None:
        """The model a subagent call goes to: the one a person asked for, the run's route's,
        or else the run's subagent model."""
        models = self.catalog.models
        spec = run.requested_model or (
            None if models is None or run.route is None else models.routes.get(run.route)
        )
        if spec is None:
            return self.subagent_model
        key = spec.model_dump_json()
        if key not in self._chosen_models:
            self._chosen_models[key] = build_model(spec)
        return self._chosen_models[key]

    def _offer(self, mcp: McpTools) -> None:
        """Offer the run's operations and ``mcp``'s tools: to each model call, or from code.

        The backend's ``search_tools`` finds only the tools it serves, so the tools of the
        MCP servers the run connects to itself are offered to each model call.
        """
        catalog = self.catalog
        tools = [*self._operations, *mcp.tools]
        searched: list[BaseTool] = []
        if catalog.search_tools:
            description = catalog.search_tools_description or self._search.tool.description
            searched = [self._search.tool.model_copy(update={"description": description})]
        self.by_name = {tool.name: tool for tool in (*tools, *searched)}
        # Every schema offered costs each call its context, and OpenAI answers some
        # requests carrying hundreds with nothing; the tools the model seldom needs are
        # called from code. A run with code mode calls its MCP servers' tools from code
        # too, so the tools offered to the model are the same whoever's servers they are.
        code_only = frozenset(catalog.code_only) | (
            {tool.name for tool in mcp.tools if is_valid_ptc_tool_name(tool.name)}
            if catalog.code_only
            else frozenset()
        )
        self.offered = [tool for tool in self.by_name.values() if tool.name not in code_only]
        in_code = [tool for tool in self.by_name.values() if tool.name in code_only - self.disabled]
        # A move from code goes through MDA too, as the model's own call of it does.
        moves = SlackMoveMiddleware(self._backend)
        self.from_code = [
            moves.code_tool(tool)
            if tool.name == MOVE_TOOL
            else self._search.code_tool(tool.description)
            if tool.name == SEARCH_TOOLS
            else tool
            for tool in [
                *in_code,
                *(
                    t
                    for t in self.by_name.values()
                    if t.name in catalog.also_from_code
                    and t.name not in self.disabled
                    and t not in in_code
                ),
            ]
        ] + self._files.code_tools([*catalog.also_from_code, *catalog.code_only])
        self.hidden = self.excluded | code_only

    def listed(self, subagent: str | None) -> frozenset[str]:
        """What the agent, or ``subagent``, calls by name itself, so never searches for:
        the run's own tools it is offered, and the graph's file, shell and Slack move
        tools."""
        if subagent is None:
            own = {tool.name for tool in self.offered}
        else:
            spec = self.subagents.get(subagent)
            own = set() if spec is None else {tool.name for tool in self.subagent_tools(spec)}
        return frozenset(own) | FILE_TOOLS | {MOVE_TOOL}

    def unsearched(self, subagent: str | None) -> frozenset[str]:
        """The tool search's tools a model call goes without: all of them in a run that
        does not search, and ``call_tool`` but for traditional mode's agent, whose
        subagents call what they find by name. A subagent whose tools leave
        ``search_tools`` out goes without it too."""
        if not self.catalog.search_tools:
            return frozenset({SEARCH_TOOLS, DISPATCH_TOOL_NAME})
        if subagent is None:
            traditional = self.catalog.tool_mode == "traditional"
            return frozenset() if traditional else frozenset({DISPATCH_TOOL_NAME})
        spec = self.subagents.get(subagent)
        searches = spec is not None and (spec.tools is None or SEARCH_TOOLS in spec.tools)
        return frozenset({DISPATCH_TOOL_NAME} | (set() if searches else {SEARCH_TOOLS}))

    def withheld(self, state: Mapping[str, object], subagent: str | None) -> frozenset[str]:
        """The tools a model call of the agent, or of ``subagent``, goes without: those the
        run hides or leaves out, those the planned call hides, ``task`` in a run with no
        subagents, and the tool search's tools it does without."""
        hidden = self.hidden if subagent is None else self.excluded
        planned = state.get("open_swe_call")
        if isinstance(planned, dict):
            hidden |= frozenset(ModelCall.model_validate(planned).hidden_tools)
        if not self.subagents:
            hidden |= {_TASK_TOOL}
        return hidden | self.unsearched(subagent)

    def direct_name(
        self, name: str, graph_tools: Sequence[object], state: Mapping[str, object]
    ) -> str | None:
        """The tool code names as ``name`` that the agent's model call this turn offers it
        as its own tool call, and that it may call, or None: the graph's ``graph_tools``
        and the run's own, less what the call goes without."""
        withheld = self.withheld(state, None) | self.disabled | {_EVAL_TOOL}
        for tool in (*graph_tools, *self.offered):
            own = getattr(tool, "name", None)
            if own is not None and own not in withheld and name in {own, to_camel_case(own)}:
                return own
        return None

    async def connect(self) -> None:
        """Load the tools of the MCP servers the run connects to itself, once for the run.

        A person who has not granted a server's connection is asked to, and the call that
        connects waits on them.
        """
        if self._mcp is not None:
            return
        async with self._connecting:
            if self._mcp is not None:
                return
            self._mcp = await McpTools.load(
                self.catalog.mcp_servers,
                self._backend,
                taken=self.by_name.keys(),
            )
            self._offer(self._mcp)

    def subagent_tools(self, subagent: SubagentSpec) -> list[BaseTool]:
        """What ``subagent`` may call of the run's tools: all it is offered, or those it names."""
        if subagent.tools is None:
            return self.offered
        return [self.by_name[name] for name in subagent.tools if name in self.by_name]


class RunToolsets:
    """Each run's ``RunTools``, made from its catalog once, and again once a worker adopts its own."""

    def __init__(self, backend: OpenSweBackend, files: FileToolsMiddleware) -> None:
        self._backend = backend
        self._files = files
        self._runs = RunLocal[list[RunTools]](list)
        # ``search_tools`` and ``call_tool`` for the agent and each subagent, over each
        # run's tool set less what that caller is offered directly.
        self._searches: dict[str | None, RunToolSearch] = {}

    def get(self, run: Run | None = None) -> RunTools:
        run = run if run is not None else self._backend.run
        if run.catalog.needs_tool_specs:
            raise RuntimeError("The run has yet to read its tool specs")
        held = self._runs.get(run)
        if not held or held[0].catalog is not run.catalog:
            held[:] = [RunTools(run.catalog, self._backend, self._files, self._search(None))]
        return held[0]

    def named(self, name: str) -> BaseTool | None:
        """The run's own tool called ``name``; None for any other, or before the run has
        read its tool specs."""
        try:
            return self.get().by_name.get(name)
        except BackendCallError, RuntimeError:
            return None

    async def ready(self, state: Mapping[str, object] | None = None) -> RunTools:
        """The run's tools, once it has read their specs: a run picked up from its
        checkpoint in another process reads them here, past the hook that reads them."""
        run = self._backend.run
        await run.load_tool_specs(run_id(), state=state)
        return self.get(run)

    async def load(self, state: Mapping[str, object] | None = None) -> RunTools:
        """The run's tools once it has read their specs, with the tools of the MCP servers
        it connects to itself."""
        tools = await self.ready(state)
        await tools.connect()
        return tools

    def tool_search(self, subagent: str | None = None) -> ToolSearchMiddleware:
        """The graph's tool search for the agent, or for ``subagent``."""
        return self._search(subagent).middleware

    def _search(self, subagent: str | None) -> RunToolSearch:
        if subagent not in self._searches:
            self._searches[subagent] = RunToolSearch(
                self._backend, partial(self._listed, subagent=subagent)
            )
        return self._searches[subagent]

    async def _listed(self, state: Mapping[str, object], subagent: str | None) -> frozenset[str]:
        return (await self.ready(state)).listed(subagent)


class BackendTools:
    """The tools the run calls that its catalog leaves out, as the backend resolves them.

    Code mode resolves a name it has no tool for from the REPL's own thread, outside
    any run, so the tool it gets is the same for every run and finds its run when called;
    a call by name the run's tools don't have gets the same tool.
    """

    def __init__(self, backend: OpenSweBackend, toolsets: RunToolsets) -> None:
        self._backend = backend
        self._toolsets = toolsets
        self._tools: dict[str, BaseTool] = {}

    def tool(self, name: str) -> BaseTool:
        """The tool called as ``name``, whichever run calls it."""
        if name not in self._tools:
            self._tools[name] = backend_tool(
                name, self._backend, self.resolve, self.close_code_names, self.direct_name
            )
        return self._tools[name]

    def direct_name(self, name: str, runtime: ToolRuntime) -> str | None:
        """The tool the agent calls as ``name`` as its own tool call this turn, not from
        code, or None. Code mode runs in the agent alone, never in a subagent."""
        return self._toolsets.get().direct_name(name, runtime.tools, runtime.state)

    async def resolve(self, name: str) -> ToolSpec | None:
        """The tool the calling run calls as ``name``, caching only successful resolutions."""
        run = current_run()
        if not run.catalog.search_tools:
            return None
        spec = run.backend_tools.get(name)
        if spec is None and (spec := await resolve_tool(self._backend, name)) is not None:
            run.backend_tools[name] = spec
        return spec

    async def known(self, name: str) -> bool:
        """Whether the run's tool search already knows the tool called as ``name``."""
        index = await run_tool_index(self._backend)
        return index is not None and index.resolve(name) is not None

    async def close_code_names(self, name: str) -> list[str]:
        """The code names nearest ``name``, which resolves to no tool, that the calling run
        may call, read from its set here: the backend hears of no name the run did not call."""
        run = current_run()
        if not run.catalog.search_tools:
            return []
        index = await run_tool_index(self._backend)
        return [] if index is None else index.close_code_names(name, run.catalog.disabled)


class RunToolsMiddleware(AgentMiddleware):
    """Offer each model call the run's tools as the graph would, and run each call of one.

    The backend's tools act on its sandbox, so they stay offered even where MDA's
    filesystem middleware drops one it cannot back itself, such as ``execute``. Hidden
    tools still run when called by name, as in-process; the backend names the ones its
    middleware hides from each call. The run connects to its MCP servers before its
    first model call, or at a call of one of their tools that a resumed run makes first.
    ``subagent`` names the subagent this middleware serves; the agent itself otherwise.
    A call by a name the run's tools don't have goes to ``backend_tools``, for a tool
    the catalog leaves out.
    """

    trace_policy = MIDDLEWARE_TRACE_POLICY

    def __init__(
        self,
        toolsets: RunToolsets,
        *,
        subagent: str | None = None,
        backend_tools: BackendTools | None = None,
        after_load: Callable[[AgentState], Awaitable[dict[str, object] | None]] | None = None,
    ) -> None:
        self._toolsets = toolsets
        self._subagent = subagent
        self._backend_tools = backend_tools
        self._after_load = after_load
        # ``task`` and ``search_tools`` as each run describes them, by the description.
        self._described_tools = RunLocal[dict[tuple[int, str], BaseTool]](dict)
        self._turns = RunLocal[TurnOrder](TurnOrder)

    async def abefore_model(self, state: AgentState, runtime: Runtime) -> dict[str, object] | None:  # noqa: ARG002
        # In a node of its own: a person asked to grant a connection resumes this node
        # alone, not the model call, whose outer wrappers, such as summarization, would
        # do their work again.
        await self._toolsets.load(state)
        if self._after_load is None:
            return None
        return await self._after_load(state)

    async def awrap_model_call(self, request: ModelRequest, handler: ModelHandler) -> ModelResponse:
        tools = await self._toolsets.load(request.state)
        if self._subagent is None:
            own = tools.offered
        else:
            spec = tools.subagents.get(self._subagent)
            own = [] if spec is None else tools.subagent_tools(spec)
        hidden = tools.withheld(request.state, self._subagent)
        offered = [
            self._described(tool, tools)
            if isinstance(tool, BaseTool) and tool.name in {_TASK_TOOL, SEARCH_TOOLS}
            else tool
            for tool in request.tools
            if getattr(tool, "name", None) not in hidden
        ]
        names = {getattr(tool, "name", None) for tool in offered}
        missing = [tool for tool in own if tool.name not in names | hidden]
        return await handler(request.override(tools=[*offered, *missing]))

    def _described(self, tool: BaseTool, tools: RunTools) -> BaseTool:
        """``task`` describing the run's own subagents, or ``search_tools`` as the run's
        catalog describes it."""
        description = tool.description
        if tool.name == SEARCH_TOOLS:
            description = tools.catalog.search_tools_description or description
        else:
            for spec in tools.subagents.values():
                description = description.replace(subagent_description(spec.name), spec.description)
        if description == tool.description:
            return tool
        key = (id(tool), description)
        described = self._described_tools.get(current_run())
        if key not in described:
            described[key] = tool.model_copy(update={"description": description})
        return described[key]

    async def awrap_tool_call(
        self, request: ToolCallRequest, handler: ToolHandler
    ) -> ToolMessage | Command:
        tools = await self._toolsets.ready(request.state)
        if self._subagent is None and (requested := model_requested(request.state)) is not None:
            # A subagent's state holds no model choice, and a run resumed inside one has
            # not planned a call of its own since; its calls bill as the choice says.
            current_run().requested = requested
        return await self._turns.get(current_run()).run(
            request, lambda call: self._call(call, handler, tools), tools.runs_last
        )

    async def _dispatch_problem(self, request: ToolCallRequest, tools: RunTools) -> str | None:
        """Why ``call_tool`` cannot run the tool it names, where the run knows better than
        the tool search: one the caller calls directly, or an integration still listing."""
        named = request.tool_call["args"].get("name")
        if not isinstance(named, str):
            return None
        if named in tools.listed(self._subagent):
            return f"`{named}` is in your tool list: call it directly."
        if self._backend_tools is not None and tools.catalog.mcp_pending:
            try:
                await self._backend_tools.resolve(named)
            except McpToolsPendingError as exc:
                return str(exc)
        return None

    async def _late_dispatch(
        self, request: ToolCallRequest, tools: RunTools
    ) -> ToolCallRequest | str | None:
        """``call_tool`` of an integration tool that finished listing after the run's last
        model call, as a call of that tool: the tool search only knew the tools listed then.
        A call that leaves out an argument the tool requires gets why instead; the backend
        checks the rest but not these."""
        if self._backend_tools is None or not tools.catalog.mcp_pending:
            return None
        named = request.tool_call["args"].get("name")
        arguments = request.tool_call["args"].get("arguments") or {}
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                return None
        if not isinstance(named, str) or not isinstance(arguments, dict):
            return None
        # The tool search checked the call of any tool it knew.
        if await self._backend_tools.known(named):
            return None
        spec = await self._backend_tools.resolve(named)
        if spec is None:
            return None
        required = spec.parameters.get("required")
        missing = [
            key
            for key in (required if isinstance(required, list) else ())
            if isinstance(key, str) and key not in arguments
        ]
        if missing:
            return f"Missing required argument(s) for {named}: {', '.join(missing)}."
        call = ToolCall(name=named, args=arguments, id=request.tool_call["id"], type="tool_call")
        return request.override(tool_call=call, tool=self._backend_tools.tool(named))

    async def _call(
        self, request: ToolCallRequest, handler: ToolHandler, tools: RunTools
    ) -> ToolMessage | Command:
        name = request.tool_call["name"]
        if name == DISPATCH_TOOL_NAME and (problem := await self._dispatch_problem(request, tools)):
            return ToolMessage(
                content=f"Error: {problem}",
                tool_call_id=request.tool_call["id"],
                name=name,
                status="error",
            )
        late = await self._late_dispatch(request, tools) if name == DISPATCH_TOOL_NAME else None
        if isinstance(late, str):
            return ToolMessage(
                content=f"Error: {late}",
                tool_call_id=request.tool_call["id"],
                name=name,
                status="error",
            )
        if late is not None:
            result = await self._call(late, handler, tools)
            if isinstance(result, ToolMessage):
                return result.model_copy(update={"name": DISPATCH_TOOL_NAME})
            return result
        # Subagents have no `eval`, so they call the run's tools directly in either mode.
        code_arm = tools.catalog.tool_mode == "code" and self._subagent is None
        wrong_mode = (tools.catalog.tool_mode == "traditional" and name == _EVAL_TOOL) or (
            code_arm
            and name not in tools.catalog.also_from_code
            and (name in tools.catalog.code_only or name in {t.name for t in tools.from_code})
        )
        if name in tools.disabled or wrong_mode:
            return ToolMessage(
                content=f"Error: call `{name}` through the assigned tool interface in this run."
                if wrong_mode
                else f"Error: `{name}` is not available in this run.",
                tool_call_id=request.tool_call["id"],
                name=name,
                status="error",
            )
        if request.tool is None:
            tool = tools.by_name.get(name)
            if tool is None and tools.catalog.mcp_servers:
                # A resumed run's call of an MCP server's tool, before any model call.
                tool = (await self._toolsets.load(request.state)).by_name.get(name)
            # Only a name the backend knows: any other gets the tool node's own answer
            # for a tool that is not there, which the run recovers from.
            if tool is None and self._backend_tools is not None and tools.catalog.search_tools:
                try:
                    spec = await self._backend_tools.resolve(name)
                except McpToolsPendingError as exc:
                    return ToolMessage(
                        content=str(exc),
                        tool_call_id=request.tool_call["id"],
                        name=name,
                        status="error",
                    )
                if spec is not None:
                    if code_arm and spec.code_name is not None:
                        return ToolMessage(
                            content=f"Error: call `{name}` from `eval` in this run.",
                            tool_call_id=request.tool_call["id"],
                            name=name,
                            status="error",
                        )
                    tool = self._backend_tools.tool(name)
            if tool is not None:
                request = request.override(tool=tool)
        return await handler(request)


class RunSubagentMiddleware(AgentMiddleware):
    """Give subagent ``name`` the system prompt and model the run's catalog gives it."""

    trace_policy = MIDDLEWARE_TRACE_POLICY

    def __init__(self, toolsets: RunToolsets, name: str) -> None:
        self._toolsets = toolsets
        self._name = name

    async def awrap_model_call(self, request: ModelRequest, handler: ModelHandler) -> ModelResponse:
        tools = await self._toolsets.ready(request.state)
        spec = tools.subagents.get(self._name)
        if spec is not None and request.system_message is not None:
            text = request.system_message.text.replace(
                subagent_prompt(self._name), spec.system_prompt
            )
            request = request.override(system_message=SystemMessage(content=text))
        if (model := tools.subagent_model_for(current_run())) is not None:
            request = request.override(model=model)
        return await RUN_GATEWAY.call(request, handler, run=current_run())


def _brief_listing(tools: Sequence[BaseTool]) -> str:
    """``tools`` as the listing names them: a line each on what it does, then how to call one."""
    if not tools:
        return ""
    lines = "\n".join(f"- `tools.{to_camel_case(tool.name)}`: {_purpose(tool)}" for tool in tools)
    return (
        "\n\nAlso on `tools`, listed here by what each does without its signature. Before "
        "calling one, get its parameters with `await tools.searchTools({ query: "
        '"<name>" })`: searching a tool\'s exact name returns its full description and '
        "JSON parameter schema first.\n\n"
        f"{lines}"
    )


def _purpose(tool: BaseTool) -> str:
    """The first sentence of ``tool``'s description, cut to ``_PURPOSE_CHARS``."""
    line = (tool.description or "").strip().split("\n", 1)[0]
    sentence = line.split(". ", 1)[0].removesuffix(".")
    if len(sentence) <= _PURPOSE_CHARS:
        return sentence
    return f"{sentence[: _PURPOSE_CHARS - 1].rstrip()}…"


@dataclass
class _CodeToolsListing:
    tools: tuple[BaseTool, ...] = ()
    # The API reference the interpreter appends to its prompt, and the message listing it.
    reference: str = ""
    text: str = ""


class RunCodeInterpreter(CodeInterpreterMiddleware):
    """Code mode over the run's tools: the graph's own it names, and those the run offers from code.

    ``active`` says whether a run has code mode at all; one without it is offered no
    ``eval`` and pays nothing for the interpreter. With ``listed_in_messages`` the tools
    code mode calls are listed in a message added whenever they change, not in the system
    prompt: they differ from person to person and from run to run, and a changed system
    prompt misses the provider's cache for everything after it.
    """

    trace_policy = MIDDLEWARE_TRACE_POLICY

    def __init__(
        self,
        toolsets: RunToolsets,
        *,
        named: Sequence[str | BaseTool] = (),
        active: Callable[[RunTools], bool] = lambda _tools: True,
        subagents: bool = True,
        mode: PersistenceMode | None = None,
        backend_tools: BackendTools | None = None,
        listed_in_messages: bool = False,
    ) -> None:
        self._toolsets = toolsets
        self._named = list(named)
        self._active = active
        self._listed_in_messages = listed_in_messages
        self._listings = RunLocal(_CodeToolsListing)
        self._tools_by_slot = RunLocal[dict[str, tuple[BaseTool, ...]]](dict)
        super().__init__(
            ptc=[],
            subagents=subagents,
            mode=mode,
            max_result_chars=EVAL_MAX_RESULT_CHARS,
            resolve_tool=None if backend_tools is None else backend_tools.tool,
        )

    @property
    def _ptc(self) -> list[str | BaseTool]:
        try:
            # Read only once a hook made sure the run has its tool specs.
            tools = self._toolsets.get()
        except BackendCallError, RuntimeError:
            # Outside a run, such as at build: only the graph's own.
            return list(self._named)
        return [*self._named, *tools.from_code]

    @_ptc.setter
    def _ptc(self, _ptc: object) -> None:
        """The interpreter sets its tools once; these are each run's."""

    @property
    def _ptc_tools_by_slot(self) -> dict[str, tuple[BaseTool, ...]]:
        """Each slot's code tools, kept by the run so a run that dies before ``after_agent`` frees them.

        They hold the run's MCP tools and backend client, and every run evals on a slot of its
        own, so a cache on the shared middleware would keep a failed run's until the process ends.
        """
        try:
            return self._tools_by_slot.get(current_run())
        except BackendCallError, RuntimeError:
            # Outside a run nothing evals, so there is nothing to keep.
            return {}

    @_ptc_tools_by_slot.setter
    def _ptc_tools_by_slot(self, _cache: object) -> None:
        """The interpreter keeps one cache for every run; each run keeps its own."""

    async def _runs_code(self, state: Mapping[str, object] | None = None) -> bool:
        return self._active(await self._toolsets.ready(state))

    async def abefore_agent(self, state: REPLState, runtime: Runtime) -> dict[str, object] | None:
        if not await self._runs_code(state):
            return None
        update = self._slot_update_for_runtime()
        # Each run evals on a slot of its own. QuickJS keeps a bounded number of warm slots
        # per process and closes the oldest past that, so a finished run's is never closed here.
        prepared: REPLState = {**state, "_quickjs_slot_id": update["_quickjs_slot_id"]}
        restored = await super().abefore_agent(prepared, runtime)
        return {**update, **(restored or {})} or None

    async def listing_before_model(self, state: REPLState) -> dict[str, object] | None:
        if not self._listed_in_messages or not await self._runs_code(state):
            return None
        listing = self._listing().text
        if not listing or listing == latest_with_id(visible_messages(state), _CODE_TOOLS):
            return None
        return {"messages": [self._listing_message(listing)]}

    @staticmethod
    def _listing_message(listing: str) -> HumanMessage:
        return harness_message(
            listing,
            message_id=f"{_CODE_TOOLS}{uuid.uuid4()}",
            source="code_tools",
            provenance=_CODE_TOOLS_CONTEXT,
        )

    def _model_messages(self, messages: list[AnyMessage], listing: str) -> list[AnyMessage]:
        """Pin the current reference after a summary, otherwise keep it in place."""
        projected: list[AnyMessage] = []
        current: AnyMessage | None = None
        position = 0
        for message in messages:
            message_id = message.id or ""
            if (
                message_id.startswith("run-guidance:")
                and Provenance.of(message) == _CODE_TOOLS_CONTEXT
            ):
                continue
            if message_id.startswith(_CODE_TOOLS):
                current = message
                position = len(projected)
            else:
                projected.append(message)
        if not listing:
            return projected
        if current is None or current.text != listing:
            current = self._listing_message(listing)
            position = len(projected)
        if projected and projected[0].additional_kwargs.get("lc_source") == "summarization":
            position = 1
        projected.insert(position, current)
        return projected

    def _listing(self) -> _CodeToolsListing:
        """The tools code mode calls, as the message that lists them."""
        exposed = tuple(filter_tools_for_ptc([], self._ptc, self_tool_name=self._tool_name))
        cached = self._listings.get(current_run())
        if len(cached.tools) == len(exposed) and all(
            previous is tool for previous, tool in zip(cached.tools, exposed, strict=True)
        ):
            return cached
        # The original order is needed to strip the interpreter's inline reference. Only
        # the separate message is alphabetical, after duplicates have been resolved.
        reference = render_ptc_prompt(exposed, tool_name=self._tool_name)
        ordered = tuple(sorted(exposed, key=lambda tool: tool.name))
        briefly = self._listed_briefly(ordered)
        listed = (
            render_ptc_prompt(
                [tool for tool in ordered if tool.name not in briefly], tool_name=self._tool_name
            )
            + _brief_listing([tool for tool in ordered if tool.name in briefly])
            if briefly or ordered != exposed
            else reference
        )
        body = listed.strip().replace("]]>", "]]]]><![CDATA[>")
        text = (
            f'<dynamic-context kind="run" id="code-tools"><![CDATA[\n{body}\n]]></dynamic-context>'
            if body
            else ""
        )
        cached.tools, cached.reference, cached.text = exposed, reference, text
        return cached

    def _listed_briefly(self, exposed: Sequence[BaseTool]) -> frozenset[str]:
        """The tools of ``exposed`` the listing names without their signatures: those of
        ``_LISTED_BRIEFLY`` that code can find with ``search_tools``, which searches the
        backend's set, so the run's catalog operations, never the graph's or MCP tools."""
        if not any(tool.name == SEARCH_TOOLS for tool in exposed):
            return frozenset()
        try:
            catalog = self._toolsets.get().catalog
        except BackendCallError, RuntimeError:
            return frozenset()
        if not catalog.search_tools:
            return frozenset()
        searchable = {spec.name for spec in catalog.operations if spec.code_name is not None}
        return frozenset(
            tool.name
            for tool in exposed
            if tool.name in _LISTED_BRIEFLY and tool.name in searchable
        )

    async def awrap_model_call(self, request: ModelRequest, handler: ModelHandler) -> ModelResponse:
        if not await self._runs_code(request.state):
            tools = [tool for tool in request.tools if getattr(tool, "name", None) != _EVAL_TOOL]
            messages = (
                self._model_messages(request.messages, "")
                if self._listed_in_messages
                else request.messages
            )
            return await handler(request.override(tools=tools, messages=messages))
        if not self._listed_in_messages:
            return await super().awrap_model_call(request, handler)
        prompt = self._prepare_for_call(request)
        listing = self._listing()
        if listing.reference:
            prompt = prompt.removesuffix(listing.reference).replace(
                "documented in the API reference below.",
                'listed in the `<dynamic-context kind="run" id="code-tools">` message.',
            )
        return await handler(
            request.override(
                system_message=self._extend(request.system_message, prompt),
                messages=self._model_messages(request.messages, listing.text),
            )
        )

    async def aafter_agent(self, state: REPLState, runtime: Runtime) -> dict[str, object] | None:
        if not await self._runs_code(state):
            return None
        return await super().aafter_agent(state, runtime)


class RunModelCallLimit(ModelCallLimitMiddleware):
    """End a run at its catalog's limit on model calls, or at ``default`` for a catalog without one."""

    trace_policy = MIDDLEWARE_TRACE_POLICY

    def __init__(self, backend: OpenSweBackend, default: int) -> None:
        self._run_backend = backend
        self._default = default
        super().__init__(run_limit=default, exit_behavior="end")

    @property
    def run_limit(self) -> int:
        try:
            limit = self._run_backend.run.catalog.model_call_limit
        except BackendCallError, RuntimeError:
            return self._default
        return self._default if limit is None else limit

    @run_limit.setter
    def run_limit(self, _limit: int | None) -> None:
        """The middleware sets its limit once; this is each run's."""
