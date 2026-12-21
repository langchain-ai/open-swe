"""Post a human review card, keep it in step with its request, and close it.

Every Slack write here edits or posts the one card, and only because someone
just acted, a GitHub event arrived, or one of the request's deadlines passed.
"""

import asyncio
import hashlib
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx2

from openswe import baby_sit
from openswe.dashboard.profiles import PROFILES
from openswe.dispatch import dispatch_agent_run
from openswe.expedited_review import card as expedited_card
from openswe.expedited_review.channels import (
    channel_choices,
    own_choices,
    sendable_channel,
    still_internal,
)
from openswe.expedited_review.eligibility import ChangedFile, ExpeditedDiff
from openswe.expedited_review.readiness import (
    PullRequestSnapshot,
    latest_review_states,
    review_authors,
)
from openswe.expedited_review.reviews import dismiss_approval
from openswe.github.http import GitHubAppUnavailable, or_none
from openswe.github.pull_request_status import PullRequestClient
from openswe.github.pull_requests import PullRequest, PullRequestPayload
from openswe.github.repo_files import RepoSettings
from openswe.github.repositories import Repository
from openswe.human_review import card as standard_card
from openswe.human_review.coverage import Coverage
from openswe.human_review.deadlines import DIFF_IMAGE_STEP, PUBLISH_STEP, schedule
from openswe.human_review.people import Outcome
from openswe.human_review.requests import (
    ChannelChoice,
    HumanReviewParticipant,
    HumanReviewRequest,
    RequestState,
)
from openswe.human_review.settling import CloseTarget
from openswe.input_messages import InputMessageContext, SystemIdentity
from openswe.jobs import queue
from openswe.prompts import prompt
from openswe.run_config import RunConfig
from openswe.slack.blocks import (
    MESSAGE_MAX_BLOCKS,
    Block,
    block_payload,
    context,
    escape,
    section,
)
from openswe.slack.cards import origin_footer, repost_thread_card
from openswe.slack.channels import SlackChannel
from openswe.slack.client import (
    add_slack_reaction,
    delete_slack_message,
    format_slack_web_link_footer,
    get_slack_permalink,
    post_slack_thread_reply_with_ts,
    remove_slack_reaction,
    update_slack_message,
    wait_for_slack_file,
)
from openswe.slack.diff_image import HostedDiff, SlackDiffImage
from openswe.slack.dm import note_for_concierge, send_dm, send_dm_with_location
from openswe.slack.http import SlackReactionRateLimited, SlackRequestError
from openswe.threads.pr_fixes import dispatch_pull_request_prompt
from openswe.users import User
from openswe.utils.dashboard_links import dashboard_thread_url
from openswe.utils.preview import skip_on_preview
from openswe.utils.startup_trace import apm_span

logger = logging.getLogger(__name__)

_AGENT_WAKER: SystemIdentity = {
    "id": "system:human-review",
    "display_name": "Human review",
    "platform": "open-swe",
}
_AGENT_WAKE_CONTEXT: InputMessageContext = {
    "sender_id": _AGENT_WAKER["id"],
    "surface": "automation",
    "kind": "system",
}
_PUBLISH_RETRY = timedelta(minutes=1)
# Slack usually finishes a slow image within seconds; the job queue's backoff covers longer.
_DIFF_IMAGE_CHECK = timedelta(seconds=10)
POST_REACTION_JOB = "human_review_post_reactions"


@dataclass
class ReviewCard:
    """A request's card in Slack, its author DM, and the request's open-to-closed lifecycle."""

    request: HumanReviewRequest

    async def _files(self) -> list[ChangedFile] | None:
        """The PR's changed files; ``None`` when the App cannot read them."""
        pr = self.request.pull_request
        try:
            async with PullRequestClient.as_app(pr.owner, pr.repo, pr.number) as pull:
                standard = self.request.kind == "standard"
                files = await ChangedFile.of_pull(
                    pull,
                    max_pages=30,
                    count=pr.changed_files if standard else None,
                )
                if standard and files is not None and pr.changed_files != len(files):
                    return None
                return files
        except GitHubAppUnavailable:
            logger.warning(
                "No GitHub App token to read the changed files",
                extra={"request_id": str(self.request.id)},
            )
            return None

    def _diff_image_key(self, shown: list[ChangedFile]) -> list[str]:
        """What a hosted diff image depicts: the head and the diff the card draws."""
        fingerprint = hashlib.sha256(
            "\0".join(file.model_dump_json() for file in shown).encode()
        ).hexdigest()
        return [self.request.head_sha, fingerprint]

    async def _diff_image_id(
        self, files: list[ChangedFile], hosting: asyncio.Future[HostedDiff | None] | None = None
    ) -> str | None:
        """The PNG of the diff the card renders inline, once Slack can show it; ``hosting``
        is that PNG's upload, if the caller already started it.

        An upload Slack is still processing stays recorded, so a later render or
        ``attach_diff_image`` shows it instead of uploading another.
        """
        request = self.request
        shown = ExpeditedDiff(files, request.excluded_hunks).shown
        key = self._diff_image_key(shown)
        recorded = request.run_config.get("slack_diff_image")
        if isinstance(recorded, list) and recorded[:2] == key and recorded[2:]:
            file_id = recorded[2]
            if isinstance(file_id, str) and file_id:
                if hosting is not None:
                    hosting.cancel()
                if file_id == request.slack_diff_file_id or await wait_for_slack_file(
                    file_id, timeout=0
                ):
                    return file_id
                return None
        hosted = await (
            hosting
            if hosting is not None
            else SlackDiffImage(shown, f"diff-{request.head_sha[:12]}.png").upload(self._span_tags)
        )
        request.run_config = {
            **request.run_config,
            "slack_diff_image": [*key, hosted.file_id if hosted else ""],
        }
        return hosted.file_id if hosted and hosted.ready else None

    async def _defer_diff_image(self) -> None:
        """Have a job add the diff image once Slack finishes processing it."""
        if self.request.pending_diff_file_id:
            logger.info(
                "Posted an expedited card before Slack processed its diff image",
                extra={
                    "request_id": str(self.request.id),
                    "slack_file_id": self.request.pending_diff_file_id,
                },
            )
            await schedule(self.request, DIFF_IMAGE_STEP, _DIFF_IMAGE_CHECK)

    async def attach_diff_image(self) -> bool:
        """Show a diff image Slack processed after the card went up; ``False`` while it can't yet."""
        file_id = self.request.pending_diff_file_id
        if not file_id:
            return True
        if not await wait_for_slack_file(file_id, timeout=0):
            return False
        files = await self._files()
        if files is None:
            return False
        async with HumanReviewRequest.locked(self.request.id) as (_, row):
            if row is None or row.pending_diff_file_id != file_id:
                return True
            self.request = row
            shown = ExpeditedDiff(files, row.excluded_hunks).shown
            if row.run_config.get("slack_diff_image") != [*self._diff_image_key(shown), file_id]:
                # The diff changed since; the card's next render hosts a new image.
                return True
            row.slack_diff_file_id = file_id
        await self.refresh()
        request = self.request
        if request.awaiting_ready and request.slack_dm_channel_id and request.slack_dm_message_ts:
            text, blocks = await self._readiness_prompt(files)
            try:
                await update_slack_message(
                    request.slack_dm_channel_id,
                    request.slack_dm_message_ts,
                    text,
                    blocks=block_payload(blocks),
                )
            except SlackRequestError as exc:
                logger.warning(
                    "Could not add the diff image to the author's confirmation DM",
                    extra={"request_id": str(request.id), "slack_error": exc.code},
                )
        return True

    async def _warn_target(self, card: tuple[str, list[Block]]) -> tuple[str, list[Block]]:
        pr = self.request.pull_request
        if not pr.base_ref:
            return card
        default_branch = await Repository.resolve_default_branch(pr.owner, pr.repo)
        if not default_branch or pr.base_ref == default_branch:
            return card
        warning = (
            f":warning: Targets non-default branch `{escape(pr.base_ref)}` "
            f"(default: `{escape(default_branch)}`)."
        )
        text, blocks = card
        return f"{text}\n{warning}", [context(warning), *blocks]

    async def post_expedited(
        self,
        *,
        title: str,
        files: list[ChangedFile],
        diff_image: asyncio.Future[HostedDiff | None] | None = None,
    ) -> str:
        """Post an expedited card and return its timestamp; ``diff_image`` is its diff
        image's upload, if the caller started it early."""
        approval = self.request
        if approval.awaiting_ready:
            raise SlackRequestError("draft card is author-only")
        if not approval.slack_channel_id:
            raise SlackRequestError("no Slack channel")
        # Hosting the diff image takes seconds (render, upload, then a short wait for
        # Slack's processing), so the card's other lookups run meanwhile.
        diff_image_id, choices, (warning, prefix) = await asyncio.gather(
            self._diff_image_id(files, diff_image),
            self._initial_channel_choices(),
            self._warn_target(("", [])),
        )
        approval.slack_diff_file_id = diff_image_id or ""
        approval.slack_channel_choices = choices
        footer = self._thread_footer()
        text, blocks = expedited_card.open_card(
            approval,
            title=title,
            author=await approval.author_mention(),
            author_login=await approval.author_login(),
            files=files,
            diff_image_id=approval.slack_diff_file_id or None,
            choices=await self._channel_choices(),
            max_blocks=MESSAGE_MAX_BLOCKS - len(prefix) - len(footer),
        )
        text, blocks = text + warning, [*prefix, *blocks, *footer]
        with apm_span("expedited_review.card.send", self._span_tags):
            if not approval.slack_thread_ts:
                channel = await SlackChannel.load(approval.slack_channel_id)
                if channel is None:
                    raise SlackRequestError("channel_not_found")
                approval.slack_thread_ts = await channel.post(text, blocks=block_payload(blocks))
                return approval.slack_thread_ts
            return await post_slack_thread_reply_with_ts(
                approval.slack_channel_id,
                approval.slack_thread_ts,
                text,
                blocks=block_payload(blocks),
                agent_thread_id=approval.thread_id or None,
            )

    async def post_expedited_once(
        self,
        *,
        title: str,
        files: list[ChangedFile],
        diff_image: asyncio.Future[HostedDiff | None] | None = None,
        configured_channel: str | None = None,
    ) -> bool:
        """Post and record the card once across nomination and recovery."""
        if diff_image is not None:
            await diff_image  # Don't hold the row lock while Slack processes the upload.
        async with HumanReviewRequest.locked(self.request.id) as (_, row):
            if row is None:
                return False
            self.request = row
            if not row.unpublished:
                return False
            if configured_channel is not None and "expedited_review_channel" not in row.run_config:
                row.run_config = {
                    **row.run_config,
                    "expedited_review_channel": configured_channel,
                }
            row.slack_message_ts = await self.post_expedited(
                title=title, files=files, diff_image=diff_image
            )
        await self._defer_diff_image()
        return True

    @property
    def _span_tags(self) -> dict[str, object]:
        return {"human_review.request_id": str(self.request.id)}

    async def _initial_channel_choices(self) -> list[ChannelChoice]:
        """The channels a new card offers to copy itself to, unless it already has some."""
        if self.request.slack_channel_choices:
            return self.request.slack_channel_choices
        with apm_span("expedited_review.card.channel_choices", self._span_tags):
            return await channel_choices(self.request)

    async def prompt_author_ready(self) -> str | None:
        """Ask only the author to undraft; return a delivery problem, if any."""
        self.request = await HumanReviewRequest.get(self.request.id) or self.request
        approval = self.request
        if approval.state != "open" or not approval.awaiting_ready:
            await self.refresh_author_dm(None)
            return None
        if approval.slack_dm_channel_id and approval.slack_dm_message_ts:
            return None
        pr = approval.pull_request
        author = (
            await User.get(pr.author_user_id)
            if pr.author_user_id
            else await User.for_login("github", pr.author)
        )
        if author is None or not author.slack_user_id:
            return "The author must link their Slack account to confirm this review request."
        files = await self._files()
        if files is None:
            return "Could not read the diff for the author-only card; try again."
        approval.slack_diff_file_id = await self._diff_image_id(files) or ""
        await approval.save()
        text, blocks = await self._readiness_prompt(files)
        dm_location = await send_dm_with_location(
            author.slack_user_id,
            text,
            blocks=block_payload(blocks),
            origin=approval.dm_origin,
        )
        if dm_location is None:
            return "Slack could not deliver the author-only confirmation; retry sending the prompt."
        approval.slack_dm_channel_id, approval.slack_dm_message_ts = dm_location
        await approval.save()
        await self._defer_diff_image()
        return None

    async def _readiness_prompt(self, files: list[ChangedFile]) -> tuple[str, list[Block]]:
        """The author-only draft card's text and blocks."""
        approval = self.request
        warning, prefix = await self._warn_target(("", []))
        origin = approval.dm_origin
        footer = await origin_footer(approval.thread_id, origin.location if origin else None)
        text, blocks = expedited_card.readiness_prompt(
            approval,
            title=approval.pull_request.title,
            author=await approval.author_mention(),
            files=files,
            diff_image_id=approval.slack_diff_file_id or None,
            max_blocks=MESSAGE_MAX_BLOCKS - len(prefix) - len(footer),
        )
        return text + warning, [*prefix, *blocks, *footer]

    async def mark_ready(self) -> bool:
        """Open a draft's card for approval now its PR is ready; ``False`` once the request closed."""
        async with HumanReviewRequest.locked(self.request.id) as (_, row):
            if row is None or row.state != "open":
                return False
            undrafted = row.awaiting_ready
            row.awaiting_ready = False
        if undrafted and (current := await HumanReviewRequest.get(self.request.id)) is not None:
            self.request = current
            await self.refresh()
        if undrafted:
            await self._wake_baby_sit()
        return True

    async def _wake_baby_sit(self) -> None:
        """A green draft's watch rests until it's ready; tell it the card no longer waits.

        Confirming in Slack after undrafting on GitHub sends no ``ready_for_review`` webhook.
        """
        pr = self.request.pull_request
        try:
            await baby_sit.wake_watch(pr.owner, pr.repo, pr.number)
        except Exception:
            logger.warning(
                "Could not wake the baby-sit watch for a ready card",
                extra={"request_id": str(self.request.id)},
                exc_info=True,
            )

    async def publish_when_ready(self) -> bool:
        """Recover an authorized post without treating GitHub readiness as permission to send."""
        if self.request.unpublished:
            await self.refresh()
        return True

    async def publish(self) -> bool:
        """Post a ready expedited card that has none yet; ``False`` when it could not be posted."""
        if not self.request.unpublished:
            return True
        files = await self._files()
        if files is None:
            logger.warning(
                "Could not publish ready expedited card without its changed files",
                extra={"request_id": str(self.request.id)},
            )
            return False
        pr = self.request.pull_request
        settings = await RepoSettings.cached(pr.owner, pr.repo)
        try:
            posted = await self.post_expedited_once(
                title=pr.title,
                files=files,
                configured_channel=settings.channel_for_files([file.filename for file in files]),
            )
        except SlackRequestError as exc:
            logger.warning(
                "Could not publish ready expedited card",
                extra={"request_id": str(self.request.id), "slack_error": exc.code},
            )
            return False
        if posted:
            await self.broadcast_configured()
        return True

    async def post_standard(self) -> str:
        """Post a standard card: a thread reply also sent to the channel, or a top-level post."""
        request = self.request
        text, blocks = await self.render(None)
        location = request.slack_location
        if location is not None:
            return await post_slack_thread_reply_with_ts(
                location[0],
                location[1],
                text,
                blocks=block_payload(blocks),
                agent_thread_id=request.thread_id or None,
                reply_broadcast=True,
            )
        channel = await SlackChannel.load(request.slack_channel_id)
        if channel is None:
            raise SlackRequestError("channel_not_found")
        return await channel.post(text, blocks=block_payload(blocks))

    async def _channel_choices(self) -> list[ChannelChoice]:
        pr = self.request.pull_request
        configured = self.request.run_config.get("expedited_review_channel")
        if configured is None:
            configured = (await RepoSettings.cached(pr.owner, pr.repo)).review_channel.strip()
        if configured:
            return []
        choices = self.request.slack_channel_choices or await own_choices(self.request)
        if self.request.slack_message_ts == self.request.slack_thread_ts:
            return [choice for choice in choices if choice["id"] != self.request.slack_channel_id]
        return choices

    async def _review_states(self) -> dict[str, str]:
        pr = self.request.pull_request
        try:
            async with PullRequestClient.as_app(pr.owner, pr.repo, pr.number) as pull:
                return await latest_review_states(pull, pr.author) or {}
        except GitHubAppUnavailable:
            logger.warning(
                "No GitHub App token to read review states",
                extra={"request_id": str(self.request.id)},
            )
            return {}

    async def _in_merge_queue(self) -> bool:
        request = self.request
        if not request.slack_message_ts:
            return False
        pr = request.pull_request
        try:
            async with PullRequestClient.as_app(pr.owner, pr.repo, pr.number) as pull:
                return await pull.in_merge_queue() is True
        except GitHubAppUnavailable, httpx2.HTTPError, ValueError:
            logger.warning("Could not read merge queue membership", exc_info=True)
            return False

    async def _render_standard(self, outcome: str | None) -> tuple[str, list[Block]]:
        request = self.request
        pr = request.pull_request
        if outcome is None:
            author, states, queued = await asyncio.gather(
                request.author_mention(), self._review_states(), self._in_merge_queue()
            )
            if queued:
                outcome = "queued"
        else:
            author = await request.author_mention()
            states = await self._review_states() if outcome == "merged" else {}
        if outcome is not None:
            return await standard_card.closed_card(
                request, title=pr.title, author=author, outcome=outcome, review_states=states
            )
        from openswe.human_review.standard import merge_wait
        from openswe.human_review.supplementary import SupplementaryReviews

        states = await SupplementaryReviews(request).engineering_states(states)
        if (
            "CHANGES_REQUESTED" not in states.values()
            and merge_wait(
                [reviewer.github_login for reviewer in request.reviewers],
                request.created_at,
                states,
                datetime.now(UTC),
                auto_merge=request.auto_merge,
            )
            is None
        ):
            approvers = [login for login, state in states.items() if state == "APPROVED"]
            coverage = await Coverage.load(request)
            if coverage is None or not coverage.uncovered(approvers):
                return await standard_card.closed_card(
                    request,
                    title=pr.title,
                    author=author,
                    outcome="approved",
                    review_states=states,
                )
        requester = request.requested_by
        return await standard_card.open_card(
            request,
            title=pr.title,
            author=author,
            requester=standard_card.mention(requester) if requester is not None else None,
            review_states=states,
            files=await self._files(),
        )

    def _thread_footer(self) -> list[Block]:
        request = self.request
        if not request.slack_location or request.slack_thread_ts == "0":
            return []
        url = dashboard_thread_url(request.thread_id)
        return [context(format_slack_web_link_footer(url))] if url else []

    async def render(
        self, outcome: str | None, *, copy: bool = False, dm: bool = False
    ) -> tuple[str, list[Block]]:
        """The card's text and blocks; ``copy`` renders the open copy posted in another channel."""
        warning, prefix = await self._warn_target(("", []))
        footer: list[Block] = []
        if copy or dm or self.request.kind == "standard":
            source = RunConfig.parse(self.request.run_config).slack_thread
            footer = await origin_footer(self.request.thread_id, fallback=source)
        elif self.request.slack_message_ts != self.request.slack_thread_ts:
            footer = self._thread_footer()
        text, blocks = await self._render_card(
            outcome, copy=copy, max_blocks=MESSAGE_MAX_BLOCKS - len(prefix) - len(footer)
        )
        return text + warning, [*prefix, *blocks, *footer]

    async def _render_card(
        self, outcome: str | None, *, copy: bool, max_blocks: int
    ) -> tuple[str, list[Block]]:
        request = self.request
        pr = request.pull_request
        if request.kind == "standard":
            return await self._render_standard(outcome)
        files = await self._files() or []
        diff_image_id = request.slack_diff_file_id or None
        author = await request.author_mention()
        if outcome is None:
            return expedited_card.open_card(
                request,
                title=pr.title,
                author=author,
                author_login=await request.author_login(),
                files=files,
                diff_image_id=diff_image_id,
                max_blocks=max_blocks,
                choices=[] if copy else await self._channel_choices(),
                thread_url=(
                    await get_slack_permalink(request.slack_channel_id, request.slack_thread_ts)
                    or ""
                )
                if copy
                else None,
            )
        return expedited_card.closed_card(
            request,
            title=pr.title,
            author=author,
            author_login=await request.author_login(),
            files=files,
            outcome=outcome,
            diff_image_id=diff_image_id,
            max_blocks=max_blocks,
        )

    async def refresh_author_dm(self, outcome: str | None) -> bool:
        request = self.request
        if not request.slack_dm_channel_id or not request.slack_dm_message_ts:
            return False
        async with HumanReviewRequest.locked(request.id) as (_, current):
            if (
                current is None
                or not current.slack_dm_channel_id
                or not current.slack_dm_message_ts
            ):
                return False
            if current.state == "open" and current.awaiting_ready and outcome is None:
                return False
            status = (
                current.detail or current.state
                if current.state != "open"
                else outcome
                or (
                    "Approved. Waiting to merge."
                    if current.approved
                    else "Ready for review. Someone else can approve it now."
                )
            )
            status_key = [
                status,
                current.pull_request.url,
                current.pull_request.title,
                current.slack_channel_id,
                current.slack_thread_ts,
                current.slack_dm_channel_id,
                current.slack_dm_message_ts,
            ]
            if current.run_config.get("author_dm_status") == status_key:
                request.run_config = current.run_config
                return True
            origin_url = (
                await get_slack_permalink(current.slack_channel_id, current.slack_thread_ts)
                if current.slack_channel_id and current.slack_thread_ts
                else None
            )
            text, blocks = expedited_card.author_status(current, status, origin_url=origin_url)
            try:
                await update_slack_message(
                    current.slack_dm_channel_id,
                    current.slack_dm_message_ts,
                    text,
                    blocks=block_payload(blocks),
                )
            except SlackRequestError:
                logger.warning(
                    "Could not update author DM card",
                    extra={"request_id": str(current.id)},
                    exc_info=True,
                )
                return False
            pr = current.pull_request
            author = (
                await User.get(pr.author_user_id)
                if pr.author_user_id
                else await User.for_login("github", pr.author)
            )
            if author is not None and author.slack_user_id:
                await note_for_concierge(author.slack_user_id, current.slack_dm_channel_id, text)
            current.run_config = {**current.run_config, "author_dm_status": status_key}
            request.run_config = current.run_config
            return True

    async def broadcast_configured(self) -> None:
        approval = self.request
        if approval.sent_elsewhere or approval.approved or approval.awaiting_ready:
            return
        pr = approval.pull_request
        configured = approval.run_config.get("expedited_review_channel")
        if not isinstance(configured, str):
            settings = await RepoSettings.cached(pr.owner, pr.repo)
            if settings.review_channel_rules:
                files = await self._files()
                if files is None:
                    logger.warning("Could not route expedited review without its changed files")
                    return
                configured = settings.channel_for_files([file.filename for file in files])
            else:
                configured = settings.review_channel.strip()
            approval.run_config = {**approval.run_config, "expedited_review_channel": configured}
            await approval.save()
        if not configured:
            return
        channel = await SlackChannel.resolve(configured)
        if channel is None:
            logger.warning(
                "Configured expedited review channel is unavailable", extra={"channel": configured}
            )
            return
        if not await still_internal(approval.slack_channel_id):
            logger.warning("Cannot broadcast expedited review from an externally shared channel")
            return
        if (channel := await sendable_channel(channel.id)) is None:
            logger.warning("Configured expedited review channel cannot receive cards")
            return
        if channel.id == approval.slack_channel_id:
            if not await self.broadcast():
                logger.warning("Could not broadcast expedited review card to its channel")
        elif error := await self.copy_to(channel):
            logger.warning(
                "Could not broadcast expedited review card", extra={"slack_error": error}
            )

    async def refresh(self) -> None:
        """Reconcile the posted card with persisted state, including changes during Slack writes."""
        while (current := await HumanReviewRequest.get(self.request.id)) is not None:
            self.request = current
            before = current.event_state()
            outcome = current.detail or current.state if current.state != "open" else None
            await self._refresh(outcome)
            latest = await HumanReviewRequest.get(current.id)
            if latest is None or latest.event_state() == before:
                return

    async def _refresh(self, outcome: str | None) -> None:
        request = self.request
        dm_updated = await self.refresh_author_dm(outcome)
        if request.unpublished and outcome is None:
            published = await self.publish()
            dm_pending = (
                request.slack_dm_channel_id and request.slack_dm_message_ts and not dm_updated
            )
            if not published or dm_pending:
                await schedule(request, PUBLISH_STEP, _PUBLISH_RETRY)
            return
        if not request.has_card or not request.slack_channel_id or not request.slack_message_ts:
            return
        text, blocks = await self.render(outcome)
        try:
            await update_slack_message(
                request.slack_channel_id,
                request.slack_message_ts,
                text,
                blocks=block_payload(blocks),
            )
        except SlackRequestError as exc:
            logger.warning(
                "Failed to update human review card",
                extra={
                    "request_id": str(request.id),
                    "kind": request.kind,
                    "slack_error": exc.code,
                },
            )
        if outcome is None and (copy := request.slack_copy) is not None:
            text, blocks = await self.render(None, copy=True)
            try:
                await update_slack_message(*copy, text, blocks=block_payload(blocks))
            except SlackRequestError as exc:
                logger.warning(
                    "Failed to update the copy of a human review card",
                    extra={"request_id": str(request.id), "slack_error": exc.code},
                )

    async def _repost(self, *, broadcast: bool, outcome: str | None = None) -> bool:
        """Replace a thread card with a fresh reply, sent to the channel if ``broadcast``."""
        request = self.request
        location = request.slack_location
        if not request.has_card or location is None or not request.slack_message_ts:
            return False
        old_ts = request.slack_message_ts
        if old_ts == request.slack_thread_ts:
            request.slack_broadcast = broadcast
            await request.save()
            await self.refresh()
            return True
        request.slack_broadcast = broadcast
        text, blocks = await self.render(outcome)

        async def adopt(message_ts: str) -> bool:
            async with HumanReviewRequest.locked(request.id) as (_, row):
                # An open card that closed meanwhile keeps its closing render; the new copy is the stray.
                kept = (
                    row is not None
                    and row.slack_message_ts == old_ts
                    and (outcome is not None or row.state == "open")
                    and not (broadcast and row.slack_copy is not None)
                )
                if kept:
                    row.slack_message_ts = message_ts
                    row.slack_broadcast = broadcast
                return kept

        await self.refresh_author_dm(outcome)
        return await repost_thread_card(
            location,
            old_ts,
            text,
            blocks,
            broadcast=broadcast,
            agent_thread_id=request.thread_id or None,
            adopt=adopt,
        )

    async def broadcast(self) -> bool:
        """Send the open card to the channel as well as its thread."""
        if self.request.sent_elsewhere or not await own_choices(self.request):
            return False
        return await self._repost(broadcast=True)

    async def copy_to(self, channel: SlackChannel) -> str | None:
        """Post the open card at the top of another channel; why it was not, or ``None``."""
        approval = self.request
        text, blocks = await self.render(None, copy=True)
        try:
            message_ts = await channel.post(text, blocks=block_payload(blocks))
        except SlackRequestError as exc:
            logger.warning(
                "Could not copy an expedited review card to another channel",
                extra={"approval_id": str(approval.id), "slack_error": exc.code},
            )
            return f"Slack refused the post: {exc.code or 'unknown error'}."
        async with HumanReviewRequest.locked(approval.id) as (_, row):
            kept = (
                row is not None
                and row.state == "open"
                and not row.approved
                and not row.sent_elsewhere
            )
            if kept:
                row.slack_copy_channel_id = channel.id
                row.slack_copy_ts = message_ts
        if not kept:
            await self._delete_copy((channel.id, message_ts))
            return "The card changed while it was being sent. Try again."
        if (current := await HumanReviewRequest.get(approval.id)) is not None:
            await ReviewCard(current).refresh()
        return None

    async def _delete_copy(self, copy: tuple[str, str]) -> bool:
        if await delete_slack_message(*copy):
            return True
        logger.warning(
            "Could not delete the copy of a human review card",
            extra={
                "request_id": str(self.request.id),
                "slack_channel": copy[0],
                "slack_ts": copy[1],
            },
        )
        return False

    async def _withdraw_copy(self) -> None:
        """Delete the card's copy in another channel; the channel id stays for later choices."""
        request = self.request
        copy = request.slack_copy
        if copy is None or not await self._delete_copy(copy):
            return
        async with HumanReviewRequest.locked(request.id) as (_, row):
            if row is not None and row.slack_copy_ts == copy[1]:
                row.slack_copy_ts = ""
        request.slack_copy_ts = ""

    async def notify_agent(
        self,
        prompt: str,
        *,
        title: str,
        unlisted: bool = False,
        origin: str | None = None,
        reviewer_pick_wake_id: str | None = None,
    ) -> bool:
        """Wake the agent thread that asked for the review, or start one for whoever asked; whether it was queued."""
        request = self.request
        pr = request.pull_request
        run_configurable = (
            {"reviewer_pick_wake_id": reviewer_pick_wake_id}
            if reviewer_pick_wake_id is not None
            else {}
        )
        if not request.thread_id:
            login = request.requester_login
            if not login:
                logger.info(
                    "Review request has no agent thread or requester to wake",
                    extra={"request_id": str(request.id)},
                )
                return False

            async def record_thread(thread_id: str) -> None:
                async with HumanReviewRequest.locked(request.id) as (_, row):
                    if row is not None:
                        row.thread_id = thread_id
                request.thread_id = thread_id

            await dispatch_pull_request_prompt(
                pr.owner,
                pr.repo,
                pr.number,
                login,
                prompt,
                title=title,
                before_dispatch=record_thread,
                system=_AGENT_WAKER,
                unlisted=unlisted,
                run_configurable=run_configurable,
                origin=origin or str(request.run_config.get("origin") or "automation"),
            )
            return True
        configurable = {**request.run_config, **run_configurable}
        configurable.update(
            {
                "source": configurable.get("source") or "slack",
                "repo": {"owner": pr.owner, "name": pr.repo},
                "pr_number": pr.number,
            }
        )
        try:
            await dispatch_agent_run(
                request.thread_id,
                prompt,
                configurable,
                source=str(configurable["source"]),
                origin=origin or str(configurable.get("origin") or "automation"),
                thread_title=None,
                context=_AGENT_WAKE_CONTEXT,
                systems=[_AGENT_WAKER],
                metadata={},
                multitask_strategy="enqueue",
            )
        except Exception:
            logger.warning(
                "Failed to notify agent about a human review request",
                extra={"request_id": str(request.id), "kind": request.kind},
                exc_info=True,
            )
            return False
        return True

    async def retire(self, state: RequestState, outcome: str) -> HumanReviewRequest | None:
        """Close an open request and mark its card; ``None`` if it was already closed."""
        updated = await HumanReviewRequest.transition(
            self.request.id, expected=("open",), state=state, detail=outcome
        )
        if updated is None:
            return None
        self.request = updated
        await self.update_blocked_reactions()
        if state != "merged" and updated.kind == "expedited":
            await self.withdraw_reviews()
        await self.refresh_in_thread(outcome=outcome)
        return updated

    async def reopen(self) -> None:
        """Undo superseding a request whose replacement never made it to Slack."""
        updated = await HumanReviewRequest.transition(
            self.request.id, expected=("superseded",), state="open", detail=""
        )
        if updated is not None:
            await ReviewCard(updated).refresh()

    async def dismiss(self, slack_user_id: str) -> Outcome:
        """Anyone who can see the card may take it down; it needs no GitHub link or access."""
        if not await self.dismiss_by(f"<@{slack_user_id}>", ""):
            return Outcome("This review request is already closed.", dm_card_success=True)
        return Outcome("Dismissed.", dm_card_success=True)

    async def dismiss_by(self, by: str, reason: str) -> bool:
        """Take the card down for ``by``, as a Dismiss click would; ``False`` if already closed."""
        detail = f": {escape(reason.strip())}" if reason.strip() else ""
        return await self.retire("cancelled", f"dismissed by {by}{detail}") is not None

    async def refresh_in_thread(self, *, outcome: str | None = None) -> None:
        """Re-render a card, reposting it into the thread only if it was also in the channel.

        The channel keeps no finished cards: its copy is deleted and the thread keeps the card.
        So does another channel the card was copied to.
        """
        await self._withdraw_copy()
        if not self.request.slack_broadcast or not await self._repost(
            broadcast=False, outcome=outcome
        ):
            await self.refresh()

    async def remove_superseded(self) -> None:
        """Delete older cards for this request's PR, so its thread only ever shows one."""
        for stale in await HumanReviewRequest.superseded_on_slack(self.request.pull_request_id):
            if (
                stale.id == self.request.id
                or not stale.has_card
                or stale.slack_message_ts == stale.slack_thread_ts
            ):
                continue
            if not await delete_slack_message(stale.slack_channel_id, stale.slack_message_ts):
                continue
            async with HumanReviewRequest.locked(stale.id) as (_, row):
                if row is not None:
                    row.slack_message_ts = ""

    async def _react(self, emoji: str, fallback: str | None = None) -> None:
        """React to a separate thread root, or a watched post; never to our own status card."""
        if skip_on_preview("pr_reaction"):
            return
        request = self.request
        if request.kind == "posted":
            await self.update_post_reactions()
            return
        location = request.slack_location
        if location is None or location == (request.slack_channel_id, request.slack_message_ts):
            return
        if await add_slack_reaction(location[0], location[1], emoji):
            return
        if fallback is not None:
            await add_slack_reaction(location[0], location[1], fallback)

    async def update_blocked_reactions(self, snapshot: PullRequestSnapshot | None = None) -> None:
        """Keep a watched post's failure and conflict reactions in step with GitHub."""
        if skip_on_preview("update_blocked_reactions"):
            return
        request = self.request
        if request.kind != "posted":
            return
        await self.update_post_reactions(snapshot)

    async def update_post_reactions(
        self, snapshot: PullRequestSnapshot | None = None, *, in_merge_queue: bool | None = None
    ) -> None:
        """Positive reactions need every linked PR; any active PR can supply a blocker.

        The post's lock keeps reaction writes in order, so a stale update can't undo a newer one.
        """
        if skip_on_preview("update_post_reactions"):
            return
        request = self.request
        channel_id, message_ts = request.slack_channel_id, request.slack_message_ts
        if not channel_id or not message_ts:
            return
        async with HumanReviewRequest.locked_post(channel_id, message_ts) as (session, rows):
            row = next((row for row in rows if row.id == request.id), None)
            if row is None:
                return
            if snapshot is not None:
                row.run_config = {
                    **row.run_config,
                    "posted_draft": snapshot.draft,
                    "posted_conflicted": snapshot.mergeable is False
                    or snapshot.mergeable_state == "dirty",
                }
                in_merge_queue = snapshot.in_merge_queue
            if in_merge_queue is not None and row.state == "open":
                row.run_config = {**row.run_config, "posted_queued": in_merge_queue}
            conn = await session.connection()
            key = f"{POST_REACTION_JOB}:{channel_id}:{message_ts}"
            if await queue.get(key, conn=conn) is not None:
                return
            try:
                await self._write_post_reactions(row, rows)
            except SlackReactionRateLimited as exc:
                await queue.schedule(
                    POST_REACTION_JOB,
                    {"channel_id": channel_id, "message_ts": message_ts},
                    due_at=datetime.now(UTC) + exc.retry_after,
                    key=key,
                    replace=False,
                    conn=conn,
                )

    @classmethod
    async def retry_post_reactions(cls, job: queue.Job) -> None:
        """Reconcile current post state and settle the retry before releasing the post lock."""
        channel_id = job.payload.get("channel_id")
        message_ts = job.payload.get("message_ts")
        if not isinstance(channel_id, str) or not isinstance(message_ts, str):
            return
        if skip_on_preview("retry_post_reactions"):
            return
        async with HumanReviewRequest.locked_post(channel_id, message_ts) as (session, rows):
            if not rows:
                return
            conn = await session.connection()
            try:
                await cls._write_post_reactions(rows[0], rows)
            except SlackReactionRateLimited as exc:
                await job.retry_later(minimum_delay=exc.retry_after, conn=conn)
            else:
                await job.finish(conn=conn)

    @staticmethod
    async def _write_post_reactions(
        row: HumanReviewRequest, rows: list[HumanReviewRequest]
    ) -> None:
        channel_id, message_ts = row.slack_channel_id, row.slack_message_ts
        active = [row for row in rows if row.state == "open"]
        expected = row.run_config.get("posted_pr_urls")
        complete = not isinstance(expected, list) or set(expected) == {
            row.pull_request.url.lower() for row in rows
        }
        reactions = {
            "warning": False,
            "construction": any(row.run_config.get("posted_conflicted") for row in active),
            "pencil2": any(row.run_config.get("posted_draft") for row in active),
            "pr-queued": complete
            and bool(active)
            and all(row.run_config.get("posted_queued") is True for row in active),
            "white_check_mark": False,
        }
        if complete and all(row.state == "merged" for row in rows):
            reactions["merged"] = True
        await remove_slack_reaction(channel_id, message_ts, "x", defer_on_rate_limit=True)
        for emoji, enabled in reactions.items():
            react = add_slack_reaction if enabled else remove_slack_reaction
            success = await react(channel_id, message_ts, emoji, defer_on_rate_limit=True)
            if emoji == "merged" and enabled and not success:
                await add_slack_reaction(
                    channel_id, message_ts, "twisted_rightwards_arrows", defer_on_rate_limit=True
                )

    async def mark_merged(self) -> None:
        updated = await self.retire("merged", "merged")
        if updated is not None:
            # ✅ means approved, so a workspace without :merged: gets 🔀 instead.
            await self._react("merged", "twisted_rightwards_arrows")
            await ReviewPicks(updated).release("it was merged")

    async def mark_closed(self) -> None:
        updated = await self.retire("cancelled", "the pull request was closed")
        if updated is not None:
            await ReviewPicks(updated).release("it was closed")

    async def mark_approved(self) -> None:
        """Record the first approval and refresh a watched post's status reactions."""
        async with HumanReviewRequest.locked(self.request.id) as (_, row):
            if row is None or row.state != "open" or row.approved_at is not None:
                return
            row.approved_at = datetime.now(UTC)
        await self.update_blocked_reactions()

    async def withdraw_reviews(self) -> None:
        """Dismiss the GitHub reviews every closed, unmerged card of this PR still has standing.

        Covers earlier cards too, so a dismissal GitHub refused is retried here.
        """
        pr = self.request.pull_request
        try:
            async with PullRequestClient.as_app(pr.owner, pr.repo, pr.number) as pull:
                for stale in await HumanReviewRequest.with_standing_reviews(
                    self.request.pull_request_id
                ):
                    async with HumanReviewRequest.locked(stale.id) as (_, row):
                        if row is None or row.state in {"open", "merged"}:
                            continue
                        for vote in row.approvals:
                            await dismiss_approval(row, vote, pull, row.detail)
        except GitHubAppUnavailable:
            logger.warning(
                "No GitHub App token to dismiss expedited review approvals",
                extra={"approval_id": str(self.request.id)},
            )


def _idle(
    reviewers: list[HumanReviewParticipant], reviewed: set[str]
) -> list[HumanReviewParticipant]:
    """Reviewers Open SWE picked whose lowercased login is not among ``reviewed``."""
    return [
        reviewer
        for reviewer in reviewers
        if reviewer.assigned_by_agent and reviewer.github_login.lower() not in reviewed
    ]


@dataclass
class ReviewPicks:
    """The reviewers Open SWE picked for a request, as GitHub and their pick DMs show them."""

    request: HumanReviewRequest

    async def complete(self, reviewed: set[str]) -> None:
        """Mark completed reviewers' assignment DMs stale without removing their participation."""
        for participant in self.request.participants:
            if participant.github_login.lower() not in reviewed:
                continue
            message = participant.pick_message
            if message is None:
                continue
            pr = self.request.pull_request
            status = f"Review submitted for <{pr.url}|{pr.label}>."
            if not await message.replace(status):
                continue
            if participant.user.slack_user_id:
                await note_for_concierge(
                    participant.user.slack_user_id,
                    message.channel_id,
                    prompt(
                        "slack/concierge-dm-edited",
                        text=status,
                        status=status,
                    ),
                )
            async with HumanReviewRequest.locked(self.request.id) as (_, row):
                if row is None:
                    continue
                for current in row.participants:
                    if current.user_id == participant.user_id and current.dm_ts == message.ts:
                        current.dm_channel_id = current.dm_ts = current.dm_text = ""
                        if current.decision == "picked":
                            current.decision = "review"

    async def _unrequest(self, pull: PullRequestClient, login: str) -> None:
        try:
            await pull.remove_requested_reviewers([login])
        except httpx2.HTTPError:
            logger.warning(
                "GitHub review request removal did not complete",
                extra={"request_id": str(self.request.id)},
                exc_info=True,
            )

    async def _close(self, participant: HumanReviewParticipant, text: str) -> None:
        """Say on a pending pick's DM why it ended, which does not notify; otherwise DM ``text``."""
        slack_user_id = participant.user.slack_user_id
        if not slack_user_id:
            return
        # Someone who accepted may be partway through the review, so they get a notification.
        message = participant.pick_message if participant.decision != "review" else None
        if message is not None and await message.show(text):
            await note_for_concierge(
                slack_user_id,
                message.channel_id,
                prompt("slack/concierge-dm-edited", text=message.text, status=text),
            )
            return
        if not await PROFILES.allows_review_request_dms(participant.github_login):
            return
        origin = self.request.dm_origin
        await send_dm(
            slack_user_id,
            text,
            blocks=block_payload(
                [
                    section(text),
                    *await origin_footer(
                        self.request.thread_id, origin.location if origin else None
                    ),
                ]
            ),
            origin=origin,
        )

    async def release(self, reason: str) -> HumanReviewRequest:
        """Take reviewers Open SWE picked who have not reviewed off the pull request, and tell them."""
        request = self.request
        if not any(reviewer.assigned_by_agent for reviewer in request.reviewers + request.picks):
            return request
        pr = request.pull_request
        try:
            async with PullRequestClient.as_app(pr.owner, pr.repo, pr.number) as pull:
                return await self._release(pull, reason)
        except GitHubAppUnavailable:
            logger.warning(
                "No GitHub App token to release Open SWE's reviewer picks",
                extra={"request_id": str(request.id)},
            )
            return request

    async def _release(self, pull: PullRequestClient, reason: str) -> HumanReviewRequest:
        request = self.request
        pr = request.pull_request
        reviewed = await review_authors(pull)
        if reviewed is None:
            logger.warning(
                "Could not read reviews to release Open SWE's reviewer picks",
                extra={"request_id": str(request.id)},
            )
            return request
        await self.complete(reviewed)
        async with HumanReviewRequest.locked(request.id) as (_, row):
            if row is None:
                return request
            released = _idle(row.reviewers + row.picks, reviewed)
            for reviewer in released:
                row.participants.remove(reviewer)
        if not released:
            return request
        current = await HumanReviewRequest.get(request.id) or request
        if current.state == "open":
            await ReviewCard(current).refresh()
        label = f"<{pr.url}|{pr.label}>"
        for reviewer in released:
            logger.info(
                "Released a reviewer Open SWE picked",
                extra={"request_id": str(request.id), "github_login": reviewer.github_login},
            )
            await self._unrequest(pull, reviewer.github_login)
            await self._close(
                reviewer,
                f"You no longer need to review {label} *{escape(pr.title)}*: {reason}. "
                "Robin removed you as a reviewer.",
            )
        return await HumanReviewRequest.get(request.id) or current

    async def drop(
        self, user_ids: set[UUID], message: str | None, *, expired: bool = False
    ) -> list[HumanReviewParticipant]:
        """Withdraw pending picks of ``user_ids`` from the card and GitHub, and tell each ``message``.

        An ``expired`` pick stays on the request so it is never picked for it again. Without a
        ``message`` nobody is told, for a pick the person ended themselves.
        """
        request = self.request
        async with HumanReviewRequest.locked(request.id) as (_, row):
            if row is None:
                return []
            dropped = [pick for pick in row.picks if pick.user_id in user_ids]
            for pick in dropped:
                if expired:
                    pick.decision = "expired"
                else:
                    row.participants.remove(pick)
        if not dropped:
            return []
        pr = request.pull_request
        try:
            async with PullRequestClient.as_app(pr.owner, pr.repo, pr.number) as pull:
                for pick in dropped:
                    await self._unrequest(pull, pick.github_login)
        except GitHubAppUnavailable:
            logger.warning(
                "No GitHub App token to withdraw review requests for dropped picks",
                extra={"request_id": str(request.id)},
            )
        for pick in dropped:
            logger.info(
                "Withdrew a pending reviewer pick",
                extra={
                    "request_id": str(request.id),
                    "github_login": pick.github_login,
                    "expired": expired,
                },
            )
            if message is not None:
                await self._close(pick, message)
        current = await HumanReviewRequest.get(request.id)
        if current is not None and current.state == "open":
            await ReviewCard(current).refresh()
        return dropped


async def close_for_pull_request(
    owner: str, repo: str, number: int, *, retries: int = 0, repair_state: bool = False
) -> bool:
    """Settle a PR's open card using its current GitHub state, not a prior observation.

    A late webhook therefore cannot close a card for a reopened PR. Only the card and the
    merged reaction change: nothing new is posted and the agent is not woken. A failed
    read is retried with backoff, since nothing else revisits a closed PR.

    The daily sweep passes ``repair_state``, having no close webhook: the stored state is
    repaired before the request retires, and a concurrent write that prevents the repair,
    or a failed read, leaves the request open for the next sweep instead of a retry.
    """
    request = await HumanReviewRequest.active_for(owner, repo, number)
    if request is None:
        return False
    try:
        async with PullRequestClient.as_app(owner, repo, number) as pull:
            read_at = datetime.now(UTC)
            payload = await or_none(pull.pull())
    except GitHubAppUnavailable:
        payload = None
    if payload is None:
        logger.warning(
            "Could not read a closed pull request to settle its review card",
            extra={"request_id": str(request.id), "kind": request.kind, "retries": retries},
        )
        if not repair_state:
            await CloseTarget(owner, repo, number, retries).retry()
        return False
    current = PullRequestPayload.model_validate(payload)
    if not current.merged and current.state != "closed":
        return False
    if repair_state and not await PullRequest.record_state(
        request.pull_request_id,
        "merged" if current.merged else "closed",
        unless_changed_since=read_at,
    ):
        return False
    if current.merged:
        await ReviewCard(request).mark_merged()
    else:
        await ReviewCard(request).mark_closed()
    return True
