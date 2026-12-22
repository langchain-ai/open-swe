"""Read-only Hub routes and native skill discovery scoped to the current run."""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from functools import partial
from typing import Final, cast

from deepagents.backends.context_hub import ContextHubBackend
from deepagents.backends.protocol import (
    BackendProtocol,
    DeleteResult,
    EditResult,
    FileDownloadResponse,
    FileUploadResponse,
    GlobResult,
    GrepResult,
    LsResult,
    ReadResult,
    WriteResult,
)
from deepagents.middleware.skills import (
    SkillMetadata,
    SkillsMiddleware,
    SkillsState,
    SkillsStateUpdate,
)
from langchain.agents.middleware.types import ExtendedModelResponse, ModelRequest, ModelResponse
from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime
from langsmith import Client, trace
from runtime_api.endpoint import call
from runtime_api.skill_hub import SkillHubSettings
from runtime_api.skills import SKILLS, RunSkills, SkillsRequest

from rt.backend import OpenSweBackend, RunLocal
from rt.prompts import prompt
from rt.run_prompt import ThreadPromptMiddleware
from rt.tools import run_id

logger = logging.getLogger(__name__)
SKILL_ROUTES: Final = ("/my-skills/", "/organization-skills/", "/skills/")
_READ_ONLY: Final = "Skills are read-only here"
# Room for a skill's lead sentence, which says what it is for, and the head of the sentence that
# says when to use it.
_DESCRIPTION_CHARS: Final = 160
# A "Use when…" sentence after the lead keeps at least this much room, cut if it is longer.
_TRIGGER_CHARS: Final = 60
# A sentence ends at `.`, `!` or `?` before a space and a non-lowercase letter, but not in `e.g.`.
_SENTENCE_END: Final = re.compile(
    r"(?<!\be\.g\.)(?<!\bi\.e\.)(?<!\bvs\.)(?<!\bcf\.)(?<=[.!?])\s+(?![a-z])"
)
# A sentence that says when to use a skill, which the model relies on to pick it.
_TRIGGER: Final = re.compile(
    r"(?:Use|Load|Invoke|Read|Trigger)s?\b[^.]*?\b(?:when(?:ever)?|for|before|after|if|on)\b"
    r"|(?:When|Whenever|Only|Not for|Do not|Also trigger)\b"
)
_CLAUSE_BREAKS: Final = ("; ", " — ", ", ", " (")
_UNPLACED: Final = "Skills not stored under their name; read each one's `Instructions:` path:"


class _NamedRepos:
    def __init__(self) -> None:
        self.asked = False
        self.skills: RunSkills | None = None
        self.lock = asyncio.Lock()


class RunSkillRepos:
    """The skill repositories the backend names for the run, asked once per run.

    The backend names them so that every Robin environment sharing the workspace keeps its
    own repositories, and so personal ones follow its private-thread check.
    """

    def __init__(self, backend: OpenSweBackend) -> None:
        self.backend = backend
        self._runs = RunLocal(_NamedRepos)

    async def named(self) -> RunSkills | None:
        if (carried := self.backend.run.catalog.skills) is not None:
            return carried
        run = self._runs.get(self.backend.run)
        async with run.lock:
            if not run.asked:
                run.asked = True
                try:
                    run.skills = await call(self.backend, SKILLS, SkillsRequest(run_id=run_id()))
                except Exception:
                    logger.exception("Cannot ask the backend for the run's skills; mounting none")
        return run.skills


class _HubRun:
    def __init__(self) -> None:
        self.opened = False
        self.backend: ContextHubBackend | None = None
        self.lock = asyncio.Lock()
        self.ahead: asyncio.Task[ContextHubBackend | None] | None = None


class HubSkillRoute(BackendProtocol):
    """A static route whose Hub snapshot and personal authority belong to one run."""

    def __init__(self, repos: RunSkillRepos, *, personal: bool) -> None:
        self._repos = repos
        self._personal = personal
        self._runs = RunLocal(_HubRun)

    def read_ahead(self) -> None:
        """Start opening this run's Hub snapshot alongside ``before_agent``."""
        run_obj = self._repos.backend.run
        if not run_obj.has_run or run_obj.awaiting_adoption:
            return
        run = self._runs.get(run_obj)
        if run.opened or run.ahead is not None:
            return
        run.ahead = asyncio.create_task(self._opened())
        run.ahead.add_done_callback(self._log_ahead_failure)

    async def warm(self) -> None:
        """Open this run's Hub snapshot ahead of directory listing."""
        await self._opened()

    @staticmethod
    def _log_ahead_failure(task: asyncio.Task[ContextHubBackend | None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.debug("Prefetching skills Hub snapshot failed", exc_info=error)

    async def _opened(self) -> ContextHubBackend | None:
        run = self._runs.get(self._repos.backend.run)
        async with run.lock:
            if not run.opened:
                run.opened = True
                try:
                    run.backend = await self._open()
                except Exception:
                    logger.exception("Cannot open run-scoped skills Hub; denying access")
        return run.backend

    async def _open(self) -> ContextHubBackend | None:
        """The run's Hub snapshot, pulled in a span of the trace that waits on it: the pull is
        a round trip nothing else shows, and reading ahead starts it under an earlier hook."""
        hub_kind = "personal" if self._personal else "organization"
        async with trace("skills.hub_open", run_type="chain", metadata={"skills_hub": hub_kind}):
            named = await self._repos.named()
            repo = (
                None
                if named is None
                else named.personal_repo
                if self._personal
                else named.organization_repo
            )
            if repo is None:
                return None
            settings = await SkillHubSettings.from_env()
            client = Client(
                api_url=settings.endpoint,
                api_key=settings.api_key.get_secret_value(),
                workspace_id=str(settings.workspace_id),
                auto_batch_tracing=False,
            )
            hub = ContextHubBackend(repo, client=client)
            try:
                listing = await hub.als("/")
            finally:
                await asyncio.to_thread(client.close)
            if listing.error:
                logger.warning(
                    "Cannot open skills Hub snapshot", extra={"hub_error": listing.error}
                )
                return None
            return hub

    async def als(self, path: str) -> LsResult:
        hub = await self._opened()
        return await hub.als(path) if hub is not None else LsResult(entries=[])

    async def aread(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        hub = await self._opened()
        return (
            await hub.aread(file_path, offset, limit)
            if hub is not None
            else ReadResult(error="Skill access denied")
        )

    async def agrep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        *,
        max_count: int | None = None,
        ignore_case: bool = False,
    ) -> GrepResult:
        hub = await self._opened()
        return (
            await hub.agrep(pattern, path, glob, max_count=max_count, ignore_case=ignore_case)
            if hub is not None
            else GrepResult(matches=[])
        )

    async def aglob(self, pattern: str, path: str | None = None) -> GlobResult:
        hub = await self._opened()
        return await hub.aglob(pattern, path) if hub is not None else GlobResult(matches=[])

    async def adownload_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        hub = await self._opened()
        return (
            await hub.adownload_files(paths)
            if hub is not None
            else [FileDownloadResponse(path=path, error="permission_denied") for path in paths]
        )

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        return WriteResult(error=_READ_ONLY, path=file_path)

    async def aedit(
        self,
        file_path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
    ) -> EditResult:
        return EditResult(error=_READ_ONLY, path=file_path)

    async def adelete(self, file_path: str) -> DeleteResult:
        return DeleteResult(error=_READ_ONLY, path=file_path)

    async def aupload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        return [FileUploadResponse(path=path, error="permission_denied") for path, _ in files]


class RunSkillsMiddleware(SkillsMiddleware):
    """Use native discovery and pinning, replacing checkpointed metadata every run."""

    name = "SkillsMiddleware"

    def __init__(
        self,
        files: BackendProtocol,
        *,
        sources: Sequence[str] = SKILL_ROUTES,
        thread_prompt: bool = False,
    ) -> None:
        self._files = files
        self._thread_prompt = ThreadPromptMiddleware() if thread_prompt else None
        super().__init__(backend=files, sources=list(sources), system_prompt=prompt("skills"))

    def format_skills_locations(self) -> str:
        sources = ", ".join(f"`{source}`" for source in reversed(self.sources))
        return (
            f"Skill sources, highest priority first: {sources}. Skills are listed under their"
            " source directory, and each one's full instructions are at"
            " `<source directory><name>/SKILL.md` unless the entry gives an `Instructions:` path."
            " When sources share a skill name, only the highest-priority one is listed."
        )

    def format_skills_list(self, skills: list[SkillMetadata]) -> str:
        if not skills:
            return super().format_skills_list(skills)
        grouped: dict[str, list[str]] = {source: [] for source in self.sources}
        unplaced: list[str] = []
        for skill in sorted(skills, key=lambda item: (item["name"], item["path"])):
            line = f"- **{skill['name']}**: {self._summary(skill)}"
            source = skill["path"].removesuffix(f"{skill['name']}/SKILL.md")
            if source in grouped:
                grouped[source].append(line)
            else:
                # A skill whose directory differs from its name: its path can't be derived.
                unplaced.append(f"{line} Instructions: `{skill['path']}`")
        sections = [
            "\n".join([f"`{source}`", *lines]) for source, lines in grouped.items() if lines
        ]
        if unplaced:
            sections.append("\n".join([_UNPLACED, *unplaced]))
        return "\n\n".join(sections)

    @classmethod
    def _summary(cls, skill: SkillMetadata) -> str:
        """The skill's description cut to one line, with its tools and annotations."""
        summary = cls._one_line(skill["description"])
        notes = [
            f"{label}: {value}"
            for label, value in (
                ("License", skill.get("license")),
                ("Compatibility", skill.get("compatibility")),
                ("Allowed tools", ", ".join(skill["allowed_tools"])),
            )
            if value
        ]
        return f"{summary} ({'; '.join(notes)})" if notes else summary

    @classmethod
    def _one_line(cls, description: str) -> str:
        """The description cut to one line: its lead sentence and its "Use when…" sentence.

        The lead says what the skill is for and the trigger sentence when to use it. Sentences
        between them are kept while they fit; whatever does not fit is cut at a clause or word.
        """
        text = " ".join(description.split())
        if len(text) <= _DESCRIPTION_CHARS:
            return text
        lead, *rest = _SENTENCE_END.split(text)
        trigger_at = next(
            (i for i, sentence in enumerate(rest) if _TRIGGER.match(sentence)), len(rest)
        )
        trigger = rest[trigger_at] if trigger_at < len(rest) and not _TRIGGER.match(lead) else ""
        room = _DESCRIPTION_CHARS - (min(len(trigger), _TRIGGER_CHARS) + 1 if trigger else 0)
        kept = cls._clip(lead, room)
        for sentence in rest[:trigger_at] if trigger else rest:
            if len(kept) + 1 + len(sentence) > room or kept.endswith("…"):
                break
            kept = f"{kept} {sentence}"
        if trigger:
            kept = f"{kept} {cls._clip(trigger, _DESCRIPTION_CHARS - len(kept) - 1)}"
        return kept

    @staticmethod
    def _clip(text: str, limit: int) -> str:
        """The text if it fits in `limit` chars, else cut at a clause or word with `…`."""
        if len(text) <= limit:
            return text
        head = text[: limit - 1]
        cut = max(head.rfind(mark) for mark in _CLAUSE_BREAKS)
        if cut < limit // 2:
            cut = head.rfind(" ")
        if cut <= 0:
            cut = len(head)
        return f"{head[:cut].rstrip(',;:')}…"

    async def abefore_agent(
        self, state: SkillsState, runtime: Runtime, config: RunnableConfig
    ) -> SkillsStateUpdate | None:
        routes = getattr(self._files, "routes", None)
        if isinstance(routes, dict):
            hubs = [route for route in routes.values() if isinstance(route, HubSkillRoute)]
            if len(hubs) > 1:
                await asyncio.gather(*(hub.warm() for hub in hubs), return_exceptions=True)
        # What is left of the hook outside this span is its wait for the Hub snapshots.
        async with trace("skills.list", run_type="chain") as span:
            listed = await super().abefore_agent(
                cast(SkillsState, {**state, "skills_metadata": None}), runtime, config
            )
            if listed is not None:
                span.add_metadata({"skills_listed": len(listed["skills_metadata"])})
            return listed

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse | ExtendedModelResponse:
        if self._thread_prompt is not None:
            handler = partial(self._thread_prompt.awrap_model_call, handler=handler)
        return await super().awrap_model_call(request, handler)
