from typing import Annotated, Any

from fastapi import HTTPException
from langgraph.config import get_config
from langgraph.prebuilt import InjectedState

from openswe.run_config import RunConfig
from openswe.slack.client import (
    SLACK_MESSAGE_URL_RE,
    SlackClient,
    fetch_slack_thread_message_by_ts,
    get_slack_permalink,
    parse_slack_message_url,
    parse_slack_thread_url,
)
from openswe.slack.records import lookup_slack_thread_id
from openswe.slack.thread_reply import (
    NO_CHANNEL_ACCESS,
    VALUE_MAX_CHARS,
    Destination,
    ThreadReply,
    may_use_channel,
)
from openswe.slack.tools.reply import send_slack_reply
from openswe.source_context import SourceContext
from openswe.threads.identity import ThreadIdentity
from openswe.threads.store import THREADS
from openswe.threads.summary import assert_thread_postable
from openswe.tools.threads import resolve_thread_actor


async def slack_offer_thread_reply(
    thread_id: str,
    text: str,
    state: Annotated[dict[str, Any] | None, InjectedState] = None,
) -> dict[str, Any]:
    """Implement the `slack_offer_thread_reply` tool."""
    body = text.strip()
    if not body:
        return {"success": False, "error": "text is required"}
    actor = await resolve_thread_actor(state)
    user = await ThreadIdentity(actor.login).user() if actor is not None else None
    if actor is None or user is None or not user.slack_user_id:
        return {
            "success": False,
            "error": "Only a signed-in person with a linked Slack account can approve a reply",
        }
    cfg = RunConfig.from_config(get_config())
    locator = thread_id.strip()
    message = parse_slack_message_url(locator) if SLACK_MESSAGE_URL_RE.fullmatch(locator) else None
    supplied_location = parse_slack_thread_url(locator) if message else None
    # Check the requester can see the channel before Robin's token reads anything in it.
    if message is not None and not await may_use_channel(
        message[0], user.slack_user_id, unlinked=False
    ):
        return {"success": False, "error": NO_CHANNEL_ACCESS}
    if message is not None and supplied_location == message:
        channel, message_ts = message
        root = await SlackClient.resolve_thread_root(channel, message_ts)
        if root is None:
            return {"success": False, "error": "The original Slack thread could not be verified."}
        supplied_location = (channel, root)
    linked_id = await lookup_slack_thread_id(*supplied_location) if supplied_location else locator
    current_location = cfg.slack_thread.location if cfg.slack_thread else None
    if (linked_id and linked_id == cfg.thread_id) or (
        supplied_location is not None and supplied_location == current_location
    ):
        return {
            "success": False,
            "error": "That is this conversation; reply here with slack_reply instead",
        }
    if linked_id:
        thread = await THREADS.get(linked_id)
        slack = SourceContext.from_metadata(thread.metadata).slack_thread if thread else None
        location = slack.location if slack is not None else None
        if thread is None or location is None:
            return {
                "success": False,
                "error": "Supply an original Slack message permalink or the ID of a Robin thread in Slack.",
            }
        try:
            await assert_thread_postable(dict(thread.metadata), actor.login, actor.email)
        except HTTPException:
            return {"success": False, "error": "The requester cannot post in that thread"}
        if supplied_location is not None and location != supplied_location:
            return {"success": False, "error": "The original Robin conversation moved."}
    elif supplied_location is not None:
        location = supplied_location
    else:
        return {"success": False, "error": "Supply an original Slack message permalink."}

    channel_id, thread_ts = location
    destination = Destination(thread_id=linked_id, channel_id=channel_id, thread_ts=thread_ts)
    if linked_id is None:
        try:
            await destination.assert_slack_access(user.slack_user_id)
        except ValueError as exc:
            return {"success": False, "error": str(exc)}
    if message is not None and message[1] != thread_ts:
        reply_message = await fetch_slack_thread_message_by_ts(channel_id, thread_ts, message[1])
        if reply_message is None or reply_message.get("thread_ts") != thread_ts:
            return {"success": False, "error": "The Slack message is not in the supplied thread."}
    reply = ThreadReply.new(destination, body, user_id=str(user.id))
    if (excess := len(reply.value()) - VALUE_MAX_CHARS) > 0:
        return {
            "success": False,
            "error": f"text is {excess} characters too long for an approval card; "
            "shorten it or link to the details",
        }
    link = await get_slack_permalink(channel_id, thread_ts)
    if linked_id is None and not link:
        return {"success": False, "error": "Robin couldn't verify the original Slack permalink."}
    posted = await send_slack_reply(
        "Reply preview for the original thread",
        "progress",
        blocks=reply.blocks(user.slack_user_id, link),
        state=state,
        allow_kickoff=False,
    )
    if not posted.get("success"):
        return posted
    return {"success": True, "destination_thread_id": linked_id, "original_thread_url": link}
