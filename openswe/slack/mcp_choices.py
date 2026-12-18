"""Slack clicks on the cards that ask a thread's owner an MCP server's choice."""

import logging

from fastapi import BackgroundTasks

from openswe.mcp.cards import ChoiceAnswer, ChoiceRefused
from openswe.mcp.choices import BUTTON_TYPE
from openswe.slack.blocks import block_payload, context
from openswe.slack.client import post_slack_ephemeral_message, update_slack_message
from openswe.slack.payloads import SlackButtonValue, SlackInteraction
from openswe.slack.responses import WebhookResponse, accepted, ignored
from openswe.slack.webhook import SlackAuthorization

logger = logging.getLogger(__name__)

__all__ = ["BUTTON_TYPE", "handle_button"]


async def handle_button(
    interaction: SlackInteraction, button: SlackButtonValue, background_tasks: BackgroundTasks
) -> WebhookResponse:
    """Store the owner's choice and start the run that calls the tool again."""
    channel_id, user_id = interaction.channel_id, interaction.user.id
    thread_ts = interaction.message.thread_ts or interaction.container.thread_ts or None
    if not (channel_id and user_id and button.thread_id and button.fingerprint and button.action):
        return ignored("Missing MCP choice context")
    authorization = await SlackAuthorization.resolve(user_id)
    try:
        if authorization.user is None or authorization.identity is None:
            raise ChoiceRefused("Sign in with LangSmith before answering this question.")
        answer = await ChoiceAnswer.record(
            button.thread_id,
            button.fingerprint,
            button.action,
            login=authorization.identity.subject,
            user_id=authorization.user.id,
        )
    except ChoiceRefused as refused:
        await post_slack_ephemeral_message(channel_id, user_id, str(refused), thread_ts=thread_ts)
        return ignored(str(refused))
    blocks = [block for block in interaction.message.blocks if block.get("type") != "actions"]
    blocks.extend(block_payload([context(f"Chose: {answer.title}")]))
    try:
        await update_slack_message(
            channel_id, interaction.message_ts, f"Chose: {answer.title}", blocks=blocks
        )
    except Exception:
        logger.warning("Could not close MCP choice card", exc_info=True)
    background_tasks.add_task(answer.resume)
    return accepted("MCP choice recorded")
