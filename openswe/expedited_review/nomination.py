"""Expedited review nomination shared by dashboard requests and agent tools."""

import asyncio
import hashlib
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Self
from uuid import UUID

from openswe.audit_logs.context import current_audit_log
from openswe.audit_logs.models import ExpeditedExclusions
from openswe.expedited_review.eligibility import (
    FILE_PAGES,
    MAX_CHANGED_LINES,
    MAX_FILES,
    ApprovalCondition,
    ChangedFile,
    EligibleDiff,
    ExcludedHunk,
    Exclusion,
    ExpeditedDiff,
    Ineligible,
    assess_eligibility,
    fingerprint_matches,
)
from openswe.expedited_review.readiness import latest_review_states
from openswe.github.codeowners import CodeOwners
from openswe.github.comments import derive_pr_state
from openswe.github.http import GitHubClient, RepoFileUnreadableError, or_none
from openswe.github.pull_request_status import PullRequestClient
from openswe.github.pull_requests import PullRequest, PullRequestPayload
from openswe.github.repo_files import RepoSettings
from openswe.human_review.deadlines import BROADCAST_STEP, schedule
from openswe.human_review.lifecycle import ReviewCard
from openswe.human_review.requests import ChannelChoice, HumanReviewRequest
from openswe.human_review.standard import Origin
from openswe.review.approvals import AUTO_APPROVE_RULES_DIR, ApprovalPolicy
from openswe.review.assessment_feedback import PublishedAssessment
from openswe.slack.channels import SlackChannel
from openswe.slack.client import GitHubPrRef, delete_slack_message
from openswe.slack.diff_image import HostedDiff, SlackDiffImage
from openswe.slack.http import SlackRequestError
from openswe.users import User
from openswe.utils.json_types import JsonObject
from openswe.utils.startup_trace import apm_span

logger = logging.getLogger(__name__)


class ExpeditedReviewIneligible(Exception):
    """The diff or author needs the standard review workflow instead."""


class ExpeditedReviewInterrupted(Exception):
    """The saved request changed before its card could be posted."""


@dataclass(frozen=True, slots=True)
class PulledRequest:
    """A pull request and its changed files as GitHub gave them, read together once for
    a request that may try expedited review and then fall back to standard review."""

    pull: JsonObject | None
    files: list[ChangedFile] | None

    @classmethod
    async def read(cls, pull: PullRequestClient) -> Self:
        payload, files = await asyncio.gather(
            or_none(pull.pull()), ChangedFile.of_pull(pull, max_pages=FILE_PAGES)
        )
        return cls(payload, files)


@dataclass(frozen=True, slots=True)
class ExpeditedReviewNomination:
    pr_ref: GitHubPrRef
    origin: Origin
    token: str
    # Read GitHub as the App rather than with ``token``: for callers that already checked
    # the requester can read the repository, so a token their own dashboard tabs pushed
    # over GitHub's secondary rate limit can't hold the request up for a minute.
    read_as_app: bool = False
    # What the caller already read of the pull request for this request; read here if not.
    pulled: PulledRequest | None = None

    def failure(self, error: str) -> JsonObject:
        return {"success": False, "error": error}

    def next_step(self, *, reused: bool, elsewhere: bool, in_thread: bool, over_mcp: bool) -> str:
        """What the agent should do once the card is up."""
        if over_mcp:
            return (
                "This diff already has an open card; no new one was posted. "
                if reused
                else "The approval card is posted. "
            ) + "Once someone approves, Robin starts a thread that merges it. Do not poll."
        if elsewhere:
            return (
                "This diff already has a card, so it stays in the Slack thread named here, not "
                'the channel you asked for. Cancel with action="cancel" and ask again to move it.'
            )
        posted = (
            "This diff already has an open card; no new one was posted."
            if reused
            else "The approval card is posted in the Slack thread."
        )
        posted += (
            " An approval goes to GitHub as the voter's review when they click. Call "
            "`merge_expedited_pr` once checks and reviews are "
            "clean; keep a `/baby-sit` watch on the PR so you are woken when they are. You are "
            "also woken when someone approves the card. Do not poll."
        )
        if reused or not in_thread:
            return posted
        return (
            f"{posted} The card is this turn's reply to the person who asked: finish with "
            "`slack_no_reply_needed` rather than a message announcing the pull request or "
            "this request."
        )

    async def discard(self, approval: HumanReviewRequest) -> None:
        async with HumanReviewRequest.locked(approval.id) as (session, row):
            if row is not None:
                await session.delete(row)

    async def rollback(
        self, approval: HumanReviewRequest, displaced: HumanReviewRequest | None
    ) -> None:
        if approval.slack_message_ts and not await delete_slack_message(
            approval.slack_channel_id, approval.slack_message_ts
        ):
            logger.error(
                "Failed to remove orphaned expedited review card",
                extra={
                    "request_id": str(approval.id),
                    "slack_channel": approval.slack_channel_id,
                    "slack_message_ts": approval.slack_message_ts,
                },
            )
        await self.discard(approval)
        if displaced is not None:
            await ReviewCard(displaced).reopen()

    async def resolve_exclusions(
        self,
        excluded: list[Exclusion],
        files: list[ChangedFile],
        pr_ref: GitHubPrRef,
        payload: PullRequestPayload,
        token: str,
    ) -> list[ExcludedHunk]:
        """Resolve against the target repository's approval criteria on its default branch, and audit them."""
        policy = await ApprovalPolicy.load(pr_ref.owner, pr_ref.repo, token=token)
        if policy.errors:
            raise ValueError(
                "Nothing can be excluded: the auto-approve rules on the default branch could not be "
                "applied: " + "; ".join(policy.errors)
            )
        changed = (
            [path for file in files for path in file.paths] if len(files) < MAX_FILES else None
        )
        approvals = policy.for_changes(changed).render()
        if approvals is None:
            raise ValueError(
                f"Nothing can be excluded: `{pr_ref.owner}/{pr_ref.repo}` has no applicable rule in "
                f"`{AUTO_APPROVE_RULES_DIR}/` on its default branch."
            )
        audited = ExpeditedExclusions(
            base_sha=payload.base_sha,
            head_sha=payload.head_sha,
            approvals_md_sha256=hashlib.sha256(approvals.encode()).hexdigest(),
            requested=excluded,
        )
        entry = current_audit_log.get()
        if entry is not None:
            entry.enrichments.expedited_exclusions = audited
            stored = await PullRequest.get(pr_ref.owner, pr_ref.repo, pr_ref.number)
            if stored is not None:
                self.audit_pull_request(stored.id)
        unique: dict[tuple[str, str, str], ExcludedHunk] = {}
        for exclusion in excluded:
            for hunk in exclusion.resolve(files):
                unique.setdefault((hunk["path"], hunk["header"], hunk["digest"]), hunk)
        audited.hunks = list(unique.values())
        return audited.hunks

    async def approval_condition(self, author: str, head_sha: str) -> ApprovalCondition | None:
        """The condition Open SWE's review of ``head_sha`` would approve on."""
        pr_ref = self.pr_ref
        assessment = await PublishedAssessment.latest(pr_ref.owner, pr_ref.repo, pr_ref.number)
        if assessment is None or not assessment.conditional_for_head(head_sha):
            return None
        return ApprovalCondition(
            assessment.approval_condition or "", assessment.auto_approved or "", head_sha
        )

    async def covered(
        self, payload: PullRequestPayload, files: list[ChangedFile], exclusions: list[ExcludedHunk]
    ) -> tuple[ApprovalCondition | None, list[ExcludedHunk]]:
        """``exclusions`` plus whatever the review's approval condition covers."""
        condition = await self.approval_condition(payload.author, payload.head_sha)
        if condition is None:
            return None, exclusions
        return condition, [*exclusions, *condition.cover(files, exclusions)]

    def event_origin(self, channel_id: str, thread_ts: str) -> JsonObject:
        origin = self.origin
        return {
            "slack_channel_id": channel_id,
            "slack_thread_ts": thread_ts,
            "requester_user_id": str(origin.requester.id) if origin.requester else None,
            "thread_id": origin.thread_id,
        }

    def nomination_details(
        self,
        channel_id: str,
        thread_ts: str,
        verdict: EligibleDiff,
        condition: ApprovalCondition | None,
        files: list[ChangedFile],
        displaced: HumanReviewRequest | None,
    ) -> JsonObject:
        """Everything the card was nominated on, for the event log."""
        return {
            "nominated_in": self.event_origin(channel_id, thread_ts),
            "changed_lines": verdict.changed_lines,
            "test_lines": verdict.test_lines,
            "generated_lines": verdict.generated_lines,
            "lockfile_lines": verdict.lockfile_lines,
            "excluded_lines": verdict.excluded_lines,
            "fingerprint": verdict.fingerprint,
            "approval_condition": condition.text if condition is not None else "",
            "files": [
                {"filename": f.filename, "additions": f.additions, "deletions": f.deletions}
                for f in files
            ],
            "displaced_request_id": str(displaced.id) if displaced is not None else None,
        }

    def audit_pull_request(self, pull_request_id: UUID) -> None:
        """The row may first exist once the card is saved, so the audit entry learns its id then."""
        entry = current_audit_log.get()
        if entry is None or entry.enrichments.expedited_exclusions is None:
            return
        entry.enrichments.expedited_exclusions.pull_request_id = pull_request_id
        entry.enrichments.resource_ids = [str(pull_request_id)]

    async def start(
        self,
        channel_id: str,
        thread_ts: str = "",
        inline_summary: str | None = "",
        excluded: list[Exclusion] | None = None,
        *,
        replace_standard: bool = True,
    ) -> JsonObject:
        pr_ref, origin, token = self.pr_ref, self.origin, self.token
        requester, thread_id = origin.requester, origin.thread_id
        own_channel, own_thread = origin.slack_channel_id, origin.slack_thread_ts
        coverage: tuple[ApprovalCondition | None, list[ExcludedHunk]] | None = None
        author_registered = False
        span_tags: dict[str, object] = {"pull_request.url": pr_ref.url}
        async with (
            GitHubClient.as_app(self.pr_ref.owner, self.pr_ref.repo)
            if self.read_as_app
            else GitHubClient.connect(token=self.token)
        ) as github:
            pull = github.repo(pr_ref.owner, pr_ref.repo).pull_request(pr_ref.number)
            with apm_span("expedited_review.read_pull_request", span_tags):
                pulled = self.pulled or await PulledRequest.read(pull)
            pr, files = pulled.pull, pulled.files
            if not replace_standard and pr:
                if files is None:
                    raise ExpeditedReviewIneligible("The diff needs standard review.")
                payload = PullRequestPayload.model_validate(pr)
                with apm_span("expedited_review.coverage", span_tags):
                    coverage = await self.covered(payload, files, [])
                if isinstance(assess_eligibility(files, coverage[1]), Ineligible):
                    raise ExpeditedReviewIneligible("The diff needs standard review.")
                if await User.for_login("github", payload.author) is None:
                    raise ExpeditedReviewIneligible("The author needs standard review.")
                author_registered = True
            if pr and pr.get("state") == "open" and files is not None and len(files) < MAX_FILES:
                payload = PullRequestPayload.model_validate(pr)
                with apm_span("expedited_review.review_states", span_tags):
                    states = await latest_review_states(pull, payload.author)
                if states is None:
                    return self.failure("Could not read the pull request's reviews")
                approvers = {login for login, state in states.items() if state == "APPROVED"}
                if approvers and "CHANGES_REQUESTED" not in states.values():
                    try:
                        with apm_span("expedited_review.codeowners", span_tags):
                            codeowners = await CodeOwners.fetch(
                                pull.repo, payload.base_ref or None, strict=True
                            )
                    except RepoFileUnreadableError:
                        return self.failure(
                            "Could not confirm the pull request's codeowner approvals"
                        )
                    if codeowners is None or await codeowners.approved_by(
                        [file.filename for file in files], approvers
                    ):
                        return self.failure(
                            "This pull request is already fully reviewed on GitHub, including all "
                            "code owners. No expedited review is needed; do not request another review."
                        )
        if not pr:
            return self.failure("Pull request is unavailable")
        if pr.get("state") != "open":
            return self.failure("Pull request is not open")
        head = pr.get("head") if isinstance(pr.get("head"), Mapping) else {}
        head_sha = head.get("sha") if isinstance(head, Mapping) else None
        if not isinstance(head_sha, str) or not head_sha:
            return self.failure("Pull request head SHA is unavailable")

        if files is None:
            return self.failure("Could not read the pull request's changed files")
        payload = PullRequestPayload.model_validate(pr)
        exclusions: list[ExcludedHunk] = []
        if excluded:
            try:
                exclusions = await self.resolve_exclusions(excluded, files, pr_ref, payload, token)
            except ValueError as exc:
                return self.failure(str(exc))
        condition, exclusions = (
            coverage
            if coverage is not None and not excluded
            else await self.covered(payload, files, exclusions)
        )
        verdict = assess_eligibility(files, exclusions)
        if isinstance(verdict, Ineligible):
            raise ExpeditedReviewIneligible(
                f"Not eligible for expedited review: {verdict.reason}. "
                f"Eligible changes touch at most {MAX_CHANGED_LINES} lines outside tests and "
                "exclusions, and every one of those files has to have a readable text diff. Test "
                f"files are not counted, and `excluded` leaves out hunks that qualify under the "
                f"target repository's `{AUTO_APPROVE_RULES_DIR}/`. When Robin's review of the current "
                "head would approve subject to human approval of the PR's condition, the card "
                "shows that condition instead of the diff. Otherwise ask for a normal review."
            )

        if not author_registered and await User.for_login("github", payload.author) is None:
            raise ExpeditedReviewIneligible(
                "Expedited review is only available for PRs authored by Robin users."
            )
        with apm_span("expedited_review.review_channel", span_tags):
            settings = await RepoSettings.cached(pr_ref.owner, pr_ref.repo)
            review_channel = settings.channel_for_files([file.filename for file in files])
            broadcast_target = (
                await SlackChannel.resolve(review_channel) if review_channel else None
            )
        if review_channel and broadcast_target is None:
            return self.failure(
                f"The configured review channel {review_channel!r} is unavailable to the bot. "
                "Invite the bot to that channel or update `reviewChannel` in `.robin/settings.json` "
                "(or legacy `.open-swe/settings.json`)."
            )
        broadcast_choice: list[ChannelChoice] = (
            [{"id": broadcast_target.id, "name": broadcast_target.name}]
            if broadcast_target is not None and broadcast_target.name
            else []
        )
        active = await HumanReviewRequest.active_for(pr_ref.owner, pr_ref.repo, pr_ref.number)
        displaced: HumanReviewRequest | None = None
        if active is not None and active.kind != "expedited":
            if not replace_standard:
                raise ExpeditedReviewIneligible("This pull request already has a review request.")
            displaced, active = active, None
        if active is not None and (
            active.requested_by_user_id != requester.id
            if requester is not None
            else bool(active.thread_id) and active.thread_id != thread_id
        ):
            return self.failure("This pull request's expedited review belongs to someone else")
        if (
            active is not None
            and fingerprint_matches(files, active.diff_fingerprint)
            and {(e["path"], e["digest"]) for e in active.excluded_hunks}
            == {(e["path"], e["digest"]) for e in exclusions}
            and active.approval_condition == (condition.text if condition is not None else "")
        ):
            self.audit_pull_request(active.pull_request_id)
            await active.log_event(
                "expedited.reused",
                head_sha=head_sha,
                nominated_in=self.event_origin(channel_id, thread_ts),
            )
            card = ReviewCard(active)
            if not active.awaiting_ready:
                await card.refresh()
                await card.broadcast_configured()
            readiness_warning = await card.prompt_author_ready()
            return {
                "success": True,
                "readiness_warning": readiness_warning,
                "approval_id": str(active.id),
                "pr_url": pr_ref.url,
                "head_sha": head_sha,
                "approvers": active.approvers,
                "completion_reply_required": active.awaiting_ready,
                "slack_channel_id": active.slack_channel_id,
                "slack_channel_name": await SlackChannel.name_for(active.slack_channel_id),
                "next": readiness_warning
                or (
                    "The full draft card is in the author's DM; no thread card is posted until ready."
                    if active.awaiting_ready
                    else self.next_step(
                        reused=True,
                        elsewhere=active.slack_channel_id != channel_id,
                        in_thread=False,
                        over_mcp=requester is not None,
                    )
                ),
            }
        if active is not None:
            displaced = active

        with apm_span("expedited_review.record_pull_request", span_tags):
            pull_request = await PullRequest.load(pr_ref.owner, pr_ref.repo, pr_ref.number)
            pull_request.title = payload.title
            pull_request.body = payload.body or ""
            pull_request.state = derive_pr_state(
                state=payload.state, merged=payload.merged, draft=payload.draft
            )
            pull_request.head_ref = payload.head_ref
            pull_request.base_ref = payload.base_ref
            pull_request.author = payload.author
            pull_request.author_github_id = payload.author_id
            pull_request = await pull_request.save()
            if thread_id:
                pull_request = await pull_request.link_thread(thread_id, source="expedited_review")
        self.audit_pull_request(pull_request.id)
        # One open request per PR, so the displaced one closes before this row is written;
        # it is reopened below if the expedited card cannot be posted.
        if displaced is not None and (
            await ReviewCard(displaced).retire("superseded", "replaced by an expedited review")
            is None
        ):
            return self.failure("The pull request's review request changed meanwhile. Try again.")
        approval = HumanReviewRequest(
            pull_request_id=pull_request.id,
            thread_id=thread_id,
            head_sha=head_sha,
            kind="expedited",
            diff_fingerprint=verdict.fingerprint,
            excluded_hunks=exclusions,
            tldr=payload.body or "" if inline_summary is None else inline_summary,
            slack_channel_choices=broadcast_choice,
            awaiting_ready=payload.draft,
            slack_channel_id=channel_id,
            slack_thread_ts=thread_ts,
            run_config={
                **origin.run_config,
                **(
                    {"expedited_review_channel": broadcast_target.id if broadcast_target else ""}
                    if not payload.draft
                    else {}
                ),
            },
            requested_by_user_id=requester.id if requester is not None else None,
        )
        diff_image: asyncio.Future[HostedDiff | None] | None = None
        card = ReviewCard(approval)
        try:
            if not payload.draft:
                # Hosting the card's diff image takes seconds, so it runs while the request is saved.
                diff_image = asyncio.ensure_future(
                    SlackDiffImage(
                        ExpeditedDiff(files, exclusions).shown, f"diff-{head_sha[:12]}.png"
                    ).upload(span_tags)
                )
            with apm_span("expedited_review.save_request", span_tags):
                approval = await approval.save()
            if approval.awaiting_ready:
                readiness_warning = await ReviewCard(approval).prompt_author_ready()
                if readiness_warning:
                    await self.discard(approval)
                    if displaced is not None:
                        await ReviewCard(displaced).reopen()
                    return self.failure(readiness_warning)
                await ReviewCard(approval).remove_superseded()
                await approval.log_event(
                    "expedited.nominated",
                    **self.nomination_details(
                        channel_id, thread_ts, verdict, condition, files, displaced
                    ),
                )
                return {
                    "success": True,
                    "approval_id": str(approval.id),
                    "pr_url": pr_ref.url,
                    "head_sha": head_sha,
                    "slack_channel_id": channel_id,
                    "slack_channel_name": await SlackChannel.name_for(channel_id),
                    "completion_reply_required": True,
                    "next": "The full draft card was sent only to the author by DM. The thread card "
                    "will be posted once they mark it ready. Keep a /baby-sit watch on the PR.",
                }
            card.request = approval
            with apm_span("expedited_review.post_card", span_tags):
                posted = await card.post_expedited_once(
                    title=payload.title, files=files, diff_image=diff_image
                )
            approval = card.request
        except SlackRequestError as exc:
            if diff_image is not None:
                diff_image.cancel()
            await self.rollback(card.request, displaced)
            return self.failure(f"Could not post the approval card in Slack: {exc.code}")
        except BaseException:
            if diff_image is not None:
                diff_image.cancel()
            await self.rollback(card.request, displaced)
            raise
        if not posted and diff_image is not None and (unused := diff_image.result()):
            await SlackDiffImage.delete_unused(unused.file_id)
        if not approval.active or not approval.slack_message_ts:
            raise ExpeditedReviewInterrupted(
                "The expedited review changed before its card was posted."
            )
        # The recovery path broadcasts the card itself if it won the race to post it.
        scheduled = False
        if posted:
            with apm_span("expedited_review.schedule_broadcast", span_tags):
                scheduled = await schedule(approval, BROADCAST_STEP, timedelta(0))
            if not scheduled:
                with apm_span("expedited_review.broadcast", span_tags):
                    await card.broadcast_configured()
        if not scheduled:
            with apm_span("expedited_review.remove_superseded", span_tags):
                await card.remove_superseded()
        with apm_span("expedited_review.prompt_author_ready", span_tags):
            readiness_warning = await card.prompt_author_ready()
        with apm_span("expedited_review.log_nomination", span_tags):
            await card.request.log_event(
                "expedited.nominated",
                **self.nomination_details(
                    channel_id, thread_ts, verdict, condition, files, displaced
                ),
                readiness_warning=readiness_warning,
            )
        next_step = self.next_step(
            reused=False,
            elsewhere=False,
            in_thread=bool(own_thread) and (channel_id, thread_ts) == (own_channel, own_thread),
            over_mcp=requester is not None,
        )
        return {
            "success": True,
            "readiness_warning": readiness_warning,
            "approval_id": str(approval.id),
            "pr_url": pr_ref.url,
            "head_sha": head_sha,
            "changed_lines": verdict.changed_lines,
            "test_lines": verdict.test_lines,
            "generated_lines": verdict.generated_lines,
            "lockfile_lines": verdict.lockfile_lines,
            "excluded_lines": verdict.excluded_lines,
            "slack_channel_id": channel_id,
            "slack_channel_name": await SlackChannel.name_for(channel_id),
            "next": readiness_warning or next_step,
        }
