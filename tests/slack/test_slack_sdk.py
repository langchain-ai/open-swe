import asyncio
import threading
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from slack_sdk.errors import SlackApiError

from openswe.slack import http
from openswe.slack.breakout_destination import BreakoutDestination
from openswe.slack.channels import PAYLOAD_TTL, SlackChannel
from openswe.slack.client import convert_mentions_to_slack_format, remove_slack_reaction
from tests.support.slack_api import SlackAPI, slack_api_server

pytestmark = pytest.mark.usefixtures("registry_db")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("@Alice Smith(U012ABCDE) hello @Bob(W034DEFGH)", "<@U012ABCDE> hello <@W034DEFGH>"),
        ("<@U012ABCDE> **MDA digest (UTC)**", "<@U012ABCDE> **MDA digest (UTC)**"),
        ("@team **MDA digest (UTC)**", "@team **MDA digest (UTC)**"),
        ("@team\nUpdates (U012ABCDE)", "@team\nUpdates (U012ABCDE)"),
        ("<@U012ABCDE> @Bob(W034DEFGH)", "<@U012ABCDE> <@W034DEFGH>"),
    ],
)
def test_convert_mentions_preserves_slack_mentions_and_unrelated_parentheses(
    text: str, expected: str
) -> None:
    assert convert_mentions_to_slack_format(text) == expected


@pytest.mark.parametrize(
    "variable",
    ["SLACK_BOT_TOKEN", "SLACK_APP_ID", "SLACK_BOT_USER_ID", "SLACK_BOT_USERNAME"],
)
@pytest.mark.parametrize("value", [None, "   "])
async def test_app_refuses_to_start_with_missing_slack_configuration(
    monkeypatch: pytest.MonkeyPatch, variable: str, value: str | None
) -> None:
    from openswe.api.app import app, lifespan

    monkeypatch.setenv("ALLOWED_GITHUB_USERS", "alice")
    monkeypatch.setenv("MDA_RUNTIME_URL", "http://127.0.0.1:2025")
    monkeypatch.setenv("REMOTE_RUNTIME_TOKEN_SECRET", "test-runtime-secret")
    monkeypatch.delenv("MDA_DEPLOYMENT_ID", raising=False)
    for name in ("SLACK_BOT_TOKEN", "SLACK_APP_ID", "SLACK_BOT_USER_ID", "SLACK_BOT_USERNAME"):
        monkeypatch.setenv(name, "test-value")
    if value is None:
        monkeypatch.delenv(variable)
    else:
        monkeypatch.setenv(variable, value)

    with pytest.raises(http.SlackConfigurationError, match=f"{variable} is required"):
        async with lifespan(app):
            pytest.fail("A deployment without Slack started")


def test_startup_needs_no_signing_secret_and_no_bot_token_agent_auth_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("SLACK_APP_ID", "SLACK_BOT_USER_ID", "SLACK_BOT_USERNAME"):
        monkeypatch.setenv(name, "test-value")
    monkeypatch.delenv("SLACK_SIGNING_SECRET", raising=False)
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("OPEN_SWE_SLACK_TRANSPORT", raising=False)
    monkeypatch.setenv("MDA_DEPLOYMENT_ID", "11111111-1111-4111-8111-111111111111")

    http.validate_slack_startup_config()

    monkeypatch.setenv("OPEN_SWE_SLACK_TRANSPORT", "channel_service")
    with pytest.raises(http.SlackConfigurationError, match="SLACK_BOT_TOKEN is required"):
        http.validate_slack_startup_config()

    monkeypatch.delenv("OPEN_SWE_SLACK_TRANSPORT")
    monkeypatch.delenv("MDA_DEPLOYMENT_ID")
    with pytest.raises(http.SlackConfigurationError, match="SLACK_BOT_TOKEN is required"):
        http.validate_slack_startup_config()


async def test_message_lookup_does_not_hide_missing_slack_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openswe.slack.client import fetch_slack_message_by_ts

    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    with pytest.raises(http.SlackConfigurationError, match="SLACK_BOT_TOKEN is required"):
        await fetch_slack_message_by_ts("C1", "1.0")


async def test_sdk_session_sends_messages_and_closes_on_rate_limit(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "test-token")
    with slack_api_server() as api:
        monkeypatch.setattr(http, "SLACK_API_BASE_URL", api.base_url, raising=False)
        api.respond(
            {"ok": False, "error": "ratelimited"}, status=429, headers={"Retry-After": "30"}
        )
        with pytest.raises(SlackApiError) as raised:
            async with http.SlackClient.bot() as client:
                session = client.session
                await client.chat_postMessage(channel="C1", text="Hello", thread_ts="1.0")
        assert raised.value.response.headers["Retry-After"] == "30"
        assert api.calls == [
            ("chat.postMessage", {"channel": "C1", "text": "Hello", "thread_ts": "1.0"})
        ]
        assert session.closed


async def test_removing_an_absent_reaction_is_already_settled(slack_api: SlackAPI) -> None:
    slack_api.respond({"ok": False, "error": "no_reaction"})
    assert await remove_slack_reaction("C1", "1.0", "x")
    slack_api.respond({"ok": False, "error": "missing_scope"})
    assert not await remove_slack_reaction("C1", "1.0", "x")


async def test_read_thread_tool_paginates_and_resolves_authors(slack_api, grant_tool_access):  # noqa: ANN001
    from openswe.slack.tools.read_thread_messages import slack_read_thread_messages

    grant_tool_access(private=True, slack_context=True)
    slack_api.respond(_PUBLIC_CHANNEL)
    slack_api.respond(
        {
            "ok": True,
            "messages": [{"ts": "1.0", "user": "U1", "text": "First message"}],
            "response_metadata": {"next_cursor": "page2"},
        }
    )
    slack_api.respond(
        {"ok": True, "messages": [{"ts": "2.0", "user": "U1", "text": "Second message"}]}
    )
    slack_api.respond({"ok": True, "user": {"profile": {"display_name": "Alice"}}})
    result = await slack_read_thread_messages("C1", "1.0")
    assert result["success"] is True
    assert result["count"] == 2
    assert "Alice" in result["formatted"]
    assert result["formatted"].index("First message") < result["formatted"].index("Second message")
    assert slack_api.calls == [
        ("conversations.info", {"channel": "C1"}),
        ("conversations.replies", {"channel": "C1", "ts": "1.0", "limit": "200"}),
        (
            "conversations.replies",
            {"channel": "C1", "ts": "1.0", "limit": "200", "cursor": "page2"},
        ),
        ("users.info", {"user": "U1"}),
    ]


@pytest.mark.parametrize("code", ["not_in_channel", "channel_not_found", "thread_not_found"])
async def test_read_thread_tool_reports_source_access_failure(
    slack_api: SlackAPI, grant_tool_access, code: str
) -> None:
    from openswe.slack.tools.read_thread_messages import slack_read_thread_messages

    grant_tool_access(private=True, slack_context=True)
    slack_api.respond(_PUBLIC_CHANNEL)
    slack_api.respond({"ok": False, "error": code})

    result = await slack_read_thread_messages("C1", "1.0")

    assert result["success"] is False
    assert result["slack_error"] == code
    assert code in result["error"]
    if code == "not_in_channel":
        assert "Forwarding a message does not grant access" in result["error"]
        assert "invite Robin" in result["error"]
        assert "upload" in result["error"]
    else:
        assert "invite Robin" not in result["error"]
    if code == "channel_not_found":
        assert "could not be found or accessed" in result["error"]
        assert "Upload" in result["error"]


async def test_read_thread_tool_does_not_report_partial_history_as_success(
    slack_api: SlackAPI, grant_tool_access
) -> None:
    from openswe.slack.tools.read_thread_messages import slack_read_thread_messages

    grant_tool_access(private=True, slack_context=True)
    slack_api.respond(_PUBLIC_CHANNEL)
    slack_api.respond(
        {
            "ok": True,
            "messages": [{"ts": "1.0", "user": "U1", "text": "First message"}],
            "response_metadata": {"next_cursor": "page2"},
        }
    )
    slack_api.respond({"ok": False, "error": "ratelimited"})

    result = await slack_read_thread_messages("C1", "1.0")

    assert result["success"] is False
    assert result["slack_error"] == "rate_limited"
    assert "invite Robin" not in result["error"]


_PUBLIC_CHANNEL = {
    "ok": True,
    "channel": {
        "id": "C1",
        "is_channel": True,
        "is_private": False,
        "is_ext_shared": False,
        "is_pending_ext_shared": False,
    },
}


@pytest.mark.parametrize(
    ("channel_id", "metadata"),
    [
        ("D1", {"ok": True, "channel": {"id": "D1", "is_im": True, "user": "U2"}}),
        (
            "C1",
            {**_PUBLIC_CHANNEL, "channel": {**_PUBLIC_CHANNEL["channel"], "is_ext_shared": True}},
        ),
        ("C1", {"ok": False, "error": "channel_not_found"}),
    ],
)
async def test_read_thread_tool_requires_verified_public_source_in_slack(
    slack_api: SlackAPI, grant_tool_access, channel_id: str, metadata: dict[str, object]
) -> None:
    from openswe.slack.tools.read_thread_messages import slack_read_thread_messages

    grant_tool_access(private=True, slack_context=True)
    slack_api.respond(metadata)

    result = await slack_read_thread_messages(channel_id, "1.0")

    assert result["success"] is False
    assert slack_api.calls == [("conversations.info", {"channel": channel_id})]


_OWN_DM = {"ok": True, "channel": {"id": "D1", "is_im": True, "user": "U1"}}


async def test_read_thread_tool_reads_the_askers_own_dm(
    slack_api: SlackAPI, grant_tool_access
) -> None:  # noqa: ANN001
    from openswe.slack.tools.read_thread_messages import slack_read_thread_messages
    from openswe.tools.access import SlackOwnDM

    grant_tool_access(private=True, slack_context=True, slack_own_dm=SlackOwnDM("D1", "U1"))
    slack_api.respond(_OWN_DM)
    slack_api.respond({"ok": True, "messages": [{"ts": "1.0", "text": "Earlier ask"}]})

    result = await slack_read_thread_messages("D1", "1.0")

    assert result["success"] is True
    assert "Earlier ask" in result["formatted"]
    assert slack_api.calls[0] == ("conversations.info", {"channel": "D1"})


async def test_read_channel_tool_reads_the_askers_own_dm(
    slack_api: SlackAPI, grant_tool_access
) -> None:  # noqa: ANN001
    from openswe.slack.tools.read_channel_messages import slack_read_channel_messages
    from openswe.tools.access import SlackOwnDM

    grant_tool_access(private=True, slack_context=True, slack_own_dm=SlackOwnDM("D1", "U1"))
    slack_api.respond(_OWN_DM)
    slack_api.respond({"ok": True, "messages": [{"ts": "0.5", "text": "Earlier ask"}]})

    assert (await slack_read_channel_messages("D1"))["success"] is True


@pytest.mark.parametrize(
    ("channel_id", "metadata"),
    [
        # Another person's DM with the bot: the exception covers only the run's own DM.
        ("D2", {"ok": True, "channel": {"id": "D2", "is_im": True, "user": "U2"}}),
        # Slack says someone else is on the other side of the run's DM.
        ("D1", {"ok": True, "channel": {"id": "D1", "is_im": True, "user": "U2"}}),
        # Not a one-to-one DM.
        ("D1", {"ok": True, "channel": {"id": "D1", "is_mpim": True, "user": "U1"}}),
        ("D1", {"ok": False, "error": "channel_not_found"}),
    ],
)
async def test_own_dm_exception_refuses_before_reading(
    slack_api: SlackAPI,
    grant_tool_access,
    channel_id: str,
    metadata: dict[str, object],  # noqa: ANN001
) -> None:
    from openswe.slack.tools.read_channel_messages import slack_read_channel_messages
    from openswe.slack.tools.read_thread_messages import slack_read_thread_messages
    from openswe.tools.access import SlackOwnDM

    grant_tool_access(private=True, slack_context=True, slack_own_dm=SlackOwnDM("D1", "U1"))
    slack_api.respond(metadata)
    assert (await slack_read_thread_messages(channel_id, "1.0"))["success"] is False
    slack_api.respond(metadata)
    assert (await slack_read_channel_messages(channel_id))["success"] is False

    assert {call[0] for call in slack_api.calls} == {"conversations.info"}


async def test_read_thread_tool_outside_slack_reads_public_channels_only(
    slack_api, grant_tool_access
):  # noqa: ANN001
    from openswe.slack.tools.read_thread_messages import slack_read_thread_messages

    grant_tool_access(private=True)

    slack_api.respond({"ok": True, "channel": {"id": "C1", "is_channel": True, "is_private": True}})
    refused = await slack_read_thread_messages("C1", "1.0")
    assert refused["success"] is False
    assert isinstance(refused["error"], str) and "public" in refused["error"]
    assert [call[0] for call in slack_api.calls] == ["conversations.info"]

    slack_api.respond(_PUBLIC_CHANNEL)
    slack_api.respond(
        {
            "ok": True,
            "messages": [
                {"ts": "1.0", "user": "U1", "text": "Who broke the build?"},
                {"ts": "1.1", "user": "U1", "text": "Never mind, it was me"},
            ],
        }
    )
    slack_api.respond({"ok": True, "user": {"profile": {"display_name": "Alice"}}})
    result = await slack_read_thread_messages("C1", "1.0")
    assert result["success"] is True
    assert result["count"] == 2
    assert "Never mind, it was me" in result["formatted"]


@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("private", [False, True])
async def test_breakout_uses_fresh_channel_cache(
    slack_api: SlackAPI, monkeypatch: pytest.MonkeyPatch, stale: bool, private: bool
) -> None:
    channel = SlackChannel(
        id="C2",
        payload={
            "id": "C2",
            "is_channel": True,
            "is_private": private,
            "is_ext_shared": False,
            "is_pending_ext_shared": False,
        },
    )
    channel.fetched_at = datetime.now(UTC) - (PAYLOAD_TTL if stale else timedelta())
    source = SlackChannel(id="C1", payload={**channel.payload, "is_private": False})
    source.fetched_at = channel.fetched_at
    monkeypatch.setattr(
        SlackChannel,
        "_row",
        AsyncMock(side_effect=lambda channel_id: source if channel_id == "C1" else channel),
    )
    if stale:
        slack_api.respond({"ok": False, "error": "channel_not_found"})

    error = await BreakoutDestination("C2").channel_error("C1")

    if stale:
        assert error is not None and "Could not find or access" in error
        assert len(slack_api.calls) == 1
    else:
        assert (error is not None) is private
        assert not slack_api.calls


@pytest.mark.parametrize("failed_channel", ["C1", "C2"])
@pytest.mark.parametrize(
    "status,code,headers,retry_after",
    [
        (429, "ratelimited", {"Retry-After": "12"}, 12),
        (200, "channel_not_found", {}, None),
    ],
)
async def test_breakout_distinguishes_unavailable_channel_verification(
    slack_api: SlackAPI,
    failed_channel: str,
    status: int,
    code: str,
    headers: dict[str, str],
    retry_after: int | None,
) -> None:
    if failed_channel == "C2":
        slack_api.respond(_PUBLIC_CHANNEL)
    slack_api.respond({"ok": False, "error": code}, status=status, headers=headers)

    error = await BreakoutDestination("C2").channel_error("C1")

    assert error is not None
    assert f"<#{failed_channel}>" in error
    if retry_after is not None:
        assert "temporarily unavailable" in error
        assert f"Try again in {retry_after} seconds" in error
        assert "make sure Robin has access" not in error
    else:
        assert "Could not find or access" in error
        assert "make sure Robin has access" in error
        assert "Try again" not in error


async def test_read_channel_tool_refuses_a_private_channel(slack_api, grant_tool_access):  # noqa: ANN001
    from openswe.slack.tools.read_channel_messages import slack_read_channel_messages

    grant_tool_access(private=True)

    slack_api.respond({"ok": True, "channel": {"id": "C1", "is_channel": True, "is_private": True}})
    result = await slack_read_channel_messages("C1")

    assert result["success"] is False
    error = result["error"]
    assert isinstance(error, str) and "public" in error
    assert [call[0] for call in slack_api.calls] == ["conversations.info"]


@pytest.mark.parametrize(
    "status,data,headers,expected",
    [
        (429, [], {"Retry-After": "12"}, 429),
        (429, None, {"Retry-After": "12"}, 429),
        (200, "upstream error", {"Content-Type": "text/plain"}, 502),
        (429, "upstream error", {"Content-Type": "text/plain", "Retry-After": "12"}, 429),
    ],
)
async def test_malformed_response_preserves_rate_limit_metadata(
    slack_api, status, data, headers, expected
):
    slack_api.respond(data, status=status, headers=headers)
    with pytest.raises(HTTPException) as raised:
        async with http.slack_http_errors(), http.SlackClient.bot() as client:
            await client.users_info(user="U1")
    assert raised.value.status_code == expected
    if expected == 429:
        assert raised.value.headers == {"Retry-After": "12"}


async def test_channel_checks_coalesce_but_later_checks_are_fresh(slack_api: SlackAPI) -> None:
    slack_api.respond(_PUBLIC_CHANNEL)

    async def check() -> object:
        async with http.SlackClient.bot() as client:
            return (await client.conversations_info(channel="C1"))["channel"]

    results = await asyncio.gather(*(check() for _ in range(20)))
    assert all(result == _PUBLIC_CHANNEL["channel"] for result in results)
    assert len(slack_api.calls) == 1

    external = {**_PUBLIC_CHANNEL["channel"], "is_ext_shared": True}
    slack_api.respond({"ok": True, "channel": external})
    assert await check() == external
    assert len(slack_api.calls) == 2


async def test_cancelling_first_check_does_not_close_shared_request(slack_api: SlackAPI) -> None:
    started, release = threading.Event(), threading.Event()

    def respond(*_args: object) -> tuple[int, object, dict[str, str]]:
        started.set()
        assert release.wait(timeout=2)
        return 200, _PUBLIC_CHANNEL, {}

    slack_api.handler = respond

    async def check() -> object:
        async with http.SlackClient.bot() as client:
            return await client.conversations_info(channel="C1")

    first = asyncio.create_task(check())
    try:
        assert await asyncio.to_thread(started.wait, 2)
        second = asyncio.create_task(check())
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        assert (await second)["channel"] == _PUBLIC_CHANNEL["channel"]
        assert len(slack_api.calls) == 1
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)


async def test_channel_rate_limit_is_shared_across_replicas_but_not_tokens_or_methods(
    slack_api: SlackAPI,
    registry_db: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from sqlalchemy import text

    from openswe.database.postgres import transaction

    slack_api.respond(
        {"ok": False, "error": "ratelimited", "secret": "must-not-log"},
        status=429,
        headers={"Retry-After": "30"},
    )
    async with http.SlackClient.bot() as client:
        with pytest.raises(SlackApiError):
            await client.conversations_info(channel="C1")
        http._CHANNEL_INFO.clear()
        with pytest.raises(SlackApiError) as raised:
            await client.conversations_info(channel="COTHER")
        assert http.slack_error(raised.value).startswith("rate_limited")
        assert len(slack_api.calls) == 1
        await client.auth_test()
        monkeypatch.setenv("SLACK_BOT_TOKEN", "another-token")
        slack_api.respond(_PUBLIC_CHANNEL)
        async with http.SlackClient.bot() as other:
            await other.conversations_info(channel="C1")
        async with transaction() as conn:
            await conn.execute(text("UPDATE event_claim SET expires_at = clock_timestamp()"))
        slack_api.respond(_PUBLIC_CHANNEL)
        assert (await client.conversations_info(channel="C1"))["channel"] == _PUBLIC_CHANNEL[
            "channel"
        ]
    assert [call[0] for call in slack_api.calls] == [
        "conversations.info",
        "auth.test",
        "conversations.info",
        "conversations.info",
    ]
    failure = next(record for record in caplog.records if hasattr(record, "slack_method"))
    assert failure.slack_error == "ratelimited"
    assert failure.slack_status == 429
    assert failure.slack_retry_after == 30
    assert "must-not-log" not in repr(failure.__dict__)
    assert "test-slack-token" not in repr(failure.__dict__)


async def test_failed_channel_lookup_backs_off_without_serving_previous_permissions(
    slack_api: SlackAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 0.0
    monkeypatch.setattr(http, "monotonic", lambda: now)
    async with http.SlackClient.bot() as client:
        slack_api.respond(_PUBLIC_CHANNEL)
        await client.conversations_info(channel="C1")
        slack_api.respond({"ok": False, "error": "fatal_error"}, status=503)
        for _ in range(3):
            with pytest.raises(SlackApiError):
                await client.conversations_info(channel="C1")
        assert len(slack_api.calls) == 2
        now = 3
        external = {**_PUBLIC_CHANNEL["channel"], "is_ext_shared": True}
        slack_api.respond({"ok": True, "channel": external})
        assert (await client.conversations_info(channel="C1"))["channel"] == external
        assert len(slack_api.calls) == 3


@pytest.mark.parametrize(
    "status,code,delay",
    [
        (429, "ratelimited", 17),
        (503, "unavailable", 60),
        (200, "internal_error", 60),
        (200, "channel_not_found", None),
        (200, "not_in_channel", None),
        (200, "missing_scope", None),
        (403, "invalid_auth", None),
    ],
)
async def test_channel_context_distinguishes_transient_and_definitive_failures(
    slack_api: SlackAPI,
    status: int,
    code: str,
    delay: int | None,
) -> None:
    from openswe.webhooks.common import resolve_slack_channel_context

    slack_api.respond(
        {"ok": False, "error": code},
        status=status,
        headers={"Retry-After": "17"} if status == 429 else {},
    )
    context = await resolve_slack_channel_context("C1", use_cache=False)
    assert not context.allows_operations
    assert context.lookup_retry_after == delay
    assert "lookup_retry_after" not in context.dump()


async def test_read_thread_tool_refuses_shared_thread_without_calling_slack(
    slack_api: SlackAPI, grant_tool_access
):  # noqa: ANN001
    from openswe.slack.tools.read_thread_messages import slack_read_thread_messages

    grant_tool_access(private=False)

    refused = await slack_read_thread_messages("C1", "1.0")
    assert refused["success"] is False
    assert refused["error"]
    assert not slack_api.calls
