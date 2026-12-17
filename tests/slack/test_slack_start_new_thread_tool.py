import importlib
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx2
import pytest

from openswe.agent_api.connections import ACTING_USER_KEY, SENDER_USER_KEY
from openswe.credential_scope import pr_author_login, private_credential_login
from openswe.dashboard.settings import Settings
from openswe.dispatch import prepare_durable_run
from openswe.run_auth import PRRequesterRequired, RunAuth
from openswe.run_config import RunConfig
from openswe.slack import solo_threads, staged_files
from openswe.slack.channels import SlackChannel
from openswe.slack.tools.read_channel_messages import ChannelNotReadable, readable_channel
from openswe.tools.access import resolve_access
from openswe.users.models import User, UserIdentity
from tests.conftest import serve_threads_from
from tests.slack.test_slack_solo_threads import _Harness
from tests.support.models import TestModels

slack_breakout_tool = importlib.import_module("openswe.slack.tools.start_new_thread")
_NONE_EFFORT_MODEL = TestModels.pick(effort="none")
_NO_NONE_EFFORT_MODEL = TestModels.pick(effort="max", without_effort="none")


def _channel(*, private: bool) -> SlackChannel | None:
    return SlackChannel.from_payload(
        {
            "id": "C1",
            "is_channel": True,
            "is_private": private,
            "is_ext_shared": False,
            "is_pending_ext_shared": False,
        }
    )


@pytest.fixture(autouse=True)
def public_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SlackChannel, "load", AsyncMock(return_value=_channel(private=False)))


@pytest.mark.parametrize("private_source", [True, False])
@pytest.mark.parametrize("source", ["C1", "D1"])
async def test_slack_breakout_thread_refuses_private_channel(
    monkeypatch: pytest.MonkeyPatch,
    private_source: bool,
    source: str,
) -> None:
    config = _config()
    config["configurable"]["slack_thread"]["channel_id"] = source
    monkeypatch.setattr("openswe.run_config.get_config", lambda: config)
    monkeypatch.setattr(
        SlackChannel,
        "load",
        AsyncMock(
            side_effect=lambda channel_id, **_: _channel(
                private=(channel_id == source) == private_source
            )
        ),
    )
    post = AsyncMock()
    monkeypatch.setattr(slack_breakout_tool, "post_slack_top_level_message_with_ts", post)

    result = await slack_breakout_tool.slack_breakout_thread(
        "Title", "Do the thing.", destination="C2"
    )

    assert result["success"] is False
    post.assert_not_awaited()


@pytest.mark.parametrize("destination", ["null", "", "#general"])
async def test_breakout_rejects_invalid_channel_before_slack_lookup(
    monkeypatch: pytest.MonkeyPatch, destination: str
) -> None:
    monkeypatch.setattr("openswe.run_config.get_config", _config)
    load = AsyncMock()
    monkeypatch.setattr(SlackChannel, "load", load)

    result = await slack_breakout_tool.slack_breakout_thread(
        "Title", "Do the thing.", destination=destination
    )

    assert result["success"] is False
    assert "destination must be a Slack channel ID" in str(result["error"])
    load.assert_not_awaited()


async def _fake_trace_url(thread_id: str, **kwargs: object) -> str:
    return "https://smith/x"


def _config() -> dict[str, Any]:
    return {
        "configurable": {
            "thread_id": "parent-thread",
            "repo": {"owner": "langchain-ai", "name": "open-swe"},
            "github_login": "alice",
            "user_email": "alice@example.com",
            "agent_model_id": "anthropic:claude-sonnet-4-5",
            "agent_effort": "high",
            "slack_thread": {
                "channel_id": "C1",
                "thread_ts": "1700000000.000001",
                "triggering_user_id": "U1",
                "triggering_user_name": "Alice",
                "triggering_user_email": "alice@example.com",
                "triggering_event_ts": "1700000000.000002",
            },
        }
    }


class _FakeThreadsClient:
    def __init__(self, captured: dict[str, Any]) -> None:
        self.captured = captured

    async def get(self, thread_id: str) -> dict[str, object]:
        return {"metadata": {"visibility": "public", "owner_type": "user", "owner_login": "alice"}}

    async def create(self, *, thread_id: str, if_exists: str, metadata: dict[str, Any]) -> None:
        self.captured["thread_create"] = {
            "thread_id": thread_id,
            "if_exists": if_exists,
            "metadata": metadata,
        }

    async def update(self, *, thread_id: str, metadata: dict[str, Any]) -> None:
        self.captured["thread_update"] = {"thread_id": thread_id, "metadata": metadata}


class _FakeClient:
    def __init__(self, captured: dict[str, Any]) -> None:
        self.threads = _FakeThreadsClient(captured)


@pytest.fixture(autouse=True)
def parent_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(slack_breakout_tool, "langgraph_client", lambda: _FakeClient({}))
    monkeypatch.setattr(slack_breakout_tool, "get_slack_permalink", AsyncMock(return_value=None))
    monkeypatch.setattr(
        slack_breakout_tool.User,
        "for_login",
        AsyncMock(
            return_value=User(
                display_name="Alice",
                identities=[UserIdentity(provider="slack", external_id="U1")],
            )
        ),
    )
    monkeypatch.setattr(
        slack_breakout_tool, "fetch_slack_thread_messages", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        slack_breakout_tool,
        "cached_settings",
        AsyncMock(return_value=Settings({"fable_enabled": False})),
    )
    # The parent conversation is the backend's unless a test says MDA's channel holds it.
    monkeypatch.setattr(slack_breakout_tool.mda_forwarding, "holds", AsyncMock(return_value=False))
    monkeypatch.setattr(slack_breakout_tool.mda_forwarding, "claim_breakout", AsyncMock())


@pytest.mark.parametrize("failure", [None, "fetch"])
async def test_breakout_queues_source_thread_files_best_effort(
    monkeypatch: pytest.MonkeyPatch, failure: str | None
) -> None:
    sandbox_path = "/workspace/.open-swe/slack-files/recording.mov"
    image_path = "/workspace/.open-swe/slack-files/logo.svg"
    source_thread = {"channel_id": "C_MOVED", "thread_ts": "1700000001.000001"}
    fetch = AsyncMock(
        return_value=[
            {
                "files": [
                    {
                        "name": "recording.mov",
                        "mimetype": "video/quicktime",
                        "url_private": "https://files.slack.com/recording.mov",
                    },
                    {
                        "name": "logo.svg",
                        "mimetype": "image/svg+xml",
                        "url_private": "https://files.slack.com/logo.svg",
                    },
                ]
            }
        ]
    )
    if failure == "fetch":
        fetch.side_effect = RuntimeError("Slack unavailable")
    pending: dict[str, dict[str, object]] = {}

    async def read_metadata(thread_id: str) -> dict[str, object]:
        assert thread_id != "parent-thread"
        return {}

    async def write_metadata(*, thread_id: str, metadata: dict[str, object]) -> None:
        pending[thread_id] = metadata

    dispatch = AsyncMock(return_value={"run_id": "run-123"})
    monkeypatch.setattr("openswe.run_config.get_config", _config)
    monkeypatch.setattr(
        slack_breakout_tool, "get_active_slack_thread", AsyncMock(return_value=source_thread)
    )
    monkeypatch.setattr(slack_breakout_tool, "fetch_slack_thread_messages", fetch)
    monkeypatch.setattr("openswe.sandboxes.state.get_sandbox_metadata", read_metadata)
    monkeypatch.setattr(
        staged_files,
        "get_client",
        lambda: SimpleNamespace(threads=SimpleNamespace(update=write_metadata)),
    )
    monkeypatch.setattr(
        slack_breakout_tool,
        "post_slack_top_level_message_with_ts",
        AsyncMock(return_value="1700000002.0"),
    )
    monkeypatch.setattr(slack_breakout_tool, "bind_slack_thread_id", AsyncMock())
    monkeypatch.setattr(slack_breakout_tool, "allow_solo_thread_followup", AsyncMock())
    monkeypatch.setattr(slack_breakout_tool, "store_slack_run_mapping", AsyncMock())
    monkeypatch.setattr(slack_breakout_tool, "mark_broken_out", AsyncMock())
    monkeypatch.setattr(slack_breakout_tool, "get_langsmith_trace_url", _fake_trace_url)
    monkeypatch.setattr(slack_breakout_tool, "dispatch_agent_run", dispatch)

    result = await slack_breakout_tool.slack_breakout_thread(
        "Investigate recording", "Investigate the attached recording.", destination="C2"
    )

    assert result["success"] is True
    content = dispatch.call_args.args[1]
    fetch.assert_awaited_once_with("C_MOVED", "1700000001.000001")
    if failure is None:
        assert "## Slack File Attachments" in content
        assert sandbox_path in content
        assert image_path in content
        assert pending == {
            result["thread_id"]: {
                staged_files.PENDING_SLACK_FILES_KEY: [
                    {"url": "https://files.slack.com/recording.mov", "path": sandbox_path},
                    {"url": "https://files.slack.com/logo.svg", "path": image_path},
                ],
                staged_files.STAGED_SLACK_FILE_PATHS_KEY: [sandbox_path, image_path],
            }
        }
    else:
        assert "## Slack File Attachments" not in content
        assert sandbox_path not in content
        assert pending == {}


def _breakout_without_files(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[str], AsyncMock, dict[str, Any]]:
    """A breakout's Slack posts and records, faked: the order of its records, its run, and
    what it wrote to the new thread."""
    order: list[str] = []

    async def bind(channel_id: str, thread_ts: str, thread_id: str) -> str:
        order.append("bind")
        return thread_id

    async def claim(thread_id: str, *, owner_login: str | None = None) -> None:
        order.append(f"claim:{owner_login}")

    async def dispatch(*args: object, **kwargs: object) -> dict[str, str]:
        order.append("dispatch")
        return {"run_id": "run-123"}

    captured: dict[str, Any] = {}
    monkeypatch.setattr("openswe.run_config.get_config", _config)
    monkeypatch.setattr(slack_breakout_tool, "langgraph_client", lambda: _FakeClient(captured))
    monkeypatch.setattr(
        slack_breakout_tool,
        "get_active_slack_thread",
        AsyncMock(return_value={"channel_id": "C1", "thread_ts": "1700000000.000001"}),
    )
    monkeypatch.setattr(
        slack_breakout_tool,
        "post_slack_top_level_message_with_ts",
        AsyncMock(return_value="1700000002.0"),
    )
    monkeypatch.setattr(slack_breakout_tool, "bind_slack_thread_id", bind)
    monkeypatch.setattr(slack_breakout_tool.mda_forwarding, "claim_breakout", claim)
    monkeypatch.setattr(slack_breakout_tool, "allow_solo_thread_followup", AsyncMock())
    monkeypatch.setattr(slack_breakout_tool, "store_slack_run_mapping", AsyncMock())
    monkeypatch.setattr(slack_breakout_tool, "mark_broken_out", AsyncMock())
    monkeypatch.setattr(slack_breakout_tool, "get_langsmith_trace_url", _fake_trace_url)
    run = AsyncMock(side_effect=dispatch)
    monkeypatch.setattr(slack_breakout_tool, "dispatch_agent_run", run)
    return order, run, captured


async def test_public_breakout_keeps_slack_history_access_on_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, dispatch, captured = _breakout_without_files(monkeypatch)
    parent = _config()
    parent["configurable"]["slack_thread"]["team_id"] = "T1"
    monkeypatch.setattr("openswe.run_config.get_config", lambda: parent)
    monkeypatch.setattr(
        "openswe.tools.access.fetch_slack_thread_messages", AsyncMock(return_value=[])
    )
    result = await slack_breakout_tool.slack_breakout_thread(
        "Title", "Instructions", destination="C1"
    )
    assert result["success"] is True
    serve_threads_from(monkeypatch, AsyncMock(return_value=captured["thread_update"]))
    opening = RunConfig.parse({**dispatch.call_args.args[2], "thread_id": result["thread_id"]})
    await readable_channel("C2", await resolve_access(opening))

    reply = RunConfig.parse(
        {
            "source": "slack",
            "thread_id": result["thread_id"],
            "slack_thread": {"team_id": "T1", "channel_id": "C1", "thread_ts": result["thread_ts"]},
        }
    )
    await readable_channel("C2", await resolve_access(reply))
    assert reply.slack_thread is not None
    reply.slack_thread.team_id = "T2"
    with pytest.raises(ChannelNotReadable):
        await readable_channel("C2", await resolve_access(reply))


@pytest.mark.parametrize("held_by_mda", [True, False])
async def test_a_breakout_of_an_mda_conversation_is_mda_s_too(
    monkeypatch: pytest.MonkeyPatch, held_by_mda: bool
) -> None:
    """The new Slack thread's replies reach MDA's Slack channel alone once Slack sends its
    events there, so a conversation the channel holds breaks out into one it holds too."""
    order, _, captured = _breakout_without_files(monkeypatch)
    holds = AsyncMock(return_value=held_by_mda)
    monkeypatch.setattr(slack_breakout_tool.mda_forwarding, "holds", holds)

    result = await slack_breakout_tool.slack_breakout_thread(
        "Investigate", "Investigate the follow-up.", destination="C1"
    )

    assert result["success"] is True
    holds.assert_awaited_once_with("parent-thread")
    # Claimed once the Slack thread names it and before its first run starts.
    assert order == (["bind", "claim:alice", "dispatch"] if held_by_mda else ["bind", "dispatch"])
    metadata = captured["thread_update"]["metadata"]
    assert metadata["visibility"] == "public"
    if held_by_mda:
        # The visibility the claim held back is the parent's, settled.
        assert metadata[slack_breakout_tool.PROVISIONAL_VISIBILITY_KEY] is None
    else:
        assert slack_breakout_tool.PROVISIONAL_VISIBILITY_KEY not in metadata


@pytest.mark.parametrize("deletes", [True, False])
@pytest.mark.parametrize(
    "failure",
    [slack_breakout_tool.ChannelThreadError("no secret"), httpx2.ConnectError("MDA unreachable")],
    ids=["no-secret", "unreachable"],
)
async def test_a_breakout_mda_cant_open_starts_no_run(
    monkeypatch: pytest.MonkeyPatch, deletes: bool, failure: Exception
) -> None:
    _, run, _ = _breakout_without_files(monkeypatch)
    monkeypatch.setattr(slack_breakout_tool.mda_forwarding, "holds", AsyncMock(return_value=True))
    monkeypatch.setattr(
        slack_breakout_tool.mda_forwarding,
        "claim_breakout",
        AsyncMock(side_effect=failure),
    )

    deleted: list[str] = []

    async def delete(channel_id: str, message_ts: str) -> bool:
        deleted.append(message_ts)
        return deletes

    detach = AsyncMock()
    monkeypatch.setattr(slack_breakout_tool, "delete_slack_message", delete)
    monkeypatch.setattr(slack_breakout_tool, "delete_slack_thread_associations", detach)

    result = await slack_breakout_tool.slack_breakout_thread(
        "Investigate", "Investigate the follow-up.", destination="C1"
    )

    run.assert_not_awaited()
    assert deleted == ["1700000002.0"]
    if deletes:
        assert result == {"success": False, "error": "Could not open the new thread; try again."}
        detach.assert_awaited_once()
    else:
        # A surviving post keeps its binding and must not be retried beside.
        assert "Do not retry" in str(result["error"])
        detach.assert_not_awaited()


@pytest.mark.parametrize(
    ("model", "effort"),
    [
        ("unknown:model", None),
        (TestModels.FABLE, None),
        (TestModels.FIREWORKS, None),
        (_NO_NONE_EFFORT_MODEL, "none"),
    ],
)
async def test_breakout_rejects_invalid_model_settings_without_creating_thread(
    hidden_model: str, monkeypatch: pytest.MonkeyPatch, model: str, effort: str | None
) -> None:
    del hidden_model
    monkeypatch.setattr("openswe.run_config.get_config", _config)
    captured: dict[str, object] = {}
    monkeypatch.setattr(slack_breakout_tool, "langgraph_client", lambda: _FakeClient(captured))
    post = AsyncMock()
    monkeypatch.setattr(slack_breakout_tool, "post_slack_top_level_message_with_ts", post)

    result = await slack_breakout_tool.slack_breakout_thread(
        "Title", "Do the thing.", destination="C1", model=model, effort=effort
    )

    assert result["success"] is False
    assert "Unsupported" in str(result["error"])
    options = result["available_models"]
    assert isinstance(options, list)
    assert any(option["id"] == TestModels.PERFORMANCE for option in options)
    assert all(option["id"] != TestModels.FABLE for option in options)
    if effort is not None:
        assert result["available_efforts"] == TestModels.option(_NO_NONE_EFFORT_MODEL)["efforts"]
    assert "thread_create" not in captured
    post.assert_not_awaited()


@pytest.mark.parametrize(
    ("model", "effort", "inherited_model"),
    [
        (None, None, None),
        (TestModels.PERFORMANCE, None, None),
        (None, "high", TestModels.FIREWORKS),
    ],
)
async def test_web_breakout_does_not_post_or_bind_slack(
    hidden_model: str,
    monkeypatch: pytest.MonkeyPatch,
    model: str | None,
    effort: str | None,
    inherited_model: str | None,
) -> None:
    del hidden_model
    config = _config()
    config["configurable"]["resolved_agent_model_id"] = inherited_model
    monkeypatch.setattr("openswe.run_config.get_config", lambda: config)
    dispatch = AsyncMock(return_value=True)
    post = AsyncMock()
    bind = AsyncMock()
    monkeypatch.setattr(slack_breakout_tool.webhook, "process_slack_web_mention", dispatch)
    monkeypatch.setattr(slack_breakout_tool, "post_slack_top_level_message_with_ts", post)
    monkeypatch.setattr(slack_breakout_tool, "bind_slack_thread_id", bind)
    result = await slack_breakout_tool.slack_breakout_thread(
        "Side question", "Explain this", destination="web", model=model, effort=effort
    )
    assert result["success"] is True
    assert "slack_url" not in result
    request = dispatch.await_args.args[0]
    assert request.context_thread_ts == _config()["configurable"]["slack_thread"]["thread_ts"]
    assert request.text == "Explain this"
    expected_effort = TestModels.option(model)["default_effort"] if model else effort
    assert dispatch.await_args.kwargs["model_choice"] == (
        (model or inherited_model, expected_effort) if model or inherited_model else None
    )
    post.assert_not_awaited()
    bind.assert_not_awaited()


@pytest.mark.parametrize(
    ("explicit", "target", "model", "effort", "expected_model", "expected_effort"),
    [
        ("C1", "C1", None, None, "anthropic:claude-sonnet-4-5", "high"),
        ("D1", "D1", None, None, "anthropic:claude-sonnet-4-5", "high"),
        ("C3", "C3", None, None, "anthropic:claude-sonnet-4-5", "high"),
        ("C1", "C1", TestModels.PERFORMANCE, "max", TestModels.PERFORMANCE, "max"),
        (
            "C1",
            "C1",
            TestModels.FIREWORKS,
            None,
            TestModels.FIREWORKS,
            TestModels.option(TestModels.FIREWORKS)["default_effort"],
        ),
        ("C1", "C1", None, "none", _NONE_EFFORT_MODEL, "none"),
    ],
)
@pytest.mark.usefixtures("registry_db")
async def test_slack_breakout_thread_success(
    monkeypatch: pytest.MonkeyPatch,
    explicit: str,
    target: str,
    model: str | None,
    effort: str | None,
    expected_model: str,
    expected_effort: str,
) -> None:
    source = "D1" if target == "D1" else "C1"
    monkeypatch.setattr(
        SlackChannel, "load", AsyncMock(return_value=_channel(private=target == source))
    )
    permalink = None
    captured: dict[str, Any] = {"stored_mappings": []}
    new_ts = "1700000000.111111"

    async def fake_post_top_level(
        channel_id: str,
        text: str,
        *,
        unfurl_links: bool = True,
        unfurl_media: bool = True,
        blocks: list[dict[str, Any]] | None = None,
    ) -> str:
        captured["top_level_post"] = {
            "channel_id": channel_id,
            "text": text,
            "unfurl_links": unfurl_links,
            "unfurl_media": unfurl_media,
            "blocks": blocks,
        }
        return new_ts

    async def fake_dispatch_agent_run(
        thread_id: str,
        content: str,
        configurable: dict[str, Any],
        *,
        source: str,
        client: Any,
        **kwargs: Any,
    ) -> dict[str, str]:
        captured["dispatch"] = {
            "thread_id": thread_id,
            "content": content,
            "configurable": configurable,
            "source": source,
            "client": client,
            "kwargs": kwargs,
        }
        return {"run_id": "run-123"}

    async def fake_store_mapping(
        channel_id: str,
        thread_ts: str,
        run_id: str,
        *,
        message_ts: str | None = None,
        triggering_user_id: str | None = None,
    ) -> None:
        captured["stored_mappings"].append(
            {
                "channel_id": channel_id,
                "thread_ts": thread_ts,
                "run_id": run_id,
                "message_ts": message_ts,
                "triggering_user_id": triggering_user_id,
            }
        )

    async def fake_bind(channel_id: str, thread_ts: str, thread_id: str) -> str:
        captured["binding"] = {
            "channel_id": channel_id,
            "thread_ts": thread_ts,
            "thread_id": thread_id,
        }
        return thread_id

    fake_client = _FakeClient(captured)
    routing = _Harness()
    routing.history = [{"ts": new_ts, "user": "BOT", "bot_id": "B1", "text": "breakout"}]
    monkeypatch.setattr(solo_threads.SlackClient, "bot", routing.bot)
    monkeypatch.setattr(solo_threads, "slack_thread_mutation_lock", routing.mutation_lock)
    config = _config()
    config["configurable"]["slack_thread"]["channel_id"] = source
    config["configurable"]["resolved_agent_model_id"] = _NONE_EFFORT_MODEL
    monkeypatch.setattr("openswe.run_config.get_config", lambda: config)
    monkeypatch.setattr(slack_breakout_tool, "bind_slack_thread_id", fake_bind)
    monkeypatch.setattr(slack_breakout_tool, "langgraph_client", lambda: fake_client)
    monkeypatch.setattr(
        slack_breakout_tool, "post_slack_top_level_message_with_ts", fake_post_top_level
    )
    monkeypatch.setattr(slack_breakout_tool, "dispatch_agent_run", fake_dispatch_agent_run)
    monkeypatch.setattr(slack_breakout_tool, "store_slack_run_mapping", fake_store_mapping)
    monkeypatch.setattr(slack_breakout_tool, "get_langsmith_trace_url", _fake_trace_url)
    monkeypatch.setattr(
        "openswe.slack.links.dashboard_api_base_url", lambda: "https://robin.example"
    )
    get_permalink = AsyncMock(return_value=permalink)
    monkeypatch.setattr(slack_breakout_tool, "get_slack_permalink", get_permalink)
    monkeypatch.setattr(
        slack_breakout_tool,
        "dashboard_thread_url",
        lambda thread_id: f"https://dashboard.example/agents/{thread_id}",
    )
    source_line = AsyncMock(return_value="<https://p/src|(source)>")
    notification = AsyncMock()
    monkeypatch.setattr(slack_breakout_tool, "source_thread_line", source_line)
    monkeypatch.setattr(slack_breakout_tool, "mark_broken_out", notification)

    result = await slack_breakout_tool.slack_breakout_thread(
        "Investigate follow-up",
        "Use the same repo and investigate the follow-up aspect in detail.",
        destination=explicit,
        model=model,
        effort=effort,
    )

    assert result["success"] is True
    if not target.startswith("D"):
        assert await solo_threads.allow_solo_thread_followup(
            channel_id=target,
            thread_ts=new_ts,
            message_ts="1700000001.0",
            user_id="U1",
            explicit_mention=False,
        )
    expected_thread_id = captured["thread_create"]["thread_id"]
    assert uuid.UUID(expected_thread_id).version == 4
    assert result == {
        "success": True,
        "thread_id": expected_thread_id,
        "thread_ts": new_ts,
        "dashboard_url": f"https://dashboard.example/agents/{expected_thread_id}",
        "slack_url": permalink
        or f"https://robin.example/dashboard/api/slack/open?channel={target}&message_ts={new_ts}",
        "next_step": "End the turn with slack_no_reply_needed; do not reply in the current thread.",
    }
    get_permalink.assert_awaited_once_with(target, new_ts)
    assert captured["top_level_post"]["channel_id"] == target
    assert captured["top_level_post"]["text"] == (
        "`/breakout`: Investigate follow-up · <https://p/src|(source)> · <@U1>\n\n"
        "*Repository:* `langchain-ai/open-swe`\n\n"
        "*Instructions for the new thread:*\n"
        "Use the same repo and investigate the follow-up aspect in detail. "
        f"<https://dashboard.example/agents/{expected_thread_id}|Open in Robin>"
    )
    assert captured["top_level_post"]["blocks"] == [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "`/breakout`: Investigate follow-up · <https://p/src|(source)> · <@U1>",
            },
        },
        {
            "type": "container",
            "title": {
                "type": "plain_text",
                "text": "Instructions for the new thread",
                "emoji": True,
            },
            "is_collapsible": True,
            "default_collapsed": True,
            "child_blocks": [
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": (
                            "*Repository:* `langchain-ai/open-swe`\n\n"
                            "*Instructions for the new thread:*\n"
                            "Use the same repo and investigate the follow-up aspect in detail."
                        ),
                    },
                }
            ],
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": f"<https://dashboard.example/agents/{expected_thread_id}|Open in Robin>",
                }
            ],
        },
    ]
    source_line.assert_awaited_once_with(source, "1700000000.000002")
    notification.assert_awaited_once_with(source, "1700000000.000001", target, new_ts)
    assert captured["top_level_post"]["unfurl_links"] is False
    assert captured["thread_create"]["if_exists"] == "do_nothing"
    assert captured["thread_create"]["thread_id"] == expected_thread_id
    assert captured["binding"]["thread_id"] == expected_thread_id
    assert captured["binding"]["channel_id"] == target
    assert captured["binding"]["thread_ts"] == new_ts
    metadata = captured["thread_update"]["metadata"]
    assert metadata["source"] == "slack"
    assert "workspace" not in metadata
    assert metadata["source_context"]["slack_thread"]["channel_id"] == target
    assert metadata["repo"] == {"owner": "langchain-ai", "name": "open-swe"}
    assert metadata["github_login"] == "alice"
    assert metadata["triggering_user_email"] == "alice@example.com"
    assert metadata["source_context"]["slack_thread"]["thread_ts"] == new_ts
    assert metadata["source_context"]["slack_thread"]["triggering_user_id"] == "U1"
    assert metadata["source_context"]["breakout_from"] == {
        "channel_id": source,
        "thread_ts": "1700000000.000001",
        "message_ts": "1700000000.000002",
    }
    dispatch = captured["dispatch"]
    assert dispatch["thread_id"] == expected_thread_id
    assert dispatch["source"] == "slack"
    assert "workspace" not in dispatch["configurable"]
    assert dispatch["configurable"]["slack_thread"]["channel_id"] == target
    assert dispatch["configurable"]["slack_thread"]["thread_ts"] == new_ts
    assert dispatch["configurable"]["repo"] == {"owner": "langchain-ai", "name": "open-swe"}
    assert dispatch["configurable"]["github_login"] == "alice"
    assert dispatch["configurable"]["agent_model_id"] == expected_model
    assert dispatch["configurable"]["agent_effort"] == expected_effort
    assert dispatch["configurable"].get("model_selection") == (
        "explicit" if model is not None or effort is not None else None
    )
    assert "Breakout Instructions" in dispatch["content"]
    assert "## Robin Links" in dispatch["content"]
    assert f"- Web: https://dashboard.example/agents/{expected_thread_id}" in dispatch["content"]
    assert "- Trace: https://smith/x" in dispatch["content"]
    assert dispatch["content"].endswith(
        "## Breakout Instructions\n"
        "Use the same repo and investigate the follow-up aspect in detail."
    )
    assert "slack_reply" not in dispatch["content"]
    assert "trace" not in captured
    assert [item["message_ts"] for item in captured["stored_mappings"]] == [new_ts]
    assert all(item["triggering_user_id"] == "U1" for item in captured["stored_mappings"])
    assert all(item["channel_id"] == target for item in captured["stored_mappings"])


@pytest.mark.parametrize(
    ("visibility", "owner_type", "actor", "background", "allowed"),
    [
        ("public", "user", "bob", False, True),
        ("private", "user", "alice", False, True),
        ("private", "user", "bob", False, False),
        ("public", "system", "bob", False, True),
        ("public", "system", "", False, True),
        ("public", "system", "bob", True, True),
        ("public", "system", "inherited-login", False, True),
        ("public", "user", "alice", True, False),
        ("private", "user", "alice", True, False),
        ("public", "user", "", False, False),
        ("private", "system", "alice", False, False),
        ("unknown", "user", "alice", False, False),
    ],
)
@pytest.mark.parametrize("linked_slack_id", ["U2", ""])
async def test_breakout_preserves_requester_and_credential_scope(
    monkeypatch: pytest.MonkeyPatch,
    linked_slack_id: str,
    visibility: str,
    owner_type: str,
    actor: str,
    background: bool,
    allowed: bool,
) -> None:
    config = _config()
    config["configurable"].update(
        github_login=actor,
        user_email=f"{actor}@example.com",
        background_task_completion=background,
    )
    saved_slack = dict(config["configurable"]["slack_thread"])
    monkeypatch.setattr(
        "openswe.credential_scope.INTEGRATIONS.listens_to_channel", AsyncMock(return_value=False)
    )
    user = (
        User(
            display_name=actor,
            identities=[UserIdentity(provider="slack", external_id=linked_slack_id)]
            if linked_slack_id
            else [],
        )
        if actor
        else None
    )
    monkeypatch.setattr(User, "for_login", AsyncMock(return_value=user))
    monkeypatch.setattr(
        User, "for_identity", AsyncMock(return_value=user if linked_slack_id else None)
    )
    metadata = {
        "visibility": visibility,
        "owner_type": owner_type,
        "owner_login": "Alice",
        "source_context": {"slack_thread": saved_slack},
    }
    get_thread = AsyncMock(return_value={"metadata": metadata})
    create = AsyncMock()
    client = SimpleNamespace(
        threads=SimpleNamespace(get=get_thread, create=create, update=AsyncMock())
    )
    post = AsyncMock(return_value="1700000000.111111")
    dispatch = AsyncMock(return_value={"run_id": "run-123"})
    monkeypatch.setattr("openswe.run_config.get_config", lambda: config)
    monkeypatch.setattr(slack_breakout_tool, "langgraph_client", lambda: client)
    monkeypatch.setattr(slack_breakout_tool, "post_slack_top_level_message_with_ts", post)
    monkeypatch.setattr(slack_breakout_tool, "bind_slack_thread_id", AsyncMock())
    monkeypatch.setattr(slack_breakout_tool, "store_slack_run_mapping", AsyncMock())
    monkeypatch.setattr(slack_breakout_tool, "get_langsmith_trace_url", _fake_trace_url)
    monkeypatch.setattr(slack_breakout_tool, "dispatch_agent_run", dispatch)

    user_id = str(user.id) if user is not None else None
    if user_id is not None:
        config["configurable"]["user_id"] = user_id
    auth = RunAuth.from_config(config).model_copy(
        update={"acting_user_id": user_id if actor != "inherited-login" else None}
    )
    with RunAuth.bind(auth):
        result = await slack_breakout_tool.slack_breakout_thread(
            "Title", "Instructions", destination="C1"
        )

    assert result["success"] is allowed
    if not allowed:
        post.assert_not_awaited()
        create.assert_not_awaited()
        dispatch.assert_not_awaited()
        return
    child_metadata = create.call_args.kwargs["metadata"]
    child_config = dispatch.call_args.args[2]
    child_config["thread_id"] = result["thread_id"]
    assert child_metadata["visibility"] == visibility
    direct = bool(actor and not background)
    expected_requester = linked_slack_id if direct else "U1"
    expected_name = actor if direct else "Alice"
    assert (
        child_metadata["source_context"]["slack_thread"]["triggering_user_id"] == expected_requester
    )
    assert child_metadata["source_context"]["slack_thread"]["triggering_user_name"] == expected_name
    assert child_config["slack_thread"]["triggering_user_id"] == expected_requester
    root_text = post.call_args_list[0].args[1]
    assert ("<@U1>" in root_text) is (not direct)
    assert ("<@U2>" in root_text) is bool(direct and linked_slack_id)
    assert child_metadata["source_context"]["breakout_from"]["message_ts"] == (
        "" if direct else "1700000000.000002"
    )
    get_thread.return_value = {"metadata": child_metadata}
    serve_threads_from(monkeypatch, get_thread)
    monkeypatch.setattr("openswe.run_config.get_config", lambda: {"configurable": child_config})
    user_owned = owner_type == "user" or bool(actor and not background)
    assert child_metadata["owner_type"] == ("user" if user_owned else "system")
    assert await pr_author_login() == (actor if user_owned else None)
    assert await private_credential_login() == (actor if visibility == "private" else None)
    if visibility == "public":
        invoker = user_id if direct and actor != "inherited-login" else None
        run_config = await prepare_durable_run(
            "agent",
            {"configurable": child_config},
            None,
            source="slack",
            on_behalf_of=dispatch.call_args.kwargs.get("on_behalf_of"),
        )
        assert run_config["metadata"].get(ACTING_USER_KEY) == invoker
        assert SENDER_USER_KEY not in run_config["metadata"]
        monkeypatch.setattr("openswe.run_config.get_config", lambda: run_config)
        if invoker is not None:
            assert await pr_author_login(for_creation=True) == actor
        else:
            with pytest.raises(PRRequesterRequired):
                await pr_author_login(for_creation=True)
    if user_owned:
        assert child_metadata["owner_login"] == actor
    else:
        assert "owner_login" not in child_metadata


async def test_breakout_rejects_unreadable_parent_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    get_thread = AsyncMock(side_effect=RuntimeError("store unavailable"))
    client = SimpleNamespace(threads=SimpleNamespace(get=get_thread))
    post = AsyncMock()
    monkeypatch.setattr("openswe.run_config.get_config", _config)
    monkeypatch.setattr(slack_breakout_tool, "langgraph_client", lambda: client)
    monkeypatch.setattr(slack_breakout_tool, "post_slack_top_level_message_with_ts", post)

    with pytest.raises(RuntimeError, match="store unavailable"):
        await slack_breakout_tool.slack_breakout_thread("Title", "Instructions", destination="C1")
    post.assert_not_awaited()
