"""The review scout run: its catalog and its preparation.

Plans a pull request's shared walkthrough in the background: places every
changed line in a chunk or in Other, and records a summary of the human input
behind the change. Runs on its own thread per PR. On a new head it only places
the lines the carried-over plan does not already cover, and when there are
none it finishes without a model call.
"""

import asyncio
import logging
import re
import uuid
from typing import Any, NotRequired

from deepagents.backends.protocol import SandboxBackendProtocol
from deepagents.middleware.subagents import GENERAL_PURPOSE_SUBAGENT
from langchain_core.messages import HumanMessage
from langchain_core.tools import BaseTool
from langgraph.graph.state import RunnableConfig
from langgraph.runtime import Runtime
from runtime_api.models import DEFAULT_LLM_REASONING, provider_model_kwargs
from runtime_api.provenance import Provenance

from openswe.dashboard.options import gate_fable_model
from openswe.dashboard.settings_cache import cached_settings
from openswe.execution import ExecutionProfile
from openswe.github.app import get_github_app_installation_token_with_expiry
from openswe.github.pull_request_key import PullRequestKey
from openswe.github.pull_request_status import PullRequestClient
from openswe.github.thread_token import cache_github_token_for_thread
from openswe.middleware import (
    BasePrepareRunMiddleware,
)
from openswe.middleware.prepare_run import PrepareRunState
from openswe.prompt import SystemPrompt
from openswe.prompts import apply_tool_descriptions, prompt
from openswe.review.author_guidance import SteeringHistory
from openswe.review_scout.launch import ReviewScoutTarget
from openswe.run_config import RunConfig
from openswe.runtime import (
    DEFAULT_LLM_MAX_TOKENS,
    ensure_sandbox_for_thread,
    get_cached_sandbox_backend,
)
from openswe.sandboxes.repo_prep import ReviewRepoPreparationError, prepare_review_repo_or_raise
from openswe.sandboxes.tool_runtime import ModelChoice, SurfaceModels, SurfaceSubagent, ToolSurface
from openswe.tools.plan_walkthrough import (
    walkthrough_move_to_other,
    walkthrough_plan_chunk,
    walkthrough_read,
    walkthrough_split_hunks,
)
from openswe.tools.record_human_input import record_human_input
from openswe.ui_invalidations import Topic
from openswe.utils.startup_trace import asubphase
from openswe.walkthrough.checkout import CheckoutError, CheckoutRateLimited, PinnedCheckout
from openswe.walkthrough.planner import READ_BUDGET_CHARS, PlannerUnavailableError, PlanWorkspace
from openswe.walkthrough.record import PlanMovedError, Walkthrough

logger = logging.getLogger(__name__)

_CLOSING_TITLE_TAG_RE = re.compile(r"</\s*pr_title\s*>", re.IGNORECASE)


class ReviewScoutState(PrepareRunState):
    scout_nothing_to_plan: NotRequired[bool]
    human_input_summary: NotRequired[str]
    has_human_input: NotRequired[bool]


async def _workspace(backend: SandboxBackendProtocol, cfg: RunConfig) -> PlanWorkspace:
    if cfg.repo is None or cfg.pr_number is None:
        raise PlannerUnavailableError("review scout run is missing its pull request")
    return await PlanWorkspace.locate(
        backend, owner=cfg.repo.owner, repo=cfg.repo.name, number=cfg.pr_number
    )


async def _ensure_scout_sandbox(thread_id: str, cfg: RunConfig) -> SandboxBackendProtocol:
    repo_name = cfg.repo.name if cfg.repo else ""
    repositories = [repo_name] if repo_name else None
    token, expires_at = await get_github_app_installation_token_with_expiry(
        repositories=repositories
    )
    if not token:
        raise RuntimeError(
            f"GitHub App installation token unavailable for scout thread {thread_id}"
        )
    cache_github_token_for_thread(
        thread_id, token, expires_at=expires_at, is_bot_token=True, repositories=repositories
    )
    # Like the reviewer's, a scout sandbox holds only a checkout every run re-derives.
    return await ensure_sandbox_for_thread(
        thread_id,
        abandon_unreachable=True,
    )


class PrepareReviewScoutRunMiddleware(BasePrepareRunMiddleware):
    state_schema = ReviewScoutState

    def __init__(self, *, thread_id: str, config: RunnableConfig) -> None:
        self._thread_id = thread_id
        self._config = config

    def _prepare_config_fingerprint(self) -> object:
        cfg = RunConfig.from_config(self._config)
        return {
            "invocation_id": cfg.invocation_id,
            "thread_id": self._thread_id,
            "repo": cfg.repo.model_dump() if cfg.repo else None,
            "pr_number": cfg.pr_number,
            "base_sha": cfg.base_sha,
            "head_sha": cfg.head_sha,
        }

    @staticmethod
    async def _first_page(workspace: PlanWorkspace) -> HumanMessage | None:
        """Give the scout the default walkthrough read, leaving the tool as a fallback."""
        try:
            async with asubphase("walkthrough_read"), asyncio.timeout(5):
                page = await workspace.read()
        except Exception:  # noqa: BLE001
            logger.warning("Could not preload the walkthrough diff", exc_info=True)
            return None
        # The reader adds lockfile notes and a continuation after budgeting the diff.
        # Leave oversized pages to the tool's normal offloading instead of cutting off the cursor.
        if len(page) > READ_BUDGET_CHARS:
            return None
        return HumanMessage(
            content=f"{prompt('review-scout/first-page')}\n\n{page}",
            additional_kwargs=Provenance.harness("walkthrough_diff").stamp(),
        )

    async def _prepare(self, state: PrepareRunState, runtime: Runtime) -> dict[str, Any]:  # noqa: ARG002
        cfg = RunConfig.from_config(self._config)
        if cfg.repo is None or cfg.pr_number is None or not cfg.base_sha or not cfg.head_sha:
            raise RuntimeError("review scout run is missing its pull request")
        backend = await _ensure_scout_sandbox(self._thread_id, cfg)
        checkout = await PinnedCheckout.locate(backend, cfg.repo.name)
        work_dir = checkout.repo_dir.rpartition("/")[0]
        nothing_to_plan = {
            "work_dir": work_dir,
            "rendered_system_prompt": "",
            "scout_nothing_to_plan": True,
            "has_human_input": False,
        }
        for attempt in range(2):
            failure: ReviewRepoPreparationError | None = None
            try:
                await prepare_review_repo_or_raise(
                    backend,
                    work_dir=work_dir,
                    repo_owner=cfg.repo.owner,
                    repo_name=cfg.repo.name,
                    head_sha=cfg.head_sha,
                    pr_number=cfg.pr_number,
                    base_sha=cfg.base_sha,
                )
            except ReviewRepoPreparationError as exc:
                failure = exc
                logger.warning(
                    "Review scout repository preparation failed",
                    extra={"pr_number": cfg.pr_number, "prep_attempt": attempt + 1},
                    exc_info=True,
                )
            # Each retry needs a fresh snapshot, even if the previous head check succeeded.
            against = None
            try:
                async with PullRequestClient.as_app(
                    cfg.repo.owner, cfg.repo.name, cfg.pr_number
                ) as pull:
                    head, against = await pull.checkout_refs()
                    if head != cfg.head_sha:
                        logger.info(
                            "Review scout head is stale; nothing to plan",
                            extra={"pr_number": cfg.pr_number, "scout_head_sha": cfg.head_sha},
                        )
                        return nothing_to_plan
            except Exception:  # noqa: BLE001
                logger.warning(
                    "Review scout could not check the current pull request head",
                    extra={"pr_number": cfg.pr_number, "scout_head_sha": cfg.head_sha},
                    exc_info=True,
                )
            if failure is None:
                break
            if attempt == 1:
                raise RuntimeError(
                    f"review scout could not check out the pull request: {failure}"
                ) from failure
            await asyncio.sleep(3)
        try:
            await checkout.pin(
                full_name=cfg.repo.full_name,
                pr_number=cfg.pr_number,
                head_sha=cfg.head_sha,
                against=against,
            )
        except CheckoutRateLimited as exc:
            # Robin's installation is out of GitHub quota; failing would only lose this head.
            target = ReviewScoutTarget.of_run(cfg)
            if target is None:
                raise
            await target.retry_at(exc.retry_at)
            logger.warning(
                "Review scout delayed by a GitHub rate limit",
                extra={**target.log_extra, "scout_retry_at": exc.retry_at.isoformat()},
            )
            return nothing_to_plan
        if (target := ReviewScoutTarget.of_run(cfg)) is not None:
            # This run got past the rate limit, so an earlier run's queued retry is moot.
            await target.cancel_retry()
        try:
            workspace = await _workspace(backend, cfg)
        except PlanMovedError:
            # A newer head's scout owns the plan now.
            logger.info(
                "Review scout head is stale; nothing to plan",
                extra={"pr_number": cfg.pr_number, "scout_head_sha": cfg.head_sha},
            )
            workspace = None
        if workspace is None or workspace.complete:
            return nothing_to_plan
        # The pull request is named only in the run context, so a scout's first model call
        # reads its instructions and Robin's execution prompt from other scouts' cache.
        execution = ExecutionProfile.current()
        system_prompt = SystemPrompt(
            shared=prompt(
                "review-scout/main",
                concise_walkthrough=await workspace.pull_request.concise_walkthrough(),
            ),
            execution=execution.prompt() if execution is not None else "",
        )
        run_context = prompt(
            "review-scout/run-context",
            pr_number=cfg.pr_number,
            repo_full_name=cfg.repo.full_name,
            pr_title=_CLOSING_TITLE_TAG_RE.sub("</pr_title_>", cfg.pr_title or ""),
            repo_dir=checkout.repo_dir,
            carried=bool(workspace.plan.chunks),
            plan=workspace.status().model_dump(),
        )
        async with asyncio.TaskGroup() as group:
            read = group.create_task(self._first_page(workspace))
            history = await SteeringHistory.load(cfg.repo.owner, cfg.repo.name, cfg.pr_number)
        if history is not None:
            human_input = prompt("review-scout/human-input", messages=history.messages_block())
            run_context = f"{run_context}\n\n{human_input}"
        messages = [
            HumanMessage(
                content=run_context,
                id=f"run-context:{uuid.uuid4()}",
                additional_kwargs=Provenance.harness("run_context").stamp(),
            )
        ]
        # Only the run context is restored after compaction. The diff can age out like a tool result.
        if (first_page := read.result()) is not None:
            messages.append(first_page)
        return {
            "work_dir": work_dir,
            **system_prompt.state(),
            "messages": messages,
            "scout_nothing_to_plan": False,
            "human_input_summary": "",
            "has_human_input": history is not None,
        }


async def finish_scout_plan(
    thread_id: str, config: RunnableConfig, human_input_summary: str
) -> None:
    """Send whatever the scout left unplanned to Other, and keep what people asked for."""
    cfg = RunConfig.from_config(config)
    if cfg.repo is None or cfg.pr_number is None or not cfg.head_sha:
        return
    extra = {
        "pr_repo_full_name": cfg.repo.full_name,
        "pr_number": cfg.pr_number,
        "scout_head_sha": cfg.head_sha,
    }
    target = ReviewScoutTarget.of_run(cfg)
    if target is not None and await target.delayed_until() is not None:
        # This run is waiting out a GitHub rate limit; its retry plans this head.
        logger.info("Review scout delayed; leaving the plan to its retry", extra=extra)
        return
    try:
        workspace = await _workspace(get_cached_sandbox_backend(thread_id), cfg)
        settled = await workspace.settle()
    except PlanMovedError:
        logger.info("Review scout head is stale; leaving the plan to the newer head", extra=extra)
        return
    except CheckoutError, PlannerUnavailableError:
        logger.exception("Review scout could not finish its plan", extra=extra)
        return
    if human_input_summary:
        await Walkthrough.set_human_input(workspace.pull_request.id, human_input_summary)
    await Topic.PULL_REQUESTS.invalidate(
        key=PullRequestKey.of(cfg.repo.owner, cfg.repo.name, cfg.pr_number)
    )
    logger.info(
        "Review scout finished its plan",
        extra={
            **extra,
            "scout_chunks": len(workspace.plan.chunks),
            "scout_settled_lines": settled,
        },
    )


async def scout_models(cfg: RunConfig) -> SurfaceModels:
    """The globally configured model for the review scout and its reading subagent."""
    settings = await cached_settings()
    model_id, effort = settings.review_scout_model
    model_id, effort = gate_fable_model(model_id, effort, fable_enabled=settings.fable_enabled)
    choice = ModelChoice(
        model_id,
        dict(
            provider_model_kwargs(
                model_id,
                effort,
                max_tokens=DEFAULT_LLM_MAX_TOKENS,
                openai_reasoning_default=DEFAULT_LLM_REASONING,
            )
        ),
    )
    return SurfaceModels(main=choice, subagent=choice)


def scout_tools() -> list[BaseTool]:
    """The scout's tools, wherever the graph that calls them runs."""
    return apply_tool_descriptions(
        [
            walkthrough_read,
            walkthrough_plan_chunk,
            walkthrough_split_hunks,
            walkthrough_move_to_other,
            record_human_input,
        ]
    )


async def review_scout_catalog(config: RunnableConfig, surface: ToolSurface) -> None:
    """Work out a scout run into ``surface``: its tools, models, subagents and loop rules."""
    cfg = RunConfig.from_config(config)
    if cfg.thread_id is None:
        raise ValueError("A scout run needs a thread")

    models = await scout_models(cfg)

    surface.base_tools = scout_tools()
    surface.models = models
    # Of the scout's own tools, a subagent gets only the reader: with the planning tools
    # and `record_human_input` it would place hunks while the scout plans and record its
    # own brief as the people's input. MDA gives it the file and shell tools regardless.
    surface.subagents = [
        SurfaceSubagent(
            name=GENERAL_PURPOSE_SUBAGENT["name"],
            description=prompt("review-scout/subagent-description"),
            system_prompt=prompt("review-scout/subagent"),
            tools=(walkthrough_read.__name__,),
        )
    ]
