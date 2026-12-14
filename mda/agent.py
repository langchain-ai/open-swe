"""Open SWE's graphs as one Managed Deep Agent.

Open SWE dispatch names the graph a run plays (``agent``, ``reviewer`` or
``review-scout``) in its context. The model loop, its checkpoints and every tool call
run here. The Open SWE backend holds every credential and plans the run: the catalog
it works out as it starts the run names the run's operations, subagents, models,
sandbox and the rules of its loop. This runtime's own middleware runs the loop
around each model call as those rules say (``rt.loop``), asking the backend only for
what needs its data or credentials. The file and shell tools are this runtime's own,
in the thread's sandbox, which every run has, but on the paths the backend serves
(``rt.file_tools``). The run token in the context authenticates every call.

None of that is built into the graph but the run's models. Each graph is built once
per process from what is the same for every run that plays it on the same models
(``GraphInputs``) and shared by every such run, thread and person, and by every read
of a thread's state. A run reads its catalog when it starts, and its tools and
middleware read it per call from the run in progress (``rt.backend.current_run``):
the operations each model call is offered and each tool call runs (``rt.run_tools``),
the model a call is routed to, the sandbox (``rt.managed_sandbox``), the skills and the
loop.

The same agent runs as the async ``general-purpose`` subagent, the graph
``open-swe--general-purpose``, for the task workers a coordinator launches with
``start_async_task``. A worker is an Open SWE thread of its own: it starts with a
worker grant, adopts its own run token, and runs this agent's middleware as it.
"""

from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Final, Self, cast

from deepagents.backends import CompositeBackend, FilesystemBackend
from deepagents.backends.protocol import BackendProtocol
from langchain.agents.middleware import AgentMiddleware, configure_trace_policy
from langchain_core.language_models import BaseChatModel
from managed_deepagents import (
    DeepAgentDefinition,
    ManagedServerRuntime,
    cached_agent,
    define_deep_agent,
)
from managed_deepagents.sandbox import SandboxDefinition
from pydantic import BaseModel, ConfigDict
from rt.backend import OpenSweBackend, RunContext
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
    with_summary_failures,
)
from rt.model_calls import OutputLimitContinuationMiddleware, model_call_guards
from rt.models import build_model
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
from rt.skills import HubSkillRoute, RunSkillRepos, RunSkillsMiddleware
from rt.slack_move import SlackMoveMiddleware
from rt.task_errors import TaskErrorMiddleware
from rt.tracing import (
    MIDDLEWARE_TRACE_POLICY,
    RootAgentTraceMiddleware,
    keep_span_bookkeeping_on_the_loop,
    trace_run_in,
)
from runtime_api.catalog import Catalog, ModelSpec
from runtime_api.models import DEFAULT_ANTHROPIC_MODEL

if TYPE_CHECKING:
    from langchain.agents.middleware.types import AgentState
    from langchain_quickjs.middleware import REPLState
    from langgraph.runtime import Runtime
    from managed_deepagents.define_deep_agent import ManagedAsyncSubAgent, ManagedSubAgent

# Middleware that sets no trace policy of its own, such as the SDK's channel middleware,
# would otherwise trace every model request's full payload on each wrapper span.
configure_trace_policy(MIDDLEWARE_TRACE_POLICY)
keep_span_bookkeeping_on_the_loop()

# What a graph built for no run's models, such as a read's, is declared with.
_DEFAULT_MODEL: Final = DEFAULT_ANTHROPIC_MODEL
# The in-process graphs' cap on model calls per run, for a catalog that sets none.
_MODEL_CALL_LIMIT: Final = 5_000
# A worker's system prompt starts as this agent's; each run's follows it.
_INSTRUCTIONS: Final = Path(__file__).with_name("instructions.md").read_text()
_WORKER_DESCRIPTION: Final = (
    "A Robin task worker: a full agent of its own, sharing this thread's sandbox, "
    "that works on one assignment in the background and reports back as a task message."
)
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


class GraphInputs(BaseModel):
    """What a graph is built from: the graph a run plays, its models, and where its
    workers report.

    They are the same for every run of the deployment that plays the graph on the same
    models, so MDA builds each graph once per process and shares it. Every graph has
    a persisted state schema covered by the reviewer's graph for thread reads.
    """

    model_config = ConfigDict(frozen=True)

    graph: Graph = "agent"
    # Where the Agent Server reports a launched worker's run ending.
    worker_webhook: str | None = None
    # The models the agent and its subagent are built with. What deepagents does with
    # the graph's own model, such as summarizing a long conversation, then uses the
    # run's model and credentials; routing may still send a call to another model.
    model: ModelSpec | None = None
    subagent_model: ModelSpec | None = None

    @classmethod
    def of(cls, graph: Graph, catalog: Catalog) -> Self:
        models = catalog.models
        if models is None:
            return cls(graph=graph, worker_webhook=catalog.worker_webhook)
        return cls(
            graph=graph,
            worker_webhook=catalog.worker_webhook,
            model=models.model,
            subagent_model=models.subagent_model,
        )

    def agent_model(self) -> BaseChatModel | str:
        return self._built(self.model)

    def sync_subagent_model(self) -> BaseChatModel | str:
        return self._built(self.subagent_model)

    def _built(self, spec: ModelSpec | None) -> BaseChatModel | str:
        return _DEFAULT_MODEL if spec is None else with_summary_failures(build_model(spec))


def _inputs(runtime: ManagedServerRuntime) -> GraphInputs:
    execution = runtime.execution_runtime
    if execution is None:
        # A read: through the reviewer's graph, which has every graph's persisted state.
        return GraphInputs(graph="reviewer")
    context = RunContext.model_validate(execution.context or {})
    trace_run_in(context.trace_project)
    return GraphInputs.of(context.graph, context.run().planned)


@dataclass(frozen=True)
class _Parts:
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
def _parts(graph: Graph) -> _Parts:
    timing = FactoryTiming()
    # Called as the run in progress: the graph serves every run.
    backend = OpenSweBackend()
    files = FileToolsMiddleware(
        backend,
        EXECUTE_TIMEOUT_SECONDS,
    )
    toolsets = RunToolsets(backend, files)
    # What the run calls that its catalog leaves out, as the backend names it.
    backend_tools = BackendTools(backend)
    skill_repos = RunSkillRepos(backend)
    org_skills = HubSkillRoute(skill_repos, personal=False)
    my_skills = HubSkillRoute(skill_repos, personal=True)
    routes: dict[str, BackendProtocol] = {
        "/organization-skills/": org_skills,
        "/my-skills/": my_skills,
    }
    skill_files = CompositeBackend(
        default=FilesystemBackend(root_dir=str(Path(__file__).resolve().parent), virtual_mode=True),
        routes=routes,
    )
    skills = RunSkillsMiddleware(skill_files)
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
            *([browser(backend)] if (browser := _BROWSERS.get(graph)) else []),
            # The system prompt in the order of how many runs share each part, for the
            # provider's prompt cache (``rt.run_prompt``).
            RunPromptMiddleware(),
            RunSkillsMiddleware(skill_files, thread_prompt=True),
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
    return _Parts(
        subagents=subagents,
        middleware=middleware,
        worker_middleware=[*middleware, AsyncWorkerLaunchMiddleware(backend)],
        sandbox=declared_sandbox(),
        routes=routes,
    )


# MDA builds this once per distinct inputs, from them alone, and shares its graph.
# `mda build` reads the agent's name without running it, so its body stays
# assignments and one `return define_deep_agent(...)`.
@cached_agent(keyed_by=_inputs)
def agent(inputs: GraphInputs) -> DeepAgentDefinition:
    parts = _parts(inputs.graph)
    sync_subagents: list[ManagedSubAgent] = parts.sync_subagents(inputs.sync_subagent_model())
    worker: ManagedAsyncSubAgent = {
        # MDA's build reads `name` and `async` as literals after any spread.
        **({"webhook": inputs.worker_webhook} if inputs.worker_webhook else {}),
        "name": "general-purpose",
        "description": _WORKER_DESCRIPTION,
        "system_prompt": _INSTRUCTIONS,
        "middleware": parts.middleware,
        "async": True,
        # The backend settles a worker's runs from their webhooks and wakes the coordinator
        # itself, so deepagents must not wake it as well.
        "notify_parent": False,
    }
    return define_deep_agent(
        name="open-swe",
        model=inputs.agent_model(),
        context_schema=RunContext,
        routes=parts.routes,
        # The thread's sandbox, for the file and shell tools run in it and for MDA's own use
        # of it, such as the browser's screenshots; the backend's operations work in the
        # same sandbox. Which sandbox a run has, and its options, are the run's catalog's; a
        # worker, MDA's async subagent of its coordinator, shares the coordinator's sandbox.
        sandbox=parts.sandbox,
        # `mda build` reads `worker`'s literal name to build its graph.
        subagents=[*sync_subagents, worker],
        middleware=parts.worker_middleware,
    )
