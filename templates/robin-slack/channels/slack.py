"""Slack, through the Channel Service: a mention or a direct message starts a run, later
messages in that thread start more, and MDA posts the agent's answer in the thread."""

import os

from managed_deepagents import channels

DEFAULT_SLACK_APP_NAME = "Robin MDA Template"
SLACK_APP_NAME_MAX_LENGTH = 35


def slack_app_name(agent_name: str) -> str:
    return agent_name.strip()[:SLACK_APP_NAME_MAX_LENGTH].strip() or DEFAULT_SLACK_APP_NAME


channel = channels.slack(
    transport="channel_service",
    app={"name": slack_app_name(os.environ.get("AGENT_NAME", ""))},
    trigger_mode="thread",
)
