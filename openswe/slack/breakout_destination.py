"""Resolve explicit and channel-configured breakout destinations."""

import logging
import re
from dataclasses import dataclass

from openswe.prompts import prompt
from openswe.routing.store import INTEGRATIONS
from openswe.slack.channels import ChannelLookupUnavailable, SlackChannel
from openswe.utils.jev import JEV, JevDecision

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BreakoutDestination:
    channel_id: str
    error: str | None = None

    @classmethod
    async def configured(cls, source_channel: str) -> BreakoutDestination:
        instructions = await INTEGRATIONS.channel_prompt(source_channel)
        references = dict.fromkeys(
            re.findall(
                r"<#[A-Z0-9]+(?:\|[^>]+)?>|(?<![\w-])#[a-z0-9][a-z0-9_-]*|\b[CGD][A-Z0-9]{8,}\b",
                instructions or "",
            )
        )
        if not references:
            return cls(source_channel)
        decision = JevDecision()
        choice = await JEV.choose_one(
            instructions or "",
            question="breakout_destination",
            instructions=prompt("slack/breakout-destination", source_channel=source_channel),
            criteria={"source": source_channel, **{ref: ref for ref in references}},
            decision=decision,
        )
        if (
            choice is None
            and decision.outcome == "classifier_failure"
            and decision.reason
            in ("missing_credentials", "classifier_auth_failure", "classifier_error")
        ):
            logger.warning(
                "Breakout destination classification unavailable; keeping source channel",
                extra={"slack_channel_id": source_channel, "reason": decision.reason},
            )
            return cls(source_channel)
        if choice == "source":
            return cls(source_channel)
        if choice is None or choice not in references:
            return cls(
                source_channel,
                "Could not determine the configured breakout destination. "
                "Name a destination channel explicitly or try again.",
            )
        try:
            channel = await SlackChannel.resolve(choice, raise_unavailable=True)
        except ChannelLookupUnavailable as exc:
            logger.info(
                "Configured breakout channel verification temporarily unavailable",
                extra={"slack_channel": choice, "retry_after_seconds": exc.retry_after},
            )
            return cls(
                source_channel,
                f"Slack channel verification is temporarily unavailable for {choice}. "
                f"Try again in {exc.retry_after} seconds.",
            )
        if channel is None:
            return cls(
                source_channel,
                f"Could not find or access the configured breakout channel {choice}. "
                "Check the channel and make sure Robin has access.",
            )
        return cls(channel.id)

    async def channel_error(self, source_channel: str) -> str | None:
        if self.error:
            return self.error
        for channel_id in dict.fromkeys((source_channel, self.channel_id)):
            try:
                channel = await SlackChannel.load(channel_id, raise_unavailable=True)
            except ChannelLookupUnavailable as exc:
                logger.info(
                    "Breakout channel verification temporarily unavailable",
                    extra={"slack_channel_id": channel_id, "retry_after_seconds": exc.retry_after},
                )
                return (
                    f"Slack channel verification is temporarily unavailable for <#{channel_id}>. "
                    f"Try again in {exc.retry_after} seconds."
                )
            if channel is None:
                return (
                    f"Could not find or access <#{channel_id}>. "
                    "Check the channel and make sure Robin has access."
                )
            if self.channel_id != source_channel and not channel.public:
                return "Breakouts between channels require a public source channel and destination."
        return None


async def resolve_breakout_destination(
    source_channel: str,
    explicit_channel: str | None = None,
) -> BreakoutDestination:
    if explicit_channel and explicit_channel.strip():
        return BreakoutDestination(explicit_channel.strip())
    return await BreakoutDestination.configured(source_channel)
