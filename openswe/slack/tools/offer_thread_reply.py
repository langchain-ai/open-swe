from typing import Annotated, Any

from fastapi import HTTPException
from langgraph.config import get_config
from langgraph.prebuilt import InjectedState

from openswe.run_config import RunConfig
from openswe.slack.client import get_slack_permalink
from openswe.slack.thread_reply import VALUE_MAX_CHARS, Destination, ThreadReply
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
    if thread_id == RunConfig.from_config(get_config()).thread_id:
        return {
            "success": False,
            "error": "That is this conversation; reply here with slack_reply instead",
        }
    thread = await THREADS.get(thread_id)
    slack = SourceContext.from_metadata(thread.metadata).slack_thread if thread else None
    location = slack.location if slack is not None else None
    if thread is None or location is None:
        return {
            "success": False,
            "error": "thread_id must be the exact ID of a Robin thread that lives in Slack",
        }
    try:
        await assert_thread_postable(dict(thread.metadata), actor.login, actor.email)
    except HTTPException:
        return {"success": False, "error": "The requester cannot post in that thread"}
    channel_id, thread_ts = location
    reply = ThreadReply.new(
        Destination(thread_id=thread_id, channel_id=channel_id, thread_ts=thread_ts),
        body,
        user_id=str(user.id),
    )
    if (excess := len(reply.value()) - VALUE_MAX_CHARS) > 0:
        return {
            "success": False,
            "error": f"text is {excess} characters too long for an approval card; "
            "shorten it or link to the details",
        }
    link = await get_slack_permalink(channel_id, thread_ts)
    posted = await send_slack_reply(
        "Reply preview for the original thread",
        "progress",
        blocks=reply.blocks(user.slack_user_id, link),
        state=state,
    )
    if not posted.get("success"):
        return posted
    return {"success": True, "destination_thread_id": thread_id, "original_thread_url": link}
