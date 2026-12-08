"""Where the backend reads runs from, and traces what it does for them."""

import logging
from collections.abc import AsyncGenerator, Awaitable, Coroutine, Mapping
from contextlib import asynccontextmanager

from langsmith import get_tracing_context, tracing_context

from openswe.config import ENV

logger = logging.getLogger(__name__)


def default_trace_project() -> str:
    """The project to read a run from when nothing on the run names where it traced.

    A run ``ROBIN_TRACE_PROJECT_GROUPS`` routes records its project on the run; any
    other run traces where the MDA deployment sends runs by default, its own project,
    ``MDA_LANGSMITH_PROJECT``. Unset, it is this backend's ``LANGSMITH_PROJECT`` (with
    the legacy ``LANGCHAIN_PROJECT`` alias), as when both run locally under one project.
    """
    return ENV.MDA_LANGSMITH_PROJECT.optional() or ENV.LANGSMITH_PROJECT.get()


@asynccontextmanager
async def run_tracing(metadata: Mapping[str, object]) -> AsyncGenerator[None]:
    """Trace what the backend does for a run only where the run traces.

    With ``ROBIN_TRACE_PROJECT_GROUPS`` set, a run may trace into a separate project, and
    the backend's own model calls for it (classifying the request, titling the thread)
    carry the same messages, so they go there alone too. The run's signed metadata names
    the project its start verified; a run that names none, or an empty one, leaves the
    default tracing setup as it is.
    """
    if not ENV.ROBIN_TRACE_PROJECT_GROUPS.is_set():
        yield
        return

    from openswe.trace_metadata import TRACE_PROJECT_KEY

    project = metadata.get(TRACE_PROJECT_KEY)
    if not isinstance(project, str) or not project:
        yield
        return
    with tracing_context(project_name=project, replicas=[{"project_name": project}]):
        yield


def traced_where_called[T](work: Awaitable[T]) -> Coroutine[None, None, T]:
    """``work``, tracing where the caller does when awaited in a fresh context.

    Work kept out of a run's context, so its output stays out of the run's stream, keeps
    the caller's project and replicas, and its tracing switched off where the caller's is,
    so a routed run's messages don't reach the default project through it. Call it where
    the work is scheduled: that context names the destination.
    """
    current = get_tracing_context()
    destination = {
        key: current[key]
        for key in ("project_name", "replicas", "enabled")
        if current.get(key) is not None
    }

    async def traced() -> T:
        with tracing_context(**destination):
            return await work

    return traced()
