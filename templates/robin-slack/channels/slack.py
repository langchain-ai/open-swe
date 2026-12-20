"""Slack, through the Channel Service: a mention or a direct message starts a run, later
messages in that thread start more, and MDA posts the agent's answer in the thread."""

from managed_deepagents import channels
from standalone.agent_name import agent_name

SLACK_APP_NAME_MAX_LENGTH = 35


def slack_app_name(agent_name: str) -> str:
    return agent_name[:SLACK_APP_NAME_MAX_LENGTH].strip()


channel = channels.slack(
    transport="channel_service",
    app={"name": slack_app_name(agent_name())},
    trigger_mode="thread",
)
