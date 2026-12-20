"""Slack, through the Channel Service: a mention or a direct message starts a run, later
messages in that thread start more, and MDA posts the agent's answer in the thread."""

import os

from managed_deepagents import channels
from standalone.agent_name import agent_name

SLACK_APP_NAME_MAX_LENGTH = 35
ICON_BIRDS = ("jay", "puffin", "kiwi", "tawny", "swift", "heron", "gentoo", "emperor")
ICON_STYLES = ("light", "dark")
AGENT_ICONS = tuple(f"{bird}-{style}" for bird in ICON_BIRDS for style in ICON_STYLES)
DEFAULT_AGENT_ICON = "jay-light"


def slack_app_name(agent_name: str) -> str:
    return agent_name[:SLACK_APP_NAME_MAX_LENGTH].strip()


def agent_icon_path(agent_icon: str) -> str:
    choice = agent_icon.strip() or DEFAULT_AGENT_ICON
    if choice not in AGENT_ICONS:
        raise ValueError(f"AGENT_ICON must be one of {', '.join(AGENT_ICONS)}, not {choice!r}")
    return f"icons/{choice}.png"


channel = channels.slack(
    transport="channel_service",
    app={
        "name": slack_app_name(agent_name()),
        "icon": agent_icon_path(os.environ.get("AGENT_ICON", "")),
    },
    trigger_mode="thread",
)
