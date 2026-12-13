"""A review app's cheap look at a commit's diff, before a review does the app's work."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, ClassVar, Literal
from uuid import uuid7

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, Field
from runtime_api.models import make_model, provider_model_kwargs

from openswe.dashboard.settings_cache import cached_settings
from openswe.github.changed_files import FileList
from openswe.plugins.records import DocumentScope, PluginDocuments
from openswe.prompts import prompt

if TYPE_CHECKING:
    from openswe.review_apps.apps import ReviewApp

REVIEW_TRIAGE = "review_triage"
NONVISUAL_PREFIX = "No visual changes: "

logger = logging.getLogger(__name__)


class TriageAnswer(BaseModel):
    verdict: Literal["visual", "nonvisual", "unsure"]
    reason: str = Field(max_length=400)


class StoredTriage(BaseModel):
    """A commit's triage for one app release, or the claim of the caller deciding it."""

    release: str
    base_sha: str
    head_sha: str
    verdict: Literal["pending", "visual", "nonvisual", "unsure"]
    reason: str = ""
    claim: str
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


@dataclass(frozen=True, slots=True)
class AppTriage:
    """One app's triage of a commit, decided by one caller on any replica and read by the rest."""

    app: ReviewApp
    repository: str
    number: int
    base_sha: str
    head_sha: str

    MAX_DIFF_CHARS: ClassVar[int] = 40_000
    MAX_TOKENS: ClassVar[int] = 1_024
    TIMEOUT: ClassVar[timedelta] = timedelta(seconds=30)
    CLAIM: ClassVar[timedelta] = TIMEOUT + timedelta(seconds=15)
    POLL_SECONDS: ClassVar[float] = 1.0

    @property
    def key(self) -> str:
        return f"pulls/{self.number}/{self.app.release}/{self.base_sha}/{self.head_sha}"

    async def skip_reason(self, files: FileList) -> str | None:
        """Why the app's work can be skipped at this commit; None runs it, as on any error."""
        try:
            decided = await self.decided(files)
        except Exception:
            logger.warning(
                "Could not read a review app's triage; running the app",
                extra={"app": str(self.app.id), "pr_number": self.number},
                exc_info=True,
            )
            return None
        if decided is None or decided.verdict != "nonvisual":
            return None
        return NONVISUAL_PREFIX + (decided.reason.strip() or "the diff renders nothing new.")

    async def decided(self, files: FileList) -> StoredTriage | None:
        """The stored verdict, deciding it unless claimed; None if its claimant stopped."""
        documents = PluginDocuments(self.app.id)
        scope = DocumentScope(repository=self.repository)
        claim = StoredTriage(
            release=str(self.app.release),
            base_sha=self.base_sha,
            head_sha=self.head_sha,
            verdict="pending",
            claim=str(uuid7()),
        )
        stored = await documents.create(
            REVIEW_TRIAGE, scope, self.key, claim.model_dump(mode="json"), by=None
        )
        found = StoredTriage.model_validate(stored.document)
        if found.claim == claim.claim:
            answer = await self.ask(files)
            found = found.model_copy(update={"verdict": answer.verdict, "reason": answer.reason})
            await documents.put(
                REVIEW_TRIAGE, scope, self.key, found.model_dump(mode="json"), by=None
            )
            return found
        created_at = datetime.fromisoformat(found.created_at)
        if created_at.tzinfo is None:
            raise ValueError("Triage timestamp must include a timezone")
        abandoned = created_at + self.CLAIM
        while found.verdict == "pending":
            if datetime.now(UTC) >= abandoned:
                return None
            await asyncio.sleep(self.POLL_SECONDS)
            current = await documents.get(REVIEW_TRIAGE, scope, self.key)
            if current is None:
                return None
            found = StoredTriage.model_validate(current.document)
        return found

    async def ask(self, files: FileList) -> TriageAnswer:
        """The model's verdict on the covered diff; ``unsure`` if incomplete or failing."""
        diff, cut = self.excerpt(files)
        if cut:
            return TriageAnswer(verdict="unsure", reason="The diff is incomplete.")
        try:
            model_id, effort = (await cached_settings()).default_thread_title_model
            kwargs = provider_model_kwargs(model_id, effort, max_tokens=self.MAX_TOKENS)
            kwargs["max_retries"] = 0
            kwargs["timeout"] = self.TIMEOUT.total_seconds()
            if model_id.startswith("anthropic:"):
                kwargs.pop("thinking", None)
            messages = [
                SystemMessage(
                    content=prompt(
                        "reviewer/app-triage",
                        name=self.app.name,
                        title=self.app.display_name,
                        triage=self.app.step.triage or "",
                    )
                ),
                HumanMessage(
                    content=prompt(
                        "reviewer/app-triage-diff",
                        number=self.number,
                        repository=self.repository,
                        diff=diff,
                    )
                ),
            ]
            config: RunnableConfig = {"callbacks": [], "run_name": "review-app-triage"}
            model = make_model(model_id, **kwargs).with_structured_output(TriageAnswer)
            async with asyncio.timeout(self.TIMEOUT.total_seconds()):
                answer = await model.ainvoke(messages, config=config)
        except Exception:
            logger.warning(
                "A review app's triage failed; running the app",
                extra={"app": str(self.app.id), "pr_number": self.number},
                exc_info=True,
            )
            return TriageAnswer(verdict="unsure", reason="Triage failed.")
        if not isinstance(answer, TriageAnswer):
            return TriageAnswer(verdict="unsure", reason="Triage gave no verdict.")
        return answer

    def excerpt(self, files: FileList) -> tuple[str, int]:
        """The diff of the files the app covers, and how many it lacks or cuts short."""
        covered = [
            file
            for file in files
            if any(
                isinstance(path := file.get(key), str) and path and self.app.step.matches(path)
                for key in ("filename", "previous_filename")
            )
        ]
        parts = [
            f"--- {file.get('filename')} ({file.get('status')})\n{patch}\n"
            for file in covered
            if isinstance(patch := file.get("patch"), str)
        ]
        diff = "".join(parts)
        missing = len(covered) - len(parts)
        if len(diff) > self.MAX_DIFF_CHARS:
            return diff[: self.MAX_DIFF_CHARS], max(missing, 1)
        return diff, missing
