"""Robin's coding agent, deployed on its own: Slack's messages start its runs and it
answers them in their threads.

It is Robin's graph (``rt.graph``), the same middleware and tools as Robin's hosted
agent. What Robin's backend would answer it, this deployment answers in its own
process (``standalone.backend``): no Robin server, port or database stands behind it.
"""

from collections.abc import Sequence
from pathlib import Path
from typing import Final

from deepagents import SubAgent
from langchain.agents.middleware import configure_trace_policy
from managed_deepagents import (
    DeepAgentDefinition,
    ManagedServerRuntime,
    cached_agent,
    define_deep_agent,
    schedule_tools,
)
from memory import memory
from pydantic import BaseModel
from rt.backend import OpenSweBackend, RunContext
from rt.graph import build_parts
from rt.middleware import with_summary_failures
from rt.models import build_model
from rt.tracing import MIDDLEWARE_TRACE_POLICY, keep_span_bookkeeping_on_the_loop
from runtime_api.catalog import RunModels
from runtime_api.model_errors import set_model_failure_replies
from standalone.backend import StandaloneBackend
from standalone.memory_scope import MemoryScopeMiddleware, mounts_memory
from standalone.model_failure_replies import MODEL_FAILURE_REPLIES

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


class AgentParams(BaseModel):
    models: RunModels
    # Without memory, none of it reaches the prompt where outsiders may read the reply.
    memory: bool


def _params(runtime: ManagedServerRuntime) -> AgentParams:
    """Every run's models are the same; memory is mounted only where the company alone reads it."""
    return AgentParams(models=_BACKEND.models, memory=mounts_memory(runtime.thread))


# `mda build` reads the agent's name without running it, so its body stays
# assignments and one `return define_deep_agent(...)`.
@cached_agent(keyed_by=_params)
def agent(params: AgentParams) -> DeepAgentDefinition:
    model = with_summary_failures(build_model(params.models.model))
    subagent_model = with_summary_failures(build_model(params.models.subagent_model))
    sync_subagents: Sequence[SubAgent] = _PARTS.sync_subagents(subagent_model)
    return define_deep_agent(
        name="robin-slack",
        model=model,
        context_schema=RunContext,
        routes=_PARTS.routes,
        # The Slack thread's sandbox, which MDA creates and keeps for the thread.
        sandbox=_PARTS.sandbox,
        subagents=sync_subagents,
        middleware=[MemoryScopeMiddleware(_BACKEND), *_PARTS.middleware],
        tools=[*schedule_tools()],
        memory=memory if params.memory else None,
    )
