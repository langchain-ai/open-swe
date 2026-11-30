"""Human decisions on protected-path pushes, including cards delivered outside their thread."""

import logging

from fastapi import BackgroundTasks, HTTPException

from openswe.prompts import prompt
from openswe.slack.client import post_slack_ephemeral_message, update_slack_message
from openswe.slack.dm import is_dm_channel, note_for_concierge, open_dm
from openswe.slack.payloads import SlackButtonValue, SlackChannelContext, SlackInteraction
from openswe.slack.records import lookup_slack_thread_id
from openswe.slack.responses import WebhookResponse, accepted, ignored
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
from openswe.users import User

logger = logging.getLogger(__name__)
BUTTON_TYPE = "workflow_push_approval"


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

    login = await User.login_for_slack(user_id)
    if not login:
        return await refuse("Link your GitHub account before answering a push approval.")
    source_id = await lookup_slack_thread_id(channel_id, thread_ts) if thread_ts else None
    thread_id = button.thread_id or source_id
    if not thread_id:
        return await refuse("This push approval is not associated with an agent thread.")
    try:
        metadata = await fetch_thread_metadata(thread_id)
        await assert_thread_postable(metadata, login)
    except HTTPException:
        logger.info("Workflow approval target is not promptable", extra={"thread_id": thread_id})
        return await refuse("You cannot answer this push approval request.")
    if not thread_is_owner(metadata, login):
        return await refuse("Only the thread owner can answer this push approval request.")
    if button.thread_id and thread_id != source_id:
        if is_dm_channel(channel_context):
            eligible = await open_dm(user_id) == channel_id
        else:
            task = await TaskMembership.context_for_thread(thread_id)
            eligible = (
                source_id is not None
                and task is not None
                and task.task.coordinator_thread_id == source_id
            )
        if not eligible:
            return await refuse("This push approval card does not belong in this conversation.")

    record = (await get_workflow_push_approvals(thread_id)).get(button.fingerprint)
    if record is None:
        return await refuse("I couldn't find that push approval request. Trigger the push again.")
    if record.get("status") != WORKFLOW_APPROVAL_PENDING:
        return await refuse("This push approval was already answered; no action was taken.")
    approved = button.action == "approve"
    decision = await decide_workflow_push_approval(
        thread_id, button.fingerprint, approved=approved, actor=login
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
    if approved and await RUNTIMES.mda_runtime.has_queued_run(
        thread_id, marked=WORKFLOW_PUSH_RETRY_KEY
    ):
        # A retry an earlier approval queued hasn't started yet, and pushes this one too.
        return accepted("Push approved, retry already queued")
    if approved:
        background_tasks.add_task(
            dispatch_followup,
            thread_id,
            metadata,
            prompt("runs/workflow-push-approved"),
            github_login=login,
            multitask_strategy="enqueue",
        )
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
