"""Run-scoped checklists and matched evidence for apps that request visual comparisons."""

import asyncio
import json
from typing import Annotated, Literal, Self
from uuid import UUID, uuid7

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, ValidationError

from openswe.plugins.records import (
    MAX_DOCUMENT_BYTES,
    AttachmentName,
    DocumentScope,
    PluginDocuments,
)
from openswe.review_apps.apps import MAX_FILES, WORKSPACE, ReviewApp, ReviewApps, SandboxFile
from openswe.review_apps.outcomes import ReviewOutcomes
from openswe.run_config import RunConfig
from openswe.sandboxes.state import get_sandbox_backend
from openswe.utils.json_types import JsonObject

_PLANS = "review_comparisons"
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Comparison(BaseModel):
    """One checklist line. Apps can add their own scenario details."""

    model_config = ConfigDict(extra="allow", strict=True)

    title: Text
    path: Text | None = None
    id: AttachmentName | None = None
    status: Literal["complete"] = "complete"
    before_url: AttachmentName | None = None
    after_url: AttachmentName | None = None
    before_dark_url: AttachmentName | None = None
    after_dark_url: AttachmentName | None = None
    before_video_url: AttachmentName | None = None
    after_video_url: AttachmentName | None = None
    reason: Text | None = None
    tried: Text | None = None
    budget: bool = False

    def pairs(self, *, final: bool) -> dict[str, tuple[str, str]]:
        pairs = {}
        for kind, before, after in (
            ("light", self.before_url, self.after_url),
            ("dark", self.before_dark_url, self.after_dark_url),
            ("video", self.before_video_url, self.after_video_url),
        ):
            if before and after:
                pairs[kind] = (before, after)
            elif final and (before or after):
                raise ValueError(f"{self.title}: include both sides of the {kind} pair or neither")
        return pairs


class ComparisonPlan(BaseModel):
    """An immutable inventory apart from the editable checklist in the review's sandbox."""

    id: UUID = Field(default_factory=uuid7)
    release: UUID
    head_sha: str
    surfaces: list[Text] = Field(min_length=1)

    @property
    def directory(self) -> str:
        return f"review-{self.id}"

    @property
    def checklist(self) -> str:
        return f"{WORKSPACE}{self.directory}.jsonl"

    @classmethod
    async def of(
        cls, cfg: RunConfig, apps: ReviewApps, app: ReviewApp, surfaces: list[str] | None = None
    ) -> Self:
        if not app.step.comparisons or not cfg.run_id or not cfg.head_sha or not cfg.thread_id:
            raise ValueError("This run does not plan comparisons for that app")
        outcomes = ReviewOutcomes(app.id, apps.repository, apps.number)
        documents = PluginDocuments(app.id)
        scope = DocumentScope(repository=apps.repository)
        key = outcomes.key(cfg.run_id)
        stored = await documents.get(_PLANS, scope, key)
        if stored is None:
            if surfaces is None:
                raise ValueError("Call plan_app_comparisons with the full surface list first")
            plan = cls(release=app.release, head_sha=cfg.head_sha, surfaces=surfaces)
            if len(set(plan.surfaces)) != len(plan.surfaces):
                raise ValueError("Give each surface a distinct title")
            template = "".join(
                json.dumps({"title": title}) + "\n" for title in plan.surfaces
            ).encode()
            if len(template) > MAX_DOCUMENT_BYTES:
                raise ValueError("The comparison checklist is too large")
            backend = await get_sandbox_backend(cfg.thread_id)
            [upload] = await backend.aupload_files([(plan.checklist, template)])
            if upload.error:
                raise ValueError(f"Could not write {plan.checklist}: {upload.error}")
            stored = await documents.create(
                _PLANS, scope, key, plan.model_dump(mode="json"), by=None
            )
            if await outcomes.closed():
                await documents.delete(_PLANS, scope, key)
                raise ValueError("The pull request closed, so its comparison plan was not kept")
        plan = cls.model_validate(stored.document)
        if plan.release != app.release or plan.head_sha != cfg.head_sha:
            raise ValueError("This plan belongs to a different app release or commit")
        if surfaces is not None and [title.strip() for title in surfaces] != plan.surfaces:
            raise ValueError(f"A plan already exists. Append discoveries to {plan.checklist}")
        return plan

    async def rows(self, thread_id: str) -> dict[str, Comparison]:
        backend = await get_sandbox_backend(thread_id)
        [download] = await backend.adownload_files([self.checklist])
        if download.content is None:
            raise ValueError(f"Could not read {self.checklist}: {download.error}")
        if len(download.content) > MAX_DOCUMENT_BYTES:
            raise ValueError("The comparison checklist is too large")
        rows: dict[str, Comparison] = {}
        for index, line in enumerate(download.content.splitlines(), 1):
            if not line.strip():
                continue
            try:
                row = Comparison.model_validate_json(line)
            except ValidationError as exc:
                raise ValueError(f"{self.checklist}:{index}: {exc}") from exc
            if row.title in rows:
                raise ValueError(f"{self.checklist}:{index}: duplicate surface: {row.title}")
            rows[row.title] = row
        if absent := set(self.surfaces) - rows.keys():
            raise ValueError(
                f"Missing planned surfaces in {self.checklist}: {', '.join(sorted(absent))}"
            )
        return rows

    async def details(self, thread_id: str) -> dict[str, JsonValue]:
        rows = await self.rows(thread_id)
        remaining = MAX_FILES // 2
        pending = 0
        for row in rows.values():
            pairs = row.pairs(final=False)
            remaining -= len(pairs)
            if not ("light" in pairs or "dark" in pairs or (row.reason and row.tried)):
                pending += 1
        return {
            "success": True,
            "checklist": self.checklist,
            "directory": self.directory,
            "primary_pairs": max(0, min(pending, remaining)),
            "extra_pairs": max(0, remaining - pending),
        }

    async def attachments(
        self, thread_id: str, images: list[tuple[str, str]], videos: list[tuple[str, str]]
    ) -> dict[str, SandboxFile]:
        names = [name for pair in images + videos for name in pair]
        if len(names) > MAX_FILES or len(videos) > 3:
            raise ValueError(f"Use at most {MAX_FILES} files and three recording pairs")
        if len(set(names)) != len(names):
            raise ValueError("Each side of each comparison needs its own file")
        prefix = f"{WORKSPACE}{self.directory}/"
        found = await SandboxFile.read(thread_id, [prefix + name for name in names])
        files = {name: found[prefix + name] for name in names}
        for before, after in images:
            size = await asyncio.to_thread(files[before].dimensions)
            if size != await asyncio.to_thread(files[after].dimensions):
                raise ValueError(f"{before} and {after} must have the same dimensions")
        if any(
            not files[name].content_type.startswith("video/") for pair in videos for name in pair
        ):
            raise ValueError("Recording pairs must be videos")
        return files

    async def collect(
        self, thread_id: str, document: JsonObject
    ) -> tuple[JsonObject, dict[str, SandboxFile]]:
        report = document.get("report", {})
        if not isinstance(report, dict) or "coverage" in report or "scenarios" in report:
            raise ValueError("The checklist supplies report.coverage and report.scenarios")
        if (
            document.get("head_sha", self.head_sha) != self.head_sha
            or document.get("status", "complete") != "complete"
        ):
            raise ValueError("Save a completed comparison for the current head")
        rows = await self.rows(thread_id)
        scenarios: dict[str, JsonObject] = {}
        missed: list[JsonObject] = []
        images: list[tuple[str, str]] = []
        videos: list[tuple[str, str]] = []
        for row in rows.values():
            if not row.path:
                raise ValueError(f"{row.title}: add a path and a comparison or a blocker")
            pairs = row.pairs(final=True)
            if not pairs:
                if not row.reason or not (row.tried or row.budget):
                    raise ValueError(
                        f"{row.title}: missing a screenshot pair or a reason and what you tried"
                    )
                reason = f"{row.reason} Tried: {row.tried}" if row.tried else row.reason
                missed.append(
                    {"title": row.title, "path": row.path, "reason": reason, "budget": row.budget}
                )
                continue
            if video := pairs.pop("video", None):
                videos.append(video)
            if not pairs or not row.id or row.id in scenarios:
                raise ValueError(
                    f"{row.title}: each comparison needs a unique id and a screenshot pair"
                )
            if row.reason or row.budget:
                raise ValueError(f"{row.title}: a paired surface cannot also be missed")
            images.extend(pairs.values())
            scenarios[row.id] = row.model_dump(mode="json", exclude_defaults=True)
        if not scenarios:
            raise ValueError("A comparison needs at least one screenshot pair")
        if any(item["budget"] for item in missed) and len(scenarios) < MAX_FILES // 2:
            raise ValueError("Use the available primary pairs before claiming the file limit")
        files = await self.attachments(thread_id, images, videos)
        coverage = {"surfaces": list(dict.fromkeys([*self.surfaces, *rows])), "missed": missed}
        return {
            **document,
            "status": "complete",
            "head_sha": self.head_sha,
            "report": {**report, "coverage": coverage, "scenarios": list(scenarios.values())},
        }, files
