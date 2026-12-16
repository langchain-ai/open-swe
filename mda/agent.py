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

from pathlib import Path
from typing import TYPE_CHECKING, Final, Self

from langchain.agents.middleware import configure_trace_policy
from langchain_core.language_models import BaseChatModel
from managed_deepagents import (
    DeepAgentDefinition,
    ManagedServerRuntime,
    cached_agent,
    define_deep_agent,
)
from pydantic import BaseModel, ConfigDict
from rt.backend import RunContext
from rt.graph import Parts, build_parts
from rt.kinds import Graph
from rt.middleware import with_summary_failures
from rt.models import build_model
from rt.tracing import (
    MIDDLEWARE_TRACE_POLICY,
    keep_span_bookkeeping_on_the_loop,
    trace_run_in,
)
from runtime_api.catalog import Catalog, ModelSpec
from runtime_api.model_errors import set_model_failure_replies
from runtime_api.models import DEFAULT_ANTHROPIC_MODEL

if TYPE_CHECKING:
    from managed_deepagents.define_deep_agent import ManagedAsyncSubAgent, ManagedSubAgent

# Middleware that sets no trace policy of its own, such as the SDK's channel middleware,
# would otherwise trace every model request's full payload on each wrapper span.
configure_trace_policy(MIDDLEWARE_TRACE_POLICY)
set_model_failure_replies(
    {
        "agent_credential_rejected": (
            "The model gateway did not accept your LangSmith login. Sign in to Robin again."
        ),
        "credential_rejected": (
            "The model gateway could not validate the credentials for this model. "
            "Ask a LangSmith workspace admin to check the workspace's provider API key "
            "and gateway credentials. If your LangSmith login expired, sign in to Robin again."
        ),
    }
)
keep_span_bookkeeping_on_the_loop()

# What a graph built for no run's models, such as a read's, is declared with.
_DEFAULT_MODEL: Final = DEFAULT_ANTHROPIC_MODEL
# A worker's system prompt starts as this agent's; each run's follows it.
_INSTRUCTIONS: Final = Path(__file__).with_name("instructions.md").read_text()
_WORKER_DESCRIPTION: Final = (
    "A Robin task worker: a full agent of its own, sharing this thread's sandbox, "
    "that works on one assignment in the background and reports back as a task message."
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


def _parts(graph: Graph) -> Parts:
    return build_parts(graph, Path(__file__).resolve().parent)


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
