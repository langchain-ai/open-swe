"""Standard human review: ask a repository's review channel to review a pull request.

A request is refused while the pull request is closed or a draft. People sign up from the card; after
the automatic assignment timeout with nobody signed up Open SWE picks someone (see
``openswe.human_review.picking``), waking an agent to pick when nobody qualifies. The
pull request, when auto-merge is enabled, merges once every reviewer approves on
GitHub, or once ``AUTO_MERGE_AFTER_HOURS`` have passed with at least one approval,
and only while it is otherwise ready.

A ``posted`` request settles here too but never merges: its message gets an
approved reaction, and once its pull request has sat green and unapproved for
the automatic assignment timeout the agent picks a reviewer, the same way.
"""

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Annotated, ClassVar, Literal, Self
from uuid import UUID, uuid7
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx2
from pydantic import AwareDatetime, BaseModel, ValidationError
from sqlalchemy.exc import IntegrityError

from openswe.dashboard.profiles import PROFILES
from openswe.dashboard.settings import get_settings
from openswe.expedited_review.eligibility import MAX_FILES, ChangedFile
from openswe.expedited_review.readiness import (
    PullRequestSnapshot,
    Readiness,
    latest_review_states,
    review_authors,
)
from openswe.github.codeowners import CodeOwners
from openswe.github.http import (
    GitHubAppUnavailable,
    GitHubClient,
    GitHubError,
    RepoClient,
    or_none,
    read_result,
)
from openswe.github.org_membership import OPEN_SWE_GITHUB_LOGINS
from openswe.github.pull_request_status import PullRequestClient
from openswe.github.pull_requests import PullRequest, PullRequestPayload
from openswe.github.repo_files import RepoFileUnreadableError, RepoSettings
from openswe.human_review.card import accept_button, decline_button, mention, snooze_button
from openswe.human_review.coverage import Area, Coverage
from openswe.human_review.deadlines import BROADCAST_STEP, DIFF_IMAGE_STEP, PUBLISH_STEP
from openswe.human_review.deadlines import schedule as _schedule
from openswe.human_review.lifecycle import ReviewCard, ReviewPicks
from openswe.human_review.merging import merge_pull_request
from openswe.human_review.people import Outcome, Participant, resolve_writer
from openswe.human_review.pick_message import PickMessage
from openswe.human_review.pick_modals import SNOOZE_DURATIONS
from openswe.human_review.picking import Candidates, Pick, Wait, choose_reviewer
from openswe.human_review.readiness import offer_readiness
from openswe.human_review.requests import (
    AUTO_ASSIGN_ASKED,
    HumanReviewParticipant,
    HumanReviewRequest,
    PostedReviewChangedError,
)
from openswe.human_review.settling import SETTLED_KINDS, SettleTarget
from openswe.human_review.supplementary import (
    STEP_PREFIX as SUPPLEMENTARY_STEP,
)
from openswe.human_review.supplementary import (
    SupplementaryReviewRefused,
    SupplementaryReviews,
)
from openswe.prompts import prompt
from openswe.slack.availability import ReviewerAvailability
from openswe.slack.blocks import actions, block_payload, escape, section
from openswe.slack.cards import origin_footer
from openswe.slack.channels import ChannelLookupUnavailable, SlackChannel
from openswe.slack.client import (
    GitHubPrRef,
    get_slack_user_info,
    post_slack_thread_reply_with_ts,
)
from openswe.slack.dm import send_dm, send_dm_with_location
from openswe.slack.http import SlackRequestError
from openswe.slack.thread_owner import ThreadOwnerGone, WakeWorkflow, wake_thread_owner
from openswe.threads import index
from openswe.threads.runtimes import RUNTIMES
from openswe.users import User
from openswe.utils.dashboard_links import DashboardLinks
from openswe.utils.json_types import JsonObject
from openswe.utils.preview import skip_on_preview
from openswe.utils.startup_trace import apm_span
from openswe.webhooks.event_log import EventLog, EventRefs

logger = logging.getLogger(__name__)

AUTO_MERGE_AFTER_HOURS = 2
SUMMARY_MAX_CHARS = 280
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
# A deadline run may start a little before the wait its timer was set for has passed.
_SCHEDULER_EARLINESS = timedelta(minutes=1)
_DEADLINE_RETRY = timedelta(minutes=5)
# Picks run one at a time so each counts the reviews the one before it handed out.
_PICK_TURN_RETRY = timedelta(seconds=20)
_REMAINING_OWNERS_ASKED = "remaining_owners_asked"


class ReviewChannelUnknownError(Exception):
    """The repository's review channels could not be read, so membership is unknown."""


async def in_review_channel(repo: RepoClient, channel_id: str) -> bool:
    """Whether ``channel_id`` is one of the repository's configured review channels."""
    try:
        settings = await RepoSettings.fetch(repo, strict=True)
    except RepoFileUnreadableError as exc:
        raise ReviewChannelUnknownError(str(exc)) from exc
    unresolved: list[str] = []
    for configured in settings.review_channels:
        channel = await SlackChannel.resolve(configured)
        if channel is None:
            unresolved.append(configured)
        elif channel.id == channel_id:
            return True
    if unresolved:
        raise ReviewChannelUnknownError(f"Could not resolve review channels {unresolved}")
    return False


async def _assignment_minutes(request: HumanReviewRequest) -> int:
    return (await get_settings()).human_review_auto_assign_minutes


class RequestResult(BaseModel):
    success: bool
    error: str = ""
    request_id: str = ""
    channel: str = ""
    channel_name: str = ""
    permalink: str = ""
    reused: bool = False
    channel_mismatch: bool = False
    requested_channel: str = ""
    summary_updated: bool = False
    claimed: bool = False
    auto_merge: bool = True
    supplementary_refusal: str = ""
    retry_after_seconds: int | None = None


@dataclass(frozen=True, slots=True)
class Origin:
    """Who asked and from where; an agent run carries its thread and Slack location."""

    requester: User | None = None
    thread_id: str = ""
    run_config: JsonObject = field(default_factory=dict)
    slack_channel_id: str = ""
    slack_thread_ts: str = ""

    def asked(self, request: HumanReviewRequest) -> bool:
        """Whether ``request`` came from this thread or this person."""
        if self.thread_id and request.thread_id == self.thread_id:
            return True
        return self.requester is not None and request.requested_by_user_id == self.requester.id


@dataclass(frozen=True, slots=True)
class AlreadyClaimed(Outcome):
    pass


def _failure(error: str) -> RequestResult:
    return RequestResult(success=False, error=error)


def summary_line(text: str, *, limit: int | None = SUMMARY_MAX_CHARS) -> str:
    """``text`` on one line, optionally cut at a word boundary."""
    flat = " ".join(_HTML_COMMENT.sub("", text).split())
    if limit is None or len(flat) <= limit:
        return flat
    return flat[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,.;:") + "…"


def request_blockers(snapshot: PullRequestSnapshot | PullRequestPayload) -> list[str]:
    """Why a pull request may not be put up for review yet."""
    blockers: list[str] = []
    if snapshot.merged:
        blockers.append("it is already merged")
    elif snapshot.state != "open":
        blockers.append("it is closed")
    if snapshot.draft:
        blockers.append("it is a draft")
    return blockers


async def _review_author_allowed(author: str, owner: str, repo: str) -> bool | None:
    if author.lower() in OPEN_SWE_GITHUB_LOGINS or await User.for_login("github", author):
        return True
    try:
        async with GitHubClient.as_app(owner, repo) as github:
            settings = await RepoSettings.fetch(github.repo(owner, repo), strict=True)
    except GitHubAppUnavailable, RepoFileUnreadableError:
        logger.exception("Could not read review author allow-list")
        return None
    return bool(author) and author.lower() in {
        login.strip().lower() for login in settings.review_allowed_authors
    }


async def review_blockers(
    pull: PullRequestClient, snapshot: PullRequestPayload | None = None
) -> list[str] | None:
    """Why ``pull`` may not be put up for review now; ``None`` when GitHub was unavailable.

    ``snapshot`` is the pull request as the caller already read it, so it isn't read again.
    """
    if snapshot is None:
        payload = await or_none(pull.pull())
        if payload is None:
            return None
        snapshot = PullRequestPayload.model_validate(payload)
    if not snapshot.head_sha:
        return None
    blockers = request_blockers(snapshot)
    author_allowed = await _review_author_allowed(snapshot.author, pull.repo.owner, pull.repo.name)
    if author_allowed is None:
        return None
    if not author_allowed:
        blockers.append("its author is not a Robin user or in reviewAllowedAuthors")
    return blockers


async def target_channel(
    pr_ref: GitHubPrRef,
    pull: PullRequestClient,
    override: str,
    snapshot: PullRequestPayload | None = None,
) -> SlackChannel | RequestResult:
    """Where ``pull``'s card goes; ``snapshot`` is the pull request as the caller already read it."""
    configured = override.strip()
    if not configured:
        settings = await RepoSettings.cached(pr_ref.owner, pr_ref.repo)
        try:
            configured = await settings.channel_for_pr(pull, snapshot=snapshot)
        except httpx2.HTTPError, ValueError:
            logger.exception("Could not resolve review channel from changed files")
            return _failure(
                "Could not read the complete changed-file list for review channel routing."
            )
    if not configured.strip():
        return _failure(
            f"{pr_ref.owner}/{pr_ref.repo} has no review channel. Set `reviewChannel` in "
            "`.robin/settings.json` (or legacy `.open-swe/settings.json`), or name a Slack channel."
        )
    try:
        channel = await SlackChannel.resolve(configured, raise_unavailable=True)
    except ChannelLookupUnavailable as exc:
        return RequestResult(
            success=False,
            error=(
                "Slack channel verification is temporarily unavailable. "
                f"Try requesting the review again in {exc.retry_after} seconds."
            ),
            retry_after_seconds=exc.retry_after,
        )
    if channel is None:
        return _failure(
            f"Could not find or access the Slack review channel {configured.strip()!r}. "
            "Check the configured channel and make sure Robin has access."
        )
    return channel


async def _point_to_card(request: HumanReviewRequest, origin: Origin, target: SlackChannel) -> None:
    """Tell the asking thread where the card went, since a broadcast cannot reach another channel."""
    # A channel mention, not the card's permalink: Slack unfurls that into a second card.
    try:
        await post_slack_thread_reply_with_ts(
            origin.slack_channel_id,
            origin.slack_thread_ts,
            f"Review requested in <#{target.id}>.",
            unfurl_links=False,
            unfurl_media=False,
        )
    except SlackRequestError as exc:
        logger.warning(
            "Could not point the asking thread at its review card",
            extra={"request_id": str(request.id), "slack_error": exc.code},
        )


def review_reminder_at(start: datetime, timezone: ZoneInfo) -> datetime:
    """Add two hours within local weekday 9am–6pm windows."""
    cursor = start.astimezone(timezone)
    remaining = timedelta(hours=2)
    while True:
        opening = datetime.combine(cursor.date(), time(9), timezone)
        closing = datetime.combine(cursor.date(), time(18), timezone)
        if cursor.weekday() >= 5 or cursor >= closing:
            cursor = datetime.combine(cursor.date() + timedelta(days=1), time(9), timezone)
            continue
        cursor = max(cursor, opening)
        available = closing - cursor
        if remaining <= available:
            return (cursor + remaining).astimezone(UTC)
        remaining -= available
        cursor = datetime.combine(cursor.date() + timedelta(days=1), time(9), timezone)


async def _existing(
    active: HumanReviewRequest, auto_merge: bool | None = None, requested_channel: str = ""
) -> RequestResult:
    if active.kind == "expedited":
        permalink = await active.permalink()
        return RequestResult(
            success=False,
            error=prompt(
                "tools/human-review-existing-expedited",
                permalink=permalink,
                awaiting_ready=active.awaiting_ready,
                posted=bool(active.slack_message_ts),
            ),
            request_id=str(active.id),
            channel=active.slack_channel_id,
            permalink=permalink,
        )
    enabled = active.kind == "standard" and active.auto_merge
    if auto_merge is not None and auto_merge != enabled:
        return _failure(
            "This pull request already has an open review request with a different auto-merge "
            "mode. Dismiss it before requesting a different mode."
        )
    return RequestResult(
        success=True,
        auto_merge=enabled,
        request_id=str(active.id),
        channel=active.slack_channel_id,
        permalink=await active.permalink(),
        reused=True,
        channel_mismatch=bool(requested_channel and requested_channel != active.slack_channel_id),
        requested_channel=requested_channel,
    )


async def _resummarize(active: HumanReviewRequest, tldr: str) -> RequestResult:
    """Whoever asked replaces their own card's summary."""
    if tldr == active.tldr:
        return await _existing(active)
    async with HumanReviewRequest.locked(active.id) as (_, row):
        if row is None or row.state != "open":
            return _failure("This review request closed before its summary could change.")
        row.tldr = tldr
    await ReviewCard(active).refresh()
    current = await HumanReviewRequest.get(active.id)
    if current is None:
        return _failure("This review request vanished.")
    result = await _existing(current)
    result.summary_updated = True
    return result


async def _request_supplementary(
    active: HumanReviewRequest,
    pull: PullRequestClient,
    result: RequestResult,
    policy_id: str,
    reason: str,
    area: str = "",
) -> RequestResult:
    """Add a supplementary review to an open request without touching its engineering card."""
    blockers = await review_blockers(pull)
    if blockers is None or blockers:
        return _failure("The pull request must be open and not a draft for a supplementary review.")
    try:
        await SupplementaryReviews(active).ask(pull, policy_id.strip(), reason, area)
    except SupplementaryReviewRefused as refused:
        return _failure(str(refused))
    return result


async def record_pull_request(
    pull: PullRequestClient, details: PullRequestPayload | None = None
) -> tuple[PullRequest, PullRequestPayload] | None:
    """Save what a review request shows of the pull request; ``None`` if unavailable.

    ``details`` is the pull request as the caller already read it, so it isn't read again.
    """
    details = details or await PullRequestPayload.read(pull)
    if details is None:
        return None
    pull_request = await PullRequest.load(pull.repo.owner, pull.repo.name, pull.number)
    pull_request.title = details.title
    pull_request.body = details.body or ""
    pull_request.head_ref = details.head_ref
    pull_request.base_ref = details.base_ref
    pull_request.author = details.author
    pull_request.author_github_id = details.author_id
    pull_request.additions = details.additions
    pull_request.deletions = details.deletions
    pull_request.changed_files = details.changed_files
    return await pull_request.save(), details


async def request_review(
    pr_ref: GitHubPrRef,
    origin: Origin,
    *,
    channel: str = "",
    inline_summary: str | None = None,
    auto_merge: bool | None = None,
    supplementary_review: str = "",
    supplementary_review_reason: str = "",
    supplementary_review_area: str = "",
    snapshot: PullRequestPayload | None = None,
) -> RequestResult:
    """Post a standard review card for ``pr_ref``, or return the one already open.

    ``inline_summary`` is the card's summary; ``None`` shows the start of the PR description.
    ``snapshot`` is the pull request as the caller just read it, so it is not read again.
    """
    try:
        async with PullRequestClient.as_app(pr_ref.owner, pr_ref.repo, pr_ref.number) as pull:
            result = await _request_review(
                pr_ref,
                pull,
                origin,
                channel=channel,
                inline_summary=inline_summary,
                auto_merge=auto_merge,
                supplementary_review=supplementary_review,
                supplementary_review_reason=supplementary_review_reason,
                supplementary_review_area=supplementary_review_area,
                snapshot=snapshot,
            )
    except GitHubAppUnavailable:
        result = _failure("Robin cannot reach this repository's GitHub App installation.")
    with apm_span("human_review.event_log", {"pull_request.url": pr_ref.url}):
        await EventLog.append(
            "human_review",
            {
                "pull_request_url": pr_ref.url,
                "thread_id": origin.thread_id,
                "requested_by_user_id": str(origin.requester.id) if origin.requester else None,
                "success": result.success,
                "error": result.error,
                "request_id": result.request_id,
            },
            event_type="request.finished",
            delivery_id=str(uuid7()),
            refs=EventRefs(
                github_repository=f"{pr_ref.owner}/{pr_ref.repo}",
                pull_request_number=pr_ref.number,
                slack_channel_id=origin.slack_channel_id,
            ),
        )
    return result


async def _request_review(
    pr_ref: GitHubPrRef,
    pull: PullRequestClient,
    origin: Origin,
    *,
    channel: str,
    inline_summary: str | None,
    auto_merge: bool | None = None,
    supplementary_review: str = "",
    supplementary_review_reason: str = "",
    supplementary_review_area: str = "",
    snapshot: PullRequestPayload | None = None,
) -> RequestResult:
    if bool(supplementary_review.strip()) != bool(supplementary_review_reason.strip()):
        return _failure("Pass supplementary_review and supplementary_review_reason together.")
    # An open card stays correctable whatever has happened to the pull request since.
    active = await HumanReviewRequest.active_for(pr_ref.owner, pr_ref.repo, pr_ref.number)
    # A supplementary-only request adds to the post rather than opening a standard card.
    displaced = (
        active
        if active is not None
        and active.kind == "posted"
        and (inline_summary or not supplementary_review)
        else None
    )
    if active is not None and displaced is None:
        result = await _existing(active, auto_merge)
        if not result.success:
            return result
        if supplementary_review:
            return await _request_supplementary(
                active,
                pull,
                result,
                supplementary_review,
                supplementary_review_reason,
                supplementary_review_area,
            )
        if active.kind == "standard" and channel.strip():
            target = await target_channel(pr_ref, pull, channel)
            if isinstance(target, RequestResult):
                return target
            if target.id != active.slack_channel_id:
                return await _existing(active, auto_merge, target.id)
        if active.kind == "standard" and inline_summary is not None and origin.asked(active):
            return await _resummarize(active, summary_line(inline_summary))
        return result

    if supplementary_review and not inline_summary:
        return _failure("A supplementary review needs an open review request or an inline_summary.")
    span_tags = {"pull_request.url": pr_ref.url}
    if snapshot is None:
        with apm_span("human_review.read_pull_request", span_tags):
            snapshot = await PullRequestPayload.read(pull)
    with apm_span("human_review.blockers", span_tags):
        blockers = None if snapshot is None else await review_blockers(pull, snapshot)
    if blockers is None:
        return _failure("GitHub was unavailable while checking the pull request.")
    if blockers:
        readiness_note = ""
        if (
            "it is a draft" in blockers
            and "it is closed" not in blockers
            and "it is already merged" not in blockers
        ):
            try:
                readiness_note = await offer_readiness(pr_ref, pull, origin)
            except Exception:
                logger.warning(
                    "Could not offer draft readiness in Slack",
                    extra={"pr_url": pr_ref.url},
                    exc_info=True,
                )
                readiness_note = (
                    "Could not confirm delivery of the review-page link. "
                    "Ask the author to use Ready for review on GitHub."
                )
        return _failure(
            f"{pr_ref.url} cannot be put up for review: "
            + "; ".join(blockers)
            + ". "
            + readiness_note
            + " "
            + prompt("tools/human-review-blocked")
        )

    with apm_span("human_review.target_channel", span_tags):
        target = await target_channel(pr_ref, pull, channel, snapshot)
    if isinstance(target, RequestResult):
        return target
    with apm_span("human_review.record_pull_request", span_tags):
        recorded = await record_pull_request(pull, snapshot)
    if recorded is None:
        return _failure("Pull request is unavailable")
    pull_request, details = recorded
    if origin.thread_id:
        pull_request = await pull_request.link_thread(origin.thread_id, source="human_review")

    in_thread = origin.slack_channel_id == target.id and bool(origin.slack_thread_ts)
    try:
        request = HumanReviewRequest(
            pull_request_id=pull_request.id,
            head_sha=details.head_sha,
            kind="standard",
            thread_id=origin.thread_id,
            run_config=origin.run_config,
            requested_by_user_id=origin.requester.id if origin.requester is not None else None,
            tldr=summary_line(details.body or "" if inline_summary is None else inline_summary),
            slack_channel_id=target.id,
            slack_thread_ts=origin.slack_thread_ts if in_thread else "",
            slack_broadcast=in_thread,
        )
        request.pull_request = pull_request
        request.auto_merge = (
            (await get_settings()).human_review_auto_merge_enabled
            if auto_merge is None
            else auto_merge
        )
        with apm_span("human_review.save_request", span_tags):
            request = await request.save(replacing_posted=displaced)
    except (IntegrityError, PostedReviewChangedError) as exc:
        # A concurrent request can take the unique slot while this one validates the PR.
        winner = await HumanReviewRequest.active_for(pr_ref.owner, pr_ref.repo, pr_ref.number)
        if winner is not None and winner.kind != "posted":
            return await _existing(winner, auto_merge, target.id if channel.strip() else "")
        if winner is not None or isinstance(exc, PostedReviewChangedError):
            return _failure("The pull request's review request changed meanwhile. Try again.")
        raise
    # Without its deadlines a request could wait forever on a reviewer who never approves.
    with apm_span("human_review.schedule_deadlines", span_tags):
        deadlines = [
            _schedule(request, "unclaimed", timedelta(minutes=await _assignment_minutes(request)))
        ]
        if request.auto_merge:
            deadlines.append(
                _schedule(request, "auto_merge", timedelta(hours=AUTO_MERGE_AFTER_HOURS))
            )
        # Independent; one left behind by a discarded request finds it gone and does nothing.
        scheduled = all(await asyncio.gather(*deadlines))
    if not scheduled:
        await _discard(request.id, displaced)
        return _failure("Robin could not schedule the review request's deadlines. Try again.")
    try:
        with apm_span("human_review.post_card", span_tags):
            message_ts = await ReviewCard(request).post_standard()
    except SlackRequestError as exc:
        await _discard(request.id, displaced)
        return _failure(
            f"Could not post in #{target.name or target.id}: {exc.code}. "
            "For a private channel, invite the bot first."
        )
    except BaseException:
        await _discard(request.id, displaced)
        raise
    request.slack_message_ts = message_ts
    with apm_span("human_review.save_request", span_tags):
        request = await request.save()
    if request.auto_merge:
        await SettleTarget.queue(pr_ref.owner, pr_ref.repo, pr_ref.number)
    if displaced is not None:
        await ReviewCard(displaced).update_blocked_reactions()
        await ReviewPicks(displaced).release("a standard review replaced the watched post")
    if not in_thread and origin.slack_channel_id and origin.slack_thread_ts:
        with apm_span("human_review.point_to_card", span_tags):
            await _point_to_card(request, origin, target)
    refusal = ""
    if supplementary_review:
        try:
            await SupplementaryReviews(request).ask(
                pull,
                supplementary_review.strip(),
                supplementary_review_reason,
                supplementary_review_area,
            )
        except SupplementaryReviewRefused as refused:
            refusal = str(refused)
    with apm_span("human_review.supplementary_reviews", span_tags):
        await SupplementaryReviews(request).start(pull)
    with apm_span("human_review.permalink", span_tags):
        permalink = await request.permalink()
    return RequestResult(
        success=True,
        supplementary_refusal=refusal,
        auto_merge=request.auto_merge,
        request_id=str(request.id),
        channel=target.id,
        channel_name=target.name,
        permalink=permalink,
    )


async def _discard(request_id: UUID, displaced: HumanReviewRequest | None) -> None:
    async with HumanReviewRequest.locked(request_id) as (session, row):
        if row is not None:
            await session.delete(row)
    if displaced is not None:
        try:
            await ReviewCard(displaced).reopen()
        except IntegrityError:
            logger.info(
                "Another review request opened before the watched post could be restored",
                extra={"request_id": str(displaced.id)},
            )


async def _request_github_review(request: HumanReviewRequest, login: str) -> bool:
    pr = request.pull_request
    try:
        async with PullRequestClient.as_app(pr.owner, pr.repo, pr.number) as pull:
            await pull.request_reviewers([login])
    except GitHubAppUnavailable:
        await request.log_event("github.request", github_login=login, status="unavailable")
        return False
    except GitHubError as refused:
        await request.log_event(
            "github.request",
            github_login=login,
            status="refused",
            status_code=refused.response.status_code,
        )
        logger.warning(
            "GitHub refused a review request",
            extra={
                "request_id": str(request.id),
                "status_code": refused.response.status_code,
                "github_message": refused.message,
            },
        )
        return False
    except httpx2.HTTPError:
        await request.log_event("github.request", github_login=login, status="failed")
        logger.warning(
            "GitHub review request did not complete",
            extra={"request_id": str(request.id)},
            exc_info=True,
        )
        return False
    await request.log_event("github.request", github_login=login, status="sent")
    return True


async def _add_reviewer(
    request: HumanReviewRequest,
    reviewer: Participant,
    *,
    picked: bool,
    alongside: bool = False,
    named_by_person: bool = False,
    timing: AutoAssignTiming | None = None,
    wake_id: str | None = None,
) -> HumanReviewRequest | Outcome:
    """Sign ``reviewer`` up, or record Open SWE's pick of them.

    A pick signing up accepts it, and someone whose pick expired may still sign up themselves.
    ``alongside`` picks them next to existing reviewers, for code those reviewers do not own.
    """
    if request.state != "open":
        return Outcome("This review request is closed.")
    if request.is_author(reviewer.user.id, reviewer.github_login):
        return Outcome("The author cannot review their own pull request.")
    async with HumanReviewRequest.locked(request.id) as (_, row):
        if row is None or row.state != "open":
            return Outcome("This review request closed before you signed up.")
        if picked and not alongside and (row.reviewers or row.picks):
            return AlreadyClaimed(
                "This pull request already has a reviewer or pending pick. Stop assigning reviewers."
            )
        existing = row.participant(reviewer.user.id)
        if existing is not None and (picked or existing.decision not in ("picked", "expired")):
            return Outcome(f"@{reviewer.github_login} is already reviewing this.")
        if existing is not None:
            existing.decision = "review"
        else:
            row.participants.append(
                HumanReviewParticipant(
                    user_id=reviewer.user.id,
                    decision="picked" if picked else "review",
                    assigned_by_agent=picked,
                )
            )
        if picked and not named_by_person and timing is None:
            timing = AutoAssignTiming.take_pending(row, wake_id)
    if picked and not named_by_person and timing is not None:
        await timing.assigned()
    logger.info(
        "Added a human reviewer",
        extra={
            "request_id": str(request.id),
            "github_login": reviewer.github_login,
            "picked": picked,
            "accepted_pick": existing is not None,
        },
    )
    current = await HumanReviewRequest.get(request.id)
    if current is None:
        return Outcome("This review request vanished.")
    await ReviewCard(current).refresh()
    return current


async def claim(request: HumanReviewRequest, user: User | None) -> Outcome:
    """Someone signs up from the card, or accepts Open SWE's pick of them; any number may.

    Whoever else Open SWE picked and is still waiting on no longer needs to.
    """
    reviewer = await resolve_writer(request, user)
    if isinstance(reviewer, Outcome):
        return reviewer
    accepting = any(pick.user_id == reviewer.user.id for pick in request.picks)
    added = await _add_reviewer(request, reviewer, picked=False)
    if isinstance(added, Outcome):
        return added
    pr = added.pull_request
    label = f"<{pr.url}|{pr.label}>"
    if others := {pick.user_id for pick in added.picks}:
        await ReviewPicks(added).drop(
            others,
            f"{mention(reviewer.user)} is reviewing {label} *{escape(pr.title)}*, so you no "
            "longer need to. Robin removed you as a reviewer.",
        )
    merge_note = (
        "It merges once every reviewer approves on GitHub."
        if added.kind == "standard" and added.auto_merge
        else "Auto-merge is off; a person must merge it."
    )
    if accepting:
        return Outcome(f"You accepted the review of {label}. {merge_note}", show_ephemeral=False)
    requested = await _request_github_review(added, reviewer.github_login)
    note = "" if requested else " GitHub did not add you as a requested reviewer."
    return Outcome(
        f"You're down to review {label}. {merge_note}{note}", show_ephemeral=not requested
    )


async def snooze(request: HumanReviewRequest, user: User | None, length: str) -> Outcome:
    """Hold ``user``'s pending pick for ``length``, one of ``SNOOZE_DURATIONS``, then remind them."""
    if user is None:
        return Outcome("Link your Robin account before snoozing a review.")
    duration = SNOOZE_DURATIONS[length]
    until = datetime.now(UTC) + duration
    async with HumanReviewRequest.locked(request.id) as (_, row):
        participant = row.participant(user.id) if row else None
        if (
            row is None
            or row.state != "open"
            or participant is None
            or participant.decision != "picked"
        ):
            return Outcome("This reviewer pick is no longer pending for you.")
        participant.joined_at = until
        row.run_config = {**row.run_config, f"review_snoozed:{user.id}": until.isoformat()}
    await _schedule(
        request, "pick_expiry", duration + timedelta(minutes=await _assignment_minutes(request))
    )
    await _schedule(request, f"snooze:{user.id}", duration)
    await request.log_event("reviewer.snoozed", user_id=str(user.id), until=until.isoformat())
    return Outcome(f"Review snoozed for {length}; your pick stays reserved until then.")


async def decline(request: HumanReviewRequest, user: User | None, reason: str) -> Outcome:
    if user is None:
        return Outcome("Link your Robin account before declining a review.")
    if request.state != "open":
        return Outcome("This review request is no longer open.")
    dropped = await ReviewPicks(request).drop({user.id}, None, expired=True)
    if not dropped:
        return Outcome("This reviewer pick is no longer pending for you.")
    await request.log_event("reviewer.declined", user_id=str(user.id), reason=reason)
    logger.info(
        "Reviewer declined a pending pick",
        extra={"request_id": str(request.id), "user_id": str(user.id), "reason": reason},
    )
    trigger = PickTrigger("declined", tuple(p.github_login for p in dropped), reason)
    await start_auto_assign(request, asked=True, trigger=trigger, origin="slack")
    return Outcome("Review declined; Robin will find another reviewer.")


async def _github_approvers(request: HumanReviewRequest) -> list[str]:
    """Who has approved the pull request on GitHub; empty when GitHub cannot be read."""
    pr = request.pull_request
    try:
        async with PullRequestClient.as_app(pr.owner, pr.repo, pr.number) as pull:
            states = await latest_review_states(pull, pr.author)
    except GitHubAppUnavailable:
        return []
    if states is None:
        logger.warning(
            "Could not read reviews before picking a reviewer",
            extra={"request_id": str(request.id)},
        )
        return []
    states = await SupplementaryReviews(request).engineering_states(states)
    return [login for login, state in states.items() if state == "APPROVED"]


async def assign(
    request: HumanReviewRequest,
    github_login: str,
    reason: str,
    *,
    replace: bool = False,
    timing: AutoAssignTiming | None = None,
    wake_id: str | None = None,
) -> RequestResult:
    """Pick ``github_login`` to review: show them on the card and DM them.

    The first reviewer stands alone. More join only for code owner areas nobody on the request
    owns, and unasked only once someone approved. ``replace`` is a person naming the reviewer:
    Open SWE's pending picks for the same code are withdrawn first.
    """
    approvers, coverage = await asyncio.gather(_github_approvers(request), Coverage.load(request))
    if approvers and (coverage is None or not coverage.uncovered(approvers)):
        names = ", ".join(f"@{login}" for login in approvers)
        return _failure(
            f"{names} already approved this pull request on GitHub for all of its code "
            "owners, so it needs no reviewer. Do not pick anyone."
        )
    user = await User.for_login("github", github_login)
    if user is None:
        return _failure(f"@{github_login} is not a Robin user; pick someone who is.")
    if not replace:
        if user.id not in await request.recent_channel_posters():
            return _failure(
                f"@{github_login} has not authored a top-level message in this review request's "
                "Slack channel within the last 7 days. Thread replies do not qualify; "
                "if no eligible poster qualifies, leave it unassigned."
            )
        if not await PROFILES.allows_auto_human_review(user.github_login or github_login):
            return _failure(
                f"@{github_login} opted out of automatic review picks; pick someone else."
            )
        availability = await ReviewerAvailability.for_user(user)
        if availability.out_of_office is True:
            return _failure(f"@{github_login} is out of office; pick someone else.")
        now = datetime.now(UTC)
        if not availability.on_shift(now):
            return _failure(
                f"@{github_login} is outside working hours in {availability.zone_name}; "
                f"their next work day starts at {availability.next_start(now).isoformat()}. "
                "Pick someone who is on shift instead."
            )
    if (previous := request.participant(user.id)) is not None and previous.decision == "expired":
        return _failure(f"@{github_login} already let this pick expire; pick someone else.")
    reviewer = await resolve_writer(request, user)
    if isinstance(reviewer, Outcome):
        return _failure(reviewer.message)
    pr = request.pull_request
    label = f"<{pr.url}|{pr.label}>"
    theirs = coverage.of(github_login) if coverage is not None else []
    if replace and (
        others := {
            p.user_id
            for p in request.picks
            if p.user_id != user.id
            and (coverage is None or not theirs or set(coverage.of(p.github_login)) & set(theirs))
        }
    ):
        await ReviewPicks(request).drop(
            others,
            f"Robin asked @{github_login} to review {label} *{escape(pr.title)}* instead, "
            "so you no longer need to.",
        )
        request = await HumanReviewRequest.get(request.id) or request
    assigned = [p.github_login for p in request.reviewers + request.picks]
    alongside = bool(assigned or approvers)
    if alongside and not replace:
        open_areas = coverage.uncovered([*assigned, *approvers]) if coverage is not None else []
        if not any(area in open_areas for area in theirs):
            return RequestResult(
                success=False,
                error=(
                    "This pull request already has a reviewer for the code "
                    f"@{github_login} owns. Do not pick anyone else for it."
                ),
                claimed=True,
            )
        if not approvers:
            return RequestResult(
                success=False,
                error=(
                    "Reviewers for the other code owners are picked only after the first "
                    "reviewer approves. Do not pick anyone else yet."
                ),
                claimed=True,
            )
    added = await _add_reviewer(
        request,
        reviewer,
        picked=True,
        alongside=alongside,
        named_by_person=replace,
        timing=timing,
        wake_id=wake_id,
    )
    if isinstance(added, Outcome):
        return RequestResult(
            success=False, error=added.message, claimed=isinstance(added, AlreadyClaimed)
        )
    if replace:
        async with HumanReviewRequest.locked(added.id) as (_, row):
            if row is not None:
                row.run_config = {**row.run_config, AUTO_ASSIGN_ASKED: True}
    await _request_github_review(added, github_login)
    minutes = await _assignment_minutes(added)
    if not await _schedule(added, "pick_expiry", timedelta(minutes=minutes)):
        logger.warning(
            "A reviewer pick will not rotate if it is never accepted",
            extra={"request_id": str(added.id), "github_login": github_login},
        )
    why = f" {escape(reason.strip())}" if reason.strip() else ""
    deadline = f" Accept within {minutes} minutes, or Robin will ask someone else."
    accept = actions(accept_button(added), decline_button(added), snooze_button(added))
    permalink = await added.permalink()
    if user.slack_user_id and await PROFILES.allows_review_request_dms(
        user.github_login or github_login
    ):
        where = "review card" if added.has_card else "Slack post"
        card = f" (<{permalink}|{where}>)" if permalink else ""
        dm_text = f"Robin picked you to review {label} *{escape(pr.title)}*{card}.{why}{deadline}"
        if not replace and (base := DashboardLinks.base_url()):
            dm_text += f" <{base}/my-settings/agent|Turn off automatic review picks>."
        origin = added.dm_origin
        sent = await send_dm_with_location(
            user.slack_user_id,
            dm_text,
            blocks=block_payload(
                [
                    section(dm_text),
                    accept,
                    *await origin_footer(added.thread_id, origin.location if origin else None),
                ]
            ),
            origin=origin,
        )
        await added.log_event(
            "notification.pick", user_id=str(user.id), sent=sent is not None, reason=reason
        )
        if sent is not None:
            await added.record_pick_message(
                user.id, PickMessage(channel_id=sent[0], ts=sent[1], text=dm_text)
            )
    await _schedule(added, f"remind:{user.id}", timedelta(0))
    return RequestResult(
        success=True,
        request_id=str(added.id),
        channel=added.slack_channel_id,
        permalink=permalink,
    )


class PendingPick(BaseModel):
    github_login: str
    accept_by: datetime | None
    snoozed_until: datetime | None


class AreaStatus(BaseModel):
    code_owners: list[str]
    changed_files: int
    approved_by: list[str]
    assigned: list[str]


class ReviewStatus(BaseModel):
    """Who an open review request is assigned to, for an agent asked about it."""

    requested_by: str
    auto_merge: bool
    # Link to the review card in Slack. The channel depends on the code changed, so it is
    # not always the team's usual review channel. Empty when no card was posted.
    slack_card: str
    slack_post: str
    reviewers: list[str]
    pending_picks: list[PendingPick]
    released: list[str]
    approved_by: list[str]
    code_owner_areas: list[AreaStatus]

    @staticmethod
    async def _slack_url(request: HumanReviewRequest) -> str:
        if not request.slack_channel_id or not request.slack_message_ts:
            return ""
        channel = await SlackChannel.load(request.slack_channel_id, use_cache=False)
        if channel is None or not channel.public:
            return ""
        return await (request.card_url() if request.has_card else request.permalink())

    @classmethod
    async def of(cls, request: HumanReviewRequest) -> Self:
        wait = timedelta(minutes=await _assignment_minutes(request))
        now = datetime.now(UTC)
        picks: list[PendingPick] = []
        for pick in request.picks:
            until = request.snoozed_until(pick.user_id)
            picks.append(
                PendingPick(
                    github_login=pick.github_login,
                    accept_by=pick.joined_at + wait if pick.joined_at else None,
                    snoozed_until=until if until and until > now else None,
                )
            )
        requester = request.requested_by
        watched_post = request.kind == "posted"
        approvers, coverage, slack_url = await asyncio.gather(
            _github_approvers(request),
            Coverage.load(request),
            cls._slack_url(request),
        )
        assigned = [p.github_login for p in request.reviewers + request.picks]
        return cls(
            requested_by=requester.login_for("github") if requester else "",
            auto_merge=not watched_post and request.auto_merge,
            slack_card="" if watched_post else slack_url,
            slack_post=slack_url if watched_post else "",
            reviewers=[p.github_login for p in request.reviewers],
            pending_picks=picks,
            released=[p.github_login for p in request.participants if p.decision == "expired"],
            approved_by=approvers,
            code_owner_areas=[
                AreaStatus(
                    code_owners=list(area.handles),
                    changed_files=len(area.files),
                    approved_by=[login for login in approvers if login.lower() in area.owners],
                    assigned=[login for login in assigned if login.lower() in area.owners],
                )
                for area in (coverage.areas if coverage is not None else ())
            ],
        )


async def _set_detail(request: HumanReviewRequest, detail: str) -> HumanReviewRequest:
    async with HumanReviewRequest.locked(request.id) as (_, row):
        if row is not None and row.state == "open":
            row.detail = detail
    return await HumanReviewRequest.get(request.id) or request


def merge_wait(
    reviewers: list[str],
    requested_at: datetime | None,
    states: dict[str, str],
    now: datetime,
    *,
    auto_merge: bool = True,
) -> str | None:
    """What approvals the merge still waits for, or ``None`` when they are enough.

    ``states`` maps each GitHub login to its latest review state.
    """
    approvers = {login.lower() for login, state in states.items() if state == "APPROVED"}
    if not approvers:
        return "an approval on GitHub"
    pending = [login for login in reviewers if login.lower() not in approvers]
    deadline_passed = (
        auto_merge
        and requested_at is not None
        and now >= requested_at + timedelta(hours=AUTO_MERGE_AFTER_HOURS)
    )
    if pending and not deadline_passed:
        return "approval from " + ", ".join(f"@{login}" for login in pending)
    return None


async def _settle_posted(
    request: HumanReviewRequest,
    pull: PullRequestClient,
    snapshot: PullRequestSnapshot,
    states: dict[str, str],
) -> None:
    """Record owner approvals; until then, time how long the pull request has sat green."""
    approvers = {login for login, state in states.items() if state == "APPROVED"}
    approved = bool(approvers)
    if approved:
        pr = request.pull_request
        try:
            codeowners = await CodeOwners.fetch(pull.repo, pr.base_ref or None, strict=True)
        except RepoFileUnreadableError:
            logger.warning(
                "Cannot confirm codeowner approvals",
                extra={"request_id": str(request.id)},
                exc_info=True,
            )
            approved = False
            codeowners = None
        if codeowners is not None:
            files = await ChangedFile.of_pull(pull)
            approved = (
                files is not None
                and len(files) < MAX_FILES
                and await codeowners.approved_by([file.filename for file in files], approvers)
            )
    if approved:
        await ReviewCard(request).mark_approved()
        await ReviewPicks(request).release(
            ", ".join(f"@{login}" for login in sorted(approvers)) + " approved it"
        )
        return
    await _pick_remaining_owners(request, sorted(approvers))
    async with HumanReviewRequest.locked(request.id) as (_, row):
        if row is None or row.state != "open":
            return
        if row.approved_at is not None:
            row.approved_at = None
    await ReviewCard(request).update_post_reactions()
    now = datetime.now(UTC)
    async with HumanReviewRequest.locked(request.id) as (_, row):
        if row is None or row.state != "open":
            return
        previous = row.ready_since
        if not snapshot.green:
            row.ready_since = None
            return
        # A check that finished after the clock started was rerun unseen, so it restarts the clock.
        ready_since = (
            now if previous is None else max(previous, snapshot.checks_finished_at or previous)
        )
        if ready_since == previous:
            return
        row.ready_since = ready_since
    wait = max(
        ready_since + timedelta(minutes=await _assignment_minutes(request)) - now, timedelta(0)
    )
    if await _schedule(request, "unclaimed", wait):
        return
    # Without its deadline nothing would ever bump the post, so the next settle schedules it again.
    async with HumanReviewRequest.locked(request.id) as (_, row):
        if row is not None and row.ready_since == ready_since:
            row.ready_since = previous


async def _posted_deadline(request: HumanReviewRequest) -> str | None:
    """Why a posted request's deadline does not bump it yet; ``None`` when it should."""
    if not await settle(request):
        await _schedule(request, "unclaimed", _DEADLINE_RETRY)
        return "retrying"
    current = await HumanReviewRequest.get(request.id)
    if current is None or current.state != "open":
        return "closed"
    if current.approved_at is not None:
        return "approved"
    waited = timedelta(minutes=await _assignment_minutes(current)) - _SCHEDULER_EARLINESS
    if current.ready_since is None:
        return "not_ready"
    elapsed = datetime.now(UTC) - current.ready_since
    if elapsed < waited:
        await _schedule(current, "unclaimed", waited + _SCHEDULER_EARLINESS - elapsed)
        return "not_ready"
    return None


async def settle(request: HumanReviewRequest) -> bool:
    """Re-read the pull request and move the request on: react, publish or update the card, or merge.

    ``False`` when the review could not be settled and should be retried.
    """
    if request.kind == "posted" and skip_on_preview("settle_posted"):
        return True
    if request.kind == "expedited":
        return await ReviewCard(request).publish_when_ready()
    if request.kind not in SETTLED_KINDS or request.state != "open":
        return True
    pr = request.pull_request
    try:
        async with PullRequestClient.as_app(pr.owner, pr.repo, pr.number) as pull:
            return await _settle(request, pull)
    except GitHubAppUnavailable:
        return False


async def _auto_merge_hold(request: HumanReviewRequest) -> str | None:
    thread_ids = set(request.pull_request.thread_ids)
    if request.thread_id:
        thread_ids.add(request.thread_id)
    try:
        for thread_id in sorted(thread_ids):
            thread = await index.get(thread_id)
            if thread is None:
                continue
            if thread.status not in {"idle", "interrupted", "error", "busy"}:
                return "auto-merge paused — could not verify PR thread activity"
            if thread.status == "busy":
                return "auto-merge paused — a PR thread has an active run"
            # Not the SDK's write client: an MDA channel's own threads are readable only.
            if await RUNTIMES.runs_on(thread.runtime, thread.metadata).has_active_run(thread_id):
                return "auto-merge paused — a PR thread has an active run"
    except Exception:
        logger.warning(
            "Could not check PR thread activity before auto-merge",
            extra={"request_id": str(request.id)},
            exc_info=True,
        )
        return "auto-merge paused — could not verify PR thread activity"
    return None


async def _settle(request: HumanReviewRequest, pull: PullRequestClient) -> bool:
    readiness = await Readiness.assess(pull, fresh=True)
    if readiness is None:
        if request.kind == "posted":
            queue_status = (await read_result(pull.in_merge_queue())).value
            if queue_status is not None:
                await ReviewCard(request).update_post_reactions(in_merge_queue=queue_status)
        return False
    snapshot = readiness.snapshot
    author_allowed = await _review_author_allowed(snapshot.author, pull.repo.owner, pull.repo.name)
    if author_allowed is None:
        return False
    if not author_allowed:
        await ReviewCard(request).retire("cancelled", "PR author is not allowed for review")
        return True
    if snapshot.merged:
        await ReviewCard(request).mark_merged()
        return True
    if snapshot.state != "open":
        await ReviewCard(request).mark_closed()
        return True
    await ReviewCard(request).update_blocked_reactions(snapshot)
    states = await SupplementaryReviews(request).engineering_states(dict(snapshot.review_states))
    await ReviewPicks(request).complete(
        {
            login.lower()
            for login, state in states.items()
            if state in {"APPROVED", "CHANGES_REQUESTED"}
        }
    )
    if request.kind == "posted":
        await _settle_posted(request, pull, snapshot, states)
        return True
    if approvers := [login for login, state in states.items() if state == "APPROVED"]:
        coverage = await Coverage.load(request)
        if coverage is not None and coverage.uncovered(approvers):
            await _pick_remaining_owners(request, approvers)
        else:
            picked = len(request.reviewers) + len(request.picks)
            request = await ReviewPicks(request).release(
                ", ".join(f"@{login}" for login in approvers) + " approved it"
            )
            # The unclaimed deadline already fired, so only a fresh one can pick again if the approval goes.
            if request.kind == "standard" and len(request.reviewers) + len(request.picks) < picked:
                await _schedule(
                    request, "unclaimed", timedelta(minutes=await _assignment_minutes(request))
                )
    waiting = merge_wait(
        [reviewer.github_login for reviewer in request.reviewers],
        request.created_at,
        states,
        datetime.now(UTC),
        auto_merge=request.auto_merge,
    )
    if waiting is None and readiness.blockers:
        waiting = "; ".join(readiness.blockers)
    if waiting is not None:
        await ReviewCard(await _set_detail(request, waiting)).refresh()
        return True
    async with HumanReviewRequest.locked(request.id) as (_, row):
        if row is None or row.state != "open" or not row.slack_message_ts:
            return True
        result = None
        hold = None
        if not row.auto_merge:
            row.detail = "approved — awaiting manual merge"
        elif hold := await _auto_merge_hold(row):
            row.detail = hold
        else:
            result = await merge_pull_request(
                row, snapshot.head_sha, snapshot.allowed_merge_methods, pull
            )
            if result.status != "merged":
                row.detail = result.message
    if hold is not None:
        await _schedule(row, "auto_merge", _DEADLINE_RETRY)
    if result is None:
        await ReviewCard(row).refresh()
        return True
    if result.status == "merged":
        await ReviewCard(request).mark_merged()
        return True
    logger.warning(
        "Auto-merge of a reviewed pull request was refused",
        extra={"request_id": str(request.id), "merge_status": result.status},
    )
    current = await HumanReviewRequest.get(request.id)
    if current is not None:
        await ReviewCard(current).refresh()
    return True


async def settle_pull_request(owner: str, repo: str, number: int, *, retries: int = 0) -> None:
    request = await HumanReviewRequest.active_for(owner, repo, number)
    if request is not None and not await settle(request):
        await SettleTarget.retry(owner, repo, number, retries)


async def settle_repository(owner: str, repo: str) -> None:
    """Re-check every open standard or posted request in a repository, for events that name no PR."""
    for request in await HumanReviewRequest.open_in_repository(owner, repo, kinds=SETTLED_KINDS):
        if not await settle(request):
            pr = request.pull_request
            await SettleTarget.retry(pr.owner, pr.repo, pr.number)


AutoAssignStatus = Literal["picked", "waiting", "woken", "failed", "disabled", "claimed"]


@dataclass(frozen=True, slots=True)
class AutoAssignResult:
    status: AutoAssignStatus
    reviewer: str = ""
    at: datetime | None = None


_AUTO_ASSIGN_RESULTS = "open_swe_reviewer_auto_assign_results"
_AUTO_ASSIGN_LATENCY = "open_swe_reviewer_auto_assign_latency"


@dataclass(frozen=True, slots=True)
class PickTrigger:
    """Background work that needs a reviewer picked; the Slack thread's agent decides."""

    kind: Literal["expired", "declined", "approved"]
    logins: tuple[str, ...] = ()
    reason: str = ""


@dataclass(frozen=True, slots=True)
class Suggestion:
    """Open SWE's choice for the picking agent, for one code owner area when ``area`` is set."""

    pick: Pick | None
    area: Area | None = None


class AutoAssignTiming(BaseModel):
    due_at: Annotated[datetime, AwareDatetime]
    trigger: Literal["asked", "deadline"]
    _pending_key: ClassVar[str] = "pending_reviewer_auto_assign"

    @classmethod
    def take_pending(cls, row: HumanReviewRequest, wake_id: str | None) -> Self | None:
        pending = row.run_config.get(cls._pending_key)
        if wake_id is None or not isinstance(pending, dict) or pending.get("wake_id") != wake_id:
            return None
        config = dict(row.run_config)
        del config[cls._pending_key]
        row.run_config = config
        try:
            return cls.model_validate(pending)
        except ValidationError:
            logger.warning("Invalid reviewer auto-assign timing", extra={"request_id": str(row.id)})
            return None

    async def wake_picker(
        self,
        request: HumanReviewRequest,
        *,
        trigger: PickTrigger | None,
        suggestions: list[Suggestion],
        origin: str | None,
    ) -> bool:
        wake_id = str(uuid7())
        pending = {**self.model_dump(mode="json"), "wake_id": wake_id}
        async with HumanReviewRequest.locked(request.id) as (_, row):
            if row is None or row.state != "open":
                return False
            row.run_config = {**row.run_config, self._pending_key: pending}
        sent = False
        try:
            sent = await _wake_picker(
                request,
                asked=self.trigger == "asked",
                trigger=trigger,
                suggestions=suggestions,
                origin=origin,
                wake_id=wake_id,
            )
            return sent
        finally:
            if not sent:
                async with HumanReviewRequest.locked(request.id) as (_, row):
                    if row is not None:
                        self.take_pending(row, wake_id)

    async def assigned(self) -> None:
        seconds = (datetime.now(UTC) - self.due_at).total_seconds()
        try:
            from langgraph_api.metrics_otlp import (
                METRIC_TIER_INFO,
                def_latency,
                get_otlp_metrics_reporter,
            )

            get_otlp_metrics_reporter().record_latency(
                def_latency(_AUTO_ASSIGN_LATENCY, METRIC_TIER_INFO),
                max(0.0, seconds),
                attributes={"trigger": self.trigger},
            )
        except Exception:
            logger.warning("Could not record reviewer auto-assign latency", exc_info=True)

    async def count(self, status: AutoAssignStatus | Literal["no_alternative"]) -> None:
        try:
            from langgraph_api.metrics_otlp import (
                METRIC_TIER_INFO,
                def_counter,
                get_otlp_metrics_reporter,
            )

            get_otlp_metrics_reporter().inc_counter(
                def_counter(_AUTO_ASSIGN_RESULTS, METRIC_TIER_INFO),
                attributes={"trigger": self.trigger, "status": status},
            )
        except Exception:
            logger.warning("Could not count reviewer auto-assign result", exc_info=True)


async def start_auto_assign(
    request: HumanReviewRequest,
    *,
    asked: bool = False,
    trigger: PickTrigger | None = None,
    origin: str | None = None,
    due_at: datetime | None = None,
) -> AutoAssignResult:
    """Pick a reviewer, waking an agent when nobody qualifies.

    ``asked`` is someone requesting it now rather than the deadline passing. A
    ``trigger`` hands the pick to the agent owning the request's Slack thread,
    with Open SWE's choice as a suggestion.
    """
    timing = AutoAssignTiming(
        due_at=due_at or datetime.now(UTC), trigger="asked" if asked else "deadline"
    )
    try:
        if asked:
            async with HumanReviewRequest.locked(request.id) as (_, row):
                if row is not None:
                    row.run_config = {**row.run_config, AUTO_ASSIGN_ASKED: True}
        result = (
            AutoAssignResult("disabled")
            if not asked and skip_on_preview("start_auto_assign")
            else await _auto_assign(request, trigger=trigger, origin=origin, timing=timing)
        )
    except Exception:
        await timing.count("failed")
        raise
    await timing.count(result.status)
    await request.log_event(
        "assignment.finished",
        asked=asked,
        status=result.status,
        github_login=result.reviewer,
        until=result.at.isoformat() if result.at else None,
        trigger=trigger.kind if trigger else None,
        reason=trigger.reason if trigger else "",
    )
    logger.info(
        "Auto-assign finished",
        extra={
            "request_id": str(request.id),
            "asked": asked,
            "status": result.status,
            "github_login": result.reviewer,
            "until": result.at.isoformat() if result.at else "",
        },
    )
    return result


async def _auto_assign(
    request: HumanReviewRequest,
    *,
    trigger: PickTrigger | None,
    timing: AutoAssignTiming,
    origin: str | None = None,
) -> AutoAssignResult:
    request = await HumanReviewRequest.get(request.id) or request
    # A decline or expiry leaves other code owners' reviewers in place; only that code needs one.
    replacing = trigger is not None and trigger.kind in ("declined", "expired")
    if not replacing and (request.reviewers or request.picks):
        return AutoAssignResult("claimed")
    pr = request.pull_request
    author_allowed = await _review_author_allowed(pr.author, pr.owner, pr.repo)
    if author_allowed is None:
        return AutoAssignResult("failed")
    if not author_allowed:
        await ReviewCard(request).retire("cancelled", "PR author is not allowed for review")
        return AutoAssignResult("disabled")
    result: RequestResult | None = None
    if trigger is not None:
        choice = await choose_reviewer(request)
    else:
        async with HumanReviewRequest.reviewer_pick_turn() as turn:
            # Someone asking now picks at once; only deadline picks wait their turn.
            if not turn and timing.trigger == "deadline":
                if await _schedule(request, "unclaimed", _PICK_TURN_RETRY):
                    return AutoAssignResult("waiting", at=datetime.now(UTC) + _PICK_TURN_RETRY)
                return AutoAssignResult("failed")
            choice = await choose_reviewer(request)
            if isinstance(choice, Pick):
                result = await assign(request, choice.login, choice.reason, timing=timing)
    if isinstance(choice, Wait):
        if await _schedule(request, "unclaimed", choice.until - datetime.now(UTC)):
            return AutoAssignResult("waiting", choice.login, choice.until)
        return AutoAssignResult("failed")
    if isinstance(choice, Pick) and result is not None:
        if result.success:
            return AutoAssignResult("picked", choice.login)
        if result.claimed:
            return AutoAssignResult("claimed")
        logger.warning(
            "Open SWE's reviewer pick was refused; waking an agent to pick",
            extra={
                "request_id": str(request.id),
                "github_login": choice.login,
                "error": result.error,
            },
        )
    woken = await timing.wake_picker(
        request, trigger=trigger, suggestions=[Suggestion(choice)] if trigger else [], origin=origin
    )
    return AutoAssignResult("woken" if woken else "failed")


async def _pick_remaining_owners(request: HumanReviewRequest, approvers: list[str]) -> None:
    """After an approval, have the thread's agent pick one reviewer per code owner area left, at once."""
    if not approvers or _REMAINING_OWNERS_ASKED in request.run_config:
        return
    coverage = await Coverage.load(request)
    if coverage is None:
        return
    assigned = [p.github_login for p in request.reviewers + request.picks]
    if not (open_areas := coverage.uncovered([*approvers, *assigned])):
        return
    if await _auto_assign_hold(request, "unclaimed"):
        return
    async with HumanReviewRequest.locked(request.id) as (_, row):
        if row is None or row.state != "open" or _REMAINING_OWNERS_ASKED in row.run_config:
            return
        row.run_config = {**row.run_config, _REMAINING_OWNERS_ASKED: True}
    candidates = await Candidates.of_request(request)
    suggestions: list[Suggestion] = []
    for area in open_areas:
        choice = (
            await choose_reviewer(request, area=area, candidates=candidates)
            if candidates is not None
            else None
        )
        suggestions.append(Suggestion(choice if isinstance(choice, Pick) else None, area))
    logger.info(
        "Asking for reviewers for the code owners an approval left",
        extra={
            "request_id": str(request.id),
            "approvers": approvers,
            "code_owner_areas": [list(area.handles) for area in open_areas],
        },
    )
    trigger = PickTrigger("approved", tuple(approvers))
    if not await _wake_picker(
        request, asked=False, trigger=trigger, suggestions=suggestions, origin="github"
    ):
        async with HumanReviewRequest.locked(request.id) as (_, row):
            if row is not None:
                row.run_config = {
                    key: value
                    for key, value in row.run_config.items()
                    if key != _REMAINING_OWNERS_ASKED
                }


async def _wake_picker(
    request: HumanReviewRequest,
    *,
    asked: bool,
    trigger: PickTrigger | None,
    suggestions: list[Suggestion],
    origin: str | None = None,
    wake_id: str | None = None,
) -> bool:
    pr = request.pull_request
    text = prompt(
        "runs/human-review-unclaimed",
        pr_url=pr.url,
        minutes=await _assignment_minutes(request),
        author=pr.author,
        posted=not request.has_card,
        asked=asked,
        trigger=trigger,
        suggestions=suggestions,
    )
    requester = request.requested_by
    thread_ts = request.slack_thread_ts or request.slack_message_ts
    if requester is not None and requester.slack_user_id and request.slack_channel_id and thread_ts:
        try:
            await wake_thread_owner(
                request.slack_channel_id,
                thread_ts,
                requester.slack_user_id,
                text,
                workflow=WakeWorkflow.REVIEWER_PICK,
                origin=origin or str(request.run_config.get("origin") or "automation"),
                unlisted=True,
                reviewer_pick_wake_id=wake_id,
            )
        except ThreadOwnerGone:
            # Retrying could never start it, and each retry picks a reviewer again.
            logger.warning(
                "The Slack thread's agent can never run again, so it won't pick a reviewer",
                extra={"request_id": str(request.id), "slack_channel": request.slack_channel_id},
                exc_info=True,
            )
            await request.log_event("assignment.wake", sent=False, asked=asked)
            return False
        except Exception:
            logger.warning(
                "Could not wake the Slack thread's agent to pick a reviewer; retrying",
                extra={"request_id": str(request.id), "slack_channel": request.slack_channel_id},
                exc_info=True,
            )
            await request.log_event("assignment.wake", sent=False, asked=asked)
            await _schedule(request, "unclaimed", _DEADLINE_RETRY)
            return False
        await request.log_event("assignment.wake", sent=True, asked=asked)
        return True
    sent = await ReviewCard(request).notify_agent(
        text,
        title=f"Pick a reviewer for {pr.repo}#{pr.number}",
        unlisted=True,
        origin=origin,
        reviewer_pick_wake_id=wake_id,
    )
    await request.log_event("assignment.wake", sent=sent, asked=asked)
    return sent


async def _remind_reviewer(request: HumanReviewRequest, user_id: str) -> str:
    try:
        participant = request.participant(UUID(user_id))
    except ValueError:
        return "invalid_reviewer"
    if (
        participant is None
        or participant.decision not in ("picked", "review")
        or not participant.assigned_by_agent
        or participant.joined_at is None
        or not participant.user.slack_user_id
    ):
        return "not_assigned"
    if not await PROFILES.allows_review_request_dms(participant.github_login):
        return "muted"
    marker = f"review_reminded:{user_id}:{participant.joined_at.isoformat()}"
    if request.run_config.get(marker):
        return "already_reminded"
    info = await get_slack_user_info(participant.user.slack_user_id)
    timezone_name = info.get("tz") if info else None
    try:
        timezone = ZoneInfo(timezone_name) if isinstance(timezone_name, str) else None
    except ZoneInfoNotFoundError:
        timezone = None
    if timezone is None:
        logger.warning(
            "Reviewer timezone unavailable",
            extra={"request_id": str(request.id), "user_id": user_id},
        )
        await _schedule(request, f"remind:{user_id}", _DEADLINE_RETRY)
        return "retrying"
    now = datetime.now(UTC)
    due = review_reminder_at(participant.joined_at, timezone)
    local_now = now.astimezone(timezone)
    if now >= due and (local_now.weekday() >= 5 or not time(9) <= local_now.time() < time(18)):
        due = review_reminder_at(now, timezone) - timedelta(hours=2)
    remaining = due - now
    if remaining > timedelta(0):
        await _schedule(request, f"remind:{user_id}", remaining)
        return "scheduled"
    pr = request.pull_request
    try:
        async with PullRequestClient.as_app(pr.owner, pr.repo, pr.number) as pull:
            details = await or_none(pull.pull())
            authors = await review_authors(pull) if details is not None else None
    except GitHubAppUnavailable:
        details = authors = None
    if details is None:
        await _schedule(request, f"remind:{user_id}", _DEADLINE_RETRY)
        return "retrying"
    if details.get("state") != "open" or details.get("merged"):
        return "closed"
    if authors is None:
        await _schedule(request, f"remind:{user_id}", _DEADLINE_RETRY)
        return "retrying"
    if participant.github_login.lower() in authors:
        return "reviewed"
    async with HumanReviewRequest.locked(request.id) as (_, row):
        current = row.participant(participant.user_id) if row else None
        if (
            row is None
            or row.state != "open"
            or current is None
            or not current.assigned_by_agent
            or current.decision not in ("picked", "review")
            or current.joined_at != participant.joined_at
            or row.run_config.get(marker)
        ):
            return "inactive"
        waited_minutes = max(
            0,
            int(
                (datetime.now(UTC) - (request.created_at or participant.joined_at)).total_seconds()
                // 60
            ),
        )
        days, minutes = divmod(waited_minutes, 1440)
        hours, minutes = divmod(minutes, 60)
        waited = (
            ", ".join(
                f"{value} {unit}{'s' if value != 1 else ''}"
                for value, unit in ((days, "day"), (hours, "hour"), (minutes, "minute"))
                if value
            )
            or "less than a minute"
        )
        sent = await send_dm(
            participant.user.slack_user_id,
            f"Reminder: Robin picked you to review <{pr.url}|{pr.label}> "
            f"*{escape(pr.title)}*. {mention(request.requested_by) if request.requested_by else 'The author'} "
            f"has been waiting {waited} since the review request was opened. "
            "Please submit your review on GitHub.",
            origin=request.dm_origin,
        )
        if sent:
            row.run_config = {**row.run_config, marker: True}
    await request.log_event("notification.reminder", user_id=user_id, sent=sent)
    if not sent:
        await _schedule(request, f"remind:{user_id}", _DEADLINE_RETRY)
        return "retrying"
    return "reminded"


async def expire_picks(request: HumanReviewRequest, *, due_at: datetime | None = None) -> str:
    """Rotate away from picks not accepted in time, when someone else could review instead.

    Reviewing on GitHub counts as accepting.
    """
    minutes = await _assignment_minutes(request)
    wait = timedelta(minutes=minutes) - _SCHEDULER_EARLINESS
    now = datetime.now(UTC)
    timing = AutoAssignTiming(due_at=due_at or now, trigger="deadline")
    stale: list[HumanReviewParticipant] = []
    for pick in request.picks:
        until = request.snoozed_until(pick.user_id)
        if until is not None and until > now:
            await _schedule(request, "pick_expiry", until - now)
            continue
        if pick.joined_at is None or now - pick.joined_at >= wait:
            stale.append(pick)
    logger.info(
        "Checking reviewer picks for expiry",
        extra={
            "request_id": str(request.id),
            "pending": [p.github_login for p in request.picks],
            "expired": [p.github_login for p in stale],
        },
    )
    if not stale:
        return "accepted"
    pr = request.pull_request
    try:
        async with PullRequestClient.as_app(pr.owner, pr.repo, pr.number) as pull:
            reviewed = await review_authors(pull)
    except GitHubAppUnavailable:
        reviewed = None
    if reviewed is None:
        await _schedule(request, "pick_expiry", _DEADLINE_RETRY)
        return "retrying"
    if started := [p for p in stale if p.github_login.lower() in reviewed]:
        logger.info(
            "A GitHub review counts as accepting the pick",
            extra={
                "request_id": str(request.id),
                "github_logins": [p.github_login for p in started],
            },
        )
        async with HumanReviewRequest.locked(request.id) as (_, row):
            for pick in row.picks if row is not None else []:
                if pick.user_id in {p.user_id for p in started}:
                    pick.decision = "review"
        request = await HumanReviewRequest.get(request.id) or request
        await ReviewCard(request).refresh()
    idle = [p for p in stale if p.github_login.lower() not in reviewed]
    if not idle:
        return "accepted"
    area = await _area_left_by(request, {p.github_login.lower() for p in idle})
    choice = await choose_reviewer(request, area=area)
    if choice is None:
        await timing.count("no_alternative")
        logger.info(
            "Nobody else can review, so an unaccepted pick stays",
            extra={"request_id": str(request.id)},
        )
        return "no_alternative"
    logger.info(
        "Rotating away from unaccepted reviewer picks",
        extra={
            "request_id": str(request.id),
            "expired": [p.github_login for p in idle],
            "next_github_login": choice.login,
            "next_waits_until": choice.until.isoformat() if isinstance(choice, Wait) else "",
        },
    )
    label = f"<{pr.url}|{pr.label}>"
    await ReviewPicks(request).drop(
        {p.user_id for p in idle},
        f"You didn't accept the review of {label} *{escape(pr.title)}* within "
        f"{minutes} minutes, so Robin released you from it.",
        expired=True,
    )
    current = await HumanReviewRequest.get(request.id)
    if current is None or current.state != "open":
        return "closed"
    if isinstance(choice, Wait):
        scheduled = await _schedule(current, "unclaimed", choice.until - datetime.now(UTC))
        await timing.count("waiting" if scheduled else "failed")
        return "rotating"
    trigger = PickTrigger("expired", tuple(p.github_login for p in idle))
    suggestions = [Suggestion(choice, area)]
    # A deadline, not a person, wakes the picker: origin "automation", whatever its source.
    woken = await timing.wake_picker(
        current, trigger=trigger, suggestions=suggestions, origin="automation"
    )
    await timing.count("woken" if woken else "failed")
    if not woken:
        await current.log_event("assignment.rotation_failed")
        return "rotation_failed"
    return "rotating"


async def _area_left_by(request: HumanReviewRequest, leaving: set[str]) -> Area | None:
    """The code owner area ``leaving`` covered that nobody else on the request does."""
    coverage = await Coverage.load(request)
    if coverage is None:
        return None
    staying = [
        p.github_login
        for p in request.participants
        if p.decision != "expired" and p.github_login.lower() not in leaving
    ]
    return next((area for area in coverage.uncovered(staying) if area.owners & leaving), None)


async def _auto_assign_hold(request: HumanReviewRequest, step: str) -> str | None:
    """Why Open SWE does not pick reviewers unasked for ``request`` now; ``None`` if it may.

    A pull request merely linked outside a review channel only gets reactions, so
    its unaccepted picks are withdrawn.
    """
    if request.kind != "posted" or request.auto_assign_asked:
        return None
    pr = request.pull_request
    try:
        async with GitHubClient.as_app(pr.owner, pr.repo) as github:
            if await in_review_channel(github.repo(pr.owner, pr.repo), request.slack_channel_id):
                return None
    except GitHubAppUnavailable:
        return None
    except ReviewChannelUnknownError:
        logger.warning(
            "Could not tell whether a posted pull request is in a review channel",
            extra={"request_id": str(request.id), "slack_channel": request.slack_channel_id},
            exc_info=True,
        )
        await _schedule(request, step, _DEADLINE_RETRY)
        return "retrying"
    logger.info(
        "Not auto-assigning a pull request posted outside its review channels",
        extra={"request_id": str(request.id), "slack_channel": request.slack_channel_id},
    )
    await ReviewPicks(request).drop(
        {pick.user_id for pick in request.picks},
        f"You no longer need to review <{pr.url}|{pr.label}> "
        f"*{escape(pr.title)}*: nobody asked Robin to find a reviewer for it.",
    )
    return "not_asked"


async def run_deadline(
    request_id: str, step: str, *, due_at: datetime | None = None
) -> dict[str, str]:
    """Scheduler entry point for the review deadlines and retried expedited card posts."""
    try:
        request = await HumanReviewRequest.get(UUID(request_id))
    except ValueError:
        request = None
    if request is None or request.state != "open":
        return {"status": "closed"}
    await request.log_event("deadline.fired", step=step)
    if step.startswith(SUPPLEMENTARY_STEP):
        status = await SupplementaryReviews(request).run(step)
        await request.log_event("supplementary.finished", step=step, status=status)
        return {"status": status}
    if step.startswith("snooze:"):
        user_id = UUID(step.removeprefix("snooze:"))
        participant = request.participant(user_id)
        if participant is None or participant.decision != "picked":
            return {"status": "inactive"}
        until = request.snoozed_until(user_id)
        if until is None:
            return {"status": "inactive"}
        remaining = until - datetime.now(UTC)
        if remaining > timedelta(0):
            await _schedule(request, step, remaining)
            return {"status": "snoozed"}
        if participant.user.slack_user_id and await PROFILES.allows_review_request_dms(
            participant.github_login
        ):
            text = f"Your review snooze ended: {request.pull_request.url}."
            origin = request.dm_origin
            sent = await send_dm_with_location(
                participant.user.slack_user_id,
                text,
                blocks=block_payload(
                    [
                        section(text),
                        actions(
                            accept_button(request), decline_button(request), snooze_button(request)
                        ),
                        *await origin_footer(
                            request.thread_id, origin.location if origin else None
                        ),
                    ]
                ),
                origin=origin,
            )
            await request.log_event(
                "notification.snooze", user_id=str(user_id), sent=sent is not None
            )
            if sent is not None:
                await request.record_pick_message(
                    user_id, PickMessage(channel_id=sent[0], ts=sent[1], text=text)
                )
        return {"status": "reminded"}
    if step.startswith("remind:"):
        return {"status": await _remind_reviewer(request, step.removeprefix("remind:"))}

    if (request.kind == "posted" or step in ("unclaimed", "pick_expiry")) and skip_on_preview(
        "run_deadline"
    ):
        return {"status": "disabled_in_preview"}
    if step in ("unclaimed", "pick_expiry") and (hold := await _auto_assign_hold(request, step)):
        return {"status": hold}
    if step == "pick_expiry":
        return {"status": await expire_picks(request, due_at=due_at)}
    if step == "unclaimed":
        if request.reviewers or request.picks:
            return {"status": "claimed"}
        if request.kind == "posted" and (waiting := await _posted_deadline(request)) is not None:
            return {"status": waiting}
        if request.kind == "standard" and request.created_at:
            remaining = (
                request.created_at
                + timedelta(minutes=await _assignment_minutes(request))
                - datetime.now(UTC)
            )
            if remaining > _SCHEDULER_EARLINESS:
                await _schedule(request, "unclaimed", remaining)
                return {"status": "waiting"}
        if request.kind == "standard" and await _github_approvers(request):
            # Re-checked later in case the approval is dismissed while the request stays open.
            await _schedule(
                request, "unclaimed", timedelta(minutes=await _assignment_minutes(request))
            )
            return {"status": "approved"}
        # A deadline, not a person, wakes any fallback picker: origin "automation".
        assigned = await start_auto_assign(request, origin="automation", due_at=due_at)
        return {"status": assigned.status}
    if step == "auto_merge":
        await settle(request)
        return {"status": "settled"}
    if step == PUBLISH_STEP:
        card = ReviewCard(request)
        if not await card.publish():
            raise RuntimeError("Could not publish ready expedited card")
        # The first attempt may also have failed to replace the author's confirmation
        # button; raising retries the job, and publish() is a no-op once the card is up.
        dm = card.request.slack_dm_channel_id and card.request.slack_dm_message_ts
        if dm and not await card.refresh_author_dm(None):
            raise RuntimeError("Could not update the author's confirmation DM")
        return {"status": "published"}
    if step == DIFF_IMAGE_STEP:
        if not await ReviewCard(request).attach_diff_image():
            raise RuntimeError("Slack has not processed the expedited card's diff image yet")
        return {"status": "attached"}
    if step == BROADCAST_STEP:
        card = ReviewCard(request)
        await card.broadcast_configured()
        await card.remove_superseded()
        return {"status": "broadcast"}
    return {"status": "unknown_step"}
