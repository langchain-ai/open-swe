"""Hand background events that need action to the agent that owns a Slack thread."""

import logging
import time
from enum import StrEnum

from langgraph_sdk.errors import APIStatusError

from openswe.input_messages import SystemIdentity
from openswe.prompts import prompt
from openswe.slack import webhook
from openswe.slack.channels import SlackChannel
from openswe.slack.records import resolve_slack_thread_id
from openswe.slack.request import SlackRequest
from openswe.trace_metadata import RunOrigin
from openswe.utils.otlp_metrics import OtlpMetrics
from openswe.webhooks import common

logger = logging.getLogger(__name__)
_BACKGROUND_EVENT: SystemIdentity = {
    "id": "system:background-event",
    "display_name": "Robin background event",
    "platform": "open-swe",
}


class WakeWorkflow(StrEnum):
    REVIEWER_PICK = "reviewer_pick"
    PR_READINESS = "pr_readiness"
    PUSH_APPROVAL = "push_approval"
    MERGE_QUEUE_RECOVERY = "merge_queue_recovery"


class ThreadOwnerWakeError(Exception):
    """The Slack thread's agent was not started, so nothing will act on the event."""


class ThreadOwnerGone(ThreadOwnerWakeError):
    """The Slack thread's agent can never run again, as when its sandbox was deleted."""


async def wake_thread_owner(
    channel_id: str,
    thread_ts: str,
    slack_user_id: str,
    event: str,
    *,
    workflow: WakeWorkflow,
    origin: str = "slack",
    wait_for_completion: bool = True,
    unlisted: bool = False,
    reviewer_pick_wake_id: str | None = None,
) -> str:
    """Start a run for the thread's owning agent, acting for ``slack_user_id``, about ``event``."""
    outcome: webhook.SlackRunOutcome | None = None
    try:
        thread_id = await resolve_slack_thread_id(channel_id, thread_ts)
        channel_context = await SlackChannel.context_for(channel_id)
        repo = await common.get_slack_repo_config(
            channel_id,
            thread_ts,
            slack_user_id=slack_user_id,
            channel_context=channel_context,
            thread_id=thread_id,
        )
        logger.info(
            "Handing a background event to the Slack thread's agent",
            extra={
                "slack_channel": channel_id,
                "slack_thread_ts": thread_ts,
                "agent_thread_id": thread_id,
            },
        )
        outcome = await webhook.start_slack_run(
            SlackRequest(
                channel_id=channel_id,
                channel_context=channel_context,
                thread_ts=thread_ts,
                # After every message in the thread, so the agent reads all of them first.
                event_ts=f"{time.time():.6f}",
                user_id=slack_user_id,
                trigger_system=_BACKGROUND_EVENT,
                origin=RunOrigin.resolve(origin),
                reviewer_pick_wake_id=reviewer_pick_wake_id,
                text=prompt("slack/thread-owner-event", event=event),
                bot_user_id=common.SLACK_BOT_USER_ID,
                thread_id=thread_id,
                unlisted=unlisted,
            ),
            repo,
            wait_for_completion=wait_for_completion,
        )
    except APIStatusError as exc:
        outcome = webhook.SlackRunOutcome.FAILED
        if exc.status_code != 410:
            raise
        raise ThreadOwnerGone(
            f"The agent of Slack thread {thread_ts} can never run again: {exc.message}"
        ) from exc
    except Exception:
        outcome = webhook.SlackRunOutcome.FAILED
        raise
    finally:
        if outcome is not None:
            OtlpMetrics.count(
                "open_swe_slack_background_handoffs",
                attributes={"workflow": workflow.value, "outcome": outcome.value},
            )
    if outcome is webhook.SlackRunOutcome.FAILED:
        raise ThreadOwnerWakeError(f"No run started for the agent of Slack thread {thread_ts}")
    return thread_id
