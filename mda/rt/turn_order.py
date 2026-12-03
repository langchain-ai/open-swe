"""Run a tool that must go last after the other calls of its turn, which run at once."""

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Mapping

from langchain_core.messages import AIMessage, ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command

# How long a call that goes last waits for a sibling that has not started: a resumed run
# never starts again the calls its turn finished before.
_UNSTARTED_GRACE_SECONDS = 2.0


class TurnOrder:
    """One run's tool calls, started and finished, by tool call id."""

    def __init__(self) -> None:
        self._started: set[str] = set()
        self._finished: set[str] = set()
        self._changed = asyncio.Condition()

    async def run(
        self,
        request: ToolCallRequest,
        call: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
        last: frozenset[str],
    ) -> ToolMessage | Command:
        """Make ``request``'s call, after its turn's other calls when its tool is in ``last``."""
        call_id = request.tool_call["id"] or ""
        if request.tool_call["name"] in last:
            await self._after(self._siblings(request, last))
        self._started.add(call_id)
        try:
            return await call(request)
        finally:
            async with self._changed:
                self._finished.add(call_id)
                self._changed.notify_all()

    async def _after(self, siblings: set[str]) -> None:
        loop = asyncio.get_running_loop()
        give_up = loop.time() + _UNSTARTED_GRACE_SECONDS
        async with self._changed:
            while pending := siblings - self._finished:
                timeout = None if pending & self._started else give_up - loop.time()
                if timeout is not None and timeout <= 0:
                    return
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._changed.wait(), timeout)

    @staticmethod
    def _siblings(request: ToolCallRequest, last: frozenset[str]) -> set[str]:
        call_id = request.tool_call["id"]
        messages = request.state.get("messages", []) if isinstance(request.state, Mapping) else []
        for message in reversed(messages):
            if isinstance(message, AIMessage) and any(
                c["id"] == call_id for c in message.tool_calls
            ):
                return {c["id"] for c in message.tool_calls if c["id"] and c["name"] not in last}
        return set()
