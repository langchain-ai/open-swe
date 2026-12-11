"""When each message of a conversation was sent, carried in the message itself.

A thread's state is the only copy of its conversation, and a message holds no time of
its own, so each one this runtime adds gets ``response_metadata.created_at`` (ISO 8601)
as it lands: a reply as the model returns it, a tool's result as the tool ends, and
what the model is handed that nothing has timed yet (a person's message, an event, a
subagent's task) before the model call that first reads it. Clients read it from the
state and from the stream alike. A provider's own ``created_at``, an epoch number, is
replaced: no reader takes it.
"""

from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Final

from langchain.agents.middleware.types import (
    AgentMiddleware,
    AgentState,
    ModelRequest,
    ModelResponse,
)
from langchain_core.messages import AIMessage, AnyMessage, BaseMessage, ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.runtime import Runtime
from langgraph.types import Command

from rt.backend import since_last_reply
from rt.tracing import MIDDLEWARE_TRACE_POLICY

CREATED_AT: Final = "created_at"


class MessageTimesMiddleware(AgentMiddleware):
    """Stamps each message the conversation gains with when it was sent."""

    trace_policy = MIDDLEWARE_TRACE_POLICY

    async def abefore_model(self, state: AgentState, runtime: Runtime) -> dict[str, object] | None:  # noqa: ARG002
        return await self.stamp_before_model(state)

    async def stamp_before_model(self, state: AgentState) -> dict[str, object] | None:
        """Time what the model is about to read for the first time, as of now."""
        untimed = [
            message
            for message in since_last_reply(list(state["messages"]))
            if message.id and not self.timed(message)
        ]
        if not untimed:
            return None
        now = self._now()
        return {"messages": [self._stamped_copy(message, now) for message in untimed]}

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        response = await handler(request)
        self.stamp(response.result)
        return response

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        result = await handler(request)
        if isinstance(result, ToolMessage):
            self.stamp([result])
        elif isinstance(update := result.update, dict):
            messages = update.get("messages")
            self.stamp(
                [m for m in messages if isinstance(m, ToolMessage)]
                if isinstance(messages, list)
                else []
            )
        return result

    @classmethod
    def stamp(cls, messages: Sequence[BaseMessage]) -> None:
        """Time each of ``messages`` that is a reply or a tool's result, as of now."""
        now = cls._now()
        for message in messages:
            if isinstance(message, AIMessage | ToolMessage) and not cls.timed(message):
                message.response_metadata = {**message.response_metadata, CREATED_AT: now}

    @staticmethod
    def timed(message: BaseMessage) -> bool:
        return isinstance(message.response_metadata.get(CREATED_AT), str)

    @staticmethod
    def _stamped_copy(message: AnyMessage, now: str) -> AnyMessage:
        return message.model_copy(
            update={"response_metadata": {**message.response_metadata, CREATED_AT: now}}
        )

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat()


class FoldedMessageTimesMiddleware(MessageTimesMiddleware):
    """MessageTimesMiddleware whose ``before_model`` stamping runs inside another node."""

    abefore_model = AgentMiddleware.abefore_model
