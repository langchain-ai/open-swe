"""Hand a pushed branch to a signed-in teammate when nobody signed-in asked for its PR.

An allowed Slack bot, or someone not signed in, can start work in a channel Robin
listens to. Robin may do the work and push a branch, but only a signed-in person can
authorize the pull request. When that refusal happens, Robin posts an **Open draft
PR** button in the thread. A teammate with a linked GitHub account clicks it, and the
same agent thread opens the draft as them. The run checks the repository access their
token has like any other PR. The PR is never opened as the bot or the thread owner.
"""

import json
import logging
from datetime import UTC, datetime, timedelta
from uuid import uuid7

import httpx2
from fastapi import BackgroundTasks
from pydantic import ValidationError

from openswe import event_claims
from openswe.github.http import GitHubAppUnavailable, GitHubClient, GitHubSignInRequired
from openswe.prompts import prompt
from openswe.routing.store import is_listening_channel
from openswe.run_config import PrHandoffTarget, RunConfig
from openswe.slack.blocks import actions, block_payload, button, context, section
from openswe.slack.client import post_slack_ephemeral_message, post_slack_thread_reply
from openswe.slack.payloads import SlackChannelContext, SlackInteraction
from openswe.slack.responses import WebhookResponse, accepted, ignored
from openswe.utils.json_types import JsonObject
from openswe.webhooks import common

logger = logging.getLogger(__name__)

BUTTON_TYPE = "pr_handoff"
ACTION_ID = "open_swe_option_select_pr_handoff"
_LIFETIME = timedelta(days=7)


class PrHandoff(PrHandoffTarget):
    """A pushed branch awaiting a signed-in teammate, packed into the button's ``value``.

    Slack signs the click and only Robin's message carries the value, so no token.
    """

    channel_id: str
    thread_ts: str
    nonce: str
    # Epoch seconds.
    expires_at: float = 0

    @property
    def branch(self) -> str:
        return f"`{self.owner}/{self.repo}:{self.head}`"

    def blocks(self) -> list[JsonObject]:
        value = {"type": BUTTON_TYPE, **self.model_dump()}
        return block_payload(
            [
                section(self.text()),
                actions(
                    button(
                        "Open draft PR",
                        action_id=ACTION_ID,
                        value=json.dumps(value),
                        style="primary",
                    )
                ),
            ]
        )

    def text(self) -> str:
        return (
            f"The changes are pushed to {self.branch}, but nobody signed in to Robin asked "
            "for this work, so I can't open the pull request. Anyone with a linked GitHub "
            "account and access to the repository can open it as a draft under their name."
        )

    @classmethod
    def from_value(cls, value: JsonObject) -> PrHandoff | None:
        """The handoff a button's ``value`` names, or ``None`` when invalid or expired."""
        try:
            handoff = cls.model_validate({k: v for k, v in value.items() if k != "type"})
        except ValidationError:
            logger.warning("Invalid PR handoff button", exc_info=True)
            return None
        if handoff.expires_at and handoff.expires_at < datetime.now(UTC).timestamp():
            return None
        return handoff

    async def queue(
        self,
        interaction: SlackInteraction,
        channel_context: SlackChannelContext,
        background_tasks: BackgroundTasks,
    ) -> WebhookResponse:
        """Open the draft as the person who clicked, once they're signed in with GitHub."""
        from openswe.slack import webhook as service
        from openswe.slack.request import SlackRequest

        user_id = interaction.user.id
        if self.channel_id != interaction.channel_id:
            return ignored("PR handoff belongs to another channel")
        authorization = await service.SlackAuthorization.resolve(user_id)
        if (needed := authorization.needed) is not None:
            await needed.prompt(self.channel_id, self.thread_ts)
            return ignored("PR handoff needs a signed-in teammate")
        if authorization.github_login is None:
            await post_slack_ephemeral_message(
                self.channel_id,
                user_id,
                "Opening this PR needs a linked GitHub account. Link GitHub in Robin's "
                "settings, then click *Open draft PR* again.",
                self.thread_ts,
            )
            return ignored("PR handoff needs a linked GitHub account")
        if not await self.visible_to(authorization.github_login):
            await post_slack_ephemeral_message(
                self.channel_id,
                user_id,
                f"Your GitHub account can't access `{self.owner}/{self.repo}`, so the PR "
                "can't open under your name. The button is still there for a teammate who can.",
                self.thread_ts,
            )
            return ignored("PR handoff clicker can't access the repository")
        claim_key = f"{self.channel_id}:{self.nonce}"
        if not await event_claims.claim(BUTTON_TYPE, claim_key, ttl=_LIFETIME):
            return ignored("PR handoff already claimed")
        try:
            await common.update_slack_message(
                self.channel_id,
                interaction.message_ts,
                interaction.message.text,
                blocks=[
                    block for block in interaction.message.blocks if block.get("type") != "actions"
                ]
                + block_payload([context(f"<@{user_id}> is opening the draft PR…")]),
            )
            thread_id = await common.resolve_slack_thread_id(self.channel_id, self.thread_ts)
            repo = await common.get_slack_repo_config(
                self.channel_id,
                self.thread_ts,
                slack_user_id=user_id,
                channel_context=channel_context,
                thread_id=thread_id,
            )
            request = SlackRequest(
                channel_id=self.channel_id,
                thread_ts=self.thread_ts,
                event_ts=f"{datetime.now(UTC).timestamp():.6f}",
                event_id=f"pr-handoff:{uuid7()}",
                user_id=user_id,
                text=f"Open the draft PR for {self.branch} into `{self.base}`.",
                turn_context=prompt(
                    "runs/slack-pr-handoff",
                    owner=self.owner,
                    repo=self.repo,
                    head=self.head,
                    base=self.base,
                    slack_user_id=user_id,
                ),
                bot_user_id=common.SLACK_BOT_USER_ID,
                thread_id=thread_id,
                channel_context=channel_context,
                team_id=interaction.team.id,
                listening_channel=await is_listening_channel(self.channel_id),
                explicit_request=True,
                option_selection=True,
                pr_handoff=PrHandoffTarget.model_validate(self.model_dump()),
            )
            background_tasks.add_task(service.process_slack_mention, request, repo)
        except Exception:
            await event_claims.release(BUTTON_TYPE, claim_key)
            try:
                await common.update_slack_message(
                    self.channel_id,
                    interaction.message_ts,
                    interaction.message.text,
                    blocks=interaction.message.blocks,
                )
            except Exception:
                logger.exception("Could not restore the PR handoff button")
            raise
        logger.info("PR handoff accepted", extra={"slack_channel": self.channel_id})
        return accepted("PR handoff queued")

    async def visible_to(self, login: str) -> bool:
        """Whether ``login``'s own GitHub authorization can read the repository."""
        try:
            async with GitHubClient.as_user(login) as github:
                await github.repo(self.owner, self.repo).info()
        except GitHubSignInRequired, httpx2.HTTPError, ValueError:
            logger.info(
                "PR handoff clicker can't read the repository",
                extra={"repo_full_name": f"{self.owner}/{self.repo}", "github_login": login},
                exc_info=True,
            )
            return False
        return True

    @staticmethod
    async def branches_exist(*, owner: str, repo: str, head: str, base: str) -> bool:
        """Check both branches with the app so a clicker's 404 isn't treated as deletion."""
        try:
            async with GitHubClient.as_app(owner, repo, permissions={"contents": "read"}) as github:
                repository = github.repo(owner, repo)
                await repository.branch_sha(head)
                await repository.branch_sha(base)
        except GitHubAppUnavailable, httpx2.HTTPError, ValueError:
            logger.info(
                "Could not confirm branches for PR handoff replacement",
                extra={"repo_full_name": f"{owner}/{repo}", "head": head, "base": base},
                exc_info=True,
            )
            return False
        return True

    @classmethod
    async def offer(cls, *, owner: str, repo: str, head: str, base: str) -> bool:
        """Post the handoff button in the run's Slack thread; ``False`` when there's none."""
        slack = RunConfig.from_runtime().slack_thread
        location = slack.location if slack is not None else None
        if location is None or slack is None or slack.is_dm:
            return False
        channel_id, thread_ts = location
        handoff = cls(
            channel_id=channel_id,
            thread_ts=thread_ts,
            owner=owner,
            repo=repo,
            head=head,
            base=base,
            nonce=uuid7().hex,
            expires_at=(datetime.now(UTC) + _LIFETIME).timestamp(),
        )
        return await post_slack_thread_reply(
            channel_id,
            slack.reply_thread_ts or thread_ts,
            handoff.text(),
            blocks=handoff.blocks(),
        )
