"""Robin's coding agent, deployed on its own: Slack's messages start its runs and it
answers them in their threads.

It is Robin's graph (``rt.graph``), the same middleware and tools as Robin's hosted
agent. What Robin's backend would answer it, this deployment answers in its own
process (``standalone.backend``): no Robin server, port or database stands behind it.
"""

from pathlib import Path
from typing import Final

from langchain.agents.middleware import configure_trace_policy
from managed_deepagents import (
    DeepAgentDefinition,
    ManagedServerRuntime,
    cached_agent,
    define_deep_agent,
)
from rt.backend import OpenSweBackend, RunContext
from rt.graph import build_parts
from rt.middleware import with_summary_failures
from rt.models import build_model
from rt.tracing import MIDDLEWARE_TRACE_POLICY, keep_span_bookkeeping_on_the_loop
from runtime_api.catalog import RunModels
from runtime_api.model_errors import set_model_failure_replies
from standalone.backend import StandaloneBackend
from standalone.model_failure_replies import MODEL_FAILURE_REPLIES
from standalone.sandbox import with_github
from tools.schedules import cancel_schedule, list_schedules, schedule

configure_trace_policy(MIDDLEWARE_TRACE_POLICY)
keep_span_bookkeeping_on_the_loop()

_BACKEND: Final = StandaloneBackend.from_files()
OpenSweBackend.serve_in_process(_BACKEND)
set_model_failure_replies(MODEL_FAILURE_REPLIES)
# Only its own skills, not Robin's hosted ones or a Hub's; and no browser, which reports
# to Robin's backend.
_PARTS: Final = build_parts(
    "agent", Path(__file__).resolve().parent, browse=False, hub_skills=False
)
_SANDBOX: Final = with_github(_PARTS.sandbox)


def _models(_runtime: ManagedServerRuntime) -> RunModels:
    """Every run's models, the same for every run: one graph serves them all."""
    return _BACKEND.models


# `mda build` reads the agent's name without running it, so its body stays
# assignments and one `return define_deep_agent(...)`.
@cached_agent(keyed_by=_models)
def agent(models: RunModels) -> DeepAgentDefinition:
    model = with_summary_failures(build_model(models.model))
    subagent_model = with_summary_failures(build_model(models.subagent_model))
    return define_deep_agent(
        name="robin-slack",
        model=model,
        context_schema=RunContext,
        routes=_PARTS.routes,
        # The Slack thread's sandbox, which MDA creates and keeps for the thread.
        sandbox=_SANDBOX,
        subagents=_PARTS.sync_subagents(subagent_model),
        middleware=_PARTS.middleware,
        tools=[schedule, list_schedules, cancel_schedule],
    )
