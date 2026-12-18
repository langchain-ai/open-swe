"""Maintain shared conventions and topic files in one daily commit."""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import PurePosixPath
from typing import Final, Literal

from deepagents import create_deep_agent
from deepagents.backends.utils import create_file_data, file_data_to_string
from langchain_core.messages import HumanMessage
from langsmith import AsyncClient
from langsmith.schemas import Entry, FileEntry
from langsmith.utils import LangSmithConflictError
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
_SHARED: Final = "memories/agent/"
AGENTS_MD: Final = _SHARED + "AGENTS.md"
_MAX_HOT_CHARS: Final = 2_800
_MAX_TOKENS: Final = 16_000
_TIMEOUT_SECONDS: Final = 600.0

type Mode = Literal["off", "propose", "edit"]
type Outcome = Literal[
    "off",
    "unconfigured",
    "missing",
    "unchanged",
    "rejected",
    "proposed",
    "saved",
    "conflict",
]


def mode() -> Mode:
    """``ROBIN_MEMORY_MAINTENANCE``; anything else counts as ``off``."""
    value = (ENV.ROBIN_MEMORY_MAINTENANCE.optional() or "").strip().lower()
    return value if value in ("propose", "edit") else "off"


async def run(job: Job) -> None:
    outcome = await maintain(mode())
    logger.info("Memory maintenance ran", extra={"job_id": str(job.id), "outcome": outcome})


async def maintain(mode: Mode) -> Outcome:
    """Curate shared memory once, saving only in ``edit`` mode."""
    if mode == "off":
        return "off"
    repo = ENV.ROBIN_MEMORY_HUB_REPO.optional()
    api_key = mda_runtime_api_key()
    if repo is None or api_key is None:
        return "unconfigured"
    async with _hub(api_key) as client:
        snapshot = await client.pull_agent(repo)
        linked_dirs = tuple(
            path + "/" for path, item in snapshot.files.items() if not isinstance(item, FileEntry)
        )
        if AGENTS_MD.startswith(linked_dirs):
            return "rejected"
        entry = snapshot.files.get(AGENTS_MD)
        if not isinstance(entry, FileEntry) or not entry.content.strip():
            return "missing"
        files = {
            "/" + path: create_file_data(item.content)
            for path, item in snapshot.files.items()
            if path.startswith(_SHARED)
            and not path.startswith(linked_dirs)
            and path.endswith(".md")
            and ".." not in PurePosixPath(path).parts
            and isinstance(item, FileEntry)
        }
        model_id, effort = DEFAULT_ROUTING_PERFORMANCE_MODEL
        kwargs = provider_model_kwargs(model_id, effort, max_tokens=_MAX_TOKENS)
        agent = create_deep_agent(model=make_model(model_id, **kwargs))
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            result = await agent.ainvoke(
                {"files": files, "messages": [HumanMessage(content=prompt("memory/maintenance"))]},
                config={"run_name": "memory-maintenance"},
            )
        updated = result["files"]
        if not files.keys() <= updated.keys():
            return "rejected"
        patch: dict[str, Entry | None] = {}
        for name, data in updated.items():
            path = name.removeprefix("/")
            content = file_data_to_string(data)
            if name in files and content == file_data_to_string(files[name]):
                continue
            if (
                not name.startswith("/" + _SHARED)
                or path.startswith(linked_dirs)
                or not path.endswith(".md")
                or ".." in PurePosixPath(path).parts
                or str(PurePosixPath(path)) != path
                or (path in snapshot.files and name not in files)
                or not content.strip()
            ):
                return "rejected"
            patch[path] = FileEntry(content=content)
        if not patch:
            return "unchanged"
        hot = file_data_to_string(updated["/" + AGENTS_MD])
        if len(hot) > _MAX_HOT_CHARS:
            return "rejected"
        change = {
            "before_chars": len(entry.content),
            "after_chars": len(hot),
            "changed_files": len(patch),
        }
        if mode == "propose":
            logger.info("Memory maintenance proposes a patch", extra=change)
            return "proposed"
        try:
            await client.push_agent(
                repo,
                files=patch,
                parent_commit=snapshot.commit_hash,
            )
        except LangSmithConflictError:
            logger.info("Memory maintenance skipped a patch: a run saved meanwhile", extra=change)
            return "conflict"
        logger.info("Memory maintenance saved a patch", extra=change)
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
