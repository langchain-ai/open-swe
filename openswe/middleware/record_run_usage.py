"""Persist usage for completed turns."""

from typing import Any

from langchain.agents.middleware import AgentState
from langgraph.runtime import Runtime

from openswe.agent_cost import finalize_agent_invocation_usage
from openswe.middleware.trace import OpenSWEMiddleware
from openswe.run_config import RunConfig


class RecordRunUsageMiddleware(OpenSWEMiddleware):
    """Persist an invocation's usage once its run ends."""

    async def aafter_agent(self, state: AgentState, runtime: Runtime) -> dict[str, Any] | None:
        del runtime
        cfg = RunConfig.from_runtime()
        if not cfg.invocation_id or not cfg.thread_id:
            return None
        await finalize_agent_invocation_usage(
            invocation_id=cfg.invocation_id,
            thread_id=cfg.thread_id,
            invocation_started_at=cfg.invocation_started_at,
            state=dict(state),
        )
        return None


record_run_usage = RecordRunUsageMiddleware()
