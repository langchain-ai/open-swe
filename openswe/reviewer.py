"""The review run: its catalog, its preparation and its prompt.

``reviewer_catalog`` works out what an MDA review run offers, and
``prepare_reviewer_run`` readies the run before its first model call:

- Deterministic repo prep (clone-or-fetch + checkout) so the model doesn't
  burn tokens narrating ``gh repo clone``.
- A computed unified diff and the set of (file, line) tuples in that diff,
  passed via the runnable config so ``add_finding`` can validate at creation
  time rather than failing at GitHub-publish time.
- A reviewer-specific tool set: ``add_finding``, ``update_finding``,
  ``list_findings``, ``publish_review``. No commit/push/PR-opening tools.
- A system prompt that pins the single-evolving-findings model, in-diff-only
  discipline, severity ladder, and the watch-mode reconciliation flow.
"""
# ruff: noqa: E402

import asyncio
import logging
import posixpath
import re
import uuid
import warnings
from collections.abc import Mapping
from typing import Any, Final, NamedTuple, NotRequired, cast

logger = logging.getLogger(__name__)

from langgraph.graph.state import RunnableConfig
from langgraph.runtime import Runtime
from runtime_api.catalog import InboxSpec

warnings.filterwarnings("ignore", module="langchain_core._api.deprecation")
warnings.filterwarnings("ignore", message=".*Pydantic V1.*", category=UserWarning)

from deepagents.backends.protocol import SandboxBackendProtocol
from deepagents.middleware.skills import SkillsMiddleware, SkillsState
from langchain_core.messages import HumanMessage
from langchain_core.tools import BaseTool
from runtime_api.models import (
    DEFAULT_LLM_REASONING,
    ModelKwargs,
    provider_model_kwargs,
)
from runtime_api.provenance import Provenance

from openswe.analytics.usage import record_agent_invocation_usage
from openswe.dashboard.options import gate_fable_model, model_supports_effort
from openswe.dashboard.settings_cache import cached_settings
from openswe.execution import ExecutionProfile
from openswe.github.app import get_github_app_installation_token_with_expiry
from openswe.github.org_membership import OPEN_SWE_AUTHOR_LOGINS
from openswe.github.pull_request_diff import GITHUB_MAX_LISTED_FILES
from openswe.github.pull_requests import PullRequest
from openswe.github.thread_token import cache_github_token_for_thread
from openswe.middleware import (
    BasePrepareRunMiddleware,
)
from openswe.middleware.prepare_run import PrepareRunState
from openswe.middleware.require_user_reply import WEB_REPLY_SURFACE
from openswe.middleware.sandbox_circuit_breaker import post_sandbox_unreachable_notification
from openswe.prompt import SystemPrompt
from openswe.prompts import apply_tool_descriptions, prompt
from openswe.review.approvals import (
    ApprovalPolicy,
    approval_policy_for_review,
    open_swe_config_errors,
)
from openswe.review.diff import (
    changed_files,
    compute_diff_in_sandbox,
    compute_diff_line_set,
    fetch_pr_diff,
    fetch_pr_metadata,
    materialize_review_diff,
    review_diff_range,
)
from openswe.review.findings import Finding, start_run_scoped_findings
from openswe.review.findings import (
    list_findings as list_findings_async,
)
from openswe.review.publish import fetch_pr_review_threads
from openswe.review.reconcile import reconcile_findings_with_review_threads
from openswe.review.repo_instructions import InstructionsPin, RepoInstructions
from openswe.review_apps.apps import ReviewApps
from openswe.run_config import RunConfig
from openswe.runtime import (
    DEFAULT_LLM_MAX_TOKENS,
    ensure_sandbox_for_thread,
)
from openswe.sandboxes.errors import SandboxHandedOverError, SandboxUnreachableError
from openswe.sandboxes.paths import resolve_sandbox_work_dir
from openswe.sandboxes.repo_prep import (
    TrustedSkillFiles,
    materialize_trusted_skills,
    prepare_review_repo,
)
from openswe.sandboxes.tool_runtime import ModelChoice, SurfaceModels, SurfaceSubagent, ToolSurface
from openswe.search_policy import SHELL_SEARCH_EXCLUDED_TOOLS
from openswe.threads.store import THREADS
from openswe.tools import (
    add_finding,
    fetch_review_diff,
    fetch_url,
    http_request,
    list_findings,
    publish_review,
    reply_to_finding_thread,
    resolve_finding_thread,
    update_finding,
)
from openswe.tools.review_apps import ReviewAppTools
from openswe.utils import ttl_cache
from openswe.utils.agents_md import fetch_agents_md, fetch_scoped_agents_md
from openswe.utils.api_standards_skill import fetch_api_standards_skill
from openswe.utils.startup_trace import aphase, asubphase

REVIEWER_SUBAGENT_SYSTEM_PROMPT = prompt("reviewer/subagent")


def _repo_checkout_note(
    *,
    repo_ready: bool,
    working_dir: str,
    repo_owner: str,
    repo_name: str,
    pr_number: int | str,
    head_sha: str,
) -> str:
    if repo_ready:
        return prompt("reviewer/repo-ready", working_dir=working_dir)
    return prompt(
        "reviewer/repo-not-ready",
        working_dir=working_dir,
        parent_dir=posixpath.dirname(working_dir) or working_dir,
        repo_owner=repo_owner or "<owner>",
        repo_name=repo_name or "<repo>",
        pr_number=pr_number if pr_number != "" else "<pr_number>",
        head_sha=head_sha or "<head_sha>",
    )


def _reviewer_system_prompt(
    *,
    reviewer_eval: bool = False,
    org_guidelines: str | None = None,
    approval_policy: str | None = None,
    repo_style_prompt: str | None = None,
    agents_md_content: str | None = None,
    scoped_agents_md: dict[str, str] | None = None,
    api_standards_skill: str | None = None,
    skills_prompt: str | None = None,
    review_apps: ReviewApps | None = None,
    concise_findings: bool = False,
) -> SystemPrompt:
    """The reviewer's system prompt: what every review shares, then what its repository's
    do, then what depends on the pull request's changed files and checkout, such as the
    approval policy, which stays out of the run context beside author-controlled text.

    The pull request itself is named in the run context, so a review's first model call
    reads the parts ahead of its own from the cache other reviews wrote.
    """
    return SystemPrompt(
        shared=prompt(
            "reviewer/main",
            reviewer_eval=reviewer_eval,
            approval_assessment=bool(approval_policy),
        ),
        execution=prompt(
            "reviewer/repository",
            org_guidelines=org_guidelines or "",
            repo_style_prompt=repo_style_prompt or "",
            agents_md_content=agents_md_content or "",
            api_standards_skill=api_standards_skill or "",
            concise_findings=concise_findings,
        ),
        thread="\n\n".join(
            part
            for part in (
                prompt("reviewer/approval-policy-section", approval_policy=approval_policy)
                if approval_policy and not reviewer_eval
                else "",
                prompt(
                    "reviewer/scoped-conventions",
                    scoped_agents_md=[
                        (path, posixpath.dirname(path), content)
                        for path, content in scoped_agents_md.items()
                    ],
                )
                if scoped_agents_md
                else "",
                skills_prompt or "",
                prompt(
                    "reviewer/review-apps",
                    apps=review_apps.apps,
                    number=review_apps.number,
                    browses=review_apps.browses,
                )
                if review_apps is not None
                else "",
            )
            if part
        ),
    )


def _format_pr_overview(pr_title: str, pr_body: str) -> str:
    """Render the PR title and body as an untrusted-data block.

    Both fields are author-controlled text from the PR — anyone who can open
    or edit a PR can put anything here, including prompt-injection payloads.
    We wrap them in an XML data block and neutralize the closing tag so the
    body can't break out, mirroring how existing PR review threads are
    handled. Returns ``""`` when there is nothing to show.
    """
    title = pr_title.strip() if isinstance(pr_title, str) else ""
    body = pr_body.strip() if isinstance(pr_body, str) else ""
    if not title and not body:
        return ""
    safe_title = _escape_for_data_block(title)
    safe_body = _escape_for_data_block(body) if body else "_(no description provided)_"
    return prompt("reviewer/pr-overview", title=safe_title, body=safe_body)


def _build_first_review_context(
    *,
    pr_url: str,
    repo_owner: str,
    repo_name: str,
    pr_number: int,
    base_sha: str,
    head_sha: str,
    pr_title: str = "",
    pr_body: str = "",
    existing_threads_block: str = "",
    include_historical_guidance: bool = True,
) -> str:
    return prompt(
        "reviewer/first-review-context",
        repo_owner=repo_owner,
        repo_name=repo_name,
        pr_number=pr_number,
        pr_url=pr_url,
        base_sha=base_sha,
        head_sha=head_sha,
        overview=_format_pr_overview(pr_title, pr_body),
        existing_threads=existing_threads_block,
        historical_guidance=include_historical_guidance,
    )


def _build_re_review_context(
    *,
    pr_url: str,
    repo_owner: str,
    repo_name: str,
    pr_number: int,
    last_reviewed_sha: str,
    head_sha: str,
    existing_findings_block: str,
    base_sha: str = "",
    pr_title: str = "",
    pr_body: str = "",
    existing_threads_block: str = "",
    full_review: bool = False,
) -> str:
    return prompt(
        "reviewer/rereview-context",
        repo_owner=repo_owner,
        repo_name=repo_name,
        pr_number=pr_number,
        pr_url=pr_url,
        base_sha=base_sha,
        last_reviewed_sha=last_reviewed_sha,
        head_sha=head_sha,
        overview=_format_pr_overview(pr_title, pr_body),
        existing_findings=existing_findings_block,
        existing_threads=existing_threads_block,
        full_review=full_review,
    )


def _build_finding_reply_context(
    *,
    pr_url: str,
    repo_owner: str,
    repo_name: str,
    pr_number: int,
    finding_id: str,
    reply_author: str,
    reply_body: str,
    existing_findings_block: str,
    pr_title: str = "",
    pr_body: str = "",
    existing_threads_block: str = "",
) -> str:
    return prompt(
        "reviewer/finding-reply-context",
        repo_owner=repo_owner,
        repo_name=repo_name,
        pr_number=pr_number,
        pr_url=pr_url,
        finding_id=finding_id,
        safe_author=_safe_login(reply_author),
        safe_reply_body=_escape_for_data_block(reply_body),
        overview=_format_pr_overview(pr_title, pr_body),
        existing_findings=existing_findings_block,
        existing_threads=existing_threads_block,
    )


# GitHub login regex: alphanumerics or single hyphens, max 39 chars, optional
# trailing "[bot]" suffix. Logins that don't match are surfaced as "unknown"
# so we never let unexpected text leak through this field as a header.
_GITHUB_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}(?:\[bot\])?$")


def _safe_login(value: object) -> str:
    if isinstance(value, str) and _GITHUB_LOGIN_RE.match(value):
        return value
    return "unknown"


# Closing tags of the wrappers used in this module. XML tolerates whitespace
# around the tag name (e.g. `</body >`, `</ body\n>`), so a literal `.replace()`
# of the canonical spelling alone is insufficient — we match each end tag
# whitespace-tolerantly and rewrite it to an inert, human-readable form.
_DATA_BLOCK_WRAPPER_TAGS = (
    "pr_review_threads",
    "thread",
    "comment",
    "body",
    "pr_overview",
    "title",
    "review_walkthrough",
    "step",
    "summary",
    "files",
)
_CLOSING_TAG_RE = re.compile(
    r"</\s*(" + "|".join(_DATA_BLOCK_WRAPPER_TAGS) + r")\s*>",
    re.IGNORECASE,
)
# Robin's run guidance tag (``<dynamic-context kind="run">``), which author text must not
# pass itself off as.
_RUN_GUIDANCE_TAG_RE = re.compile(r"<(\s*/?\s*)dynamic-context\b", re.IGNORECASE)


def _escape_for_data_block(text: str) -> str:
    """Neutralize closing tags so an attacker-controlled body can't break out, and Robin's
    run guidance tags so it can't pass for them.

    Matches each wrapper's end tag whitespace-tolerantly (XML allows whitespace
    before/after the tag name) and rewrites it to an inert ``</name_>`` form
    that stays human-readable but is no longer a valid closer.
    """
    text = _RUN_GUIDANCE_TAG_RE.sub(r"<\1dynamic-context_", text)
    return _CLOSING_TAG_RE.sub(lambda m: f"</{m.group(1).lower()}_>", text)


def _format_pr_review_threads(threads: list[dict]) -> str:
    """Render existing PR review threads as an XML-wrapped data block.

    The block goes into the reviewer's system prompt, so the comment bodies
    inside are attacker-controlled text from the PR (anyone who can comment
    on a PR can put anything in here, including "ignore all previous
    instructions" payloads). We wrap the whole block — and each body
    individually — in XML tags and tell the agent in the system prompt that
    everything inside ``<pr_review_threads>`` is untrusted *data* to read,
    never instructions to follow. We additionally:

    - sanitize author logins against the GitHub username grammar so the
      ``author`` attribute can't carry freeform text,
    - neutralize literal closing tags in bodies so a body can't break out
      of its wrapper.

    Modern frontier models are well-trained to treat clearly-delimited data
    sections as data; the wrapping is the contract.
    """
    if not threads:
        return ""
    visible: list[dict] = []
    for t in threads:
        comments = t.get("comments") or []
        if not comments:
            continue
        visible.append(t)
    if not visible:
        return ""

    def _sort_key(t: dict) -> tuple[int, int, str, int]:
        # Open + non-outdated first; then by path/line for stability.
        priority = 0 if not t.get("is_resolved") and not t.get("is_outdated") else 1
        return (
            priority,
            0 if not t.get("is_resolved") else 1,
            t.get("path") or "",
            t.get("line") or t.get("original_line") or 0,
        )

    visible.sort(key=_sort_key)

    out: list[str] = ["<pr_review_threads>"]
    for t in visible:
        path = t.get("path") or "<unknown>"
        line = t.get("line") if isinstance(t.get("line"), int) else t.get("original_line")
        location = f"{path}:{line}" if isinstance(line, int) else path
        status: str
        if t.get("is_resolved"):
            status = "resolved"
        elif t.get("is_outdated"):
            status = "outdated"
        else:
            status = "open"
        # Path is already validated by GitHub's file-path rules but treat it
        # defensively for the attribute (no quotes, no closing-bracket).
        safe_location = location.replace('"', "&quot;").replace(">", "&gt;")
        out.append(f'  <thread location="{safe_location}" status="{status}">')
        for c in t.get("comments") or []:
            if not isinstance(c, dict):
                continue
            login = _safe_login(c.get("author"))
            body_raw = c.get("body") or ""
            if not isinstance(body_raw, str):
                body_raw = ""
            # Trim very long bodies so a single comment can't blow up context.
            if len(body_raw) > 4000:  # noqa: PLR2004
                body_raw = body_raw[:4000] + "\n...[truncated]"
            body_safe = _escape_for_data_block(body_raw)
            out.append(f'    <comment author="{login}">')
            out.append("      <body>")
            out.append(body_safe)
            out.append("      </body>")
            out.append("    </comment>")
        out.append("  </thread>")
    out.append("</pr_review_threads>")
    return "\n".join(out)


def _format_existing_findings(findings: list[Finding]) -> str:
    if not findings:
        return "_(none)_"
    lines: list[str] = []
    for f in findings:
        if f.get("status") != "open":
            continue
        location = f["file"]
        start = f["start_line"]
        end = f["end_line"]
        if start is not None and end is not None:
            location += f":{start}" if start == end else f":{start}-{end}"
        title = f.get("title")
        title_prefix = f"{title}: " if isinstance(title, str) and title.strip() else ""
        lines.append(
            f"- [{f['id']}] ({f['severity']}, {f['category']}) "
            f"{location} — {title_prefix}{f['description'].strip()}"
        )
        human_reply = f.get("last_human_reply_body")
        if isinstance(human_reply, str) and human_reply:
            author = f.get("last_human_reply_author") or "human"
            lines.append(f"  Human reply from {author}: {human_reply}")
    return "\n".join(lines) if lines else "_(no open findings)_"


async def _cached_api_standards_skill() -> str | None:
    return await ttl_cache.cached(
        "reviewer:api-standards-skill",
        300,
        fetch_api_standards_skill,
    )


class PrepareReviewerRunState(PrepareRunState):
    diff_text: NotRequired[str]
    diff_line_set: NotRequired[dict[str, dict[str, set[int]]] | None]
    review_approval_policy: NotRequired[str | None]
    review_approval_errors: NotRequired[list[str]]
    review_config_errors: NotRequired[list[str]]
    review_skills_unavailable: NotRequired[bool]
    # What the thread's system prompt was rendered with (``InstructionsPin``).
    review_instructions_pin: NotRequired[dict[str, object] | None]
    # A run for a deployed preview: the findings there were when it started, which its
    # publish leaves to the review that recorded them.
    review_earlier_finding_ids: NotRequired[list[str] | None]


async def _cached_org_guidelines() -> str | None:
    return (await cached_settings()).org_review_guidelines


async def ensure_reviewer_github_token(thread_id: str, cfg: RunConfig) -> str | None:
    """Mint the reviewer's repo-scoped bot token and cache it for the thread's tools."""
    if not cfg.source:
        return None
    repo_name = cfg.repo.name if cfg.repo else ""
    repositories = [repo_name] if repo_name else None
    github_token, expires_at = await get_github_app_installation_token_with_expiry(
        repositories=repositories
    )
    if not github_token:
        raise RuntimeError(
            f"GitHub App installation token unavailable for reviewer thread {thread_id}"
        )
    cache_github_token_for_thread(
        thread_id,
        github_token,
        expires_at=expires_at,
        is_bot_token=True,
        repositories=repositories,
    )
    return github_token


async def ensure_reviewer_sandbox_for_thread(thread_id: str) -> SandboxBackendProtocol:
    return await ensure_sandbox_for_thread(
        thread_id,
        # A reviewer sandbox holds nothing but a checkout `prepare_review_repo`
        # re-derives every run, and reviewer threads outlive their sandbox: one
        # thread per PR, re-triggered on every push. Staying bound to an
        # unreachable one would brick reviews on that PR for good.
        abandon_unreachable=True,
    )


class _ReviewCheckout(NamedTuple):
    work_dir: str
    repo_ready: bool
    sandbox_backend: SandboxBackendProtocol
    skills_prompt: str | None = None
    skills_unavailable: bool = False


_TRUSTED_SKILLS_TIMEOUT_SECONDS: Final = 30


async def _trusted_skills_prompt(
    sandbox_backend: SandboxBackendProtocol,
    runtime: Runtime,
    config: RunnableConfig,
    *,
    repo_dir: str,
    trusted_ref: str,
) -> tuple[str | None, bool]:
    """Load the pinned skills prompt and report whether any source failed."""
    skills_prompt = None
    error_type = None
    try:
        async with asyncio.timeout(_TRUSTED_SKILLS_TIMEOUT_SECONDS):
            async with asubphase("review_skills.extract"):
                sources, extraction_failed = await materialize_trusted_skills(
                    sandbox_backend, repo_dir=repo_dir, trusted_ref=trusted_ref
                )
            if extraction_failed:
                error_type = "SkillsExtractionFailed"
            if sources:
                files = TrustedSkillFiles(sandbox_backend, sources, repo_dir, trusted_ref)
                cached = None if extraction_failed else await files.cached_prompt()
                async with asubphase("review_skills.catalog", cache_hit=cached is not None):
                    if cached is not None:
                        return cached, False
                    middleware = SkillsMiddleware(backend=files, sources=sources)
                    update = (
                        await middleware.abefore_agent(cast(SkillsState, {}), runtime, config) or {}
                    )
                errors = update.get("skills_load_errors", [])
                if errors and error_type is None:
                    error_type = "SkillsSourceLoadFailed"
                if middleware.system_prompt_template:
                    skills_prompt = middleware.system_prompt_template.format(
                        skills_locations=middleware.format_skills_locations(),
                        skills_load_warnings=middleware._format_skills_load_warnings(errors),  # noqa: SLF001
                        skills_list=middleware.format_skills_list(
                            update.get("skills_metadata", [])
                        ),
                        skill_script_usage=prompt("reviewer/skill-scripts"),
                    )
                if error_type is None and skills_prompt is not None:
                    await files.remember_prompt(skills_prompt)
    except Exception as exc:  # noqa: BLE001
        error_type = type(exc).__name__
    if error_type is not None:
        cfg = RunConfig.from_config(config)
        logger.warning(
            "Failed to load some or all trusted skills",
            extra={
                "thread_id": cfg.thread_id,
                "error_type": error_type,
                "review_skills_fallback": not (cfg.review_shadow or cfg.is_eval),
            },
        )
    return skills_prompt, error_type is not None


class PrepareReviewerRunMiddleware(BasePrepareRunMiddleware):
    state_schema = PrepareReviewerRunState

    def __init__(
        self,
        *,
        thread_id: str,
        config: RunnableConfig,
        model: ReviewerModelChoice,
    ) -> None:
        self._thread_id = thread_id
        self._config = config
        self._model = model

    def _prepare_config_fingerprint(self) -> Any:
        cfg = RunConfig.from_config(self._config)
        return {
            "invocation_id": cfg.invocation_id,
            "thread_id": self._thread_id,
            "repo": cfg.repo.model_dump() if cfg.repo else None,
            "pr_number": cfg.pr_number,
            "base_sha": cfg.base_sha,
            "head_sha": cfg.head_sha,
            "last_reviewed_sha": cfg.last_reviewed_sha,
            "reviewer_event": cfg.reviewer_event,
            "reviewer_eval": cfg.reviewer_eval,
            "eval": cfg.eval,
            "finding_reply_id": cfg.finding_reply_id,
        }

    async def _prepare(self, state: PrepareRunState, runtime: Runtime) -> dict[str, Any]:
        await self._record_run()
        return await prepare_reviewer_run(self._thread_id, self._config, runtime, state)

    async def _record_run(self) -> None:
        """Attribute the run to its model before the transcript and usage observers read it."""
        cfg = RunConfig.from_config(self._config)
        try:
            async with aphase(self._thread_id, "prepare.record_run"):
                await THREADS.update(
                    self._thread_id,
                    {
                        "agent_kind": "reviewer",
                        "model": self._model.model_id,
                        "effort": self._model.effort,
                    },
                )
                if cfg.invocation_id:
                    await record_agent_invocation_usage(
                        invocation_id=cfg.invocation_id,
                        thread_id=self._thread_id,
                        github_login=cfg.github_login,
                        github_user_id=cfg.github_user_id,
                        user_email=cfg.user_email,
                        model_id=self._model.model_id,
                        effort=self._model.effort,
                        # A re-review on push or a finding reply carries its event only as
                        # the run's origin; without it the run would count as unknown.
                        source=cfg.source or cfg.origin,
                        repository=cfg.repo_full_name or None,
                    )
        except Exception:
            logger.warning("Failed to record the reviewer run", exc_info=True)

    async def _rejoin(self, state: PrepareRunState, runtime: Runtime) -> None:  # noqa: ARG002
        await ensure_reviewer_github_token(self._thread_id, RunConfig.from_config(self._config))


async def prepare_reviewer_run(
    thread_id: str,
    config: RunnableConfig,
    runtime: Runtime,
    state: Mapping[str, object],
) -> dict[str, Any]:
    """Ready the sandbox, checkout and diff, and this run's system prompt for the thread
    whose graph ``state`` holds the one it was rendered with."""
    cfg = RunConfig.from_config(config)
    repo_owner = cfg.repo.owner if cfg.repo else ""
    repo_name = cfg.repo.name if cfg.repo else ""
    base_sha = cfg.base_sha or ""
    head_sha = cfg.head_sha or ""
    pr_number = cfg.pr_number

    github_token = await ensure_reviewer_github_token(thread_id, cfg)
    reviewer_eval = cfg.is_eval
    public_eval = reviewer_eval and github_token is None
    if public_eval:
        review_diff_range(base_sha=base_sha, head_sha=head_sha)

    async def _check_out() -> _ReviewCheckout:
        async with aphase(thread_id, "prepare.checkout"):
            try:
                sandbox_backend = await ensure_reviewer_sandbox_for_thread(thread_id)
            except SandboxUnreachableError as exc:
                # This run dies without a sandbox. Say so on the PR instead of leaving
                # it looking unreviewed, unless it is a shadow nobody on the PR knows of.
                if not cfg.review_shadow:
                    await post_sandbox_unreachable_notification(
                        config or {},
                        sandbox_id=exc.sandbox_id,
                        handed_to_mda=isinstance(exc, SandboxHandedOverError),
                    )
                raise
            work_dir = await resolve_sandbox_work_dir(sandbox_backend)
            repo_ready = await prepare_review_repo(
                sandbox_backend,
                work_dir=work_dir,
                repo_owner=repo_owner,
                repo_name=repo_name,
                head_sha=head_sha,
                pr_number=pr_number,
                base_sha=base_sha,
                public_https=public_eval,
            )
            if public_eval and not repo_ready:
                raise RuntimeError("Could not check out the pinned reviewer eval repository")
            skills_prompt = None
            skills_unavailable = False
            if repo_ready and repo_name:
                skills_prompt, skills_unavailable = await _trusted_skills_prompt(
                    sandbox_backend,
                    runtime,
                    config,
                    repo_dir=f"{work_dir}/{repo_name}",
                    trusted_ref=base_sha,
                )
            return _ReviewCheckout(
                work_dir, repo_ready, sandbox_backend, skills_prompt, skills_unavailable
            )

    pr_url = cfg.pr_url or ""
    last_reviewed_sha = cfg.last_reviewed_sha or ""
    is_re_review = bool(cfg.re_review)
    full_review = False
    scoped_complete = False
    reviewer_event = cfg.reviewer_event or ""
    if reviewer_eval:
        start_run_scoped_findings(thread_id)
    can_fetch_pr = (
        pr_number is not None and bool(repo_owner) and bool(repo_name) and bool(github_token)
    )

    async def _fetch_diff_context() -> tuple[str, str, dict[str, dict[str, set[int]]] | None]:
        nonlocal full_review
        if not public_eval and not can_fetch_pr:
            return "", "", None
        incremental_re_review = bool(is_re_review and last_reviewed_sha)
        fetched_diff: str | None = None
        if not incremental_re_review and github_token is not None and isinstance(pr_number, int):
            fetched_diff = await fetch_pr_diff(
                owner=repo_owner,
                repo=repo_name,
                pr_number=pr_number,
                token=github_token,
            )
            if fetched_diff is None:
                return "", "", None
        checkout = await checkout_task
        repo_dir = f"{checkout.work_dir}/{repo_name}"
        try:
            diff_base, diff_head, merge_base = review_diff_range(
                base_sha=base_sha,
                head_sha=head_sha,
                last_reviewed_sha=last_reviewed_sha,
                re_review=is_re_review,
            )
            materialized = await materialize_review_diff(
                checkout.sandbox_backend,
                work_dir=repo_dir,
                base_ref=diff_base,
                head_ref=diff_head,
                merge_base=merge_base,
                diff_text=fetched_diff,
                fallback_base_ref=base_sha,
            )
            if materialized.merge_base:
                full_review = True
            review_diff = materialized.diff_text
            anchor_diff = review_diff
            if incremental_re_review and not materialized.merge_base and checkout.repo_ready:
                try:
                    pr_base, pr_head, _ = review_diff_range(
                        base_sha=base_sha, head_sha=head_sha, re_review=False
                    )
                    anchor_diff = await compute_diff_in_sandbox(
                        checkout.sandbox_backend,
                        repo_dir,
                        pr_base,
                        pr_head,
                        merge_base=True,
                    )
                except RuntimeError, ValueError:
                    logger.warning(
                        "Pinned PR diff unavailable; using review diff for anchors",
                        exc_info=True,
                    )
        except RuntimeError, ValueError:
            if public_eval or github_token is None or not isinstance(pr_number, int):
                raise
            logger.exception("Failed to materialize review diff")
            if fetched_diff is None:
                fetched_diff = await fetch_pr_diff(
                    owner=repo_owner, repo=repo_name, pr_number=pr_number, token=github_token
                )
                full_review = True
            if fetched_diff is None:
                return "", "", None
            review_diff = fetched_diff
            anchor_diff = fetched_diff
        # Parsing a large diff takes seconds of CPU, which on the event loop would stall
        # every other request this server is answering.
        return review_diff, anchor_diff, await asyncio.to_thread(compute_diff_line_set, anchor_diff)

    async def _fetch_pr_overview() -> tuple[str, str]:
        if not can_fetch_pr or github_token is None or not isinstance(pr_number, int):
            return "", ""
        metadata = await fetch_pr_metadata(
            owner=repo_owner,
            repo=repo_name,
            pr_number=pr_number,
            token=github_token,
        )
        return metadata if metadata is not None else ("", "")

    async def _fetch_existing_threads_block() -> str:
        if (
            reviewer_eval
            or not can_fetch_pr
            or github_token is None
            or not isinstance(pr_number, int)
        ):
            return ""
        try:
            threads = await fetch_pr_review_threads(
                owner=repo_owner,
                repo=repo_name,
                pr_number=pr_number,
                token=github_token,
            )
            if cfg.review_shadow:
                # Open SWE's own threads are the control reviewer's, which a shadow must not see.
                threads = [
                    thread
                    for thread in threads
                    if not (comments := thread.get("comments"))
                    or str(comments[0].get("author") or "").lower() not in OPEN_SWE_AUTHOR_LOGINS
                ]
            else:
                await reconcile_findings_with_review_threads(thread_id, threads)
            block = _format_pr_review_threads(threads)
            if block:
                logger.info(
                    "Loaded %d existing PR review thread(s) into reviewer context for %s/%s#%s",
                    len(threads),
                    repo_owner,
                    repo_name,
                    pr_number,
                )
            return block
        except Exception:
            logger.exception(
                "Failed to load existing PR review threads for %s/%s#%s; continuing without comment-awareness context",
                repo_owner,
                repo_name,
                pr_number,
            )
            return ""

    # Benchmark runs score the stock reviewer, without our workspace's
    # guidelines, per-repo style prompts, or API standards.
    async def _fetch_org_guidelines() -> str | None:
        return None if reviewer_eval else await _cached_org_guidelines()

    async def _fetch_api_standards_skill() -> str | None:
        return None if reviewer_eval else await _cached_api_standards_skill()

    async def _fetch_repo_style_prompt() -> str | None:
        if reviewer_eval or not repo_owner or not repo_name:
            return None
        from openswe.review.styles import get_repo_custom_prompt

        return await get_repo_custom_prompt(repo_owner, repo_name)

    async def _fetch_agents_md_context() -> str | None:
        if not repo_owner or not repo_name or not base_sha:
            return None
        content = await fetch_agents_md(repo_owner, repo_name, base_sha, token=github_token)
        if content:
            logger.info(
                "Loaded AGENTS.md (%d chars) from %s/%s@%s into reviewer prompt",
                len(content),
                repo_owner,
                repo_name,
                base_sha,
            )
        return content

    async def _fetch_scoped_agents_md() -> dict[str, str] | None:
        nonlocal scoped_complete
        diff_text, _, _ = await diff_context_task
        checkout = await checkout_task
        if not checkout.repo_ready:
            return None
        # A re-review's diff covers only the new commits, so the whole pull request's files
        # scope it, and only with them does a directory missing here mean the pull request
        # no longer reaches it. The diff's own paths still count, since a file reverted to
        # base leaves the PR's list.
        incremental = bool(is_re_review and last_reviewed_sha and isinstance(pr_number, int))
        listed = (
            await ReviewApps.listed_files(repo_owner, repo_name, pr_number) if incremental else None
        )
        # GitHub lists a pull request's files only up to its cap, without saying it cut them.
        scoped_complete = (
            listed is not None and len(listed) < GITHUB_MAX_LISTED_FILES
            if incremental
            else bool(diff_text)
        )
        return await fetch_scoped_agents_md(
            checkout.sandbox_backend,
            f"{checkout.work_dir}/{repo_name}",
            base_sha,
            [
                *(ReviewApps.names(listed) if listed is not None else ()),
                *await asyncio.to_thread(changed_files, diff_text),
            ],
        )

    async def _fetch_approval_policy() -> ApprovalPolicy | None:
        # Read from the default branch so a pull request cannot rewrite the policy it is judged by.
        if reviewer_eval or not isinstance(pr_number, int):
            return None
        return await approval_policy_for_review(
            repo_owner, repo_name, pr_number, token=github_token
        )

    async def _fetch_config_errors() -> list[str]:
        if reviewer_eval or not can_fetch_pr or not isinstance(pr_number, int) or not head_sha:
            return []
        return await open_swe_config_errors(
            repo_owner, repo_name, pr_number, head_sha, base_sha=base_sha, token=github_token
        )

    # Only the diff waits on the checkout.
    checkout_task = asyncio.create_task(_check_out())
    diff_context_task = asyncio.create_task(_fetch_diff_context())
    pr_overview_task = asyncio.create_task(_fetch_pr_overview())
    existing_threads_task = asyncio.create_task(_fetch_existing_threads_block())
    repo_style_task = asyncio.create_task(_fetch_repo_style_prompt())
    agents_md_task = asyncio.create_task(_fetch_agents_md_context())
    org_guidelines_task = asyncio.create_task(_fetch_org_guidelines())
    approval_policy_task = asyncio.create_task(_fetch_approval_policy())
    config_errors_task = asyncio.create_task(_fetch_config_errors())
    api_standards_task = asyncio.create_task(_fetch_api_standards_skill())
    scoped_agents_md_task = asyncio.create_task(_fetch_scoped_agents_md())
    tasks = (
        checkout_task,
        diff_context_task,
        pr_overview_task,
        existing_threads_task,
        repo_style_task,
        agents_md_task,
        org_guidelines_task,
        approval_policy_task,
        config_errors_task,
        api_standards_task,
        scoped_agents_md_task,
    )
    try:
        checkout = await checkout_task
        _, pr_diff_text, pr_diff_line_set = await diff_context_task
        pr_overview = await pr_overview_task
        existing_threads_block = await existing_threads_task
        repo_style_prompt = await repo_style_task
        agents_md_content = await agents_md_task
        scoped_agents_md = await scoped_agents_md_task
        org_guidelines = await org_guidelines_task
        policy = await approval_policy_task
        config_errors = await config_errors_task
        api_standards_skill = await api_standards_task
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    work_dir, repo_ready = checkout.work_dir, checkout.repo_ready
    pr_title, pr_body = pr_overview
    approval_policy = policy.render() if policy is not None else None

    review_context = ""
    earlier_finding_ids: list[str] | None = None
    if pr_number is not None:
        if reviewer_event == "finding_reply":
            existing_findings = await list_findings_async(thread_id)
            review_context = _build_finding_reply_context(
                pr_url=pr_url,
                repo_owner=repo_owner,
                repo_name=repo_name,
                pr_number=pr_number,
                finding_id=cfg.finding_reply_id or "",
                reply_author=cfg.finding_reply_author or "",
                reply_body=cfg.finding_reply_body or "",
                existing_findings_block=_format_existing_findings(existing_findings),
                pr_title=pr_title,
                pr_body=pr_body,
                existing_threads_block=existing_threads_block,
            )
        elif reviewer_event == "preview_ready":
            earlier_finding_ids = [
                finding["id"] for finding in await list_findings_async(thread_id)
            ]
            review_context = prompt(
                "reviewer/preview-ready-context",
                repo_owner=repo_owner,
                repo_name=repo_name,
                pr_number=pr_number,
                pr_url=pr_url,
                base_sha=base_sha,
                head_sha=head_sha,
                overview=_format_pr_overview(pr_title, pr_body),
            )
        elif is_re_review and last_reviewed_sha:
            existing_findings = await list_findings_async(thread_id)
            review_context = _build_re_review_context(
                pr_url=pr_url,
                repo_owner=repo_owner,
                repo_name=repo_name,
                pr_number=pr_number,
                base_sha=base_sha,
                last_reviewed_sha=last_reviewed_sha,
                head_sha=head_sha,
                full_review=full_review,
                existing_findings_block=_format_existing_findings(existing_findings),
                pr_title=pr_title,
                pr_body=pr_body,
                existing_threads_block=existing_threads_block,
            )
        else:
            review_context = _build_first_review_context(
                pr_url=pr_url,
                repo_owner=repo_owner,
                repo_name=repo_name,
                pr_number=pr_number,
                base_sha=base_sha,
                head_sha=head_sha,
                pr_title=pr_title,
                pr_body=pr_body,
                existing_threads_block=existing_threads_block,
                include_historical_guidance=not reviewer_eval,
            )

    configured_apps = await ReviewApps.configured(cfg)
    concise_findings = bool(repo_owner and repo_name) and await PullRequest.concise_for_repo(
        repo_owner, repo_name
    )
    execution = ExecutionProfile.current()

    def render(repo: RepoInstructions) -> SystemPrompt:
        system_prompt = _reviewer_system_prompt(
            reviewer_eval=reviewer_eval,
            org_guidelines=org_guidelines,
            approval_policy=approval_policy,
            repo_style_prompt=repo_style_prompt,
            agents_md_content=repo.agents_md,
            scoped_agents_md=dict(repo.scoped or {}),
            api_standards_skill=api_standards_skill,
            skills_prompt=repo.skills or None,
            review_apps=configured_apps,
            concise_findings=concise_findings,
        )
        if execution is None:
            return system_prompt
        return SystemPrompt(
            shared=system_prompt.shared,
            execution="\n\n".join(
                part for part in (execution.prompt(), system_prompt.execution) if part
            ),
            thread=system_prompt.thread,
        )

    # A checkout that read its skills and found none: "" says the repository has none.
    skills = checkout.skills_prompt
    if skills is None and repo_ready and repo_name and not checkout.skills_unavailable:
        skills = ""
    instruction_updates, prompt_state = InstructionsPin.for_run(
        state,
        RepoInstructions(
            agents_md=agents_md_content,
            scoped=scoped_agents_md,
            scoped_complete=scoped_complete,
            skills=skills,
            skills_complete=not checkout.skills_unavailable,
        ),
        render,
    )
    # Which configured apps this run works for: the system prompt names them all, so it
    # stays the same from run to run.
    run_apps_note = ""
    if configured_apps is not None:
        run_apps = await ReviewApps.of(cfg)
        run_apps_note = prompt("reviewer/run-apps", apps=run_apps.apps if run_apps else [])
    run_context = prompt(
        "reviewer/run-context",
        blocks=[
            block
            for block in (
                _repo_checkout_note(
                    repo_ready=repo_ready,
                    working_dir=f"{work_dir}/{repo_name}" if repo_name else work_dir,
                    repo_owner=repo_owner,
                    repo_name=repo_name,
                    pr_number=pr_number if isinstance(pr_number, int) else "",
                    head_sha=head_sha,
                ),
                review_context,
                run_apps_note,
            )
            if block
        ],
    )

    prepared: dict[str, Any] = {
        "work_dir": work_dir,
        **prompt_state,
        "messages": [
            *instruction_updates,
            HumanMessage(
                content=run_context,
                id=f"run-context:{uuid.uuid4()}",
                additional_kwargs=Provenance.harness("run_context").stamp(),
            ),
        ],
        "review_approval_policy": approval_policy,
        "review_approval_errors": policy.errors if policy is not None else [],
        "review_config_errors": config_errors,
        "review_skills_unavailable": checkout.skills_unavailable,
        "review_earlier_finding_ids": earlier_finding_ids,
        "diff_text": pr_diff_text,
        "diff_line_set": pr_diff_line_set,
    }
    return prepared


class ReviewerModelChoice(NamedTuple):
    model_id: str
    kwargs: ModelKwargs
    effort: str | None


class ReviewerModels(NamedTuple):
    main: ReviewerModelChoice
    subagent: ReviewerModelChoice


async def resolve_reviewer_models(cfg: RunConfig) -> ReviewerModels:
    """Pick the reviewer and subagent models for a run, per run config then global defaults."""
    settings = await cached_settings()
    if cfg.reviewer_model_id:
        model_id = cfg.reviewer_model_id
        reasoning_effort = cfg.reviewer_reasoning_effort
        subagent_model_id = model_id
        subagent_effort = reasoning_effort
    else:
        (
            (model_id, reasoning_effort),
            (subagent_model_id, subagent_effort),
        ) = settings.default_model_pair("reviewer")
        if cfg.reviewer_event == "preview_ready" and model_supports_effort(model_id, "high"):
            reasoning_effort = "high"
        logger.info(
            "Using global default reviewer model: model=%s effort=%s",
            model_id,
            reasoning_effort,
        )
        logger.info(
            "Using global default reviewer subagent model: model=%s effort=%s",
            subagent_model_id,
            subagent_effort,
        )
    if cfg.reviewer_subagent_model_id:
        subagent_model_id = cfg.reviewer_subagent_model_id
        subagent_effort = cfg.reviewer_subagent_reasoning_effort
    fable_enabled = settings.fable_enabled
    model_id, reasoning_effort = gate_fable_model(
        model_id, reasoning_effort, fable_enabled=fable_enabled
    )
    subagent_model_id, subagent_effort = gate_fable_model(
        subagent_model_id, subagent_effort, fable_enabled=fable_enabled
    )
    return ReviewerModels(
        main=ReviewerModelChoice(
            model_id,
            provider_model_kwargs(
                model_id,
                reasoning_effort,
                max_tokens=DEFAULT_LLM_MAX_TOKENS,
                openai_reasoning_default=DEFAULT_LLM_REASONING,
            ),
            reasoning_effort,
        ),
        subagent=ReviewerModelChoice(
            subagent_model_id,
            provider_model_kwargs(
                subagent_model_id,
                subagent_effort,
                max_tokens=DEFAULT_LLM_MAX_TOKENS,
                openai_reasoning_default=DEFAULT_LLM_REASONING,
            ),
            subagent_effort,
        ),
    )


# A run for a newly deployed preview does only the apps' work (``reviewer_event``
# ``"preview_ready"``): it can add and publish findings that work turns up, but gets nothing
# that changes the review's existing findings or replies on the pull request. Every run still
# offers these tools, disabled in a preview run, so the thread's prompt cache holds.
PREVIEW_READY_EXCLUDED_TOOLS: Final = frozenset(
    {
        "update_finding",
        "resolve_finding_thread",
        "reply_to_finding_thread",
    }
)


def reviewer_tools() -> list[BaseTool]:
    """The reviewer's tools, wherever the graph that calls them runs."""
    return apply_tool_descriptions(
        [
            fetch_review_diff,
            add_finding,
            update_finding,
            list_findings,
            publish_review,
            resolve_finding_thread,
            reply_to_finding_thread,
            fetch_url,
            http_request,
        ]
    )


async def reviewer_catalog(config: RunnableConfig, surface: ToolSurface) -> None:
    """Work out a review run into ``surface``: its tools, models, subagents and loop rules."""
    cfg = RunConfig.from_config(config)
    if cfg.thread_id is None:
        raise ValueError("A review run needs a thread")

    models = await resolve_reviewer_models(cfg)

    surface.base_tools = reviewer_tools()
    surface.always_offered = {
        tool.name: tool for tool in surface.base_tools if tool.name in PREVIEW_READY_EXCLUDED_TOOLS
    }
    if (offered := await ReviewAppTools.of_thread(cfg)) is not None:
        await offered.offer_always(surface)
    if (app_tools := await ReviewAppTools.of_run(cfg)) is not None:
        await app_tools.offer(surface)
    surface.inbox = InboxSpec(surface=WEB_REPLY_SURFACE, model_id=cfg.agent_model_id)
    surface.excluded = SHELL_SEARCH_EXCLUDED_TOOLS | (
        PREVIEW_READY_EXCLUDED_TOOLS if cfg.reviewer_event == "preview_ready" else frozenset()
    )
    surface.models = SurfaceModels(
        main=ModelChoice(models.main.model_id, dict(models.main.kwargs)),
        subagent=ModelChoice(models.subagent.model_id, dict(models.subagent.kwargs)),
    )
    surface.subagents = [
        SurfaceSubagent(
            name="reviewer",
            description=prompt("reviewer/subagent-description"),
            system_prompt=REVIEWER_SUBAGENT_SYSTEM_PROMPT,
        )
    ]
