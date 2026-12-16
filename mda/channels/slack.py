"""Slack, through Open SWE's own Slack app: the conversations MDA's channel holds.

The app delivers its events and clicks to LangSmith Trigger Server or the Channel
Service, as ``OPEN_SWE_SLACK_TRANSPORT`` says, which hands this channel the
conversations it can start (mentions, including allowed bots', DMs,
listening channels, new concierge DMs, ``/btw`` questions and breakouts), everything
later in them and the clicks there. This channel owns those conversations' threads. Its handler decides what
each message starts and builds the turn's prompt, asking the backend only for what
needs Open SWE's records (``rt.slack``), and what a click starts
(``rt.slack_clicks``). The agent posts its own replies with Open SWE's Slack tools,
so the channel posts nothing itself.
"""

import os

from managed_deepagents import SlackChannelServiceOptions, channels
from rt.intake import backend_endpoint
from rt.slack import start_edit, start_turn
from rt.slack_clicks import start_click, start_shortcut

# How the Slack app's events reach this deployment. The deploy workflow sets it per
# environment, the same when `mda deploy` builds the channel and when it runs.
_TRANSPORT = os.environ.get("OPEN_SWE_SLACK_TRANSPORT") or "trigger_server"
if _TRANSPORT not in ("trigger_server", "channel_service"):
    raise ValueError(
        f"OPEN_SWE_SLACK_TRANSPORT must be trigger_server or channel_service, not {_TRANSPORT!r}"
    )

# Options both transports carry out the same.
_OPTIONS = SlackChannelServiceOptions(
    # Every message reaches the handler, which decides what it starts.
    trigger_mode="all",
    auto_post=False,
    # No 👀 on the message that starts a run.
    reactions=False,
    # A bot's mention reaches the handler, which starts runs only for the bots on Open
    # SWE's allow-list.
    ignore_bots=False,
    # The handler picks each message's strategy; anything else redirects the work in progress.
    multitask_strategy="interrupt",
    on_event={
        "mention": start_turn,
        "directMessage": start_turn,
        "message": start_turn,
        # A person's edit of a message the conversation holds: the backend gives the
        # agent the correction. Deletions start nothing, as on the backend.
        "edit": start_edit,
        # Feedback reactions and the summon reaction, which the backend acts on as
        # /webhooks/slack does; they start no run here.
        "reaction": backend_endpoint("/mda/slack/reactions"),
        "interaction": start_click,
        # Explain this: message shortcuts arrive as Slack sends them.
        "shortcut": start_shortcut,
        # A channel's own changes keep the backend's channel, incident and review guide
        # records, as /webhooks/slack does; they start no run.
        "channel": backend_endpoint("/mda/slack/channel-events"),
    },
)

channel = (
    channels.slack(transport="channel_service", **_OPTIONS)
    if _TRANSPORT == "channel_service"
    else channels.slack(**_OPTIONS)
)
