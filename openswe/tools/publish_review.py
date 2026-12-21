"""Tool: ``publish_review``. Post the findings list to GitHub as a PR Review."""

import asyncio
import json
import logging
from collections.abc import Collection, Mapping
from typing import Annotated, Any
from uuid import uuid7

import httpx2
from langgraph.config import get_config
from pydantic import JsonValue, TypeAdapter

from openswe.agent_api.tool_state import StateKeys
from openswe.analytics.usage import record_reviewer_publication
from openswe.audit_logs.tools import audit_tool
from openswe.dashboard.settings import get_settings
from openswe.github.approval_policy import PullRequestApproval
from openswe.github.checks import review_check_conclusion
from openswe.github.http import GitHubClient, GitHubError
from openswe.github.pull_requests import PullRequest
from openswe.github.thread_token import (
    GitHubAuthError,
    invalidate_cached_github_token,
    resolve_thread_github_token,
)
from openswe.review.approval_withdrawal import ApprovalWithdrawal
from openswe.review.approvals import ApprovalPolicy, approval_mode_for
from openswe.review.assessment_feedback import PublishedAssessment
from openswe.review.diff import compute_diff_line_set, fetch_pr_diff, is_range_in_diff
from openswe.review.events import ReviewEvents
from openswe.review.findings import (
    REVIEWER_EVAL_PUBLICATION_KEY,
    Finding,
    ReviewerThreadMissingError,
    comment_ids_for_finding,
    get_thread_id_from_runtime,
    get_thread_last_reviewed_sha,
    get_thread_metadata,
    get_thread_slack_ref,
    mark_surfaced,
    mutate_findings,
    posted_resolution_comment_ids_for_finding,
    replace_findings,
    resolve_review_head_sha,
    resolved_thread_ids_for_finding,
    review_id_for_finding,
    set_reviewer_thread_metadata,
    set_surface_state,
    thread_ids_for_finding,
    thread_missing_tool_result,
)
from openswe.review.findings import (
    list_findings as list_findings_async,
)
from openswe.review.publish import (
    PublishSelection,
    ReviewAssessment,
    approval_allowed_for_diff,
    clear_review_started_comment,
    fetch_pr_review_threads,
    fetch_review_comments,
    fetch_review_thread_id_for_comment,
    open_swe_review_exists,
    parse_review_comment_marker,
    post_pull_request_review,
    render_failed_status_comment,
    render_inline_comment_payload,
    render_resolution_comment,
    render_review_body,
    replace_status_comment,
    reply_to_review_comment,
    resolve_review_thread,
    settle_review_check_run,
)
from openswe.review.reconcile import reconcile_findings_with_review_threads
from openswe.review.reviews import PendingReview
from openswe.review.shadow import ReviewShadow
from openswe.review.team_publication import TeamPublication
from openswe.review_apps.apps import ReviewAppResult, ReviewApps
from openswe.run_config import RunConfig
from openswe.slack.client import post_slack_thread_reply
from openswe.utils.dashboard_links import dashboard_review_url
from openswe.utils.langsmith import get_langsmith_trace_url

logger = logging.getLogger(__name__)


class ReviewNotPublished(Exception):
    """GitHub refused the review, so the call failed; its message is the tool's result."""

    def __init__(self, result: Mapping[str, object]) -> None:
        super().__init__(json.dumps(result))


class PendingReviewBlock(Exception):
    """A failed attempt to recover from a pending review owned by Robin."""

    def __init__(
        self, error: str, pending_review_id: int | None = None, *, draft_cleared: bool = False
    ) -> None:
        super().__init__(error)
        self.error = error
        self.pending_review_id = pending_review_id
        self.draft_cleared = draft_cleared

    @staticmethod
    def _why(exc: Exception) -> str:
        return exc.message if isinstance(exc, GitHubError) else f"{type(exc).__name__}: {exc}"

    @classmethod
    async def clear(cls, *, owner: str, repo: str, pr_number: int, token: str) -> int:
        """Delete the pending review ``token`` holds on the pull request; its id."""
        try:
            async with GitHubClient.connect(token=token) as github:
                pull = github.repo(owner, repo).pull_request(pr_number)
                pending_review_id = await PendingReview.own_id(pull)
                if pending_review_id is None:
                    raise cls(
                        "GitHub refused the review because of a pending review, "
                        "but listing the pull request's reviews found none",
                        None,
                    )
                try:
                    await pull.delete_review(pending_review_id)
                except httpx2.HTTPError as exc:
                    raise cls(
                        f"Could not delete pending review {pending_review_id}: {cls._why(exc)}",
                        pending_review_id,
                    ) from exc
        except (httpx2.HTTPError, ValueError) as exc:
            raise cls(
                f"Could not list the pull request's reviews to find the pending one: "
                f"{cls._why(exc)}",
                None,
            ) from exc
        logger.warning(
            "Deleted a pending review that blocked Robin's review",
            extra={
                "pending_review_id": pending_review_id,
                "repository": f"{owner}/{repo}",
                "pr_number": pr_number,
            },
        )
        return pending_review_id

    async def report(
        self, *, thread_id: str, owner: str, repo: str, pr_number: int, token: str
    ) -> dict[str, Any]:
        """Leave a notice on the pull request; the tool's result, saying how to resolve it."""
        review_id = self.pending_review_id
        named = f"pending review {review_id}" if review_id else "a pending review"
        if self.draft_cleared:
            reason = "the retry failed after Robin deleted its draft review"
            follow_up = "Check the error in Robin before requesting another review."
            hint = (
                "Robin deleted its draft review, but the retry failed. Do not call "
                "publish_review again in this run. Report the GitHub error to the requester."
            )
        else:
            reason = (
                f"Robin's GitHub account holds {named} on this PR, and GitHub accepts no "
                "other review from it until that one is submitted or deleted"
            )
            follow_up = (
                "Robin couldn't clear it. Once it's gone, push a commit or re-request "
                "a review from Robin."
            )
            reviews = f"repos/{owner}/{repo}/pulls/{pr_number}/reviews"
            hint = (
                f"Robin already tried to delete {named} once; do not call publish_review "
                "again. Report the review as blocked: someone with access to Robin's GitHub "
                f"identity must submit or delete it (DELETE {reviews}/{review_id or '<id>'}), "
                "then re-request a review."
            )
        body = render_failed_status_comment(
            pr_number=pr_number,
            thread_id=thread_id,
            reason=reason,
            follow_up=follow_up,
            reviewed=True,
        )
        try:
            await replace_status_comment(
                thread_id=thread_id,
                owner=owner,
                repo=repo,
                pr_number=pr_number,
                body=body,
                token=token,
            )
        except Exception:
            logger.warning(
                "Could not leave the review recovery failure notice on the pull request",
                exc_info=True,
                extra={"pending_review_id": review_id, "pr_number": pr_number},
            )
        return {
            "success": False,
            "published": False,
            "error": self.error,
            "error_kind": "publish_retry_failed" if self.draft_cleared else "pending_review",
            "pending_review_id": review_id,
            "hint": hint,
        }


async def _record_reviewer_usage(**kwargs: Any) -> None:
    try:
        await record_reviewer_publication(**kwargs)
    except Exception:  # noqa: BLE001
        logger.debug("Failed to record reviewer usage", exc_info=True)


@audit_tool()
async def publish_review(
    ranking: list[str],
    state: Annotated[
        dict[str, object] | None,
        StateKeys(
            "diff_text",
            "diff_line_set",
            "review_earlier_finding_ids",
            "review_approval_errors",
            "review_config_errors",
            "review_skills_unavailable",
            "review_approval_policy",
        ),
    ] = None,
    assessment: ReviewAssessment | None = None,
) -> dict[str, Any]:
    """Implement the `publish_review` tool."""
    config = get_config()
    cfg = RunConfig.from_config(config)
    apps_only = cfg.reviewer_event == "preview_ready"
    pr_number = cfg.pr_number
    head_sha = cfg.head_sha
    is_re_review = cfg.posts_only_new_findings

    if not cfg.repo:
        return {"success": False, "error": "Missing repo info in run config"}
    if pr_number is None:
        return {"success": False, "error": "Missing pr_number in run config"}
    if not head_sha:
        return {"success": False, "error": "Missing head_sha in run config"}

    token: str | None = None
    carried_over: frozenset[str] = frozenset()
    try:
        if is_re_review and not apps_only and not cfg.review_shadow and not cfg.is_eval:
            thread_id = get_thread_id_from_runtime()
            findings = await list_findings_async(thread_id)
            resolved_head = await resolve_review_head_sha(thread_id, cfg)
            if PublishSelection.carried_over_candidates(findings, head_sha=resolved_head):
                token = await resolve_thread_github_token()
                if token:
                    carried_over = await PublishSelection.carried_over_ids(
                        findings,
                        head_sha=resolved_head,
                        owner=cfg.repo.owner,
                        repo=cfg.repo.name,
                        token=token,
                    )
        if ranking_error := await _record_ranking(ranking, cfg, state, carried_over=carried_over):
            return ranking_error
    except ReviewerThreadMissingError as exc:
        return thread_missing_tool_result(exc)

    if cfg.review_shadow:
        return await ReviewShadow.publish(
            get_thread_id_from_runtime(),
            head_sha=head_sha,
            re_review=is_re_review,
            assessment=assessment,
        )

    if cfg.is_eval:
        try:
            return await _publish_review_eval_dry_run_async(
                head_sha=head_sha,
                base_sha=cfg.base_sha or "",
            )
        except ReviewerThreadMissingError as exc:
            return thread_missing_tool_result(exc)

    if not token:
        token = await resolve_thread_github_token()
    if not token:
        return {"success": False, "error": "No GitHub token available"}

    try:
        try:
            apps = await ReviewApps.of(cfg) if cfg.run_id else None
            app_results = await apps.results(cfg.run_id, head_sha) if apps and cfg.run_id else ()
        except Exception:
            logger.warning("Could not load saved app results", exc_info=True)
            app_results = ()
        result = await _publish_review_async(
            owner=cfg.repo.owner,
            repo=cfg.repo.name,
            pr_number=pr_number,
            head_sha=head_sha,
            token=token,
            base_sha=cfg.base_sha or "",
            is_re_review=is_re_review,
            langgraph_run_id=_current_run_id(config),
            reviewer_run_id=cfg.run_id,
            trace_link_config_override=cfg.review_trace_link_enabled,
            state=state,
            assessment=assessment,
            apps_only=apps_only,
            app_results=app_results,
            carried_over=carried_over,
        )
        events = ReviewEvents.from_config(cfg)
        if events is not None:
            await events.append(
                "review.published" if result.get("success") else "review.publish_failed",
                run_id=cfg.invocation_id,
                head_sha=head_sha,
                result=TypeAdapter(dict[str, JsonValue]).validate_python(result),
            )
        if result.get("published") is False:
            raise ReviewNotPublished(result)
        return result
    except ReviewerThreadMissingError as exc:
        return thread_missing_tool_result(exc)
    except GitHubAuthError as exc:
        thread_id = get_thread_id_from_runtime()
        if thread_id:
            await invalidate_cached_github_token(thread_id)
        return {
            "success": False,
            "error": (
                "GitHub returned 401 — the cached OAuth token is invalid or revoked. "
                "Please re-authenticate and trigger the review again."
            ),
            "auth_error": str(exc),
        }


async def _record_ranking(
    ranking: list[str],
    cfg: RunConfig,
    state: dict[str, Any] | None = None,
    *,
    carried_over: Collection[str] = (),
) -> dict[str, Any] | None:
    """Store the reviewer's best-first order over the findings this publish would post.

    Returns a tool error instead when ``ranking`` is not exactly that set, once each.
    """
    thread_id = get_thread_id_from_runtime()
    findings = await list_findings_async(thread_id)
    head_sha = await resolve_review_head_sha(thread_id, cfg) if cfg.posts_only_new_findings else ""
    selection = PublishSelection(
        findings,
        destination=cfg.review_destination,
        re_review=cfg.posts_only_new_findings,
        head_sha=head_sha,
        earlier=_state_errors(state, "review_earlier_finding_ids")
        if cfg.reviewer_event == "preview_ready"
        else (),
        carried_over=carried_over,
    )
    expected = [finding["id"] for finding in selection.rankable]
    known = {finding["id"] for finding in findings}
    duplicates = sorted({finding_id for finding_id in ranking if ranking.count(finding_id) > 1})
    unknown = [finding_id for finding_id in ranking if finding_id not in known]
    missing = [finding_id for finding_id in expected if finding_id not in ranking]
    if duplicates or unknown or missing:
        return {
            "success": False,
            "error": (
                "ranking must list every finding in expected_finding_ids exactly once, "
                "most important first. Nothing was published."
            ),
            "expected_finding_ids": expected,
            "missing": missing,
            "unknown": unknown,
            "duplicates": duplicates,
        }

    expected_ids = set(expected)
    ranks = {
        finding_id: position
        for position, finding_id in enumerate(
            (finding_id for finding_id in ranking if finding_id in expected_ids), start=1
        )
    }

    def _assign(latest: list[Finding]) -> bool:
        changed = False
        for finding in latest:
            rank = ranks.get(finding["id"])
            if rank is not None and finding.get("rank") != rank:
                finding["rank"] = rank
                changed = True
        return changed

    if ranks:
        await mutate_findings(thread_id, _assign)
    return None


async def _resolve_review_trace_url(thread_id: str, config_override: bool | None) -> str | None:
    if config_override is False:
        return None
    if not (await get_settings()).review_trace_links_enabled:
        return None
    if not thread_id:
        return None
    return await get_langsmith_trace_url(thread_id)


async def _publish_review_eval_dry_run_async(
    *,
    head_sha: str,
    base_sha: str = "",
) -> dict[str, Any]:
    """Simulate publish_review for benchmark runs without posting to GitHub."""
    thread_id = get_thread_id_from_runtime()
    findings = await list_findings_async(thread_id)
    selection = PublishSelection(
        findings,
        destination="eval",
        re_review=False,
        head_sha=head_sha,
    )
    eligible_with_payload = selection.postable
    finding_ids = [
        finding["id"]
        for finding, _payload in eligible_with_payload
        if isinstance(finding.get("id"), str)
    ]
    publication = {
        "finding_ids": finding_ids,
        "findings": [finding for finding, _payload in eligible_with_payload],
    }

    await set_reviewer_thread_metadata(
        thread_id,
        last_reviewed_sha=head_sha,
        last_reviewed_base_sha=base_sha,
        extra={REVIEWER_EVAL_PUBLICATION_KEY: publication},
    )

    return {
        "success": True,
        "dry_run": True,
        "review_id": None,
        "surfaced_count": len(eligible_with_payload),
        "hidden_count": max(len(selection.open) - len(eligible_with_payload), 0),
        "resolved_thread_count": 0,
    }


async def _publish_review_async(
    *,
    owner: str,
    repo: str,
    pr_number: int,
    head_sha: str,
    token: str,
    is_re_review: bool,
    langgraph_run_id: str | None = None,
    reviewer_run_id: str | None = None,
    trace_link_config_override: bool | None = None,
    state: dict[str, Any] | None = None,
    assessment: ReviewAssessment | None = None,
    base_sha: str = "",
    apps_only: bool = False,
    app_results: tuple[ReviewAppResult, ...] = (),
    carried_over: Collection[str] | None = None,
) -> dict[str, Any]:
    """Publish findings and verified app results without changing the code verdict for apps-only runs."""
    thread_id = get_thread_id_from_runtime()
    dry_run = True
    policy: object = None
    approval_errors = _state_errors(state, "review_approval_errors")
    config_errors = _state_errors(state, "review_config_errors")
    skills_unavailable = not apps_only and (state or {}).get("review_skills_unavailable") is True
    gives_verdict = assessment is not None
    if apps_only:
        approval_errors = config_errors = []
        assessment = None
    if config_errors:
        assessment = None
    if assessment is not None:
        # The policy was read at the base commit when the run started; the mode is
        # read now so an admin switching a repository off or to dry run wins mid-review.
        policy = state.get("review_approval_policy") if state else None
        mode = await approval_mode_for(owner, repo)
        if not policy or mode == "off":
            assessment = None
        dry_run = mode != "approve"
    # The run config's head_sha is frozen at run creation; a push that arrived
    # mid-run updated the live head in thread metadata. Prefer that so the
    # review anchors to (and last_reviewed_sha advances to) the commit actually
    # reviewed, not the stale one this run was created for.
    reviewed_head_sha = (
        head_sha
        if apps_only
        else await resolve_review_head_sha(thread_id, RunConfig(head_sha=head_sha))
    )
    if assessment is not None and assessment.head_sha != reviewed_head_sha:
        return {
            "success": False,
            "error": "Assessment commit differs from the current review head. Review it again.",
        }
    if reviewed_head_sha != head_sha:
        metadata = await get_thread_metadata(thread_id)
        live_base_sha = metadata.get("review_base_sha")
        base_sha = live_base_sha if isinstance(live_base_sha, str) else ""
    head_sha = reviewed_head_sha
    if assessment is not None and assessment.decision != "needs_human_review":
        async with GitHubClient.connect(token=token) as github:
            requires_human = await ApprovalPolicy.requires_human_review(
                github.repo(owner, repo), pr_number
            )
        if requires_human:
            assessment = assessment.model_copy(
                update={
                    "decision": "needs_human_review",
                    "approval_condition": None,
                    "auto_approved": None,
                    "explanation": (
                        "Robin cannot auto-approve changes to its prompts, bundled skills, or "
                        "approval logic and policy, or changes whose file list could not be verified."
                    ),
                }
            )
    app_results = tuple(result for result in app_results if result.head_sha == head_sha)
    if app_results:
        try:
            async with GitHubClient.connect(token=token) as github:
                repository = github.repo(owner, repo)
                pull = repository.pull_request(pr_number)
                published = await pull.published_app_results(
                    head_sha, {result.marker for result in app_results}
                )
                app_results = tuple(
                    result for result in app_results if result.marker not in published
                )
        except httpx2.HTTPError, ValueError:
            logger.warning("Could not verify app result publication", exc_info=True)
            app_results = ()
    review_trace_url = await _resolve_review_trace_url(thread_id, trace_link_config_override)
    review_ui_url = dashboard_review_url(owner, repo, pr_number)
    findings = await _backfill_findings_from_pr_threads(
        thread_id=thread_id,
        owner=owner,
        repo=repo,
        pr_number=pr_number,
        token=token,
    )
    if assessment is not None:
        assessment = assessment.settled(findings)

    # Re-reviews only post NEW findings. Anything with a recorded review comment
    # id already lives on GitHub from a prior publish — reposting would create
    # duplicate inline comments and break the resolve-on-fix flow (only
    # whichever duplicate id we'd cache last would resolve later).
    resolved_carried_over = (
        carried_over
        if carried_over is not None
        else await PublishSelection.carried_over_ids(
            findings,
            head_sha=head_sha,
            owner=owner,
            repo=repo,
            token=token,
        )
        if is_re_review and not apps_only
        else ()
    )
    selection = PublishSelection(
        findings,
        destination="github",
        re_review=is_re_review,
        head_sha=head_sha,
        earlier=_state_errors(state, "review_earlier_finding_ids") if apps_only else (),
        carried_over=resolved_carried_over,
    )
    open_unpublished = selection.open
    eligible = selection.eligible

    inline_comments: list[dict[str, Any]] = []
    eligible_with_payload: list[tuple[Finding, dict[str, Any]]] = []
    for finding in eligible:
        payload = render_inline_comment_payload(finding)
        if payload is None:
            continue
        inline_comments.append(payload)
        eligible_with_payload.append((finding, payload))

    if apps_only and not inline_comments and not app_results:
        return {
            "success": True,
            "review_id": None,
            "surfaced_count": 0,
            "skipped_empty_re_review": True,
        }

    keeps_verdict = (
        not gives_verdict and not open_unpublished and not approval_errors and not config_errors
    )

    # With nothing new to surface, skip the "no issues found" summary if Open
    # SWE has already reviewed this PR — the user already saw the previous
    # result, and posting another summary on every push is noise. We can't rely
    # on the static re_review flag alone: a push that lands mid-run is delivered
    # as a queued message into the still-running first-review run, whose
    # configurable still says re_review=False, so that path would post a
    # duplicate "No issues found". Key off the actual PR state (an existing Open
    # SWE review summary) instead. Still resolve threads for findings that just
    # moved to resolved, and advance last_reviewed_sha so subsequent pushes
    # don't redo the same diff.
    if (
        assessment is None
        and not inline_comments
        and not app_results
        and not approval_errors
        and not config_errors
        and not skills_unavailable
        and await _open_swe_already_reviewed(
            thread_id=thread_id,
            owner=owner,
            repo=repo,
            pr_number=pr_number,
            token=token,
            is_re_review=is_re_review,
        )
    ):
        resolved_thread_count = await _resolve_threads_for_resolved_findings(
            owner=owner,
            repo=repo,
            pr_number=pr_number,
            token=token,
            findings=findings,
        )
        await PullRequest(owner=owner, repo=repo, number=pr_number).link_review(
            reviewer_thread_id=thread_id, head_sha=head_sha, finding_count=0
        )
        await set_reviewer_thread_metadata(
            thread_id,
            last_reviewed_sha=head_sha,
            last_reviewed_base_sha=base_sha,
            last_reviewed_run_id=reviewer_run_id,
        )
        await _record_reviewer_usage(
            thread_id=thread_id,
            owner=owner,
            repo=repo,
            pr_number=pr_number,
            head_sha=head_sha,
            findings=await list_findings_async(thread_id),
        )
        withdrawal = ApprovalWithdrawal(
            owner=owner, repo=repo, number=pr_number, keep_head=keeps_verdict
        )
        await withdrawal.attempt(token=token)
        if not keeps_verdict:
            await PullRequestApproval.record_auto_approval(owner, repo, pr_number, "")
        # The withdrawal's read of the reviews spares listing them again when Robin has none.
        if not withdrawal.found_no_change_requests:
            await _withdraw_open_swe_change_requests(
                owner=owner, repo=repo, pr_number=pr_number, token=token
            )
        await clear_review_started_comment(thread_id=thread_id, owner=owner, repo=repo, token=token)
        conclusion, check_title, check_summary = review_check_conclusion(0)
        await settle_review_check_run(
            thread_id=thread_id,
            owner=owner,
            repo=repo,
            token=token,
            conclusion=conclusion,
            title=check_title,
            summary=check_summary,
        )
        return {
            "success": True,
            "review_id": None,
            "surfaced_count": 0,
            "hidden_count": max(len(open_unpublished), 0),
            "resolved_thread_count": resolved_thread_count,
            "skipped_empty_re_review": True,
            "reviewed_head_sha": head_sha,
        }

    approved = (
        not dry_run
        and assessment is not None
        and assessment.decision == "would_approve"
        and await approval_allowed_for_diff(
            owner=owner,
            repo=repo,
            pr_number=pr_number,
            base_sha=base_sha,
            head_sha=head_sha,
            token=token,
        )
    )
    # Withdraws an approval of a head that moved if this publish stops before its own withdrawal.
    publication = (
        ApprovalWithdrawal(
            owner=owner,
            repo=repo,
            number=pr_number,
            expected_base_sha=base_sha,
            publication_id=uuid7(),
            publication_head_sha=head_sha,
        )
        if approved
        else None
    )
    publication_guard = await publication.queue() if publication is not None else None
    # Robin can't approve a pull request it authored; its decision stands in for the approval.
    self_approved = False
    request_changes = bool(config_errors)
    # The pending review deleted to make way for this one, once one was.
    cleared_pending_review: int | None = None
    # GitHub forbids approving or requesting changes on your own pull request; comment instead.
    for _ in range(2):
        review_body = render_review_body(
            pr_number=pr_number,
            surfaced_count=len(inline_comments),
            trace_url=review_trace_url,
            ui_url=review_ui_url,
            assessment=assessment,
            approved=approved,
            dry_run=dry_run,
            approval_errors=approval_errors,
            config_errors=config_errors,
            skills_unavailable=skills_unavailable,
            app_results=app_results,
            apps_only=apps_only,
        )

        if not apps_only and reviewer_run_id:
            review_body += "\n\n" + TeamPublication.marker(thread_id, reviewer_run_id)
        if approved and publication is not None:
            review_body = f"{review_body}\n\n{publication.publication_marker}"
        review_request: dict[str, Any] = {
            "owner": owner,
            "repo": repo,
            "pr_number": pr_number,
            "head_sha": head_sha,
            "body": review_body,
            "inline_comments": inline_comments,
            "token": token,
            "event": "APPROVE" if approved else "REQUEST_CHANGES" if request_changes else "COMMENT",
        }
        try:
            review_response = await post_pull_request_review(**review_request)
        except GitHubAuthError:
            await ApprovalWithdrawal.cancel_guard(publication_guard)
            raise
        if (
            cleared_pending_review is None
            and isinstance(review_response, dict)
            and review_response.get("_error_kind") == "pending_review"
        ):
            # A pending review of Robin's own blocks every review it posts until it's gone.
            try:
                cleared_pending_review = await PendingReviewBlock.clear(
                    owner=owner, repo=repo, pr_number=pr_number, token=token
                )
                try:
                    review_response = await post_pull_request_review(**review_request)
                except GitHubAuthError:
                    await ApprovalWithdrawal.cancel_guard(publication_guard)
                    raise
                if (
                    isinstance(review_response, dict)
                    and "_error" in review_response
                    and review_response.get("_error_kind")
                    not in {"self_review", "unresolved_anchor"}
                ):
                    raise PendingReviewBlock(
                        f"Failed to POST PR review after deleting pending review "
                        f"{cleared_pending_review}: {review_response['_error']}",
                        draft_cleared=True,
                    )
            except PendingReviewBlock as block:
                if isinstance(review_response, dict):
                    await ApprovalWithdrawal.cancel_rejected_guard(
                        publication_guard, review_response.get("_status")
                    )
                return await block.report(
                    thread_id=thread_id, owner=owner, repo=repo, pr_number=pr_number, token=token
                )
        if isinstance(review_response, dict):
            publication_guard = await ApprovalWithdrawal.cancel_rejected_guard(
                publication_guard, review_response.get("_status")
            )
        if (
            (approved or request_changes)
            and isinstance(review_response, dict)
            and review_response.get("_error_kind") == "self_review"
        ):
            self_approved = approved
            approved = request_changes = False
        else:
            break
    # If GitHub rejected the batch because one or more inline comments anchor
    # to a file/line that's not in the PR diff, drop just those findings and
    # retry once. Returning the bare 422 to the agent only invites it to
    # retry publish_review with byte-identical args until findings drain.
    unresolvable_findings: list[str] = []
    if (
        isinstance(review_response, dict)
        and review_response.get("_error_kind") == "unresolved_anchor"
    ):
        live_head: str | None = None
        try:
            async with GitHubClient.connect(token=token) as github:
                live_head = await github.repo(owner, repo).pull_request(pr_number).head_sha()
        except httpx2.HTTPError, ValueError:
            logger.warning(
                "Could not read live PR head after 422 unresolved_anchor",
                extra={"repository": f"{owner}/{repo}", "pr_number": pr_number},
                exc_info=True,
            )
        valid_with_payload, dropped_ids = await _filter_against_pr_diff(
            eligible_with_payload,
            owner=owner,
            repo=repo,
            pr_number=pr_number,
            token=token,
            state=state,
        )
        if live_head and live_head != head_sha:
            return {
                "success": False,
                "published": False,
                "error_kind": "head_superseded",
                "reviewed_head_sha": head_sha,
                "live_head_sha": live_head,
                "error": (
                    f"Failed to POST PR review: PR head moved from {head_sha[:12]} to "
                    f"{live_head[:12]} while reviewing, so GitHub rejected inline comments "
                    f"for {head_sha[:12]} ({review_response['_error']})"
                ),
                "unresolvable_findings": dropped_ids,
                "hint": (
                    f"The pull request is now at {live_head[:12]}, not {head_sha[:12]}. "
                    "Do not retry against the superseded commit. "
                    "Wait for or run a re-review on the new head."
                ),
            }
        if dropped_ids and valid_with_payload:
            retry_inline = [p for _, p in valid_with_payload]
            retry_body = render_review_body(
                pr_number=pr_number,
                surfaced_count=len(retry_inline),
                trace_url=review_trace_url,
                ui_url=review_ui_url,
                approval_errors=approval_errors,
                config_errors=config_errors,
                skills_unavailable=skills_unavailable,
                app_results=app_results,
                apps_only=apps_only,
            )
            if not apps_only and reviewer_run_id:
                retry_body += "\n\n" + TeamPublication.marker(thread_id, reviewer_run_id)
            retry_response = await post_pull_request_review(
                owner=owner,
                repo=repo,
                pr_number=pr_number,
                head_sha=head_sha,
                body=retry_body,
                inline_comments=retry_inline,
                token=token,
                event="REQUEST_CHANGES" if request_changes else "COMMENT",
            )
            if isinstance(retry_response, dict) and "_error" not in retry_response:
                review_response = retry_response
                inline_comments = retry_inline
                eligible_with_payload = valid_with_payload
                unresolvable_findings = dropped_ids
            else:
                retry_error = (
                    retry_response.get("_error", "unknown error")
                    if isinstance(retry_response, dict)
                    else "no response"
                )
                return {
                    "success": False,
                    "published": False,
                    "error": f"Failed to POST PR review: {retry_error}",
                    "unresolvable_findings": dropped_ids,
                    "hint": (
                        "Call update_finding(status='resolved') on these ids "
                        "or fix their file/line before retrying."
                    ),
                }
        else:
            # Either nothing to drop (no diff_line_set available, so we can't
            # tell which findings are bad) or everything would be dropped.
            # Either way, do not retry — surface the structural signal so the
            # agent stops retrying with the same args.
            return {
                "success": False,
                "published": False,
                "error": f"Failed to POST PR review: {review_response['_error']}",
                "unresolvable_findings": dropped_ids,
                "hint": (
                    "Call update_finding(status='resolved') on these ids "
                    "or fix their file/line before retrying."
                ),
            }
    if isinstance(review_response, dict) and "_error" in review_response:
        return {
            "success": False,
            "published": False,
            "error": f"Failed to POST PR review: {review_response['_error']}",
        }
    if review_response is None:
        # Defensive guard: with the upstream change this should never happen,
        # but keep a clear signal if it does so the agent doesn't retry blindly.
        return {
            "success": False,
            "published": False,
            "error": "Failed to POST PR review: no response from GitHub",
        }
    review_id = review_response.get("id") if isinstance(review_response, dict) else None
    if approved and not unresolvable_findings and not isinstance(review_id, int):
        return {"success": False, "published": False, "error": "GitHub did not return a review ID"}
    # The anchor retry above posts a plain comment, so only the first post can be an approval.
    approval_id = (
        review_id if approved and not unresolvable_findings and isinstance(review_id, int) else None
    )
    if not apps_only:
        withdrawal = ApprovalWithdrawal(
            owner=owner,
            repo=repo,
            number=pr_number,
            keep_head=approval_id is not None or keeps_verdict,
            expected_base_sha=base_sha if approval_id is not None or self_approved else None,
            review_id=review_id if isinstance(review_id, int) else None,
        )
        live_head = await withdrawal.attempt(token=token)
        await ApprovalWithdrawal.cancel_guard(publication_guard)
        if live_head != head_sha:
            approval_id = None
            approved = False
        kept = approval_id is not None or (
            self_approved
            and live_head == head_sha
            and not unresolvable_findings
            and isinstance(review_id, int)
        )
        if not keeps_verdict:
            await PullRequestApproval.record_auto_approval(
                owner, repo, pr_number, head_sha if kept else ""
            )
        # The withdrawal's read of the reviews spares listing them again when Robin has none.
        if not config_errors and not withdrawal.found_no_change_requests:
            await _withdraw_open_swe_change_requests(
                owner=owner, repo=repo, pr_number=pr_number, token=token
            )

    if assessment is not None and isinstance(review_id, int) and not unresolvable_findings:
        # GitHub already accepted the review; a storage failure must not prompt a duplicate post.
        try:
            if langgraph_run_id is None:
                current_run_id = (await get_thread_metadata(thread_id)).get(
                    "current_reviewer_run_id"
                )
                if isinstance(current_run_id, str) and current_run_id:
                    langgraph_run_id = current_run_id
            await PublishedAssessment(
                **assessment.model_dump(),
                review_id=review_id,
                owner=owner,
                repo=repo,
                pr_number=pr_number,
                approved=approved,
                dry_run=dry_run,
                run_id=langgraph_run_id,
                thread_id=thread_id,
                policy_sha256=PublishedAssessment.policy_digest(
                    policy if isinstance(policy, str) else None
                ),
                skills_unavailable=skills_unavailable,
            ).save()
            await set_reviewer_thread_metadata(thread_id, extra={"review_assessment_id": review_id})
        except Exception:
            logger.exception("Failed to save published assessment", extra={"review_id": review_id})

    if review_id is not None and inline_comments:
        # Record the GitHub review id AND inline comment ids in a single
        # findings write. Previously these were three separate read-replace
        # cycles (out-of-diff review id, inline review id, comment ids); each
        # extra write widened the window where a crash could leave findings
        # half-stamped — surfaced on GitHub but with no recorded comment id, so
        # a later resolve-on-fix couldn't find the thread.
        comment_records: list[dict[str, Any]] = []
        if inline_comments:
            comment_records = await fetch_review_comments(
                owner=owner,
                repo=repo,
                pr_number=pr_number,
                review_id=review_id,
                token=token,
            )
            if langgraph_run_id is None:
                metadata = await get_thread_metadata(thread_id)
                current_run_id = metadata.get("current_reviewer_run_id")
                if isinstance(current_run_id, str) and current_run_id:
                    langgraph_run_id = current_run_id
        await _record_review_publication(
            thread_id=thread_id,
            review_id=review_id,
            inline_with_payload=eligible_with_payload,
            comment_records=comment_records,
            langgraph_run_id=langgraph_run_id,
            unresolvable_ids=unresolvable_findings,
        )

    if review_id is not None and inline_comments:
        current_findings = await list_findings_async(thread_id)
        if _missing_comment_ids_for_published_findings(current_findings, eligible_with_payload):
            await _backfill_findings_from_pr_threads(
                thread_id=thread_id,
                owner=owner,
                repo=repo,
                pr_number=pr_number,
                token=token,
            )
        await _store_thread_ids_on_findings(
            thread_id=thread_id,
            owner=owner,
            repo=repo,
            pr_number=pr_number,
            token=token,
        )

    resolved_thread_count = await _resolve_threads_for_resolved_findings(
        owner=owner,
        repo=repo,
        pr_number=pr_number,
        token=token,
        findings=await list_findings_async(thread_id),
    )

    if apps_only:
        added: dict[str, Any] = {
            "success": True,
            "review_id": review_id,
            "surfaced_count": len(inline_comments),
            "resolved_thread_count": resolved_thread_count,
        }
        if unresolvable_findings:
            added["unresolvable_findings"] = unresolvable_findings
        return added

    try:
        await PullRequest(owner=owner, repo=repo, number=pr_number).link_review(
            reviewer_thread_id=thread_id,
            github_review_id=review_id if isinstance(review_id, int) else None,
            head_sha=head_sha,
            finding_count=len(inline_comments),
        )
    except Exception:
        if assessment is None:
            raise
        logger.exception(
            "Failed to record completion of published assessment",
            extra={"review_id": review_id, "pr_number": pr_number},
        )
        return {
            "success": True,
            "review_id": review_id,
            "surfaced_count": len(inline_comments),
            "completion_recorded": False,
            "warning": "GitHub review published, but completion was not saved; merge remains blocked.",
        }

    if not is_re_review:
        await _maybe_post_slack_completion_reply(
            thread_id=thread_id,
            owner=owner,
            repo=repo,
            pr_number=pr_number,
            review_id=review_id,
            surfaced_count=len(inline_comments),
        )

    await set_reviewer_thread_metadata(
        thread_id,
        last_reviewed_sha=head_sha,
        last_reviewed_base_sha=base_sha,
        last_reviewed_run_id=reviewer_run_id,
    )
    await _record_reviewer_usage(
        thread_id=thread_id,
        owner=owner,
        repo=repo,
        pr_number=pr_number,
        head_sha=head_sha,
        findings=await list_findings_async(thread_id),
    )
    await clear_review_started_comment(thread_id=thread_id, owner=owner, repo=repo, token=token)
    conclusion, check_title, check_summary = review_check_conclusion(len(inline_comments))
    await settle_review_check_run(
        thread_id=thread_id,
        owner=owner,
        repo=repo,
        token=token,
        conclusion=conclusion,
        title=check_title,
        summary=check_summary,
    )

    result: dict[str, Any] = {
        "success": True,
        "review_id": review_id,
        "surfaced_count": len(inline_comments),
        "reviewed_head_sha": head_sha,
        "hidden_count": max(len(open_unpublished) - len(inline_comments), 0),
        "resolved_thread_count": resolved_thread_count,
    }
    if unresolvable_findings:
        result["unresolvable_findings"] = unresolvable_findings
        result["hint"] = (
            "Some findings had anchors not in the PR diff; "
            "call update_finding to fix or resolve them."
        )
    return result


async def _withdraw_open_swe_change_requests(
    *, owner: str, repo: str, pr_number: int, token: str
) -> None:
    """Dismiss Robin's change requests once the configuration they flagged is valid."""
    try:
        async with GitHubClient.connect(token=token) as github:
            refused = await (
                github.repo(owner, repo)
                .pull_request(pr_number)
                .withdraw_open_swe_approvals(
                    reason="The Robin configuration in this pull request is valid now.",
                    state="changes_requested",
                )
            )
    except httpx2.HTTPError, ValueError:
        logger.warning(
            "Could not list Open SWE change requests to withdraw",
            extra={"repository": f"{owner}/{repo}", "pr_number": pr_number},
            exc_info=True,
        )
        return
    if refused:
        logger.error(
            "Open SWE change requests for valid configuration are still standing",
            extra={
                "repository": f"{owner}/{repo}",
                "pr_number": pr_number,
                "github_review_ids": refused,
            },
        )


def _state_errors(state: dict[str, Any] | None, key: str) -> list[str]:
    errors = state.get(key) if state else None
    return [error for error in errors if isinstance(error, str)] if isinstance(errors, list) else []


async def _open_swe_already_reviewed(
    *,
    thread_id: str,
    owner: str,
    repo: str,
    pr_number: int,
    token: str,
    is_re_review: bool,
) -> bool:
    """Decide whether to suppress a duplicate empty "no issues found" summary.

    Suppress only when we are *certain* a prior Robin review exists, so a
    transient GitHub failure never causes a double-post:

    - ``is_re_review`` is a durable signal (the dispatching webhook set it from
      the persisted ``last_reviewed_sha``), so trust it outright.
    - Otherwise consult durable reviewer state (``last_reviewed_sha`` on thread
      metadata): a non-empty value means this thread already published once.
    - Only as a last resort hit the GitHub reviews API. That call is tri-state:
      ``True``/``False`` are authoritative, but ``None`` means "unknown"
      (pagination or the request failed). On ``None`` we do NOT suppress — a
      possible duplicate summary is better than silently swallowing the only
      review the user will ever see, and re-posting is the safe failure mode.
    """
    if is_re_review:
        return True
    metadata = await get_thread_metadata(thread_id)
    if get_thread_last_reviewed_sha(metadata):
        return True
    exists = await open_swe_review_exists(owner=owner, repo=repo, pr_number=pr_number, token=token)
    return exists is True


async def _backfill_findings_from_pr_threads(
    *,
    thread_id: str,
    owner: str,
    repo: str,
    pr_number: int,
    token: str,
) -> list[Finding]:
    findings = await list_findings_async(thread_id)
    if not findings:
        return findings
    review_threads = await fetch_pr_review_threads(
        owner=owner,
        repo=repo,
        pr_number=pr_number,
        token=token,
    )
    if not review_threads:
        return findings
    return await reconcile_findings_with_review_threads(thread_id, review_threads)


def _missing_comment_ids_for_published_findings(
    findings: list[Finding],
    eligible_with_payload: list[tuple[Finding, dict[str, Any]]],
) -> bool:
    finding_ids = {
        finding.get("id")
        for finding, _payload in eligible_with_payload
        if isinstance(finding.get("id"), str)
    }
    for finding in findings:
        if finding.get("id") in finding_ids and not comment_ids_for_finding(finding):
            return True
    return False


def _apply_review_id(
    findings: list[Finding],
    *,
    finding_ids: set[str],
    review_id: int,
) -> bool:
    updated = False
    for finding in findings:
        if finding.get("id") in finding_ids and review_id_for_finding(finding) != review_id:
            finding["github_review_id"] = review_id
            mark_surfaced(finding)
            updated = True
    return updated


def _apply_comment_ids(
    findings: list[Finding],
    *,
    comment_id_by_finding_id: dict[str, int],
    langgraph_run_id: str | None,
) -> bool:
    updated = False
    for finding in findings:
        finding_id = finding.get("id")
        if not isinstance(finding_id, str):
            continue
        comment_id = comment_id_by_finding_id.get(finding_id)
        if comment_id is None:
            continue
        comment_ids = comment_ids_for_finding(finding)
        if comment_id not in comment_ids:
            comment_ids.append(comment_id)
            finding["github_review_comment_ids"] = comment_ids
        mark_surfaced(finding)
        if langgraph_run_id:
            finding["github_review_run_id"] = langgraph_run_id
        updated = True
    return updated


def _comment_id_by_finding_id(
    eligible_with_payload: list[tuple[Finding, dict[str, Any]]],
    comment_records: list[dict[str, Any]],
) -> dict[str, int]:
    """Map each surfaced finding id to its GitHub comment id via the marker.

    The embedded Robin marker is the *only* source of truth. Every comment
    this reviewer posts carries a ``<!-- open-swe-review-comment {...} -->``
    marker keyed by finding id (see ``render_inline_comment_body``), so the
    match is exact. The old ``(path, line, body)`` fallback collided whenever
    two findings shared a path/line/body — it cached the same comment id on
    both, which corrupts resolve-on-fix (resolving one would target the wrong
    thread). Findings whose comment lacks a parseable marker are left out here;
    ``_backfill_findings_from_pr_threads`` recovers them via the same marker
    against the PR's review threads.
    """
    by_marker_id: dict[str, int] = {}
    for record in comment_records:
        body = record.get("body", "")
        comment_id = record.get("id")
        if isinstance(body, str) and isinstance(comment_id, int):
            marker = parse_review_comment_marker(body)
            if marker is not None:
                by_marker_id[marker["id"]] = comment_id

    out: dict[str, int] = {}
    for finding_snapshot, _payload in eligible_with_payload:
        finding_id = finding_snapshot.get("id")
        if isinstance(finding_id, str) and finding_id in by_marker_id:
            out[finding_id] = by_marker_id[finding_id]
    return out


async def _record_review_publication(
    *,
    thread_id: str,
    review_id: int,
    inline_with_payload: list[tuple[Finding, dict[str, Any]]],
    comment_records: list[dict[str, Any]],
    langgraph_run_id: str | None,
    unresolvable_ids: Collection[str] = (),
) -> None:
    """Stamp the review id and inline comment ids onto findings in one write.

    Collapsing the review-id and comment-id updates into a single
    read-modify-write keeps publication identity atomic: a finding is never
    persisted carrying a review id without also carrying whatever comment id
    GitHub returned for it in the same record.
    """
    review_finding_ids = {
        finding.get("id")
        for finding, _payload in inline_with_payload
        if isinstance(finding.get("id"), str)
    }
    comment_id_by_finding_id = _comment_id_by_finding_id(inline_with_payload, comment_records)

    latest = await list_findings_async(thread_id)
    changed = _apply_review_id(
        latest,
        finding_ids={fid for fid in review_finding_ids if isinstance(fid, str)},
        review_id=review_id,
    )
    changed = (
        _apply_comment_ids(
            latest,
            comment_id_by_finding_id=comment_id_by_finding_id,
            langgraph_run_id=langgraph_run_id,
        )
        or changed
    )
    dropped = set(unresolvable_ids)
    for finding in latest:
        if finding.get("id") in dropped and finding.get("in_diff", True):
            finding["in_diff"] = False
            changed = True
    if changed:
        await replace_findings(thread_id, latest)


async def _resolve_diff_line_set(
    *,
    owner: str,
    repo: str,
    pr_number: int,
    token: str,
    state: dict[str, Any] | None = None,
) -> dict[str, dict[str, set[int]]] | None:
    """Fetch the live PR diff line set, falling back to cached state only if the fetch fails."""
    diff_text = await fetch_pr_diff(owner=owner, repo=repo, pr_number=pr_number, token=token)
    if diff_text is not None:
        return await asyncio.to_thread(compute_diff_line_set, diff_text)
    if isinstance(state, dict):
        state_cached = state.get("diff_line_set")
        if isinstance(state_cached, dict):
            return state_cached
    return RunConfig.from_runtime().diff_line_set


async def _filter_against_pr_diff(
    eligible_with_payload: list[tuple[Finding, dict[str, Any]]],
    *,
    owner: str,
    repo: str,
    pr_number: int,
    token: str,
    state: dict[str, Any] | None = None,
) -> tuple[list[tuple[Finding, dict[str, Any]]], list[str]]:
    """Drop findings whose path/line range is not in the current PR diff.

    Returns ``(valid_with_payload, dropped_finding_ids)``. When the diff
    cannot be resolved (fetch failed and no cached set), we return everything
    unchanged and an empty drop list — the caller will then surface the
    original error rather than retry blindly.
    """
    diff_line_set = await _resolve_diff_line_set(
        owner=owner, repo=repo, pr_number=pr_number, token=token, state=state
    )
    if diff_line_set is None:
        return list(eligible_with_payload), []

    valid: list[tuple[Finding, dict[str, Any]]] = []
    dropped: list[str] = []
    for finding, payload in eligible_with_payload:
        path = payload.get("path")
        # Prefer the finding's recorded range; fall back to the payload line.
        start_line = finding.get("start_line")
        end_line = finding.get("end_line")
        if end_line is None:
            payload_line = payload.get("line")
            if isinstance(payload_line, int):
                end_line = payload_line
                if start_line is None:
                    start_line = payload_line
        side = finding.get("side") if finding.get("side") in {"LEFT", "RIGHT"} else "RIGHT"
        if isinstance(path, str) and is_range_in_diff(
            diff_line_set, path, start_line, end_line, side=side
        ):
            valid.append((finding, payload))
        else:
            finding_id = finding.get("id")
            if isinstance(finding_id, str):
                dropped.append(finding_id)
    return valid, dropped


async def _maybe_post_slack_completion_reply(
    *,
    thread_id: str,
    owner: str,
    repo: str,
    pr_number: int,
    review_id: int | None,
    surfaced_count: int,
) -> None:
    """Post a one-line completion summary to the Slack thread that started this review.

    Only fires for first reviews (gated by the caller). No-op if the reviewer
    thread has no ``slack_thread`` metadata — i.e. the review wasn't started
    from Slack.
    """
    metadata = await get_thread_metadata(thread_id)
    slack_ref = get_thread_slack_ref(metadata)
    if slack_ref is None:
        return
    channel_id = slack_ref.get("channel_id")
    thread_ts = slack_ref.get("thread_ts")
    if not isinstance(channel_id, str) or not isinstance(thread_ts, str):
        return

    if surfaced_count == 0:
        headline = "*Robin Review*: No issues found."
    else:
        issue_word = "issue" if surfaced_count == 1 else "issues"
        headline = f"*Robin Review* found {surfaced_count} potential {issue_word}."

    review_url = f"https://github.com/{owner}/{repo}/pull/{pr_number}"
    if isinstance(review_id, int):
        review_url = f"{review_url}#pullrequestreview-{review_id}"
    text = f"{headline} <{review_url}|View review>"

    await post_slack_thread_reply(channel_id, thread_ts, text, agent_thread_id=thread_id)


async def _store_thread_ids_on_findings(
    *,
    thread_id: str,
    owner: str,
    repo: str,
    pr_number: int,
    token: str,
) -> None:
    findings = await list_findings_async(thread_id)
    comment_ids_by_finding_id: dict[str, list[int]] = {}
    for finding in findings:
        finding_id = finding.get("id")
        comment_ids = comment_ids_for_finding(finding)
        if isinstance(finding_id, str) and comment_ids and not thread_ids_for_finding(finding):
            comment_ids_by_finding_id[finding_id] = comment_ids
    if not comment_ids_by_finding_id:
        return

    threads = await fetch_pr_review_threads(
        owner=owner,
        repo=repo,
        pr_number=pr_number,
        token=token,
    )
    thread_id_by_comment_id: dict[int, str] = {}
    for thread in threads:
        github_thread_id = thread.get("id")
        if not isinstance(github_thread_id, str) or not github_thread_id:
            continue
        for comment in thread.get("comments") or []:
            if not isinstance(comment, dict):
                continue
            comment_id = comment.get("id")
            if isinstance(comment_id, int):
                thread_id_by_comment_id[comment_id] = github_thread_id

    updated = False
    for finding in findings:
        finding_id = finding.get("id")
        if not isinstance(finding_id, str):
            continue
        thread_ids = thread_ids_for_finding(finding)
        for comment_id in comment_ids_by_finding_id.get(finding_id, []):
            github_thread_id = thread_id_by_comment_id.get(comment_id)
            if not github_thread_id or github_thread_id in thread_ids:
                continue
            thread_ids.append(github_thread_id)
            finding["github_review_thread_ids"] = thread_ids
            mark_surfaced(finding)
            updated = True

    if updated:
        await replace_findings(thread_id, findings)


async def _resolve_threads_for_resolved_findings(
    *,
    owner: str,
    repo: str,
    pr_number: int,
    token: str,
    findings: list[Finding],
) -> int:
    """Resolve GitHub review threads for findings that just transitioned to resolved.

    Posts a resolution comment to the thread, then resolves it. Multiple threads
    can exist when an earlier run duplicated a comment before publication identity
    was backfilled.
    """
    resolved_count = 0
    mutated = False
    for finding in findings:
        status = finding.get("status")
        if status not in {"resolved", "dismissed"}:
            continue

        thread_node_ids = thread_ids_for_finding(finding)
        comment_ids = comment_ids_for_finding(finding)

        for comment_id in comment_ids:
            thread_node_id = await fetch_review_thread_id_for_comment(
                owner=owner,
                repo=repo,
                pr_number=pr_number,
                review_comment_id=comment_id,
                token=token,
            )
            if thread_node_id and thread_node_id not in thread_node_ids:
                thread_node_ids.append(thread_node_id)

        if not thread_node_ids:
            continue

        resolved_thread_ids = resolved_thread_ids_for_finding(finding)
        posted_resolution_comment_ids = posted_resolution_comment_ids_for_finding(finding)

        for idx, thread_node_id in enumerate(thread_node_ids):
            if thread_node_id in resolved_thread_ids:
                continue

            primary_comment_id = comment_ids[idx] if idx < len(comment_ids) else None
            resolution_body = render_resolution_comment(finding, status)
            if (
                primary_comment_id
                and primary_comment_id not in posted_resolution_comment_ids
                and resolution_body is not None
            ):
                reply_response = await reply_to_review_comment(
                    owner=owner,
                    repo=repo,
                    pr_number=pr_number,
                    review_comment_id=primary_comment_id,
                    body=resolution_body,
                    token=token,
                )
                if reply_response and isinstance(reply_response.get("id"), int):
                    posted_resolution_comment_ids.append(primary_comment_id)
                    mutated = True

            ok = await resolve_review_thread(thread_node_id=thread_node_id, token=token)
            if ok:
                resolved_thread_ids.append(thread_node_id)
                resolved_count += 1
                mutated = True

        if resolved_thread_ids:
            finding["github_resolved_thread_ids"] = resolved_thread_ids
        if posted_resolution_comment_ids:
            finding["github_posted_resolution_comment_ids"] = posted_resolution_comment_ids
        finding["github_review_thread_ids"] = thread_node_ids
        if all(thread_id in resolved_thread_ids for thread_id in thread_node_ids):
            set_surface_state(finding, "resolved")
        else:
            mark_surfaced(finding)

    if mutated:
        thread_id = get_thread_id_from_runtime()
        await replace_findings(thread_id, findings)

    return resolved_count


def _current_run_id(config: Mapping[str, Any]) -> str | None:
    candidates = [config.get("run_id"), RunConfig.from_config(config).run_id]
    for candidate in candidates:
        if isinstance(candidate, str) and candidate:
            return candidate
    return None
