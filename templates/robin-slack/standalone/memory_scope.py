"""Each run's memory scope, from the conversation kind MDA verified."""

from typing import TYPE_CHECKING, Any

from langchain.agents.middleware import AgentMiddleware, AgentState
from langgraph.runtime import Runtime
from managed_deepagents import ManagedThread
from runtime_api.catalog import MemoryScope

if TYPE_CHECKING:
    from standalone.backend import StandaloneBackend

_EXTERNAL = MemoryScope(thread="external")


def memory_scope(thread: ManagedThread | None, person: str | None) -> MemoryScope:
    """``public``/``other`` only where Slack confirmed the conversation isn't shared."""
    origin = thread.origin if thread is not None else None
    kind = origin.conversation_kind if origin is not None else None
    if kind is None or kind["provider"] != "slack" or kind.get("is_ext_shared") is not False:
        return _EXTERNAL
    if kind["kind"] == "public_channel":
        return MemoryScope(thread="public")
    if kind["kind"] == "direct_message":
        sender = origin.sender.id if origin is not None and origin.sender is not None else None
        if person is None or sender != person:
            return _EXTERNAL
    return MemoryScope(thread="other")


def mounts_memory(thread: ManagedThread | None) -> bool:
    """Whether the run's conversation lets it mount memory at all, whoever the run is for."""
    origin = thread.origin if thread is not None else None
    sender = origin.sender.id if origin is not None and origin.sender is not None else None
    return memory_scope(thread, sender).internal


def _person(runtime: object) -> str | None:
    info = getattr(runtime, "server_info", None)
    principal = getattr(info, "principal", None)
    person = getattr(principal, "id", None)
    return person if isinstance(person, str) and person else None


class MemoryScopeMiddleware(AgentMiddleware):
    """Sets the run's scope on the backend; goes first in the middleware."""

    def __init__(self, backend: StandaloneBackend) -> None:
        super().__init__()
        self._backend = backend

    def _set(self, runtime: object) -> None:
        thread = getattr(runtime, "thread", None)
        self._backend.set_memory_scope(
            memory_scope(thread if isinstance(thread, ManagedThread) else None, _person(runtime))
        )

    def before_agent(self, state: AgentState, runtime: Runtime) -> None:
        self._set(runtime)
        return None

    async def abefore_agent(self, state: AgentState, runtime: Runtime) -> None:
        self._set(runtime)
        return None

    def wrap_model_call(self, request: Any, handler: Any) -> Any:
        self._set(request.runtime)
        return handler(request)

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        self._set(request.runtime)
        return await handler(request)

    def wrap_tool_call(self, request: Any, handler: Any) -> Any:
        self._set(request.runtime)
        return handler(request)

    async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
        self._set(request.runtime)
        return await handler(request)
