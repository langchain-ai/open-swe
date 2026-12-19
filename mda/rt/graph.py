"""The middleware and subagents of Robin's graphs, built once per process and shared by every run.

Each deployment root that plays these graphs declares its own agent around them: Robin's
hosted deployment (``agent.py``) and a deployment with no Robin backend, which serves the
backend's calls in its own process (``rt.backend.InProcessBackend``).
"""

from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Final, cast

from deepagents.backends import CompositeBackend, FilesystemBackend
from deepagents.backends.protocol import BackendProtocol
from langchain.agents.middleware import AgentMiddleware
from langchain_core.language_models import BaseChatModel
from managed_deepagents.sandbox import SandboxDefinition

from rt.backend import OpenSweBackend
from rt.browser import AgentBrowserMiddleware, ReportedBrowserMiddleware, ReviewBrowserMiddleware
from rt.context_window import RoutedWindowMiddleware
from rt.factory_timing import FactoryTiming
from rt.file_tools import FILE_TOOLS, FileToolsMiddleware
from rt.gateway import RUN_GATEWAY
from rt.kinds import Graph
from rt.managed_sandbox import (
    EXECUTE_TIMEOUT_SECONDS,
    ManagedSandboxMiddleware,
    booted_sandbox,
    declared_sandbox,
    opened_sandbox,
)
from rt.message_times import FoldedMessageTimesMiddleware
from rt.middleware import (
    AsyncWorkerLaunchMiddleware,
    BackendRunMiddleware,
    DescribedToolsMiddleware,
    ReportRepliesMiddleware,
    RuntimeToolsMiddleware,
)
from rt.model_calls import OutputLimitContinuationMiddleware, model_call_guards
from rt.run_prompt import RunPromptMiddleware
from rt.run_tools import (
    BackendTools,
    RunCodeInterpreter,
    RunModelCallLimit,
    RunSubagentMiddleware,
    RunToolsets,
    RunToolsMiddleware,
    subagent_description,
    subagent_prompt,
)
from rt.skills import SKILL_ROUTES, HubSkillRoute, RunSkillRepos, RunSkillsMiddleware
from rt.slack_move import SlackMoveMiddleware
from rt.task_errors import TaskErrorMiddleware
from rt.tracing import RootAgentTraceMiddleware

if TYPE_CHECKING:
    from langchain.agents.middleware.types import AgentState
    from langchain_quickjs.middleware import REPLState
    from langgraph.runtime import Runtime
    from managed_deepagents.define_deep_agent import ManagedSubAgent

# The in-process graphs' cap on model calls per run, for a catalog that sets none.
_MODEL_CALL_LIMIT: Final = 5_000
# The subagent each graph delegates to with ``task``; its description, prompt and
# tools are each run's.
_SUBAGENTS: Final[dict[Graph, str]] = {
    "agent": "general-purpose",
    "reviewer": "reviewer",
    "review-scout": "general-purpose",
}
# A LangSmith browser per thread the dashboard shows, for the graphs that browse; the
# deployment's workspace needs the LangSmith browser beta.
_BROWSERS: Final[dict[Graph, type[ReportedBrowserMiddleware]]] = {
    "agent": AgentBrowserMiddleware,
    "reviewer": ReviewBrowserMiddleware,
}
# Callable from the reviewer's code mode, so large results can be filtered or written
# to files without passing through the model. ``publish_review`` stays out: only a
# direct call waits for the other calls of its turn (``rt.turn_order``).
_REVIEWER_PTC_TOOLS: Final = (
    "read_file",
    "write_file",
    "fetch_url",
    "http_request",
    "list_findings",
    "add_finding",
    "update_finding",
    "resolve_finding_thread",
    "reply_to_finding_thread",
)


@dataclass(frozen=True)
class Parts:
    """A graph's subagents and middleware, built once and shared by every run."""

    subagents: list[ManagedSubAgent]
    middleware: list[AgentMiddleware]
    worker_middleware: list[AgentMiddleware]
    sandbox: SandboxDefinition
    routes: dict[str, BackendProtocol]

    def sync_subagents(self, model: BaseChatModel | str) -> list[ManagedSubAgent]:
        """The graph's sync subagents, built with ``model``."""
        return [{**subagent, "model": model} for subagent in self.subagents]


def _code_mode(
    graph: Graph, toolsets: RunToolsets, files: FileToolsMiddleware, backend_tools: BackendTools
) -> RunCodeInterpreter:
    """The graph's code mode, with every tool the run offers from code callable from it:
    those its catalog lists, and those ``search_tools`` finds on the backend."""
    if graph == "reviewer":
        return RunCodeInterpreter(
            toolsets,
            named=[
                *(name for name in _REVIEWER_PTC_TOOLS if name not in FILE_TOOLS),
                *files.code_tools(_REVIEWER_PTC_TOOLS),
            ],
        )
    # As the in-process agent's code mode: state per turn, subagents through `task`,
    # for a run that offers tools from code.
    return RunCodeInterpreter(
        toolsets,
        # Also for a run whose catalog leaves tools out: code mode calls those.
        active=lambda tools: (
            tools.catalog.tool_mode != "traditional"
            and (bool(tools.from_code) or tools.catalog.search_tools)
        ),
        subagents=False,
        mode="turn",
        backend_tools=backend_tools,
        listed_in_messages=True,
    )


@cache
def build_parts(
    graph: Graph, skills_root: Path, *, browse: bool = True, hub_skills: bool = True
) -> Parts:
    """``graph``'s parts, whose ``/skills/`` are ``skills_root``'s, which mount the run's
    Hub skills only if ``hub_skills`` and offer MDA's browser only if ``browse``."""
    timing = FactoryTiming()
    # Called as the run in progress: the graph serves every run.
    backend = OpenSweBackend()
    files = FileToolsMiddleware(
        backend,
        EXECUTE_TIMEOUT_SECONDS,
    )
    toolsets = RunToolsets(backend, files)
    # What the run calls that its catalog leaves out, as the backend names it.
    backend_tools = BackendTools(backend, toolsets)
    skill_repos = RunSkillRepos(backend)
    org_skills = HubSkillRoute(skill_repos, personal=False)
    my_skills = HubSkillRoute(skill_repos, personal=True)
    routes: dict[str, BackendProtocol] = {
        "/organization-skills/": org_skills,
        "/my-skills/": my_skills,
    }
    if not hub_skills:
        routes.clear()
    sources = SKILL_ROUTES if hub_skills else ("/skills/",)
    skill_files = CompositeBackend(
        default=FilesystemBackend(root_dir=str(skills_root), virtual_mode=True),
        routes=routes,
    )
    skills = RunSkillsMiddleware(skill_files, sources=sources)
    managed_sandbox = ManagedSandboxMiddleware(toolsets.named)
    message_times = FoldedMessageTimesMiddleware()
    # Every message carries when it was sent, and the backend's usage sees every reply
    # and every tool call.
    reports: list[AgentMiddleware] = [
        message_times,
        ReportRepliesMiddleware(backend),
        RuntimeToolsMiddleware(backend, FILE_TOOLS),
    ]
    subagent = _SUBAGENTS[graph]
    subagents: list[ManagedSubAgent] = [
        {
            "name": subagent,
            "description": subagent_description(subagent),
            "system_prompt": subagent_prompt(subagent),
            "tools": [],
            "middleware": cast(
                list[AgentMiddleware],
                [
                    *reports,
                    skills,
                    files,
                    managed_sandbox,
                    RunToolsMiddleware(
                        toolsets, subagent=subagent, after_load=message_times.stamp_before_model
                    ),
                    toolsets.tool_search(subagent),
                    RunSubagentMiddleware(toolsets, subagent),
                    *model_call_guards(subagent=True),
                ],
            ),
        }
    ]
    slack_move = SlackMoveMiddleware(backend)
    code_mode = _code_mode(graph, toolsets, files, backend_tools)

    async def refresh_checkouts(state: object, _runtime: object) -> dict[str, object] | None:
        return await files.checkout_refresh_before_model(cast("AgentState", state))

    async def list_and_stamp(state: AgentState) -> dict[str, object] | None:
        listed = await code_mode.listing_before_model(cast("REPLState", state))
        listed_messages = listed.get("messages") if isinstance(listed, dict) else None
        if isinstance(listed_messages, list):
            message_times.stamp(listed_messages)
        stamped = await message_times.stamp_before_model(state)
        if listed is None:
            return stamped
        if stamped is None:
            return listed
        stamped_messages = stamped.get("messages")
        merged = dict(listed)
        merged["messages"] = [
            *(stamped_messages if isinstance(stamped_messages, list) else []),
            *(listed_messages if isinstance(listed_messages, list) else []),
        ]
        return merged

    async def breakout_and_stamp(state: object, runtime: object) -> dict[str, object] | None:
        result = await slack_move.breakout_before_model(
            cast("AgentState", state), cast("Runtime", runtime)
        )
        if result is None:
            return None
        stamped = await message_times.stamp_before_model(cast("AgentState", state))
        if stamped is None:
            return result
        stamped_messages = stamped.get("messages")
        reply_messages = result.get("messages")
        merged = dict(result)
        merged["messages"] = [
            *(stamped_messages if isinstance(stamped_messages, list) else []),
            *(reply_messages if isinstance(reply_messages, list) else []),
        ]
        return merged

    # This agent's own, as the agent a worker is; deepagents passes no middleware down.
    # Middleware types are invariant in the state they extend; the agent merges them all.
    middleware = cast(
        list[AgentMiddleware],
        [
            BackendRunMiddleware(
                backend,
                opened_sandbox,
                booted_sandbox,
                read_ahead=[RUN_GATEWAY.read_ahead, org_skills.read_ahead, my_skills.read_ahead],
                pre_model=[refresh_checkouts, breakout_and_stamp],
            ),
            managed_sandbox,
            *reports,
            files,
            TaskErrorMiddleware(),
            # A Slack conversation's move goes through MDA, before the backend's tool would.
            slack_move,
            RunToolsMiddleware(toolsets, backend_tools=backend_tools, after_load=list_and_stamp),
            code_mode,
            # Inside the run's tools, so it sees the tools each call offers; a call through
            # `call_tool` is stored, reported and run as the tool it names.
            toolsets.tool_search(),
            DescribedToolsMiddleware(backend),
            *([browser(backend)] if browse and (browser := _BROWSERS.get(graph)) else []),
            # The system prompt in the order of how many runs share each part, for the
            # provider's prompt cache (``rt.run_prompt``).
            RunPromptMiddleware(),
            RunSkillsMiddleware(skill_files, sources=sources, thread_prompt=True),
            OutputLimitContinuationMiddleware(),
            RunModelCallLimit(backend, _MODEL_CALL_LIMIT),
            *model_call_guards(),
            RoutedWindowMiddleware(),
            # Innermost, so only the agent's own model calls are its thread's main conversation.
            RootAgentTraceMiddleware(lambda: backend.run.catalog.trace_metadata),
        ],
    )
    timing.lap("middleware")
    timing.log(graph_name=graph, subagents=len(subagents) + 1, middleware=len(middleware))
    return Parts(
        subagents=subagents,
        middleware=middleware,
        worker_middleware=[*middleware, AsyncWorkerLaunchMiddleware(backend)],
        sandbox=declared_sandbox(),
        routes=routes,
    )
