"""Tools for reviews that do work for apps.

The run's own repository and pull request bind every write; no argument can name another.
Files are read from the run's sandbox under ``/workspace/``.
"""

from typing import Literal

from langchain_core.tools import BaseTool
from pydantic import JsonValue, ValidationError

from openswe.prompts import apply_tool_descriptions
from openswe.review_apps.apps import ReviewApps, SandboxFile
from openswe.review_apps.browser import ReviewBrowser
from openswe.review_apps.comparisons import ComparisonPlan
from openswe.review_apps.outcomes import ReviewOutcomes
from openswe.run_config import RunConfig
from openswe.sandboxes.tool_runtime import ToolSurface
from openswe.utils.json_types import JsonObject


class ReviewAppTools:
    """The outcome, storage, comparison and sign-in tools enabled by a review's apps."""

    def __init__(self, apps: ReviewApps) -> None:
        self.apps = apps
        self.tools: list[BaseTool] = apply_tool_descriptions(
            [
                record_app_review_outcome,
                *([save_app_document] if apps.writes else []),
                *([plan_app_comparisons] if any(app.step.comparisons for app in apps.apps) else []),
            ]
        )

    @staticmethod
    async def of_run(cfg: RunConfig) -> ReviewAppTools | None:
        """The tools of a review that works for apps; None for any other run."""
        apps = await ReviewApps.of(cfg)
        return None if apps is None else ReviewAppTools(apps)

    @staticmethod
    async def of_thread(cfg: RunConfig) -> ReviewAppTools | None:
        """The tools of every app the review's thread may work for; None when none may."""
        apps = await ReviewApps.configured(cfg)
        return None if apps is None else ReviewAppTools(apps)

    async def offer_always(self, surface: ToolSurface) -> None:
        """Offers these tools, and the browser when an app browses, to every run of the
        thread, so its tools and prompt stay the same from run to run and keep the provider's
        cache. A run whose own apps don't use one has it disabled: ``offer`` gives a run
        only its own, and the browser works only in a run with ``surface.browser``."""
        session_tools = await ReviewBrowser.sign_in() if self.apps.browses else []
        surface.always_offered = {
            **surface.always_offered,
            **{tool.name: tool for tool in (*self.tools, *session_tools)},
        }
        surface.browser_offered = self.apps.browses

    async def offer(self, surface: ToolSurface) -> None:
        """Adds these tools to ``surface``, with the browser and its sign-in when an app
        browses."""
        session_tools: list[BaseTool] = []
        if self.apps.browses:
            session_tools = await ReviewBrowser.sign_in()
            surface.browser = await ReviewBrowser.spec()
        surface.base_tools = [*surface.base_tools, *self.tools, *session_tools]

    async def tool(self, name: str) -> BaseTool | None:
        """The tool a call names; the sign-in tool loads only when no other matches."""
        found = next((tool for tool in self.tools if tool.name == name), None)
        if found is not None or not self.apps.browses:
            return found
        session_tools = await ReviewBrowser.sign_in()
        return next((tool for tool in session_tools if tool.name == name), None)


async def plan_app_comparisons(app: str, surfaces: list[str] | None = None) -> dict[str, JsonValue]:
    """Start or recover the current review's comparison checklist."""
    cfg = RunConfig.from_runtime()
    try:
        apps = await ReviewApps.of(cfg)
        if apps is None or cfg.thread_id is None:
            raise ValueError("this review does no work for apps")
        plan = await ComparisonPlan.of(cfg, apps, apps.app(app), surfaces)
        return await plan.details(cfg.thread_id)
    except ValueError as exc:
        return {"success": False, "error": str(exc)}


async def save_app_document(
    app: str,
    collection: str,
    key: str,
    document: JsonObject,
    files: dict[str, str] | None = None,
) -> dict[str, JsonValue]:
    """Implement the `save_app_document` tool."""
    cfg = RunConfig.from_runtime()
    try:
        apps = await ReviewApps.of(cfg)
        if apps is None or cfg.thread_id is None:
            raise ValueError("this review does no work for apps")
        approved = apps.app(app)
        if approved.step.comparisons:
            if files or not key.endswith("/"):
                raise ValueError("Comparisons use the checklist's files and a key ending in /")
            plan = await ComparisonPlan.of(cfg, apps, approved)
            document, attachments = await plan.collect(cfg.thread_id, document)
        else:
            named = files or {}
            found = await SandboxFile.read(cfg.thread_id, list(named.values()))
            attachments = {name: found[path] for name, path in named.items()}
        stored = await apps.save(app, collection, key, document, attachments)
        if cfg.run_id and cfg.head_sha:
            await ReviewOutcomes(approved.id, apps.repository, apps.number).saved(
                cfg.run_id, cfg.head_sha, collection, stored
            )
    except (ValueError, ValidationError) as exc:
        return {"success": False, "error": str(exc)}
    result: dict[str, JsonValue] = {"success": True, "key": stored}
    if url := approved.result_url(apps.repository, apps.number):
        result["url"] = url
    return result


async def record_app_review_outcome(
    app: str,
    status: Literal["complete", "blocked", "failed", "skipped"],
    reason: str = "",
    retryable: bool = False,
) -> dict[str, JsonValue]:
    """Record the outcome of this run's work for an app."""
    cfg = RunConfig.from_runtime()
    try:
        apps = await ReviewApps.of(cfg)
        if apps is None or not cfg.run_id or not cfg.head_sha:
            raise ValueError("This run has no app review to finish")
        approved = apps.app(app)
        await ReviewOutcomes(approved.id, apps.repository, apps.number).finish(
            cfg.run_id,
            cfg.head_sha,
            status,
            reason,
            requires_result=bool(approved.step.writes),
            retryable=retryable,
        )
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    return {"success": True}
