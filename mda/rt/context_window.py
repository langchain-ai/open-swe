"""Whether a routed call fits its model's context window.

deepagents' summarization decides when to compact from the model it sees, which is the
graph's own model: Robin routes a call to another model inside it (``rt.middleware``). A
thread on a 1M-token model routed to a 272K one can then send more than that model takes,
and the provider rejects the call. ``RoutedWindowMiddleware`` checks the request as it
goes out, with the run's prompts and tools, to the model it goes to, the fallback
included. ``RoutedContextOverflowError`` takes the summarization's own recovery for a
rejected call: it compacts the conversation and calls again once, without spending a
call the provider would reject.

Middleware past Robin's own, such as MDA's memory, adds to the request after the check;
a request that only those push over is rejected by the provider and recovered as before.
"""

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Final

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models import BaseChatModel
from langchain_core.messages.utils import count_tokens_approximately

from rt.tracing import MIDDLEWARE_TRACE_POLICY

# As deepagents' own budget: 5% headroom on the advertised window, less the reply's room,
# which is capped at a quarter of the window when a model asks for all of it.
_HEADROOM: Final = 0.95
_OUTPUT_CAP_DIVISOR: Final = 4


# The model the summarization compacts for, while Robin routes a call inside it.
_GRAPH_MODEL: ContextVar[BaseChatModel | None] = ContextVar("graph_model", default=None)


class RoutedContextOverflowError(ContextOverflowError):
    """The routed call won't fit its model; the summarization compacts and calls again.

    Named as providers name theirs, so a run that never recovers reports
    ``context_too_long``.
    """


@contextmanager
def routing_from(graph_model: BaseChatModel) -> Iterator[None]:
    """Check the calls made inside against ``graph_model``'s window."""
    token = _GRAPH_MODEL.set(graph_model)
    try:
        yield
    finally:
        _GRAPH_MODEL.reset(token)


class RoutedWindowMiddleware(AgentMiddleware):
    """Inside Robin's prompt, tool and retry middleware, so it checks the request sent."""

    trace_policy = MIDDLEWARE_TRACE_POLICY

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        if (graph_model := _GRAPH_MODEL.get()) is not None:
            check_routed_fits(request, graph_model)
        return await handler(request)


def check_routed_fits(request: ModelRequest, graph_model: BaseChatModel) -> None:
    """Raise ``RoutedContextOverflowError`` when ``request`` won't fit its model, where that model's
    window is smaller than the one the summarization compacts for."""
    limit = _max_input(request.model)
    graph_limit = _max_input(graph_model)
    if limit is None or graph_limit is None or limit >= graph_limit:
        # The summarization compacts for this window already, or none is known.
        return
    budget = _budget(request, limit)
    counted = (
        [request.system_message, *request.messages] if request.system_message else request.messages
    )
    tokens = count_tokens_approximately(counted, tools=request.tools)
    if tokens > budget:
        msg = f"About {tokens} input tokens exceed this model's budget of {budget}."
        raise RoutedContextOverflowError(msg)


def _max_input(model: object) -> int | None:
    profile = getattr(model, "profile", None)
    limit = profile.get("max_input_tokens") if isinstance(profile, dict) else None
    return limit if isinstance(limit, int) and not isinstance(limit, bool) else None


def _budget(request: ModelRequest, limit: int) -> int:
    output = 0
    for key in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
        value = request.model_settings.get(key, getattr(request.model, key, None))
        if isinstance(value, int) and not isinstance(value, bool):
            output = max(output, value)
    headroom = int(limit * _HEADROOM)
    reserved = output if output < headroom else min(output, limit // _OUTPUT_CAP_DIVISOR)
    return max(0, headroom - reserved)
