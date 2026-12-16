from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock

import pytest
from runtime_api.slack import SlackNotice

from openswe.slack import breakout, breakout_destination, breakout_links
from openswe.slack.channels import ChannelLookupUnavailable, SlackChannel
from openswe.slack.parsed_message import ParsedSlackMessage
from openswe.slack.request import SlackRequest
from openswe.users import User
from openswe.users.models import UserIdentity
from openswe.utils.jev import JevUnavailable

Command = breakout.BreakoutCommand


def _channel(channel_id: str, *, private: bool) -> SlackChannel | None:
    return SlackChannel.from_payload(
        {
            "id": channel_id,
            "name": channel_id.lower(),
            "is_channel": True,
            "is_private": private,
            "is_ext_shared": False,
            "is_pending_ext_shared": False,
        }
    )


@pytest.fixture(autouse=True)
def public_channels(monkeypatch, langsmith_users):
    alice = langsmith_users.add("alice")
    alice.identities.append(UserIdentity(provider="slack", external_id="U_ALICE"))
    monkeypatch.setattr(breakout.common, "account_link_reason", AsyncMock(return_value=None))
    load = AsyncMock(side_effect=lambda channel_id, **_: _channel(channel_id, private=False))
    monkeypatch.setattr(SlackChannel, "load", load)
    monkeypatch.setattr(
        breakout_destination.INTEGRATIONS, "channel_prompt", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(breakout.common, "thread_exists", AsyncMock(return_value=False))
    monkeypatch.setattr(User, "login_for_slack", AsyncMock(return_value="alice"))
    return load


def _request() -> SlackRequest:
    return SlackRequest(
        channel_id="C1",
        thread_ts="100.0",
        event_ts="105.0",
        original_message_ts="105.0",
        user_id="U_ALICE",
        text="<@U0BOT> /breakout fix it",
        bot_user_id="U0BOT",
        thread_id="old-thread",
    )


def _patch_slack(monkeypatch) -> SimpleNamespace:
    posted = SimpleNamespace(
        notifications=AsyncMock(),
        ephemeral=AsyncMock(),
        source_line=AsyncMock(return_value="<https://slack/p105|(source)>"),
    )
    monkeypatch.setattr(breakout, "source_thread_line", posted.source_line)
    monkeypatch.setattr(breakout, "mark_broken_out", posted.notifications)
    monkeypatch.setattr(breakout, "post_slack_ephemeral_message", posted.ephemeral)
    return posted


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("<@U0BOT> /breakout fix it", Command("fix it")),
        ("<@U0BOT> /breakout in <#C2> fix it", Command("fix it", "<#C2>", "C2")),
        ("<@U0BOT> /breakout <#C2>, fix it", Command("fix it", "<#C2>,", "C2")),
        ("<@U0BOT> /breakout in <#C2>", Command("", "<#C2>", "C2")),
        ("<@U0BOT> /breakout in #target fix it", Command("fix it", "#target")),
        ("<@U0BOT> /breakout in the parser", Command("in the parser")),
        ("<@U0BOT> /breakout to <#C2|target> fix it", Command("fix it", "<#C2|target>", "C2")),
        ("<@U0BOT> /breakout to the parser", Command("to the parser")),
        ("<@U0BOT> /breakout into <#C2>", Command("", "<#C2>", "C2")),
        (
            "details <@U0BOT> /breakout <#C2|target> fix it",
            Command("fix it", "<#C2|target>", "C2", "details"),
        ),
        ("details <@U0BOT> /breakout", Command("", prior_text="details")),
        (
            "<@U0BOT> /WORKSPACE:Infra /breakout fix it",
            Command("<@U0BOT> /WORKSPACE:Infra /breakout fix it"),
        ),
        ("<@U0BOT> /breakout:web <#C2> why", Command("<#C2> why")),
        (
            "<@U0BOT> /breakout fix workspace:infra bug",
            Command("fix workspace:infra bug"),
        ),
    ],
)
def test_breakout_command_from_message(text, expected):
    assert Command.from_message(ParsedSlackMessage.parse(text, "U0BOT")) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("explicit", "expected", "without_thread", "private_channel", "configured"),
    [
        ("", "C1", False, False, False),
        ("C3", "C3", False, False, False),
        ("", "C1", True, False, False),
        ("", "C1", False, True, False),
        ("C1", "C1", False, True, False),
        ("", "C2", False, False, True),
        ("C3", "C3", False, False, True),
    ],
)
async def test_breakout_with_text_starts_new_thread_with_old_transcript(
    monkeypatch, explicit, expected, without_thread, private_channel, configured, public_channels
):
    if configured:
        monkeypatch.setattr(
            breakout_destination.INTEGRATIONS,
            "channel_prompt",
            AsyncMock(return_value="Breakouts from #ask go to #work unless explicitly overridden."),
        )
        monkeypatch.setattr(
            breakout_destination, "JEV", SimpleNamespace(choose_one=AsyncMock(return_value="#work"))
        )
        monkeypatch.setattr(
            SlackChannel, "resolve", AsyncMock(return_value=_channel("C2", private=False))
        )
    public_channels.side_effect = lambda channel_id, **_: _channel(
        channel_id, private=private_channel
    )
    posted = _patch_slack(monkeypatch)
    root = AsyncMock(return_value="200.0")
    monkeypatch.setattr(breakout, "post_slack_top_level_message_with_ts", root)
    monkeypatch.setattr(breakout, "langgraph_client", lambda: object())
    monkeypatch.setattr(
        breakout,
        "dashboard_thread_url",
        lambda thread_id: f"https://dashboard.example/agents/{thread_id}",
    )
    update = AsyncMock(return_value=None)
    monkeypatch.setattr(breakout, "update_slack_message", update)
    monkeypatch.setattr(
        breakout.common, "resolve_slack_thread_id", AsyncMock(return_value="new-thread")
    )
    mention = AsyncMock()
    monkeypatch.setattr(breakout.service, "process_slack_mention", mention)

    request = _request()
    command = Command("fix it", channel_id=explicit, options="/model:perf")
    if without_thread:
        request = request.model_copy(update={"thread_id": None})
        command = Command("fix it", channel_id=explicit)
    monkeypatch.setattr(breakout.common, "get_slack_repo_config", AsyncMock(return_value=None))
    await breakout.process_slack_breakout(request, command, None)

    assert mention.await_args is not None
    assert root.await_args is not None
    assert root.await_args.args[0] == expected
    assert root.await_args.args[1] == (
        "`/breakout`: fix it · <https://slack/p105|(source)> · <@U_ALICE>"
    )
    update.assert_awaited_once_with(
        expected,
        "200.0",
        "`/breakout`: fix it · <https://slack/p105|(source)> · <@U_ALICE> "
        "<https://dashboard.example/agents/new-thread|Open in Robin>",
        blocks=ANY,
        unfurl_links=False,
        unfurl_media=False,
    )
    assert root.await_args.kwargs["blocks"] == [
        {"type": "section", "text": {"type": "mrkdwn", "text": root.await_args.args[1]}}
    ]
    assert update.await_args.kwargs["blocks"] == [
        {"type": "section", "text": {"type": "mrkdwn", "text": root.await_args.args[1]}},
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": "<https://dashboard.example/agents/new-thread|Open in Robin>",
                }
            ],
        },
    ]
    posted.source_line.assert_awaited_once_with("C1", "105.0")
    posted.notifications.assert_awaited_once_with("C1", "100.0", expected, "200.0")
    sent = mention.await_args.args[0]
    assert (sent.thread_ts, sent.thread_id, sent.text, sent.context_thread_ts) == (
        "200.0",
        "new-thread",
        command.thread_text,
        "100.0",
    )
    assert sent.breakout_root_suffix == " · <https://slack/p105|(source)> · <@U_ALICE>"
    posted.ephemeral.assert_not_awaited()


@pytest.mark.parametrize(
    ("choice", "confidence", "private", "exists", "target"),
    [
        ("<#C2|work>", 1.0, False, True, "C2"),
        ("source", 1.0, False, True, "C1"),
        ("<#C2|work>", 0.55, False, True, None),
        (JevUnavailable("missing_credentials"), 1.0, False, True, "C1"),
        (JevUnavailable("classifier_auth_failure"), 1.0, False, True, "C1"),
        (JevUnavailable("classifier_error"), 1.0, False, True, "C1"),
        ("#not-configured", 1.0, False, True, None),
        ("C0123456789", 1.0, False, True, "C2"),
        ("<#C2|work>", 1.0, False, ChannelLookupUnavailable(17), None),
        ("<#C2|work>", 1.0, False, False, None),
        ("<#C2|work>", 1.0, True, True, None),
    ],
)
@pytest.mark.parametrize("instruction", ["", "fix it"])
async def test_configured_breakout_routes_only_to_a_verified_destination(
    monkeypatch, public_channels, choice, confidence, private, exists, target, instruction
):
    posted = _patch_slack(monkeypatch)
    monkeypatch.setattr(
        breakout_destination.INTEGRATIONS,
        "channel_prompt",
        AsyncMock(
            return_value="Send breakouts to C0123456789."
            if choice == "C0123456789"
            else "Breakouts from #ask go to <#C2|work>."
        ),
    )
    monkeypatch.setattr(
        type(breakout_destination.JEV),
        "ask",
        AsyncMock(
            return_value=SimpleNamespace(
                choices={
                    "breakout_destination": SimpleNamespace(choice=choice, confidence=confidence)
                }
            ),
            side_effect=choice if isinstance(choice, JevUnavailable) else None,
        ),
    )
    monkeypatch.setattr(
        SlackChannel,
        "resolve",
        AsyncMock(
            return_value=_channel("C2", private=private) if exists else None,
            side_effect=exists if isinstance(exists, ChannelLookupUnavailable) else None,
        ),
    )
    public_channels.side_effect = lambda channel_id, **_: _channel(
        channel_id, private=private and channel_id == "C2"
    )
    start = AsyncMock()
    move = AsyncMock()
    monkeypatch.setattr(breakout, "_start", start)
    monkeypatch.setattr(breakout, "_move", move)

    await breakout.process_slack_breakout(_request(), Command(instruction), None)

    if target is None:
        start.assert_not_awaited()
        move.assert_not_awaited()
        posted.ephemeral.assert_awaited_once()
        if isinstance(exists, ChannelLookupUnavailable):
            assert "Try again in 17 seconds" in posted.ephemeral.await_args.args[2]
    else:
        action = start if instruction else move
        assert action.await_args.args[2 if instruction else 1] == target
        posted.ephemeral.assert_not_awaited()


@pytest.mark.asyncio
async def test_breakout_after_mention_preserves_preceding_text_as_prior_message(monkeypatch):
    posted = _patch_slack(monkeypatch)
    root = AsyncMock(return_value="200.0")
    monkeypatch.setattr(breakout, "post_slack_top_level_message_with_ts", root)
    monkeypatch.setattr(breakout, "langgraph_client", lambda: object())
    monkeypatch.setattr(
        breakout.common, "resolve_slack_thread_id", AsyncMock(return_value="new-thread")
    )
    mention = AsyncMock()
    monkeypatch.setattr(breakout.service, "process_slack_mention", mention)
    text = "Context for this task.\nMore details <@U0BOT> /breakout fix it"
    command = Command.from_message(ParsedSlackMessage.parse(text, "U0BOT"))

    assert command == Command("fix it", prior_text="Context for this task.\nMore details")
    await breakout.process_slack_breakout(
        _request().model_copy(update={"text": text}), command, None
    )

    assert root.await_args.args[1].startswith("`/breakout`: fix it · ")
    sent = mention.await_args.args[0]
    assert sent.text == "fix it"
    assert sent.prior_message_text == "Context for this task.\nMore details"
    assert sent.context_thread_ts == "100.0"
    posted.notifications.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [True, False])
async def test_web_breakout_notifies_source_thread_only_after_starting(monkeypatch, started):
    posted = _patch_slack(monkeypatch)
    monkeypatch.setattr(
        breakout.service, "process_slack_web_mention", AsyncMock(return_value=started)
    )
    monkeypatch.setattr(
        breakout_links, "dashboard_thread_url", lambda _: "https://dashboard/agents/new"
    )
    reply = AsyncMock()
    monkeypatch.setattr(breakout_links, "post_slack_thread_reply", reply)

    await breakout.process_slack_web(_request(), Command("fix it"), None)

    if started:
        text = "<@U_ALICE> continued in a <https://dashboard/agents/new|private web breakout>."
        reply.assert_awaited_once()
        assert reply.await_args is not None
        args, kwargs = reply.await_args
        assert args == ("C1", "100.0", text)
        assert SlackNotice.marks(kwargs)
    else:
        reply.assert_not_awaited()
    posted.ephemeral.assert_not_awaited()


@pytest.mark.asyncio
async def test_bare_breakout_refuses_private_threads(monkeypatch):
    posted = _patch_slack(monkeypatch)
    client = SimpleNamespace(
        threads=SimpleNamespace(
            get=AsyncMock(
                return_value={"metadata": {"visibility": "private", "owner_login": "alice"}}
            )
        )
    )
    monkeypatch.setattr(breakout, "langgraph_client", lambda: client)
    monkeypatch.setattr(breakout.common, "thread_exists", AsyncMock(return_value=True))
    move = AsyncMock()
    monkeypatch.setattr(breakout, "move_slack_thread", move)

    await breakout.process_slack_breakout(_request(), Command(""), None)

    move.assert_not_awaited()
    posted.notifications.assert_not_awaited()
    posted.ephemeral.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [Command("fix it", "<#G2|secret>", "G2"), Command("", "<#G2|secret>", "G2")],
)
async def test_breakout_never_goes_to_a_private_channel(monkeypatch, public_channels, command):
    posted = _patch_slack(monkeypatch)
    public_channels.side_effect = lambda channel_id, **_: _channel(channel_id, private=True)
    root = AsyncMock()
    monkeypatch.setattr(breakout, "post_slack_top_level_message_with_ts", root)
    move = AsyncMock()
    monkeypatch.setattr(breakout, "move_slack_thread", move)

    await breakout.process_slack_breakout(_request(), command, None)

    root.assert_not_awaited()
    move.assert_not_awaited()
    posted.notifications.assert_not_awaited()
    assert posted.ephemeral.await_args.args[3] == "100.0"


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["", "C1", "C2"])
async def test_breakout_refuses_a_channel_it_cannot_look_up(monkeypatch, public_channels, target):
    posted = _patch_slack(monkeypatch)
    public_channels.side_effect = None
    public_channels.return_value = None
    root = AsyncMock()
    monkeypatch.setattr(breakout, "post_slack_top_level_message_with_ts", root)

    await breakout.process_slack_breakout(_request(), Command("fix it", channel_id=target), None)

    root.assert_not_awaited()
    posted.ephemeral.assert_awaited_once()


@pytest.mark.asyncio
async def test_breakout_never_leaves_a_private_channel(monkeypatch, public_channels):
    posted = _patch_slack(monkeypatch)
    public_channels.side_effect = lambda channel_id, **_: _channel(
        channel_id, private=channel_id == "C1"
    )
    root = AsyncMock()
    monkeypatch.setattr(breakout, "post_slack_top_level_message_with_ts", root)

    await breakout.process_slack_breakout(_request(), Command("fix it", "<#C2>", "C2"), None)

    root.assert_not_awaited()
    posted.notifications.assert_not_awaited()
    assert "public source channel and destination" in posted.ephemeral.await_args.args[2]


@pytest.mark.asyncio
async def test_a_breakout_handed_to_mda_opens_its_thread_then_hands_over_the_first_turn(
    monkeypatch,
):
    posted = _patch_slack(monkeypatch)
    root = AsyncMock(return_value="200.0")
    monkeypatch.setattr(breakout, "post_slack_top_level_message_with_ts", root)
    monkeypatch.setattr(breakout, "langgraph_client", lambda: object())
    monkeypatch.setattr(breakout, "dashboard_thread_url", lambda _thread_id: "")
    monkeypatch.setattr(breakout.common, "get_slack_repo_config", AsyncMock(return_value=None))
    resolve = AsyncMock(return_value="new-thread")
    monkeypatch.setattr(breakout.common, "resolve_slack_thread_id", resolve)
    bind = AsyncMock()
    monkeypatch.setattr(breakout, "bind_slack_thread_id", bind)
    claim = AsyncMock()
    monkeypatch.setattr(breakout.mda_forwarding, "claim_side", claim)
    monkeypatch.setattr(breakout.service, "slack_login", AsyncMock(return_value="alice"))
    mention = AsyncMock()
    monkeypatch.setattr(breakout.service, "process_slack_mention", mention)
    hand_to_mda = AsyncMock()

    await breakout.process_slack_breakout(
        _request(), Command("fix it"), None, hand_to_mda=hand_to_mda
    )

    side = breakout.mda_forwarding.side_thread_id("C1", "105.0")
    # The new Slack thread joins the command's own thread, which MDA's channel runs.
    bind.assert_awaited_once_with("C1", "200.0", side)
    claim.assert_awaited_once_with(side, owner_login="alice")
    resolve.assert_not_awaited()
    mention.assert_not_awaited()
    [opening, repo] = hand_to_mda.await_args.args
    assert repo is None
    assert (opening.channel_id, opening.thread_ts, opening.thread_id, opening.text) == (
        "C1",
        "200.0",
        side,
        "fix it",
    )
    assert (opening.context_channel_id, opening.context_thread_ts) == ("C1", "100.0")
    posted.notifications.assert_awaited_once_with("C1", "100.0", "C1", "200.0")


@pytest.mark.asyncio
async def test_moving_a_thread_stays_on_the_backend_even_with_mda(monkeypatch):
    _patch_slack(monkeypatch)
    move = AsyncMock()
    monkeypatch.setattr(breakout, "_move", move)
    hand_to_mda = AsyncMock()

    await breakout.process_slack_breakout(_request(), Command(""), None, hand_to_mda=hand_to_mda)

    move.assert_awaited_once()
    hand_to_mda.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_breakout_handed_to_mda_branches_off_the_conversations_thread(
    monkeypatch,
):
    _patch_slack(monkeypatch)
    monkeypatch.setattr(
        breakout, "post_slack_top_level_message_with_ts", AsyncMock(return_value="200.0")
    )
    monkeypatch.setattr(breakout, "dashboard_thread_url", lambda _thread_id: "")
    monkeypatch.setattr(breakout.common, "get_slack_repo_config", AsyncMock(return_value=None))
    bind = AsyncMock()
    monkeypatch.setattr(breakout, "bind_slack_thread_id", bind)
    claim = AsyncMock()
    monkeypatch.setattr(breakout.mda_forwarding, "claim_side", claim)
    monkeypatch.setattr(breakout.service, "slack_login", AsyncMock(return_value="alice"))
    hand_to_mda = AsyncMock()

    await breakout.process_slack_breakout(
        _request(), Command("fix it"), None, hand_to_mda=hand_to_mda, branches=True
    )

    # A new thread of the channel's, as the requester's, which starts with what the
    # conversation's thread holds: MDA's channel seeds it from there.
    side = breakout.mda_forwarding.side_thread_id("C1", "105.0")
    bind.assert_awaited_once_with("C1", "200.0", side)
    claim.assert_awaited_once_with(side, owner_login="alice")
    [opening, _repo] = hand_to_mda.await_args.args
    assert (opening.thread_id, opening.held_thread_id) == (side, "old-thread")
    # Its first turn still reads the Slack thread, for what the agent never got there.
    assert (opening.context_channel_id, opening.context_thread_ts) == ("C1", "100.0")


@pytest.mark.asyncio
async def test_a_breakout_that_opens_nothing_tells_whoever_asked_for_the_reason(monkeypatch):
    posted = _patch_slack(monkeypatch)
    told: list[str] = []

    async def tell(_request: SlackRequest, text: str) -> None:
        told.append(text)

    await breakout.process_slack_breakout(
        _request(), Command("fix it", "#nowhere"), None, hand_to_mda=AsyncMock(), tell=tell
    )

    # MDA's Slack channel replies in the thread with it, instead of a private notice.
    assert told == [
        "`#nowhere` is not a Slack channel. Pick one from Slack's autocomplete: "
        "`/breakout #channel`."
    ]
    posted.ephemeral.assert_not_awaited()
