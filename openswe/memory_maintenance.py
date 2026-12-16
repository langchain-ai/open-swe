"""Robin's memory maintenance: a daily job that cleans up its shared ``/memories/agent/AGENTS.md``.

That file is loaded into every run, so each line in it costs on every model call. Runs add to
it and nothing removes anything, so it drifts: duplicates, details that belong in a topic
file, status, names. Once a day this job pulls the file from the Context Hub repository the
MDA deployment keeps memory in, asks a model for the same conventions with the drift removed,
and pushes the result back as a commit on the version it read. A run saving meanwhile makes
that commit conflict, which leaves the file alone until the next day.

``ROBIN_MEMORY_MAINTENANCE`` says what the job does: ``off`` (the default) nothing,
``propose`` logs the cleanup it would save, ``edit`` saves it. The logs carry sizes, the
model's summary and how many lines went, never the lines themselves: what the job removes
is often what must not sit in logs. The before and after are in the model call's trace.
"""

import asyncio
import difflib
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Final, Literal

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langsmith import AsyncClient
from langsmith.schemas import FileEntry
from langsmith.utils import LangSmithConflictError
from pydantic import BaseModel, Field
from runtime_api.model_catalog import DEFAULT_ROUTING_PERFORMANCE_MODEL
from runtime_api.models import make_model, provider_model_kwargs

from openswe.agent_api.client import mda_runtime_api_key
from openswe.config import ENV
from openswe.jobs.queue import Job
from openswe.prompts import prompt
from openswe.utils.langsmith import resolve_tenant_id

logger = logging.getLogger(__name__)

JOB: Final = "memory_maintenance"
SCHEDULE: Final = "17 9 * * *"
# The hot file's path in the deployment's Context Hub repository.
AGENTS_MD: Final = "memories/agent/AGENTS.md"
_MAX_TOKENS: Final = 16_000
_TIMEOUT_SECONDS: Final = 600.0

type Mode = Literal["off", "propose", "edit"]
# ``rejected``: the model's version grew or emptied the file. ``conflict``: a run saved to the
# repository between the pull and the push.
type Outcome = Literal[
    "off", "unconfigured", "missing", "unchanged", "rejected", "proposed", "saved", "conflict"
]


class Cleaned(BaseModel):
    content: str = Field(
        description="The whole file after cleanup, or exactly the original when nothing "
        "should change."
    )
    summary: str = Field(
        description="What was removed or merged and why, in a few lines; 'No changes' otherwise."
    )


def mode() -> Mode:
    """``ROBIN_MEMORY_MAINTENANCE``; anything else counts as ``off``."""
    value = (ENV.ROBIN_MEMORY_MAINTENANCE.optional() or "").strip().lower()
    return value if value in ("propose", "edit") else "off"


async def run(job: Job) -> None:
    outcome = await maintain(mode())
    logger.info("Memory maintenance ran", extra={"job_id": str(job.id), "outcome": outcome})


async def maintain(mode: Mode) -> Outcome:
    """Clean up the file once, saving only in ``edit`` mode."""
    if mode == "off":
        return "off"
    repo = ENV.ROBIN_MEMORY_HUB_REPO.optional()
    api_key = mda_runtime_api_key()
    if repo is None or api_key is None:
        return "unconfigured"
    async with _hub(api_key) as client:
        snapshot = await client.pull_agent(repo)
        entry = snapshot.files.get(AGENTS_MD)
        if not isinstance(entry, FileEntry) or not entry.content.strip():
            return "missing"
        before = entry.content
        cleaned = await _clean(before)
        after = cleaned.content
        if after == before:
            return "unchanged"
        change = {
            "before_chars": len(before),
            "after_chars": len(after),
            "summary": cleaned.summary,
            "removed_lines": _removed_lines(before, after),
        }
        if not after.strip() or len(after) > len(before):
            logger.warning("Memory maintenance rejected the model's version", extra=change)
            return "rejected"
        if mode == "propose":
            logger.info("Memory maintenance proposes a cleanup", extra=change)
            return "proposed"
        try:
            await client.push_agent(
                repo,
                files={AGENTS_MD: FileEntry(content=after)},
                parent_commit=snapshot.commit_hash,
            )
        except LangSmithConflictError:
            logger.info("Memory maintenance skipped a cleanup: a run saved meanwhile", extra=change)
            return "conflict"
        logger.info("Memory maintenance saved a cleanup", extra=change)
        return "saved"


@asynccontextmanager
async def _hub(api_key: str) -> AsyncGenerator[AsyncClient]:
    """A client on the MDA deployment's workspace, where its Context Hub repository lives."""
    client = AsyncClient(
        api_url=ENV.LANGSMITH_ENDPOINT.get(),
        api_key=api_key,
        workspace_id=ENV.MDA_WORKSPACE_ID.optional() or await resolve_tenant_id(),
    )
    try:
        yield client
    finally:
        await client.aclose()


async def _clean(content: str) -> Cleaned:
    model_id, effort = DEFAULT_ROUTING_PERFORMANCE_MODEL
    kwargs = provider_model_kwargs(model_id, effort, max_tokens=_MAX_TOKENS)
    kwargs["timeout"] = _TIMEOUT_SECONDS
    if model_id.startswith("anthropic:"):
        kwargs.pop("thinking", None)
    model = make_model(model_id, **kwargs).with_structured_output(Cleaned)
    messages = [
        SystemMessage(content=prompt("memory/maintenance")),
        HumanMessage(content=f"<agents-md>\n{content}\n</agents-md>"),
    ]
    config: RunnableConfig = {"run_name": "memory-maintenance"}
    async with asyncio.timeout(_TIMEOUT_SECONDS):
        cleaned = await model.ainvoke(messages, config=config)
    if not isinstance(cleaned, Cleaned):
        raise TypeError("Memory maintenance got no structured answer")
    return cleaned


def _removed_lines(before: str, after: str) -> int:
    """How many of ``before``'s lines ``after`` no longer has, as is."""
    diff = difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="", n=0)
    return sum(1 for line in diff if line.startswith("-") and not line.startswith("---"))
