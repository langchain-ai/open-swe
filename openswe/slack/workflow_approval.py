"""Human decisions on protected-path pushes, including cards delivered outside their thread."""

import logging
from dataclasses import dataclass

from fastapi import BackgroundTasks, HTTPException

from openswe.prompts import prompt
from openswe.slack.client import post_slack_ephemeral_message, update_slack_message
from openswe.slack.dm import is_dm_channel, note_for_concierge, open_dm
from openswe.slack.payloads import SlackButtonValue, SlackChannelContext, SlackInteraction
from openswe.slack.records import lookup_slack_thread_id
from openswe.slack.responses import WebhookResponse, accepted, ignored
from openswe.slack.webhook import SlackAuthorization
from openswe.tasks.store import TaskMembership
from openswe.threads.plan_api import fetch_thread_metadata
from openswe.threads.runtimes import RUNTIMES
from openswe.threads.summary import assert_thread_postable, thread_is_owner
from openswe.threads.workflow_approval import (
    WORKFLOW_APPROVAL_PENDING,
    WORKFLOW_PUSH_RETRY_KEY,
    decide_workflow_push_approval,
    get_workflow_push_approvals,
)
from openswe.threads.workflow_approval_api import dispatch_followup

logger = logging.getLogger(__name__)
BUTTON_TYPE = "workflow_push_approval"


class PushApprovalRefused(Exception):
    """Why a click on a push approval card changes nothing, told only to the clicker."""


@dataclass(frozen=True)
class PushApprover:
    """The owner answering one thread's push approval from a Slack card."""

    thread_id: str
    login: str
    metadata: dict[str, object]

    @classmethod
    async def for_click(
        cls,
        *,
        slack_user_id: str,
        channel_id: str,
        card_thread_id: str,
        conversation_thread_id: str | None,
        dm: bool,
        approved: bool,
    ) -> PushApprover:
        """Check the clicker owns the card's thread and the card belongs where it was clicked.

        A card names its thread when it was shared outside it: a task worker's card in its
        coordinator's Slack thread, or in the owner's DM.
        """
        authorization = await SlackAuthorization.resolve(slack_user_id)
        if authorization.needed:
            raise PushApprovalRefused("Sign in with LangSmith before answering a push approval.")
        # Cancelling calls no GitHub API, so it needs the linked login but not a usable token.
        login = authorization.github_login if approved else authorization.linked_github_login
        if not login:
            raise PushApprovalRefused("Link your GitHub account before answering a push approval.")
        thread_id = card_thread_id or conversation_thread_id
        if not thread_id:
            raise PushApprovalRefused("This push approval is not associated with an agent thread.")
        try:
            metadata = await fetch_thread_metadata(thread_id)
            await assert_thread_postable(metadata, login)
        except HTTPException as error:
            logger.info(
                "Workflow approval target is not promptable",
                extra={"thread_id": thread_id, "status_code": error.status_code},
            )
            raise PushApprovalRefused("You cannot answer this push approval request.") from error
        if not thread_is_owner(metadata, login):
            raise PushApprovalRefused(
                "Only the thread owner can answer this push approval request."
            )
        if card_thread_id and thread_id != conversation_thread_id:
            if dm:
                eligible = await open_dm(slack_user_id) == channel_id
            else:
                task = await TaskMembership.context_for_thread(thread_id)
                eligible = (
                    conversation_thread_id is not None
                    and task is not None
                    and task.task.coordinator_thread_id == conversation_thread_id
                )
            if not eligible:
                raise PushApprovalRefused(
                    "This push approval card does not belong in this conversation."
                )
        return cls(thread_id=thread_id, login=login, metadata=metadata)

    async def retry_queued(self) -> bool:
        """Whether a retry an earlier approval queued hasn't started yet, so it pushes this one too."""
        return await (await RUNTIMES.mda_runtime_of(self.thread_id)).has_queued_run(
            self.thread_id, marked=WORKFLOW_PUSH_RETRY_KEY
        )

    async def retry(self) -> None:
        """Have the approved thread retry its blocked push."""
        await dispatch_followup(
            self.thread_id,
            self.metadata,
            prompt("runs/workflow-push-approved"),
            github_login=self.login,
            multitask_strategy="enqueue",
        )


async def handle_button(
    interaction: SlackInteraction,
    button: SlackButtonValue,
    background_tasks: BackgroundTasks,
    *,
    channel_context: SlackChannelContext,
    thread_ts: str,
) -> WebhookResponse:
    channel_id = interaction.channel_id
    user_id = interaction.user.id
    if not channel_id or not user_id or not button.fingerprint:
        return ignored("Missing push approval context")
    if button.action not in {"approve", "reject"}:
        return ignored("Unknown push approval action")

    async def refuse(reason: str) -> WebhookResponse:
        await post_slack_ephemeral_message(
            channel_id,
            user_id,
            reason,
            thread_ts=interaction.message.thread_ts or interaction.container.thread_ts or None,
        )
        if is_dm_channel(channel_context):
            await note_for_concierge(user_id, channel_id, reason)
        return ignored(reason)

    source_id = await lookup_slack_thread_id(channel_id, thread_ts) if thread_ts else None
    try:
        approver = await PushApprover.for_click(
            slack_user_id=user_id,
            channel_id=channel_id,
            card_thread_id=button.thread_id,
            conversation_thread_id=source_id,
            dm=is_dm_channel(channel_context),
            approved=button.action == "approve",
        )
    except PushApprovalRefused as refused:
        return await refuse(str(refused))
    thread_id, login = approver.thread_id, approver.login

    worker = thread_id != source_id
    record = (await get_workflow_push_approvals(thread_id)).get(button.fingerprint)
    if record is None:
        return await refuse("I couldn't find that push approval request. Trigger the push again.")
    if record.get("status") != WORKFLOW_APPROVAL_PENDING and not (
        worker and record.get("worker_retry_pending") is True
    ):
        return await refuse("This push approval was already answered; no action was taken.")
    approved = button.action == "approve"
    decision = await decide_workflow_push_approval(
        thread_id, button.fingerprint, approved=approved, actor=login, queue_worker_retry=worker
    )
    if decision is None:
        return await refuse("I couldn't find that push approval request. Trigger the push again.")
    record, changed = decision
    if not changed:
        await _close_card(interaction, str(record.get("status")))
        return await refuse("This push approval was already answered; no action was taken.")

    verdict = "approved" if approved else "rejected"
    await _close_card(interaction, verdict)
    confirmation = f"Push {verdict}. " + (
        "Robin will retry the blocked push." if approved else "No protected files will be pushed."
    )
    await post_slack_ephemeral_message(
        channel_id,
        user_id,
        confirmation,
        thread_ts=interaction.message.thread_ts or interaction.container.thread_ts or None,
    )
    if is_dm_channel(channel_context):
        await note_for_concierge(user_id, channel_id, confirmation)
    if approved and worker:
        return accepted("Push approved, retry queued")
    if approved and await approver.retry_queued():
        # A retry an earlier approval queued hasn't started yet, and pushes this one too.
        return accepted("Push approved, retry already queued")
    if approved:
        background_tasks.add_task(approver.retry)
    return accepted(f"Push {verdict}" + (", retry queued" if approved else ""))


async def _close_card(interaction: SlackInteraction, verdict: str) -> None:
    blocks = [block for block in interaction.message.blocks if block.get("type") != "actions"]
    blocks.append(
        {
            "type": "context",
            "elements": [{"type": "plain_text", "text": f"Push {verdict}"}],
        }
    )
    try:
        await update_slack_message(
            interaction.channel_id,
            interaction.message_ts,
            interaction.message.text or f"Push {verdict}",
            blocks=blocks,
        )
    except Exception:
        logger.warning("Could not close push approval card", exc_info=True)
