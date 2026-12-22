"""Post a reply someone approved into another Slack thread, on their own click.

Agents can post buttons of their own, so the card's ``value`` carries an HMAC only
Robin can make. Once the clicker may post there, Robin posts the text itself as a
notice, exactly as approved; the thread's agent reads it back on its next turn.
"""

import hashlib
import hmac
import json
import logging
from datetime import UTC, datetime, timedelta
from uuid import uuid7

from fastapi import BackgroundTasks, HTTPException
from pydantic import BaseModel, ValidationError
from runtime_api.slack import SlackNotice

from openswe import event_claims
from openswe.config import ENV
from openswe.slack.blocks import actions, block_payload, button, context, markdown, section
from openswe.slack.channels import SlackChannel
from openswe.slack.client import (
    fetch_slack_thread_message_by_ts,
    post_slack_ephemeral_message,
    post_slack_thread_reply,
    update_slack_message,
)
from openswe.slack.dm import note_for_concierge
from openswe.slack.http import SLACK_REQUEST_ERRORS
from openswe.slack.payloads import SlackInteraction
from openswe.slack.records import lookup_slack_thread_id
from openswe.slack.responses import WebhookResponse, accepted, ignored
from openswe.slack.webhook import SlackAuthorization
from openswe.source_context import SourceContext
from openswe.threads.store import THREADS
from openswe.threads.summary import assert_thread_postable
from openswe.utils.json_types import JsonObject
from openswe.webhooks import common

logger = logging.getLogger(__name__)

BUTTON_TYPE = "thread_reply"
ACTION_ID = "open_swe_option_select_thread_reply"
LIFETIME = timedelta(days=1)
# Slack caps a button's value at 2,000 characters, and the reply travels in it.
VALUE_MAX_CHARS = 2000


# One refusal for every channel check, so it never shows whether a channel, or a
# message in it, exists when the person can't see it.
NO_CHANNEL_ACCESS = (
    "Robin can only post an approved reply in an internal Slack conversation you can see."
)


async def may_use_channel(channel_id: str, slack_user_id: str, *, unlinked: bool) -> bool:
    """Whether the person can see this internal channel, before Robin reads anything in it.

    Robin-linked threads may sit in any public channel; unlinked ones need a channel,
    not a DM, that the person is in.
    """
    channel = await common.resolve_slack_channel_context(channel_id, use_cache=False)
    if not channel.allows_operations:
        return False
    if unlinked and (not channel_id.startswith(("C", "G")) or channel.is_im or channel.is_mpim):
        return False
    public = channel.is_private is False and not channel.is_im and not channel.is_mpim
    if public and not unlinked:
        return True
    try:
        return await SlackChannel.has_member(channel_id, slack_user_id)
    except SLACK_REQUEST_ERRORS:
        logger.warning("Slack channel membership lookup failed", exc_info=True)
        return False


class Destination(BaseModel):
    """The Slack thread a reply goes to, and its Robin thread if linked."""

    thread_id: str | None = None
    channel_id: str
    thread_ts: str

    async def assert_slack_access(self, slack_user_id: str) -> None:
        unlinked = self.thread_id is None
        if not await may_use_channel(self.channel_id, slack_user_id, unlinked=unlinked):
            raise ValueError(NO_CHANNEL_ACCESS)
        if self.thread_id is None:
            parent = await fetch_slack_thread_message_by_ts(
                self.channel_id, self.thread_ts, self.thread_ts
            )
            if (
                parent is None
                or parent.get("thread_ts") not in (None, self.thread_ts)
                or parent.get("subtype") in {"tombstone", "message_deleted"}
            ):
                raise ValueError("The original Slack thread could not be verified.")


class ThreadReply(Destination):
    """A reply awaiting its approver's click, packed into the button's signed ``value``."""

    text: str
    user_id: str
    nonce: str
    # Epoch seconds.
    expires_at: float
    signature: str = ""

    @classmethod
    def new(cls, destination: Destination, text: str, *, user_id: str) -> ThreadReply:
        reply = cls(
            **destination.model_dump(),
            text=text,
            user_id=user_id,
            nonce=uuid7().hex,
            expires_at=(datetime.now(UTC) + LIFETIME).timestamp(),
        )
        return reply.model_copy(update={"signature": reply.digest()})

    def digest(self) -> str:
        fields = json.dumps(self.model_dump(exclude={"signature"}), sort_keys=True)
        secret = ENV.DASHBOARD_JWT_SECRET.require().encode()
        return hmac.new(secret, f"{BUTTON_TYPE}\n{fields}".encode(), hashlib.sha256).hexdigest()

    def value(self) -> str:
        return json.dumps(
            {"type": BUTTON_TYPE, **self.model_dump(exclude_none=True)}, ensure_ascii=False
        )

    def blocks(self, approver_slack_id: str, link: str | None) -> list[JsonObject]:
        where = f"<{link}|the original thread>" if link else "the original thread"
        if self.thread_id is None:
            where = f"{where} in <#{self.channel_id}>"
        return block_payload(
            [
                section(f"*Reply for {where}*, posted only when <@{approver_slack_id}> clicks:"),
                markdown(self.text),
                actions(
                    button(
                        "Post in original thread",
                        action_id=ACTION_ID,
                        value=self.value(),
                        style="primary",
                    )
                ),
            ]
        )

    @classmethod
    def from_value(cls, value: JsonObject) -> ThreadReply | None:
        """The reply a button Robin signed carries, or ``None`` when forged or expired."""
        try:
            reply = cls.model_validate({k: v for k, v in value.items() if k != "type"})
        except ValidationError:
            logger.warning("Invalid thread reply button", exc_info=True)
            return None
        if not hmac.compare_digest(reply.signature, reply.digest()):
            logger.warning("Thread reply button carries no valid signature")
            return None
        if reply.expires_at < datetime.now(UTC).timestamp():
            return None
        return reply

    async def assert_destination(self, clicker: SlackAuthorization) -> None:
        """Raise ``ValueError`` unless the clicker may still post in the same Slack thread."""
        if self.thread_id is None:
            if await lookup_slack_thread_id(self.channel_id, self.thread_ts):
                raise ValueError("Robin has joined the original thread. Ask for a new reply card.")
            await self.assert_slack_access(clicker.slack_user_id)
            return
        thread = await THREADS.get(self.thread_id)
        if thread is None:
            raise ValueError("The original thread no longer exists.")
        slack = SourceContext.from_metadata(thread.metadata).slack_thread
        if slack is None or slack.location != (self.channel_id, self.thread_ts):
            raise ValueError("The original conversation moved, so this reply was not posted.")
        await self.assert_slack_access(clicker.slack_user_id)
        metadata = dict(thread.metadata)
        email = clicker.user.email if clicker.user is not None else None
        try:
            await assert_thread_postable(metadata, clicker.subject_for(metadata), email)
        except HTTPException as exc:
            raise ValueError("You can't post in the original thread.") from exc

    async def handle(
        self, interaction: SlackInteraction, background_tasks: BackgroundTasks
    ) -> WebhookResponse:
        clicker = await SlackAuthorization.resolve(interaction.user.id)
        if clicker.user is None or clicker.identity is None or str(clicker.user.id) != self.user_id:
            await post_slack_ephemeral_message(
                interaction.channel_id,
                interaction.user.id,
                "Only the signed-in approver can post this reply. No action was taken.",
                interaction.message.thread_ts or None,
            )
            return ignored("Thread reply approver was not verified")
        if not await event_claims.claim(BUTTON_TYPE, self.nonce, ttl=LIFETIME):
            return ignored("Thread reply already posted")
        background_tasks.add_task(self._deliver, interaction, clicker)
        return accepted("Thread reply queued")

    async def _deliver(self, interaction: SlackInteraction, clicker: SlackAuthorization) -> None:
        channel, ts, slack_user_id = (
            interaction.channel_id,
            interaction.message_ts,
            interaction.user.id,
        )
        shown = [block for block in interaction.message.blocks if block.get("type") != "actions"]
        delivered = False
        try:
            await update_slack_message(
                channel,
                ts,
                interaction.message.text,
                blocks=shown + block_payload([context("Posting in the original thread…")]),
            )
            await note_for_concierge(
                slack_user_id, channel, "Clicked Post in original thread on a reply card."
            )
            await self.assert_destination(clicker)
            notice = SlackNotice(kind=BUTTON_TYPE, key=self.nonce)
            posted = await post_slack_thread_reply(
                self.channel_id,
                self.thread_ts,
                self.text,
                blocks=block_payload([markdown(self.text)])
                + [
                    {
                        **context("Approved in a conversation with Robin."),
                        "block_id": notice.block_id,
                    }
                ],
                agent_thread_id=self.thread_id,
                notice=notice,
            )
            if not posted:
                raise RuntimeError("Slack refused the approved reply")
            delivered = True
            await update_slack_message(
                channel,
                ts,
                interaction.message.text,
                blocks=shown + block_payload([context("Posted in the original thread.")]),
            )
        except Exception as exc:
            logger.warning("Could not post an approved thread reply", exc_info=True)
            if delivered:
                return
            await event_claims.release(BUTTON_TYPE, self.nonce)
            try:
                await update_slack_message(
                    channel, ts, interaction.message.text, blocks=interaction.message.blocks
                )
            except Exception:
                logger.warning("Could not restore the thread reply card", exc_info=True)
            error = (
                str(exc)
                if isinstance(exc, ValueError)
                else "Could not post in the original thread. Try again."
            )
            await post_slack_ephemeral_message(
                channel, slack_user_id, error, interaction.message.thread_ts or None
            )
