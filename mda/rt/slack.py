"""What Open SWE's Slack channel does with each message in the conversations it holds.

The handler decides what a message starts from the message itself, as the
backend's ``/webhooks/slack`` decides for the conversations it holds: a mention,
a direct message, a listening channel's message, a follow-up in a thread only its
author talks in, a ``/btw`` question, a breakout or a move. It asks the backend
only for what needs Open SWE's records (``runtime_api.slack``): the facts the
decision needs (``slack_message_facts``), then the turn (``start_slack_turn``),
which gates it, makes a new conversation this channel's, records the thread and
signs the run. A turn's prompt is built here, from the Slack thread as the bot
token reads it (``rt.slack_prompt``); a ``/btw`` question, a breakout and a move
come back built. A mention, a direct message or an explicit request redirects
the thread's work in progress; any other follow-up waits its turn behind it. A
concierge DM's runs go on the DM's one thread, and a ``/btw`` question's or a new
breakout's on one of their own, which the backend names. When the backend starts
nothing and says why, such as a person who must sign in to Open SWE first, the
handler replies with it in the Slack thread.
"""

import asyncio
import logging
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import Enum
from typing import Any, Final, Literal, cast

from langchain_core.messages.content import create_text_block
from managed_deepagents import (
    ChannelReplyResult,
    ChannelRun,
    ChannelRunResult,
    SlackActivityEvent,
    SlackChannelAddress,
    SlackChannelThread,
    SlackMessageEvent,
    reply,
    slack,
)
from managed_deepagents._channels.slack.api import slack_api  # noqa: PLC2701
from pydantic import JsonValue
from runtime_api.slack import (
    ACT_ON_SLACK_MESSAGE,
    SLACK_MESSAGE_FACTS,
    START_SLACK_TURN,
    ActOnSlackMessage,
    SlackMessage,
    SlackMessageFacts,
    SlackMessageFactsRequest,
    SlackMessageOrigin,
    SlackNotice,
    SlackTurnDeclined,
    SlackTurnStart,
    StartSlackTurn,
)
from runtime_api.slack_content import SlackContent
from runtime_api.stream import SERVER_STREAM_MODES

from rt import slack_prompt
from rt.input_messages import ChannelIdentity
from rt.intake import ask_backend
from rt.send_trace import SlackSendTrace
from rt.slack_choices import SlackChoiceMessage
from rt.slack_message import Breakout, ParsedSlackMessage, SlackAction

EXTERNAL_CHANNEL: Final = "Robin does not operate in channels with external participants."
# Nothing redelivers a message whose turn failed to start, so the person hears it.
TURN_FAILED: Final = "Something went wrong before I could start on this. Mention me to retry."
#: The message subtypes this channel starts runs for, as Trigger Server forwards them.
_STARTED_SUBTYPES: Final = frozenset({"", "file_share"})
#: The subtypes an untagged message in a listening channel or a solo thread counts with.
_REQUEST_SUBTYPES: Final = frozenset({"", "file_share", "thread_broadcast"})
#: A concierge DM's one conversation, as the backend keys it.
CONCIERGE_TS: Final = "0"
_LEADING_MENTION: Final = re.compile(r"\s*<@([^>]+)>")
#: What a person's post links for the backend to watch it, as ``/webhooks/slack`` checks.
_PULL_REQUEST_LINKS: Final = ("/pull/", "/agents/reviews/")
_REVIEW_CARD_PREFIXES: Final = ("Review requested for ", "Expedited review requested for ")

logger = logging.getLogger(__name__)

type Kind = Literal["turn", "by_the_way", "breakout", "web", "move"]


class _Backend(Enum):
    """A message the backend answers, as ``/webhooks/slack`` always has, not this channel:
    the handler hands it back (``act_on_slack_message``)."""

    ANSWERS = "answers"


BACKEND: Final = _Backend.ANSWERS

_bot: tuple[str, str] | None = None


class SlackThreadPrefetch:
    """A message's Slack thread, read as soon as the message arrives.

    Only a channel mention is read early: a DM may turn out to be a concierge DM, whose
    history is the whole DM. A read the turn doesn't use is cancelled.
    """

    def __init__(self, key: tuple[str, str] | None = None) -> None:
        self._key = key
        self._read = (
            asyncio.ensure_future(slack_prompt.slack_history(*key)) if key is not None else None
        )

    @classmethod
    def start(cls, message: SlackMessage) -> SlackThreadPrefetch:
        if not message.explicit_mention or message.channel_type == "im":
            return cls()
        return cls((message.channel_id, message.reply_thread_ts or message.thread_ts))

    async def history(self, channel_id: str, thread_ts: str) -> list[dict[str, Any]]:
        """The thread's messages: the early read when it is of this thread, else a new one."""
        read, self._read = self._read, None
        if read is not None and self._key == (channel_id, thread_ts):
            return await read
        if read is not None:
            read.cancel()
        return await slack_prompt.slack_history(channel_id, thread_ts)

    def discard(self) -> None:
        if self._read is not None:
            self._read.cancel()
            self._read = None


def decline_text(declined: SlackTurnDeclined) -> str:
    """What the Slack thread hears when the backend starts nothing for a message."""
    if declined.reason == "external_channel":
        return EXTERNAL_CHANNEL
    if declined.reason == "breakout":
        return declined.message or "Could not break out this thread; try again."
    settings = (
        f"<{declined.settings_url}|Sign in with LangSmith>"
        if declined.settings_url
        else "Sign in with LangSmith in Robin"
    )
    if declined.reason == "sign_in_again":
        return (
            "🔐 Your LangSmith sign-in needs to be renewed. "
            f"{settings} and follow the prompts to link Slack, then tag me again."
        )
    return (
        "👋 Sign in with LangSmith to chat with Robin. "
        f"{settings} and follow the prompts to link Slack, then tag me again. "
        "GitHub is optional and only needed for coding features."
    )


async def _bot_identity() -> tuple[str, str]:
    """Open SWE's bot user and its name in Slack, as ``auth.test`` reports them; kept."""
    global _bot  # noqa: PLW0603 - an app keeps its bot user for good
    # Robin's Slack app is installed in one workspace per environment, so the Slack token
    # reads here and in rt.slack_prompt, rt.slack_clicks and rt.slack_choices name no team.
    if _bot is None:
        identity = await slack_api(await slack.installation_token(), "auth.test", {})
        user_id, name = identity.get("user_id"), identity.get("user")
        _bot = (
            user_id if isinstance(user_id, str) else "",
            name if isinstance(name, str) else "",
        )
    return _bot


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


async def start_turn(
    event: SlackMessageEvent, thread: SlackChannelThread
) -> ChannelRunResult | ChannelReplyResult | None:
    """The run a message starts on its conversation's thread, the reply that says why
    it starts none, or ``None``.

    A message that starts a turn is traced from its posting (``rt.send_trace``).
    """
    received_at = datetime.now(UTC)
    raw = event.payload
    nested = raw.get("assistant_thread")
    grant_holder = nested if isinstance(nested, dict) else {}
    app_id = thread.source_thread_key.split(":")[2:3]
    bot_user_id, bot_username = await _bot_identity()
    bot_id = _text(raw.get("bot_id"))
    mention = f"<@{bot_user_id}>"
    # As the backend's ``SlackPost.text_for``: an alert bot posts a summary line as text and
    # its message, mention and all, as an attachment, so its own card follows the text.
    card = (
        slack_prompt.card_text(raw) if bot_id and bot_user_id and mention not in event.text else ""
    )
    card_mention = mention in card
    text = (
        "\n".join(part for part in (event.text.strip(), card) if part)
        if card_mention
        else event.text
    )
    message = SlackMessage(
        thread_id=thread.id,
        app_id=app_id[0] if app_id else "",
        team_id=event.team_id or "",
        channel_id=event.channel_id,
        channel_type=_text(raw.get("channel_type")),
        message_ts=event.message_ts,
        thread_ts=event.thread_ts,
        reply_thread_ts=_text(raw.get("thread_ts")),
        subtype=_text(raw.get("subtype")),
        user_id=event.user_id or "",
        bot_id=bot_id,
        bot_app_id=_text(raw.get("app_id")),
        text=text,
        attachments=_attachments(raw.get("attachments")),
        explicit_mention=event.key == "mention" or card_mention,
        action_token=_text(raw.get("action_token")) or _text(grant_holder.get("action_token")),
    )
    logger.info(
        "Slack search grant extracted",
        extra={
            "slack_delivery_id": event.delivery_id,
            "slack_event_type": _text(raw.get("type")),
            "slack_channel_id": message.channel_id,
            "slack_message_ts": message.message_ts,
            "slack_thread_ts": message.thread_ts,
            "agent_thread_id": str(message.thread_id),
            "event_action_token_present": bool(_text(raw.get("action_token"))),
            "assistant_action_token_present": bool(_text(grant_holder.get("action_token"))),
            "event_action_token_type": type(raw.get("action_token")).__name__,
            "assistant_action_token_type": type(grant_holder.get("action_token")).__name__,
            "action_token_present": bool(message.action_token),
        },
    )
    if not message.team_id or not message.app_id:
        return None
    parsed = ParsedSlackMessage.parse(text, bot_user_id, bot_username)
    # A mention in a channel almost always starts a turn, so its Slack thread is read
    # while the backend checks the message.
    early = SlackThreadPrefetch.start(message)
    try:
        facts_began = datetime.now(UTC)
        facts = await ask_backend(
            SLACK_MESSAGE_FACTS,
            SlackMessageFactsRequest(**message.model_dump()),
            msg_id=f"facts_{event.delivery_id}",
        )
        facts_ended = datetime.now(UTC)
        decided = _decide(message, facts, parsed, bot_user_id, is_message=_is_message(raw))
        if (
            decided is not BACKEND
            and facts.channel == "ok"
            and facts.automation_channel
            and _is_message(raw)
            and message.subtype in {"", "bot_message", "file_share"}
            and (not message.reply_thread_ts or message.reply_thread_ts == message.message_ts)
            and bool(message.user_id or message.bot_id)
            and not (bot_user_id and message.user_id == bot_user_id)
            and message.bot_app_id != message.app_id
        ):
            try:
                await ask_backend(
                    ACT_ON_SLACK_MESSAGE,
                    ActOnSlackMessage(
                        team_id=message.team_id,
                        app_id=message.app_id,
                        delivery_id=event.delivery_id,
                        event=raw,
                        automation_only=True,
                    ),
                    msg_id=f"automation_{event.delivery_id}",
                )
            except Exception:
                logger.exception(
                    "Slack automation delivery failed", extra={"delivery_id": event.delivery_id}
                )
        if isinstance(decided, str):
            return reply(decided)
        if decided is BACKEND:
            # Not this channel's to start: the backend answers it, and hears it only from
            # here once Slack's Events URL points at Trigger Server.
            await ask_backend(
                ACT_ON_SLACK_MESSAGE,
                ActOnSlackMessage(
                    team_id=message.team_id,
                    app_id=message.app_id,
                    delivery_id=event.delivery_id,
                    event=raw,
                ),
                msg_id=f"msg_{event.delivery_id}",
            )
            return None
        if decided is None:
            return None
        kind, turn = decided
        if bot_id and facts.bot_trigger_mode == "true" and not message.explicit_mention:
            card = slack_prompt.card_text(raw)
            text = "\n".join(part for part in (event.text.strip(), card) if part)
            message.text = turn.text = text
            parsed = ParsedSlackMessage.parse(text, bot_user_id, bot_username)
        # Only a message that starts a turn is traced, so the channel's chatter isn't.
        send = SlackSendTrace.open(
            thread_id=str(thread.id),
            channel_id=message.channel_id,
            message_ts=message.message_ts,
            text=text,
            received_at=received_at,
            facts=(facts_began, facts_ended),
            project=facts.send_trace_project,
        )
        try:
            if kind != "turn":
                with send.step("start_slack_turn"):
                    start = await ask_backend(
                        START_SLACK_TURN, turn, msg_id=f"msg_{event.delivery_id}"
                    )
                if start.declined is not None:
                    send.no_run(f"declined: {start.declined.reason}")
                    return reply(decline_text(start.declined))
                with send.step("branch_seed"):
                    seed = await _branch_seed(start, thread)
                return _handed(send, start, thread, seed)
            return await _start_turn(
                event,
                thread,
                message,
                facts,
                parsed,
                turn,
                (bot_user_id, bot_username),
                send,
                early,
            )
        except Exception as exc:
            send.no_run("failed", error=f"{type(exc).__name__}: {exc}")
            logger.exception(
                "Slack turn failed to start",
                extra={
                    "slack_delivery_id": event.delivery_id,
                    "slack_channel_id": message.channel_id,
                    "slack_message_ts": message.message_ts,
                },
            )
            # A person can retry; a bot's post can't, and the note would be noise under it.
            return None if message.bot_id or not message.user_id else reply(TURN_FAILED)
        except BaseException as exc:
            send.no_run("failed", error=f"{type(exc).__name__}: {exc}")
            raise
    finally:
        early.discard()


def _handed(
    send: SlackSendTrace,
    start: SlackTurnStart,
    thread: SlackChannelThread,
    seed: Mapping[str, JsonValue] | None = None,
) -> ChannelRunResult | None:
    """The run the backend built, as the channel starts it, carrying the message's trace."""
    if start.run is not None:
        send.started(start.run, thread_id=str(start.thread_id or thread.id))
    else:
        send.no_run("no run")
    return run_result(start, seed)


def _attachments(value: object) -> list[dict[str, JsonValue]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _is_message(raw: Mapping[str, object]) -> bool:
    return raw.get("type") == "message"


def _decide(
    message: SlackMessage,
    facts: SlackMessageFacts,
    parsed: ParsedSlackMessage,
    bot_user_id: str,
    *,
    is_message: bool,
) -> str | tuple[Kind, StartSlackTurn] | _Backend | None:
    """What a message starts, as the backend's ``/webhooks/slack`` decides it: ``None``
    for nothing, a reply's text, :data:`BACKEND` for one the backend answers itself, or
    the turn's kind and the call that starts it."""
    explicit = message.explicit_mention
    if message.bot_app_id == message.app_id or (bot_user_id and message.user_id == bot_user_id):
        return None
    if facts.channel != "ok":
        # A person's mention in a channel with external participants hears why.
        refused = (
            facts.channel == "external" and explicit and not (message.subtype or message.bot_id)
        )
        return EXTERNAL_CHANNEL if refused and message.user_id else None

    bot = bool(message.bot_id or message.subtype == "bot_message")
    if bot and not (
        message.bot_id
        and facts.allowed_bot
        and facts.bot_trigger_mode != "false"
        and (
            explicit
            or (
                facts.bot_trigger_mode == "true"
                and facts.listening_channel
                and not facts.dm
                and (not message.reply_thread_ts or message.reply_thread_ts == message.message_ts)
            )
        )
        and message.subtype in {"", "bot_message"}
        and message.bot_app_id != message.app_id
    ):
        return None
    if not (message.user_id or bot) or (bot_user_id and message.user_id == bot_user_id):
        return None
    dm = facts.dm
    # A person's post linking a pull request, though not for the agent: the backend
    # watches it, reacting as the pull request is merged or fails, and may offer a review.
    unaddressed = (
        BACKEND
        if is_message
        and not (bot or dm or explicit)
        and message.subtype in _REQUEST_SUBTYPES
        and not (bot_user_id and f"<@{bot_user_id}>" in message.text)
        and any(link in message.text for link in _PULL_REQUEST_LINKS)
        else None
    )
    listening_channel = facts.listening_channel and not dm
    listening = listening_channel and is_message and not explicit
    leading = _LEADING_MENTION.match(message.text)
    if not dm and not bot and not explicit and leading and leading[1] != bot_user_id:
        # Addressed to another person; tagging the agent anywhere still asks it.
        return unaddressed
    direct_message = dm and bool(message.user_id)
    if not (
        explicit
        or (listening and message.subtype in _REQUEST_SUBTYPES)
        or (bot and facts.allowed_bot)
        or direct_message
        or facts.solo_followup
    ):
        return unaddressed
    breakout = Breakout.of(parsed)
    kind = _kind(message, facts, parsed, breakout, dm=dm, bot=bot)
    if kind is None or kind is BACKEND:
        return kind
    performance_command = parsed.performance_model and not facts.concierge and not bot
    turn = StartSlackTurn(
        **message.model_dump(),
        kind=kind,
        concierge=facts.concierge,
        listening_channel=listening_channel,
        treat_all_messages_as_mentions=direct_message or listening or facts.solo_followup,
        performance_command=performance_command,
        move_channel_id=breakout.channel_id if kind == "move" else "",
    )
    return kind, turn


def _kind(
    message: SlackMessage,
    facts: SlackMessageFacts,
    parsed: ParsedSlackMessage,
    breakout: Breakout,
    *,
    dm: bool,
    bot: bool,
) -> Kind | _Backend | None:
    """Which kind of turn a message addressed to Open SWE starts, :data:`BACKEND` when
    the backend answers it, as for a conversation it holds, or ``None`` for nothing."""
    started = message.subtype in _STARTED_SUBTYPES or (bot and message.subtype == "bot_message")
    command = message.explicit_mention and not (dm or bot) and started
    if command and parsed.action is SlackAction.BY_THE_WAY:
        return "by_the_way"
    if command and parsed.action is SlackAction.BREAKOUT_WEB and breakout.instruction:
        return "web"
    if command and parsed.action is SlackAction.BREAKOUT:
        if breakout.instruction or (breakout.channel and not breakout.channel_id):
            # A new thread, or one naming no channel Slack knows, which the breakout says.
            return "breakout"
        if facts.conversation == "mda" and not facts.concierge:
            return "move"
        return BACKEND
    if facts.conversation == "backend":
        return BACKEND
    if not started:
        # A kind of message this channel never starts: the backend answers it, except
        # in a conversation the channel holds, where nothing does.
        return None if facts.conversation == "mda" else BACKEND
    if facts.conversation == "new" and parsed.action in {
        SlackAction.BREAKOUT,
        SlackAction.BREAKOUT_WEB,
    }:
        return BACKEND
    return "turn"


async def _start_turn(
    event: SlackMessageEvent,
    thread: SlackChannelThread,
    message: SlackMessage,
    facts: SlackMessageFacts,
    parsed: ParsedSlackMessage,
    turn: StartSlackTurn,
    bot: tuple[str, str],
    send: SlackSendTrace,
    early: SlackThreadPrefetch,
) -> ChannelRunResult | ChannelReplyResult | None:
    """Read the Slack thread, ask the backend for the turn, and build its prompt."""
    bot_user_id, bot_username = bot
    root_ts = CONCIERGE_TS if facts.concierge else message.thread_ts
    context_ts = message.reply_thread_ts or root_ts
    with send.step("read_slack_thread"):
        # What the conversation's thread holds. A concierge DM's runs go on another thread,
        # whose state the handler can't read.
        state_read = True
        if facts.concierge:
            history, state = await early.history(message.channel_id, context_ts), None
        else:
            history, (state, state_read) = await asyncio.gather(
                early.history(message.channel_id, context_ts), _conversation_state(thread)
            )
        current = next(
            (item for item in history if str(item.get("ts")) == message.message_ts), None
        )
        if current is None:
            history.append(
                {
                    "ts": message.message_ts,
                    "text": message.text,
                    "user": message.user_id,
                    "attachments": message.attachments,
                    "files": event.payload.get("files", []),
                    **(
                        {"bot_id": message.bot_id, "bot_profile": {"name": facts.bot_name}}
                        if message.bot_id
                        else {}
                    ),
                }
            )
        else:
            if message.attachments and not current.get("attachments"):
                current["attachments"] = message.attachments
            if not current.get("files"):
                current["files"] = event.payload.get("files", [])
        await slack_prompt.await_link_unfurls(
            message.channel_id,
            context_ts,
            current if current is not None else history[-1],
        )
        context, _ = slack_prompt.select_context_messages(
            history,
            message.message_ts,
            bot_user_id,
            bot_username,
            treat_all_messages_as_mentions=turn.treat_all_messages_as_mentions,
            held_timestamps=None if facts.concierge or not state_read else _held_timestamps(state),
        )
        context_user_ids = [user for item in context if (user := _text(item.get("user")))]
        texts = [
            message.text,
            slack_prompt.format_messages_for_prompt(
                context + context, {}, bot_user_id, bot_username
            ),
        ]
        names = await slack_prompt.user_names(
            [
                *context_user_ids,
                *(m for text in texts for m in slack_prompt.mentioned_user_ids(text)),
            ]
        )
        channel_names = await slack_prompt.public_channel_names(
            [m for text in texts for m in slack_prompt.mentioned_channel_ids(text)]
        )
        links_section, link_images = await slack_prompt.resolved_links(
            context, names, channel_id=message.channel_id
        )
        image_urls = slack_prompt.image_urls(context, link_images)
    source = dict(current or {})
    source.update({key: event.payload[key] for key in ("blocks", "text") if key in event.payload})
    source.setdefault("text", event.text)
    source.setdefault("bot_id", message.bot_id)
    source.setdefault("attachments", message.attachments)
    if source.get("blocks") or source.get("attachments"):
        parsed = ParsedSlackMessage.parse(SlackContent.message(source), bot_user_id, bot_username)
    performance = turn.performance_command
    turn.clean_text = _clean_text(parsed, bot, names, channel_names, performance=performance)
    turn.context_user_ids = context_user_ids
    turn.participant_user_ids = sorted(slack_prompt.participant_ids(context))
    turn.has_images = bool(image_urls)
    # A reply under the agent's review request card is about its pull request; a
    # concierge DM's Slack thread holds no card.
    turn.review_card = (
        message.message_ts != root_ts
        and not (facts.concierge and message.reply_thread_ts)
        and any(
            slack_prompt.is_own_message(item, bot_user_id)
            and _text(item.get("text")).startswith(_REVIEW_CARD_PREFIXES)
            for item in history
        )
    )
    with send.step("start_slack_turn"):
        start = await ask_backend(START_SLACK_TURN, turn, msg_id=f"msg_{event.delivery_id}")
    if start.declined is not None:
        send.no_run(f"declined: {start.declined.reason}")
        return reply(decline_text(start.declined))
    if start.run is None or start.prompt is None:
        send.no_run("no run")
        return None
    if message.user_id and not (message.bot_id or message.bot_app_id):
        await SlackChoiceMessage.expire(
            history,
            channel_id=message.channel_id,
            bot_user_id=bot_user_id,
            before=message.message_ts,
            concierge=facts.concierge,
            context_ts=context_ts,
        )
    with send.step("build_prompt"):
        prompt = start.prompt
        if prompt.sender_name and message.user_id not in names:
            names[message.user_id] = prompt.sender_name
        if prompt.promptable_user_ids is not None:
            # A private thread's prompt quotes, links and shows only what its people wrote, and
            # Robin's notices.
            allowed = set(prompt.promptable_user_ids)
            quoted = SlackNotice.private_thread_messages(
                context, lambda item: _text(item.get("user")) in allowed, bot_user_id=bot_user_id
            )
            if len(quoted) != len(context):
                context = quoted
                links_section, link_images = await slack_prompt.resolved_links(
                    context, names, channel_id=message.channel_id
                )
                image_urls = slack_prompt.image_urls(context, link_images)
        images = await slack_prompt.image_blocks(image_urls)
        # The model has what earlier runs on this thread handed it; a concierge DM's runs go
        # on another thread, whose state the handler can't read, so its context may repeat.
        if start.thread_id not in {None, thread.id}:
            state = None
        elif facts.concierge:
            state, _ = await _conversation_state(thread)
        visible, dispatched = slack_prompt.dispatched_context(state)
        described = {message.user_id} if prompt.first_turn else set(prompt.person_ids)
        run_input = slack_prompt.build_input(
            context,
            names,
            prompt.logins,
            person_ids_by_user_id=prompt.person_ids,
            channel_names_by_id=channel_names,
            channel=cast(ChannelIdentity, prompt.channel),
            bot_user_id=bot_user_id,
            event_ts=message.message_ts,
            source_message_ts=message.message_ts,
            message_origin=SlackMessageOrigin(
                channel_id=message.channel_id,
                thread_ts=root_ts,
                message_ts=message.message_ts,
                user_id=message.user_id,
                reply_thread_ts=message.reply_thread_ts,
            )
            if message.user_id and not message.bot_id
            else None,
            trigger_user_id=message.user_id,
            request_text=turn.clean_text,
            request_blocks=[
                cast(dict[str, Any], create_text_block(turn.clean_text)),
                *cast(list[dict[str, Any]], images),
            ],
            turn_context=slack_prompt.thread_turn_context(
                request="\n\n".join(prompt.turn_sections),
                resolved_links=links_section,
                channel_prompt=prompt.channel_prompt,
            ),
            constant_context=slack_prompt.thread_constant_context(
                concierge=facts.concierge,
            ),
            dispatched_timestamps=dispatched,
            run_described_person_ids={
                person for slack_id in described if (person := prompt.person_ids.get(slack_id))
            },
            visible_context_hashes=visible,
            trigger_system=slack_prompt.bot_system_identity(message.bot_id, facts.bot_name)
            if message.bot_id
            else None,
            explicit_mention=message.explicit_mention
            or slack_prompt.mentions_open_swe(message.text, bot_user_id, bot_username),
            bot_username=bot_username,
        )
        start.run.input = cast(dict[str, JsonValue], dict(run_input))
    return _handed(send, start, thread)


async def start_edit(
    event: SlackActivityEvent, thread: SlackChannelThread
) -> ChannelRunResult | ChannelReplyResult | None:
    """What a person's edit of a message the conversation holds starts: the backend
    gives the agent the correction, as a note for its run in progress or as a turn.

    Only the author's edit of its text counts: an unfurl adds attachments alone, and
    a bot's edits are its own. The thread must hold the message, so an edit of one the
    agent never got starts nothing; a concierge DM's runs go on another thread, whose
    state the handler can't read, so its edits start nothing.
    """
    raw = event.payload
    edited, previous = raw.get("message"), raw.get("previous_message")
    if not (isinstance(edited, Mapping) and isinstance(previous, Mapping)):
        return None
    author = _text(edited.get("user"))
    text = SlackContent.message(edited)
    if (
        not author
        or author != _text(previous.get("user"))
        or edited.get("bot_id")
        or SlackContent.body(edited) == SlackContent.body(previous)
    ):
        return None
    _, held = slack_prompt.dispatched_context(await thread.get_state())
    if event.message_ts not in held:
        return None
    key = thread.source_thread_key.split(":")
    if len(key) < 4:
        return None
    turn = StartSlackTurn(
        thread_id=thread.id,
        app_id=key[2],
        team_id=key[3],
        channel_id=event.channel_id,
        channel_type=_text(raw.get("channel_type")),
        message_ts=event.message_ts,
        event_ts=_text(raw.get("event_ts")) or _text(raw.get("ts")),
        thread_ts=event.thread_ts,
        reply_thread_ts=_text(edited.get("thread_ts")),
        user_id=author,
        text=text,
        attachments=_attachments(edited.get("attachments")),
        kind="edit",
    )
    start = await ask_backend(START_SLACK_TURN, turn, msg_id=f"msg_{event.delivery_id}")
    if start.declined is not None:
        return reply(decline_text(start.declined))
    return run_result(start)


async def _conversation_state(thread: SlackChannelThread) -> tuple[Any, bool]:
    """The conversation thread's state, and whether it could be read.

    One that can't be read doesn't hold the turn back: its context is chosen as for a
    thread that records no Slack timestamps, and the prompt may repeat what earlier runs
    saw.
    """
    try:
        return await thread.get_state(), True
    except Exception as error:  # noqa: BLE001 - the message is still answered
        logger.warning(
            "Could not read the conversation a Slack turn continues (%s)",
            type(error).__name__,
        )
        return None, False


def _held_timestamps(state: Any) -> set[str] | None:
    """The Slack messages the conversation's thread holds: none for a thread no run started
    on, and ``None`` for one that records no Slack timestamps, which predates them."""
    if state is None:
        return set()
    _, held = slack_prompt.dispatched_context(state)
    return held or None


def _clean_text(
    parsed: ParsedSlackMessage,
    bot: tuple[str, str],
    names: dict[str, str],
    channel_names: dict[str, str],
    *,
    performance: bool,
) -> str:
    """The request as the prompt has it: options taken out, mentions named."""
    bot_user_id, bot_username = bot
    text = (
        slack_prompt.replace_bot_mention_with_username(
            parsed.without(performance_model=performance),
            bot_user_id,
            bot_username,
        ).strip()
        or "(no text in mention)"
    )
    return slack_prompt.label_mentions(text, names, channel_names)


async def _branch_seed(
    start: SlackTurnStart, thread: SlackChannelThread
) -> Mapping[str, JsonValue] | None:
    """What a branch's new thread starts with: the state values of the conversation's
    thread, which the handler reads as the conversation's runs do; ``None`` for no branch,
    or a thread no run started on yet.

    The backend's prompt left out the Slack messages that thread holds. One that can't be
    read starts the branch without them, so the question is still answered.
    """
    if start.run is None or not start.branches_conversation:
        return None
    try:
        state = await thread.get_state()
    except Exception as error:  # noqa: BLE001 - the branch is still answered
        logger.warning(
            "Could not read the conversation a Slack branch starts with (%s)",
            type(error).__name__,
        )
        return None
    values = state["values"] if state is not None else None
    # Agent Server's state, as JSON.
    return cast(Mapping[str, JsonValue], values) if isinstance(values, Mapping) and values else None


def run_result(
    start: SlackTurnStart, seed: Mapping[str, JsonValue] | None = None
) -> ChannelRunResult | None:
    """The run the backend built, as the channel starts it, or ``None``.

    ``seed`` is what a branch's new thread starts with: the run's input follows its
    messages.
    """
    run = start.run
    if run is None:
        return None
    run_input: dict[str, Any] = dict(run.input)
    if seed:
        held = seed.get("messages")
        added = run_input.get("messages")
        run_input = {
            **seed,
            **run_input,
            "messages": [
                *(held if isinstance(held, list) else []),
                *(added if isinstance(added, list) else []),
            ],
        }
    started: ChannelRun = {
        "stream": {"stream_mode": list(SERVER_STREAM_MODES)},
        "input": run_input,
        "context": run.context,
        "metadata": run.metadata,
        "multitask_strategy": "interrupt" if start.interrupts else "enqueue",
    }
    if run.webhook:
        started["webhook"] = run.webhook
    if start.thread_id is not None:
        # The agent answers with its own Slack tools, so the run posts nothing (no ``auto_post``).
        started["thread"] = {"mode": "persistent", "id": str(start.thread_id)}
        if start.slack_thread is not None:
            # Its status, Stop and file uploads go to that Slack thread.
            started["conversation"] = SlackChannelAddress(
                conversation_id=start.slack_thread.channel_id,
                thread_ts=start.slack_thread.thread_ts,
            )
    # A list carries the run's options; a dict alone would be the run's state.
    return [started]
