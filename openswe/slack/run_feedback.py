"""Native Slack ratings on individual agent replies."""

import logging
from typing import Literal

from openswe.analytics.feedback import record_feedback_submission
from openswe.slack.blocks import ContextActionsBlock, plain_text
from openswe.slack.channels import SlackChannel
from openswe.slack.client import slack_thread_mutation_lock
from openswe.slack.payloads import (
    SlackBlockAction,
    SlackInteraction,
    SlackPayload,
    parse_json_object,
)
from openswe.slack.records import lookup_slack_run_mapping
from openswe.utils.langsmith import create_langsmith_feedback

logger = logging.getLogger(__name__)

FEEDBACK_ACTION = "open_swe_run_feedback"


class RunFeedbackValue(SlackPayload):
    run_id: str
    rating: Literal["up", "down"]

    @classmethod
    def block(cls, run_id: str) -> ContextActionsBlock:
        return {
            "type": "context_actions",
            "elements": [
                {
                    "type": "feedback_buttons",
                    "action_id": FEEDBACK_ACTION,
                    "positive_button": {
                        "text": plain_text("Good response"),
                        "value": cls(run_id=run_id, rating="up").model_dump_json(),
                    },
                    "negative_button": {
                        "text": plain_text("Bad response"),
                        "value": cls(run_id=run_id, rating="down").model_dump_json(),
                    },
                }
            ],
        }


async def process_feedback(interaction: SlackInteraction, action: SlackBlockAction) -> None:
    try:
        selection = RunFeedbackValue.parse(parse_json_object((action.value or "{}").encode()))
        channel_id = interaction.channel_id
        message_ts = interaction.message_ts
        user_id = interaction.user.id
        if selection is None or not (channel_id and message_ts and user_id):
            return
        mapping = await lookup_slack_run_mapping(channel_id, message_ts)
        if (
            mapping is None
            or mapping.run_id != selection.run_id
            or mapping.triggering_user_id != user_id
        ):
            return
        context = await SlackChannel.context_for(channel_id, use_cache=False)
        if not context.allows_operations:
            return
        key = f"slack_reply:{channel_id}:{user_id}:{message_ts}"
        async with slack_thread_mutation_lock(
            channel_id, message_ts, purpose=f"run_feedback:{user_id}"
        ):
            saved = await create_langsmith_feedback(
                selection.run_id,
                key,
                thread_id=mapping.agent_thread_id,
                score=1.0 if selection.rating == "up" else 0.0,
                source_info={
                    "source": "slack_reply",
                    "channel_id": channel_id,
                    "message_ts": message_ts,
                    "user_id": user_id,
                },
            )
        if saved:
            await record_feedback_submission(
                feedback_key=f"run:{selection.run_id}:{key}",
                rating=5 if selection.rating == "up" else 1,
                source="slack",
                run_key=selection.run_id,
                slack_user_id=user_id,
            )
        else:
            logger.warning(
                "Could not save Slack reply feedback", extra={"feedback_run_id": selection.run_id}
            )
    except Exception:
        logger.exception("Could not process Slack reply feedback")
