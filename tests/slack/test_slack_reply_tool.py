import importlib
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    ToolMessage,
    message_to_dict,
    messages_from_dict,
    messages_to_dict,
)
from runtime_api.loop import ReplyOnBehalf
from runtime_api.model_errors import MODEL_FAILURE_REPLY_KEY
from runtime_api.tool_messages import MessageView

from openswe.agent_api import run_calls
from openswe.agent_api.connections import SENDER_USER_KEY
from openswe.dashboard.langsmith_oauth import LangSmithModelAccess
from openswe.input_messages import input_message_timestamps
from openswe.schedules import delivery
from openswe.schedules import store as schedules
from openswe.slack import orphan
from openswe.slack.client import SLACK_DETACHED_AT_KEY
from openswe.slack.http import SlackRequestError
from openswe.slack.records import SlackThread
from openswe.users.models import User, UserIdentity
from openswe.utils.run_usage import summarize_run_usage

slack_reply_tool = importlib.import_module("openswe.slack.tools.reply")


@pytest.fixture(autouse=True)
def _patch_slack_side_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def mutation_lock(*_args: object, **_kwargs: object):
        yield

    monkeypatch.setattr(slack_reply_tool, "slack_thread_mutation_lock", mutation_lock)
    monkeypatch.setattr(slack_reply_tool, "restore_slack_thinking_status", AsyncMock())
    monkeypatch.setattr(slack_reply_tool, "get_slack_permalink", AsyncMock(return_value=None))


def _config() -> dict[str, Any]:
    return {
        "configurable": {
            "slack_thread": {
                "channel_id": "C1",
                "thread_ts": "1.0",
            }
        }
    }


@pytest.mark.parametrize(
    ("origin", "slack_id", "failure_kind", "lookup_error", "tagged"),
    [
        pytest.param("slack", "USENDER", "model_access", None, True, id="slack-sender"),
        pytest.param("slack", "UOTHER", "model_access", None, False, id="different-slack-user"),
        pytest.param("slack", None, "model_access", None, False, id="missing-slack-user"),
        pytest.param(
            "slack", "USENDER", "model_access", TimeoutError, False, id="user-lookup-timeout"
        ),
        pytest.param("dashboard", "USENDER", "model_access", None, False, id="dashboard-followup"),
        pytest.param("slack", "USENDER", None, None, False, id="model-authored"),
    ],
)
async def test_reply_on_behalf_tags_only_the_expired_login_owner(
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
    slack_id: str | None,
    failure_kind: str | None,
    lookup_error: type[Exception] | None,
    tagged: bool,
) -> None:
    person = User(identities=[UserIdentity(provider="slack", external_id="USENDER")])
    monkeypatch.setattr(User, "get", AsyncMock(return_value=person, side_effect=lookup_error))
    post = AsyncMock()
    monkeypatch.setattr(run_calls, "send_slack_reply", post)
    run = run_calls.TokenRun.__new__(run_calls.TokenRun)
    run.config = _config()
    run.config["configurable"].update(origin=origin, source="slack")
    if slack_id is not None:
        run.config["configurable"]["slack_thread"]["triggering_user_id"] = slack_id
    run.config["metadata"] = {SENDER_USER_KEY: str(person.id)}
    monkeypatch.setattr(run, "kind", SimpleNamespace(restore=None), raising=False)

    async def in_run(_name, work):
        return await work()

    monkeypatch.setattr(run, "in_run", in_run)
    text = LangSmithModelAccess.SIGN_IN_AGAIN
    message = AIMessage(content=text, response_metadata={MODEL_FAILURE_REPLY_KEY: failure_kind})
    await run.reply_on_behalf(ReplyOnBehalf(text=text, messages=[message_to_dict(message)]))

    post.assert_awaited_once()
    posted, response_type = post.await_args.args
    assert response_type == "final"
    if tagged:
        assert posted.startswith("<@USENDER>, I couldn't answer")
        assert "sign in to Robin again, then retry" in posted
        assert post.await_args.kwargs["blocks"][0]["text"] == {"type": "mrkdwn", "text": posted}
    else:
        assert posted == text
        assert post.await_args.kwargs["blocks"] is None


@pytest.mark.usefixtures("registry_db")
@pytest.mark.parametrize("mode", ["standard", "breakout", "approval_card"])
async def test_kickoff_stays_until_a_subsequent_reply_posts(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    monkeypatch.setattr(
        slack_reply_tool,
        "get_config",
        lambda: {
            "configurable": {
                "thread_id": "thread-one",
                "source": "slack",
                "slack_kickoff_eligible": True,
                "slack_breakout": mode == "breakout",
                "slack_thread": {"channel_id": "C1", "thread_ts": "1.0"},
            }
        },
    )
    posts = iter(["1.1", SlackRequestError("rate_limited"), "1.2", "1.3"])
    monkeypatch.setattr(slack_reply_tool, "_post_and_store_mapping", AsyncMock(side_effect=posts))
    deleted = AsyncMock()

    @asynccontextmanager
    async def bot():
        yield type("Slack", (), {"chat_delete": deleted})()

    monkeypatch.setattr(slack_reply_tool.SlackClient, "bot", bot)
    if mode == "approval_card":
        from openswe.slack.tools import offer_thread_reply

        monkeypatch.setenv("DASHBOARD_JWT_SECRET", "test-secret")
        monkeypatch.setattr(offer_thread_reply, "get_config", slack_reply_tool.get_config)
        monkeypatch.setattr(
            offer_thread_reply,
            "resolve_thread_actor",
            AsyncMock(return_value=SimpleNamespace(login="reviewer", email=None)),
        )
        monkeypatch.setattr(
            offer_thread_reply.ThreadIdentity,
            "user",
            AsyncMock(
                return_value=User(identities=[UserIdentity(provider="slack", external_id="U1")])
            ),
        )
        metadata = {"source_context": {"slack_thread": {"channel_id": "C2", "thread_ts": "2.0"}}}
        monkeypatch.setattr(
            offer_thread_reply.THREADS,
            "get",
            AsyncMock(return_value=SimpleNamespace(metadata=metadata)),
        )
        monkeypatch.setattr(offer_thread_reply, "assert_thread_postable", AsyncMock())
        monkeypatch.setattr(offer_thread_reply, "get_slack_permalink", AsyncMock(return_value=None))
        assert (await offer_thread_reply.slack_offer_thread_reply("thread-two", "Done"))["success"]
    else:
        assert await slack_reply_tool.slack_reply("Investigating", "progress") == {
            "success": True,
            "message_ts": "1.1",
            "message_url": None,
        }
    assert await slack_reply_tool.slack_reply("Update", "final") == {
        "success": False,
        "error": "rate_limited",
        "slack_error": "rate_limited",
        "message_chars": 6,
        "hint": slack_reply_tool._slack_reply_failure_hint("rate_limited"),
    }
    deleted.assert_not_awaited()
    if mode == "approval_card":
        assert (await slack_reply_tool.slack_reply("Done", "final"))["success"]
        deleted.assert_not_awaited()
        return
    assert await slack_reply_tool.slack_reply("Update", "progress") == {
        "success": True,
        "message_ts": "1.2",
        "message_url": None,
    }
    assert await slack_reply_tool.slack_reply("Done", "final") == {
        "success": True,
        "message_ts": "1.3",
        "message_url": None,
    }
    if mode == "breakout":
        deleted.assert_not_awaited()
    else:
        deleted.assert_awaited_once_with(channel="C1", ts="1.1")


@pytest.mark.usefixtures("registry_db")
async def test_kickoff_delete_failure_does_not_interrupt_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await SlackThread.record_kickoff("C1", "1.0", "1.1")
    monkeypatch.setattr(
        slack_reply_tool,
        "get_config",
        lambda: {
            "configurable": {
                "thread_id": "thread-one",
                "source": "slack",
                "slack_thread": {"channel_id": "C1", "thread_ts": "1.0"},
            }
        },
    )
    monkeypatch.setattr(slack_reply_tool, "_post_and_store_mapping", AsyncMock(return_value="1.2"))

    deleted = AsyncMock(side_effect=[TimeoutError("failed"), None])

    @asynccontextmanager
    async def bot():
        yield type("Slack", (), {"chat_delete": deleted})()

    monkeypatch.setattr(slack_reply_tool.SlackClient, "bot", bot)
    posted = {
        "success": True,
        "message_ts": "1.2",
        "message_url": None,
    }
    assert await slack_reply_tool.slack_reply("Update", "final") == posted
    thread = await SlackThread.find("C1", "1.0")
    assert thread is not None and thread.kickoff_ts == "1.1"
    assert await slack_reply_tool.slack_reply("Another update", "final") == posted
    assert deleted.await_count == 2
    thread = await SlackThread.find("C1", "1.0")
    assert thread is not None and thread.kickoff_recorded and thread.kickoff_ts is None


@pytest.mark.parametrize("recipient", [None, "U2", "W123ABC"])
async def test_slack_reply_preserves_option_recipient(
    monkeypatch: pytest.MonkeyPatch, recipient: str | None
) -> None:
    monkeypatch.setattr(slack_reply_tool, "get_config", _config)
    post = AsyncMock(return_value="2.0")
    monkeypatch.setattr(slack_reply_tool, "_post_and_store_mapping", post)

    result = await slack_reply_tool.slack_reply(
        "<@U2>, choose",
        "final",
        options=["Keep fallback"],
        option_user_id=recipient,
        option_responses={"Keep fallback": "Keep fallback (K7M)"} if recipient else None,
    )

    assert result["success"] is True
    blocks = post.await_args.kwargs["blocks"]
    actions = next(block for block in blocks if block["type"] == "actions")
    [button] = actions["elements"]
    assert button["text"]["text"] == "Keep fallback"
    assert "K7M" not in post.await_args.args[2]
    value = json.loads(button["value"])
    assert value == {
        "type": "open_swe_option",
        **(
            {"response": "Keep fallback (K7M)", "label": "Keep fallback", "user_id": recipient}
            if recipient
            else {"response": "Keep fallback"}
        ),
    }


@pytest.mark.parametrize(
    ("recipient", "options", "blocks"),
    [
        (recipient, ["Yes"], None)
        for recipient in (
            "",
            " ",
            "Ramon",
            "<@U123ABC>",
            " U123ABC",
            "U123ABC ",
            "u123abc",
            "C123ABC",
        )
    ]
    + [("U2", None, None), ("U2", ["Yes"], [])],
)
async def test_scoped_options_reject_inputs_that_cannot_carry_the_recipient(
    monkeypatch: pytest.MonkeyPatch,
    recipient: str,
    options: list[str] | None,
    blocks: list[dict[str, object]] | None,
) -> None:
    post = AsyncMock()
    monkeypatch.setattr(slack_reply_tool, "_post_and_store_mapping", post)

    result = await slack_reply_tool.slack_reply(
        "Choose", "final", options=options, blocks=blocks, option_user_id=recipient
    )

    assert result["success"] is False
    post.assert_not_awaited()


@pytest.mark.parametrize(
    "permalink",
    [None, "https://example.slack.com/archives/C1/p20?thread_ts=1.0&cid=C1"],
)
async def test_slack_reply_holds_mutation_lock_while_posting(
    monkeypatch: pytest.MonkeyPatch,
    permalink: str | None,
) -> None:
    lock_held = False

    @asynccontextmanager
    async def mutation_lock(*_args: object, **_kwargs: object):
        nonlocal lock_held
        lock_held = True
        try:
            yield
        finally:
            lock_held = False

    async def post(*_args: Any, **_kwargs: Any) -> str:
        assert lock_held is True
        return "2.0"

    monkeypatch.setattr(slack_reply_tool, "get_config", _config)
    monkeypatch.setattr(slack_reply_tool, "slack_thread_mutation_lock", mutation_lock)
    monkeypatch.setattr(slack_reply_tool, "_post_and_store_mapping", post)
    lookup = AsyncMock(return_value=permalink)
    monkeypatch.setattr(slack_reply_tool, "get_slack_permalink", lookup)

    assert await slack_reply_tool.slack_reply("hello", "final") == {
        "success": True,
        "message_ts": "2.0",
        "message_url": permalink,
    }
    lookup.assert_awaited_once_with("C1", "2.0")
    assert lock_held is False


async def test_compact_reply_checks_all_seen_timestamps_and_counts_only_the_latest_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    messages = [
        HumanMessage(
            content=[
                {
                    "type": "text",
                    "text": '<input-message timestamp="1.0">large input</input-message>',
                },
                {"type": "image", "base64": "large image"},
            ]
        ),
        ToolMessage(
            content=json.dumps({"human_timestamps": ["2.0"], "formatted": "large thread"}),
            tool_call_id="a",
        ),
        AIMessage(content="earlier", response_metadata={"model": "old"}),
        HumanMessage(content="guidance"),
        AIMessage(
            content="large output",
            response_metadata={"model_id": "current"},
            usage_metadata={"input_tokens": 20, "output_tokens": 2, "total_tokens": 22},
        ),
    ]
    wire = messages_to_dict(
        MessageView.SLACK_REPLY.select(messages, input_timestamps=input_message_timestamps)
    )
    assert "large" not in json.dumps(wire)
    state = {"messages": messages_from_dict(wire)}
    assert summarize_run_usage(state) == summarize_run_usage({"messages": messages})
    seen: set[str] = set()
    monkeypatch.setattr(
        slack_reply_tool.SlackRun, "reply_progress", AsyncMock(return_value=(seen, 0))
    )
    monkeypatch.setattr(slack_reply_tool.SlackRun, "record_reply_conflict", AsyncMock())
    latest = {
        "human_timestamps": ["1.0", "2.0", "3.0"],
        "image_urls": {"2.0": ["old.png"], "3.0": ["new.png"]},
    }
    monkeypatch.setattr(slack_reply_tool, "fetch_and_format_thread", AsyncMock(return_value=latest))
    conflict = await slack_reply_tool._stale_reply_guard(state, "C1", "1.0", "run-1")
    assert seen == {"1.0", "2.0"}
    assert conflict is not None and conflict["image_urls"] == ["new.png"]


@pytest.mark.usefixtures("registry_db")
async def test_freshness_conflicts_survive_offloaded_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    latest = {
        "human_timestamps": ["1.0", "2.0"],
        "formatted": "new request",
        "image_urls": {"1.0": ["seen.png"], "2.0": ["new.png"]},
    }
    monkeypatch.setattr(slack_reply_tool, "fetch_and_format_thread", AsyncMock(return_value=latest))
    messages = [HumanMessage(content='<input-message timestamp="1.0">request</input-message>')]
    conflict = await slack_reply_tool._stale_reply_guard(
        {"messages": messages}, "C1", "1.0", "run-1"
    )
    assert conflict is not None
    assert conflict["formatted"] == "new request"
    assert conflict["image_urls"] == ["new.png"]
    messages.append(
        ToolMessage(content="Result offloaded to /large_tool_results/reply", tool_call_id="a")
    )
    assert (
        await slack_reply_tool._stale_reply_guard({"messages": messages}, "C1", "1.0", "run-1")
        is None
    )
    latest["human_timestamps"] = ["1.0", "2.0", "3.0"]
    assert (
        await slack_reply_tool._stale_reply_guard({"messages": messages}, "C1", "1.0", "run-1")
        is not None
    )
    latest["human_timestamps"] = ["1.0", "2.0", "3.0", "4.0"]
    assert (
        await slack_reply_tool._stale_reply_guard({"messages": messages}, "C1", "1.0", "run-1")
        is None
    )


async def test_freshness_conflict_shows_the_model_images_posted_meanwhile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conflict = {"success": False, "error": "new_slack_messages", "image_urls": ["new.png"]}
    image = {"type": "image", "base64": "aGk=", "mime_type": "image/png"}
    monkeypatch.setattr(slack_reply_tool, "get_config", lambda: {"configurable": {}})
    monkeypatch.setattr(slack_reply_tool, "send_slack_reply", AsyncMock(return_value=conflict))
    monkeypatch.setattr(slack_reply_tool, "fetch_image_block", AsyncMock(return_value=image))

    result = await slack_reply_tool.slack_reply("done", "final", state={"messages": []})

    assert isinstance(result, list)
    assert json.loads(result[0]["text"]) == {"success": False, "error": "new_slack_messages"}
    assert result[1] == image


async def test_whole_channel_reply_stays_in_user_started_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def active_thread(thread_id: str, _fallback: Any) -> dict[str, str]:
        assert thread_id == "thread-code"
        return {"channel_id": "C-code", "thread_ts": "0"}

    async def post(_channel_id: str, _thread_ts: str, _message: str, **kwargs: Any) -> str:
        assert kwargs["post_thread_ts"] == "9.000"
        return "10.000"

    monkeypatch.setattr(
        slack_reply_tool,
        "get_config",
        lambda: {
            "configurable": {
                "thread_id": "thread-code",
                "slack_thread": {
                    "channel_id": "C-code",
                    "thread_ts": "0",
                    "reply_thread_ts": "9.000",
                },
            }
        },
    )
    monkeypatch.setattr(slack_reply_tool, "get_active_slack_thread", active_thread)
    monkeypatch.setattr(slack_reply_tool, "_post_and_store_mapping", post)

    assert await slack_reply_tool.slack_reply("threaded", "final") == {
        "success": True,
        "message_ts": "10.000",
        "message_url": None,
    }


@pytest.mark.parametrize("slack_error", ["channel_not_found", "not_in_channel"])
async def test_slack_reply_hints_not_to_retry_channel_errors(
    slack_error: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_post_and_store_mapping(
        channel_id: str,
        thread_ts: str,
        message: str,
        *,
        blocks: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> str:
        raise SlackRequestError(slack_error)

    monkeypatch.setattr(slack_reply_tool, "get_config", _config)
    monkeypatch.setattr(slack_reply_tool, "_post_and_store_mapping", fake_post_and_store_mapping)

    result = await slack_reply_tool.slack_reply("hello", "final")

    assert result["success"] is False
    assert result["error"] == slack_error
    assert result["slack_error"] == slack_error
    assert result["message_chars"] == 5
    assert "do not retry" in result["hint"]
    assert "trace output" in result["hint"]


@pytest.mark.parametrize("response_type", ["progress", "final"])
@pytest.mark.parametrize("options", [None, ["Yes", "No"]])
async def test_final_replies_offer_feedback_on_their_run(
    monkeypatch: pytest.MonkeyPatch,
    response_type: Literal["progress", "final"],
    options: list[str] | None,
) -> None:
    config = _config()
    config["run_id"] = "run-1"
    config["configurable"]["slack_thread"]["triggering_user_id"] = "U1"
    monkeypatch.setattr(slack_reply_tool, "get_config", lambda: config)
    post = AsyncMock(return_value="2.0")
    monkeypatch.setattr(slack_reply_tool, "_post_and_store_mapping", post)

    assert await slack_reply_tool.slack_reply("Answer", response_type, options=options) == {
        "success": True,
        "message_ts": "2.0",
        "message_url": None,
    }
    assert post.await_args is not None
    blocks = post.await_args.kwargs["blocks"]
    feedback = [block for block in blocks if block["type"] == "context_actions"]
    if response_type == "final":
        [widget] = feedback[0]["elements"]
        assert widget["type"] == "feedback_buttons"
        assert widget["action_id"] == "open_swe_run_feedback"
        for button, rating in (("positive_button", "up"), ("negative_button", "down")):
            assert json.loads(widget[button]["value"]) == {"run_id": "run-1", "rating": rating}
    else:
        assert feedback == []
    assert blocks[0] == {"type": "markdown", "text": "Answer"}
    if options:
        assert blocks[1]["type"] == "actions"


async def test_long_reply_retains_all_text_with_feedback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config()
    config["run_id"] = "run-1"
    config["configurable"]["slack_thread"]["triggering_user_id"] = "U1"
    monkeypatch.setattr(slack_reply_tool, "get_config", lambda: config)
    post = AsyncMock(return_value="2.0")
    monkeypatch.setattr(slack_reply_tool, "_post_and_store_mapping", post)

    assert await slack_reply_tool.slack_reply("x" * 12001, "final") == {
        "success": True,
        "message_ts": "2.0",
        "message_url": None,
    }
    assert post.await_args is not None
    blocks = post.await_args.kwargs["blocks"]
    assert blocks[-1]["type"] == "context_actions"
    assert "".join(block["text"]["text"] for block in blocks[:-1]) == "x" * 12001
    assert all(len(block["text"]["text"]) <= 3000 for block in blocks[:-1])


async def test_slack_reply_keeps_code_highlighted_over_native_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    post = AsyncMock(return_value="2.0")
    message = "# Heading\n\n" + "x" * 12000 + "\n\n```diff\n-old\n+new\n```\n\nafter"
    monkeypatch.setattr(slack_reply_tool, "get_config", _config)
    monkeypatch.setattr(slack_reply_tool, "_post_and_store_mapping", post)

    assert await slack_reply_tool.slack_reply(message, "progress") == {
        "success": True,
        "message_ts": "2.0",
        "message_url": None,
    }
    assert post.await_args.args[2].startswith("*Heading*\n")
    blocks = post.await_args.kwargs["blocks"]
    [code] = [block for block in blocks if block["type"] == "rich_text"]
    assert code["elements"][0] == {
        "type": "rich_text_preformatted",
        "elements": [{"type": "text", "text": "-old\n+new"}],
        "language": "diff",
    }
    assert blocks[0]["text"]["text"] == "*Heading*"
    assert blocks[-1]["text"]["text"] == "after"


@pytest.mark.parametrize("custom", [False, True])
async def test_slack_reply_rejects_oversized_message_with_options(
    monkeypatch: pytest.MonkeyPatch,
    custom: bool,
) -> None:
    post = AsyncMock()
    monkeypatch.setattr(slack_reply_tool, "get_config", _config)
    monkeypatch.setattr(slack_reply_tool, "_post_and_store_mapping", post)

    result = await slack_reply_tool.slack_reply(
        "x" * 12001,
        "final",
        options=None if custom else ["Yes"],
        blocks=[{"type": "actions", "elements": []}] if custom else None,
    )

    assert isinstance(result, dict)
    assert result["success"] is False
    assert result["retry"] is True
    assert "options" in result["error"]
    post.assert_not_awaited()


@pytest.mark.parametrize(
    "response_type,count,accepted",
    [("progress", 49, True), ("progress", 50, False), ("final", 48, True), ("final", 49, False)],
)
async def test_custom_blocks_reserve_room_for_the_dashboard_link_and_feedback(
    monkeypatch: pytest.MonkeyPatch,
    count: int,
    accepted: bool,
    response_type: Literal["progress", "final"],
) -> None:
    post = AsyncMock(return_value="2.0")
    config = _config()
    config["run_id"] = "run-1"
    config["configurable"]["slack_thread"]["triggering_user_id"] = "U1"
    monkeypatch.setattr(slack_reply_tool, "get_config", lambda: config)
    monkeypatch.setattr(slack_reply_tool, "_post_and_store_mapping", post)
    result = await slack_reply_tool.slack_reply(
        "Chunk", response_type, blocks=[{"type": "markdown", "text": "code"}] * count
    )
    assert isinstance(result, dict)
    assert result["success"] is accepted
    if not accepted:
        assert result["retry"] is True
        post.assert_not_awaited()
    elif response_type == "final":
        assert post.await_args is not None
        posted_blocks = post.await_args.kwargs["blocks"]
        assert len(posted_blocks) == 49
        assert posted_blocks[-1]["type"] == "context_actions"


async def test_reply_moves_the_thread_to_the_dashboard_when_its_slack_thread_is_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        slack_reply_tool,
        "get_config",
        lambda: {
            "configurable": {
                "thread_id": "T1",
                "slack_thread": {"channel_id": "C1", "thread_ts": "1.0"},
            }
        },
    )
    monkeypatch.setattr(
        slack_reply_tool,
        "get_active_slack_thread",
        AsyncMock(return_value={"channel_id": "C1", "thread_ts": "1.0"}),
    )
    monkeypatch.setattr(
        slack_reply_tool,
        "post_slack_thread_reply_with_ts",
        AsyncMock(side_effect=SlackRequestError("thread_not_found")),
    )
    monkeypatch.setattr(
        orphan.THREADS,
        "get",
        AsyncMock(
            return_value=SimpleNamespace(
                metadata={
                    "source_context": {"slack_thread": {"channel_id": "C1", "thread_ts": "1.0"}}
                }
            )
        ),
    )
    update = AsyncMock(return_value=SimpleNamespace())
    monkeypatch.setattr(orphan.THREADS, "update", update)
    monkeypatch.setattr(orphan, "delete_slack_thread_associations", AsyncMock())

    result = await slack_reply_tool.slack_reply("The answer", "final")

    assert result["moved_to_dashboard"] is True
    assert result["retry"] is False
    metadata = update.await_args.kwargs["metadata"]
    assert update.await_args.kwargs["thread_id"] == "T1"
    assert metadata["source"] == "dashboard"
    assert metadata[SLACK_DETACHED_AT_KEY]
    assert "slack_thread" not in metadata["source_context"]


async def test_reply_stops_calling_slack_once_the_thread_lives_in_the_dashboard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        slack_reply_tool,
        "get_config",
        lambda: {
            "configurable": {
                "thread_id": "T1",
                "slack_thread": {"channel_id": "C1", "thread_ts": "1.0"},
            }
        },
    )
    monkeypatch.setattr(slack_reply_tool, "get_active_slack_thread", AsyncMock(return_value=None))
    monkeypatch.setattr(
        slack_reply_tool.THREADS,
        "get",
        AsyncMock(return_value=SimpleNamespace(metadata={SLACK_DETACHED_AT_KEY: "now"})),
    )
    post = AsyncMock()
    monkeypatch.setattr(slack_reply_tool, "post_slack_thread_reply_with_ts", post)

    assert (await slack_reply_tool.slack_reply("The answer", "final"))["moved_to_dashboard"] is True
    post.assert_not_awaited()


@pytest.mark.parametrize("missing", ["read", "write"])
async def test_reply_does_not_claim_a_handoff_when_detaching_fails(
    monkeypatch: pytest.MonkeyPatch,
    missing: str,
) -> None:
    monkeypatch.setattr(
        slack_reply_tool,
        "get_config",
        lambda: {
            "configurable": {
                "thread_id": "T1",
                "slack_thread": {"channel_id": "C1", "thread_ts": "1.0"},
            }
        },
    )
    monkeypatch.setattr(
        slack_reply_tool,
        "get_active_slack_thread",
        AsyncMock(return_value={"channel_id": "C1", "thread_ts": "1.0"}),
    )
    monkeypatch.setattr(
        slack_reply_tool,
        "post_slack_thread_reply_with_ts",
        AsyncMock(side_effect=SlackRequestError("thread_not_found")),
    )
    monkeypatch.setattr(orphan, "delete_slack_thread_associations", AsyncMock())
    monkeypatch.setattr(
        orphan.THREADS,
        "get",
        AsyncMock(return_value=None if missing == "read" else SimpleNamespace(metadata={})),
    )
    monkeypatch.setattr(orphan.THREADS, "update", AsyncMock(return_value=None))

    result = await slack_reply_tool.slack_reply("The answer", "final")

    assert result["moved_to_dashboard"] is False
    assert result["retry"] is True


@pytest.mark.parametrize(
    ("refusal", "triggering_user_id"),
    [
        (None, "UTRIGGER"),
        (None, None),
        (None, "legacy"),
        ("missing", "UTRIGGER"),
        ("malformed", "UTRIGGER"),
        ("ask", "UTRIGGER"),
        ("redirected", "UTRIGGER"),
        ("reattributed", "UTRIGGER"),
        ("invalid-user", "UTRIGGER"),
        ("owned", "UTRIGGER"),
        ("external", "UTRIGGER"),
        ("unverified", "UTRIGGER"),
        ("not-member", "UTRIGGER"),
        ("deleted", "UTRIGGER"),
        ("human", "UTRIGGER"),
    ],
)
async def test_automation_reply_is_pinned_to_the_verified_event(
    monkeypatch: pytest.MonkeyPatch, refusal: str | None, triggering_user_id: str | None
) -> None:
    route: dict[str, str | None] = {"channel_id": "C0ALERTS01", "thread_ts": "171.1"}
    if triggering_user_id != "legacy":
        route["triggering_user_id"] = triggering_user_id
    metadata = {
        "owner_type": "system",
        "visibility": "public",
        "schedule_id": "automation-1",
        "automation_slack_reply": route,
        "source_context": {"slack_thread": {"channel_id": "COTHER001", "thread_ts": "9.0"}},
    }
    config: dict[str, object] = {
        "source": "schedule",
        "schedule_id": "automation-1",
        "thread_id": "automation-thread",
        "run_id": "automation-run",
        "automation_slack_reply": route,
        "slack_thread": {"channel_id": "COTHER001", "thread_ts": "9.0"},
    }
    if refusal in {"missing", "ask"}:
        config.pop("automation_slack_reply")
        if refusal == "ask":
            config.update(slack_ask=True, slack_by_the_way_thread_ts="9.0")
    elif refusal == "malformed":
        config["automation_slack_reply"] = {"channel_id": "DOTHER001", "thread_ts": "9.0"}
    elif refusal == "redirected":
        config["automation_slack_reply"] = {"channel_id": "COTHER001", "thread_ts": "9.0"}
    elif refusal in {"reattributed", "invalid-user"}:
        config["automation_slack_reply"] = {
            **route,
            "triggering_user_id": "UOTHER" if refusal == "reattributed" else "<@UTRIGGER>",
        }
    elif refusal == "human":
        config["github_login"] = "alice"
    monkeypatch.setattr(slack_reply_tool, "get_config", lambda: {"configurable": config})
    monkeypatch.setattr(
        schedules.THREADS, "get", AsyncMock(return_value=SimpleNamespace(metadata=metadata))
    )
    monkeypatch.setattr(
        schedules,
        "get_agent_schedule",
        AsyncMock(return_value=None if refusal == "deleted" else {"id": "automation-1"}),
    )
    channel = delivery.SlackChannel.from_payload(
        {
            "id": route["channel_id"],
            "is_member": refusal != "not-member",
            "is_ext_shared": refusal == "external",
            "is_pending_ext_shared": False,
        }
    )
    load = AsyncMock(return_value=None if refusal == "unverified" else channel)
    monkeypatch.setattr(delivery.SlackChannel, "load", load)
    monkeypatch.setattr(
        delivery,
        "lookup_slack_thread_id",
        AsyncMock(return_value="someone-else" if refusal == "owned" else None),
    )
    generic = AsyncMock(side_effect=AssertionError("Automation must not use mutable Slack routing"))
    monkeypatch.setattr(slack_reply_tool, "get_active_slack_thread", generic)
    mapping = AsyncMock()
    monkeypatch.setattr(slack_reply_tool, "store_slack_message_run_mapping", mapping)
    post = AsyncMock(return_value="171.2")
    monkeypatch.setattr(slack_reply_tool, "post_slack_thread_reply_with_ts", post)

    result = await slack_reply_tool.slack_reply("Answer", "final")

    assert result["success"] is (refusal is None)
    generic.assert_not_awaited()
    slack_reply_tool.restore_slack_thinking_status.assert_not_awaited()
    if refusal is not None:
        post.assert_not_awaited()
        mapping.assert_not_awaited()
    else:
        mapping.assert_awaited_once_with(
            "C0ALERTS01",
            "171.1",
            "171.2",
            run_id="automation-run",
            triggering_user_id=None if triggering_user_id == "legacy" else triggering_user_id,
            agent_thread_id="automation-thread",
            inherit_current_run=False,
        )
        assert post.await_args.args == ("C0ALERTS01", "171.1", "Answer")
        assert post.await_args.kwargs["agent_thread_id"] == "automation-thread"
        assert slack_reply_tool.SlackNotice.marks({"blocks": post.await_args.kwargs["blocks"]})
        load.assert_awaited_once_with("C0ALERTS01", use_cache=False)


@pytest.mark.parametrize(
    "kind", ["options", "nested-button", "long", "empty-blocks", "oversized", "deleted-parent"]
)
async def test_automation_reply_preserves_notice_and_never_offers_continuation(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    route = {"channel_id": "C0ALERTS01", "thread_ts": "171.1"}
    monkeypatch.setattr(
        slack_reply_tool,
        "get_config",
        lambda: {
            "configurable": {
                "source": "schedule",
                "thread_id": "automation-thread",
                "automation_slack_reply": route,
            }
        },
    )
    monkeypatch.setattr(
        delivery.AutomationThreadDelivery,
        "for_run",
        AsyncMock(return_value=delivery.AutomationThreadDelivery(**route)),
    )
    post = AsyncMock(
        return_value="171.2",
        side_effect=SlackRequestError("thread_not_found") if kind == "deleted-parent" else None,
    )
    move = AsyncMock()
    monkeypatch.setattr(slack_reply_tool, "post_slack_thread_reply_with_ts", post)
    monkeypatch.setattr(slack_reply_tool, "move_thread_to_dashboard", move)
    message = "x" * 12_000 + "\n```\nx = 1\n```\n" * 60 if kind == "long" else "answer"
    if kind == "oversized":
        message = "x" * 40_001
    result = await slack_reply_tool.slack_reply(
        message,
        "final",
        options=["Continue"] if kind == "options" else None,
        blocks=[{"type": "section", "accessory": {"type": "button", "action_id": "continue"}}]
        if kind == "nested-button"
        else []
        if kind == "empty-blocks"
        else None,
    )
    assert result["success"] is (kind in {"long", "empty-blocks"})
    move.assert_not_awaited()
    if kind in {"long", "empty-blocks"}:
        posted_blocks = post.await_args.kwargs["blocks"]
        assert slack_reply_tool.SlackNotice.marks({"blocks": posted_blocks})
        assert len(posted_blocks) < slack_reply_tool.MESSAGE_MAX_BLOCKS
        visible = "\n".join(block["text"]["text"] for block in posted_blocks[:-1])
        assert "".join(visible.split()) == "".join(message.split())
    elif kind != "deleted-parent":
        post.assert_not_awaited()
