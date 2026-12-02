import asyncio
import json
import threading
import urllib.request
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx2
import pytest
from fastapi import BackgroundTasks
from sqlalchemy import text
from starlette.requests import Request
from starlette.types import Message

from openswe.database import transaction
from openswe.slack import routes
from openswe.slack.channels import SlackChannel
from openswe.slack.payloads import SlackChannelContext
from openswe.webhooks import common, event_log
from openswe.webhooks.event_log import RETAINED_DAYS, EventLog, EventLogQuery, EventRefs


async def test_posthog_webhook_excludes_raw_payload_and_keeps_unlinked_events(monkeypatch):
    from openswe.analytics import posthog
    from openswe.webhooks.event_log import LoggedEvent

    monkeypatch.setenv("POSTHOG_API_KEY", "test-key")
    monkeypatch.setenv("DD_ENV", "staging")
    requests: list[dict[str, object]] = []

    async def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        return httpx2.Response(200)

    monkeypatch.setattr(posthog, "pooled_transport", lambda **kwargs: httpx2.MockTransport(respond))
    event = LoggedEvent(
        source="github",
        event_type="issue_comment",
        delivery_id="delivery-1",
        received_at=datetime.now(UTC),
        user_id=None,
        repository_id=None,
        pull_request_id=None,
        payload={
            "action": "created",
            "repository": {"full_name": "acme/widgets"},
            "comment": {"body": "private content"},
        },
    )
    await posthog.record_webhook(event)
    assert requests[0]["properties"]["distinct_id"] == "open-swe:webhook:github"
    assert requests[0]["event"] == "Webhook Received"
    assert requests[0]["properties"]["repo"] == "acme/widgets"
    assert "private content" not in json.dumps(requests)
    assert requests[0]["properties"]["action"] == "created"
    assert requests[0]["properties"]["environment"] == "staging"
    user_id = uuid4()
    from openswe.users import User

    monkeypatch.setattr(User, "for_login", AsyncMock(return_value=User(id=user_id)))
    await posthog.record_webhook(event.model_copy(update={"user_id": user_id}))
    for name in ("usage", "MCP Tool Called"):
        await posthog.record_usage(
            login="alice",
            email="alice@example.com",
            name=name,
            properties={
                "inputs": "private inputs",
                "results": "private results",
                "tool": "safe_tool",
                "is_error": False,
            },
        )
    assert {request["properties"]["distinct_id"] for request in requests[1:]} == {str(user_id)}
    assert requests[2]["properties"]["$set"] == {
        "email": "alice@example.com",
        "github_login": "alice",
    }
    for email in (None, ""):
        await posthog.record_usage(login="alice", email=email, name="usage", properties={})
        assert requests[-1]["properties"]["$set"] == {"github_login": "alice"}
    monkeypatch.setattr(User, "for_login", AsyncMock(return_value=None))
    await posthog.record_usage(
        login="unknown",
        email=None,
        name="usage",
        properties={},
    )
    assert "private inputs" not in json.dumps(requests)
    assert "private results" not in json.dumps(requests)
    assert requests[3]["properties"]["tool"] == "safe_tool"
    assert requests[3]["properties"]["is_error"] is False
    author_id = uuid4()
    monkeypatch.setattr(posthog.PullRequest, "author_user_id_of", AsyncMock(return_value=author_id))
    bot_comment = event.model_copy(
        update={
            "pull_request_id": uuid4(),
            "payload": {
                **event.payload,
                "sender": {"id": 41898282, "login": "github-actions[bot]", "type": "Bot"},
            },
        }
    )
    await posthog.record_webhook(bot_comment)
    assert requests[-1]["properties"]["distinct_id"] == "github:41898282"
    assert requests[-1]["properties"]["$process_person_profile"] is True
    assert requests[-1]["properties"]["$set"] == {
        "is_bot": True,
        "github_login": "github-actions[bot]",
    }
    assert requests[-1]["properties"]["pull_request_author_id"] == str(author_id)
    owner_id = uuid4()
    await posthog.record_webhook(
        bot_comment.model_copy(update={"visibility": "private", "visible_to_user_id": owner_id})
    )
    assert requests[-1]["properties"]["distinct_id"] == str(owner_id)
    assert requests[-1]["properties"]["visibility"] == "private"
    assert not {"repo", "repository_id", "pull_request_id", "pull_request_author_id"} & set(
        requests[-1]["properties"]
    )
    await posthog.record_webhook(
        event.model_copy(
            update={
                "source": "slack",
                "event_type": "message",
                "payload": {"event": {"message": {"bot_id": "B123"}}},
            }
        )
    )
    assert requests[-1]["properties"]["distinct_id"] == "slack:B123"
    assert requests[-1]["properties"]["sender_type"] == "bot"
    monkeypatch.delenv("POSTHOG_API_KEY")
    await posthog.record_webhook(event)
    assert len(requests) == 9


class TestPostHogProxy:
    def system_bypass(self, host: str) -> bool:
        ready = threading.Event()
        self.loop.call_soon_threadsafe(ready.set)
        self.responsive = ready.wait(timeout=1)
        return urllib.request._proxy_bypass_macosx_sysconf(
            host, {"exclude_simple": False, "exceptions": ["127.0.0.0/8"]}
        )

    async def respond(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        try:
            while line := await reader.readline():
                headers = await reader.readuntil(b"\r\n\r\n")
                self.requests.append(line.rstrip())
                if line.startswith(b"CONNECT"):
                    writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
                    await writer.drain()
                    return
                for header in headers.split(b"\r\n"):
                    if header.lower().startswith(b"content-length:"):
                        await reader.readexactly(int(header.split(b":", 1)[1]))
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            self.closed.put_nowait(None)

    @pytest.mark.parametrize(
        "scheme,bypass,proxy_name,prefix",
        [
            ("http", "", "HTTP_PROXY", "http://"),
            ("https", "", "HTTPS_PROXY", "http://"),
            ("http", "127.0.0.1", "HTTP_PROXY", "http://"),
            ("http", "127.0.0.0/8", "HTTP_PROXY", "http://"),
            ("http", "system", "HTTP_PROXY", "http://"),
            ("http", "", "HTTP_PROXY", ""),
            ("http", "", "ALL_PROXY", "http://"),
        ],
    )
    async def test_capture_routes_through_environment_proxy(
        self, monkeypatch, scheme, bypass, proxy_name, prefix
    ):
        from openswe.analytics import posthog
        from openswe.utils import http_pool
        from openswe.utils.http_pool import close_pool

        self.requests: list[bytes] = []
        self.connections = 0
        self.closed: asyncio.Queue[None] = asyncio.Queue()
        for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
            monkeypatch.delenv(name, raising=False)
            monkeypatch.delenv(name.upper(), raising=False)
        monkeypatch.setenv("POSTHOG_API_KEY", "test-key")
        server = await asyncio.start_server(self.respond, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            host = f"127.0.0.1:{port}" if bypass else "localhost:1"
            monkeypatch.setenv("POSTHOG_HOST", f"{scheme}://{host}")
            proxy = "http://127.0.0.1:1" if bypass else f"{prefix}127.0.0.1:{port}"
            if bypass == "system":
                monkeypatch.setattr(http_pool, "getproxies", lambda: {"http": proxy})
                self.loop = asyncio.get_running_loop()
                self.responsive = False
                monkeypatch.setattr(http_pool, "proxy_bypass", self.system_bypass)
            else:
                monkeypatch.setenv(proxy_name, proxy)
                monkeypatch.setenv("NO_PROXY", bypass)
            try:
                count = 1 if scheme == "https" else 2
                for _ in range(count):
                    await posthog._capture("usage", {"distinct_id": "test-user"})
                assert self.connections == 1
                if scheme == "https":
                    assert self.requests == [b"CONNECT localhost:1 HTTP/1.1"]
                else:
                    target = b"/i/v0/e/" if bypass else b"http://localhost:1/i/v0/e/"
                    assert self.requests == [b"POST " + target + b" HTTP/1.1"] * 2
                await close_pool()
                await asyncio.wait_for(self.closed.get(), timeout=2)
                if scheme == "http":
                    await posthog._capture("usage", {"distinct_id": "test-user"})
                    assert self.connections == 2
            finally:
                await close_pool()
                if scheme == "http":
                    await asyncio.wait_for(self.closed.get(), timeout=2)
            if bypass == "system":
                assert self.responsive, "System proxy evaluation blocked the event loop"


async def _partitions() -> set[str]:
    async with transaction() as conn:
        rows = await conn.execute(
            text(
                "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
                "WHERE i.inhparent = 'event_log'::regclass"
            )
        )
        return set(rows.scalars().all())


async def test_kinds_name_actions_and_narrow_by_prefix(registry_db: None) -> None:
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/mda/channel-api/record_github_delivery",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
        }
    )
    since = datetime.now(UTC)
    for event_type, payload in (
        ("pull_request", {"action": "opened", "number": 1}),
        ("pull_request", {"action": "opened", "number": 2}),
        ("pull_request", {"action": "closed", "number": 1}),
        ("pull_request_review", {"action": "submitted"}),
        ("push", {"ref": "refs/heads/main"}),
    ):
        await EventLog.record(
            request, json.dumps(payload).encode(), "github", event_type=event_type
        )

    kinds = await EventLog.kinds(since)
    assert [(kind.event_type, kind.count) for kind in kinds] == [
        ("pull_request.closed", 1),
        ("pull_request.opened", 2),
        ("pull_request_review.submitted", 1),
        ("push", 1),
    ]
    narrowed = await EventLog.kinds(since, source="github", event_type="pull_request")
    assert [kind.event_type for kind in narrowed] == ["pull_request.closed", "pull_request.opened"]
    assert all(kind.payload_shape is None for kind in narrowed)
    (opened,) = await EventLog.kinds(since, source="github", event_type="pull_request.opened")
    assert opened.payload_shape == {"action": "string", "number": "number"}
    window = {"start_time": since, "end_time": datetime.now(UTC), "source": "github"}
    prefixed = await EventLog.search(EventLogQuery(**window, event_type_prefix="pull_request"))
    assert sorted(event.event_type for event in prefixed.items) == [
        "pull_request.closed",
        "pull_request.opened",
        "pull_request.opened",
    ]
    pages = []
    cursor = None
    while True:
        page = await EventLog.search(
            EventLogQuery(**window, event_type_prefix="pull_request", limit=1, cursor=cursor)
        )
        pages += page.items
        if page.cursor is None:
            break
        cursor = page.cursor
    assert len(pages) == 3

    window = {"start_time": since, "end_time": datetime.now(UTC)}
    first = await EventLog.search(
        EventLogQuery(**window, source="github", event_type="pull_request.opened", limit=1)
    )
    assert [event.payload for event in first.items] == [{"action": "opened", "number": 2}]
    rest = await EventLog.search(
        EventLogQuery(
            **window, source="github", event_type="pull_request.opened", cursor=first.cursor
        )
    )
    assert [event.payload for event in rest.items] == [{"action": "opened", "number": 1}]
    assert rest.cursor is None


async def test_rotation_keeps_the_retained_days_and_tomorrow(registry_db: None) -> None:
    first = date(2026, 9, 1)
    await EventLog.rotate_partitions(first)
    assert await _partitions() == {"event_log_20260901", "event_log_20260902"}

    today = first + timedelta(days=RETAINED_DAYS)
    await EventLog.rotate_partitions(today)
    assert await _partitions() == {
        f"event_log_{day.strftime('%Y%m%d')}"
        for day in (first + timedelta(days=1), today, today + timedelta(days=1))
    }


async def test_record_creates_its_partition_and_stores_form_bodies_as_objects(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openswe.analytics import posthog

    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_export(event: event_log.LoggedEvent) -> None:
        started.set()
        await release.wait()

    monkeypatch.setattr(posthog, "record_webhook", slow_export)
    monkeypatch.setattr(
        "openswe.slack.channels.SlackChannel.load",
        AsyncMock(
            return_value=SlackChannel.from_payload(
                {
                    "id": "CPUBLIC",
                    "is_channel": True,
                    "is_member": True,
                    "is_private": False,
                    "is_im": False,
                    "is_mpim": False,
                }
            )
        ),
    )
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/webhooks/slack/commands",
            "query_string": b"",
            "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
        }
    )

    try:
        await asyncio.wait_for(
            EventLog.record(
                request,
                b"command=%2Foswe&text=hello+there",
                "slack",
                event_type="/oswe",
                delivery_id="trigger-1",
                refs=EventRefs(slack_channel_id="CPUBLIC"),
            ),
            timeout=2,
        )
        await asyncio.wait_for(started.wait(), timeout=2)
    finally:
        release.set()
        await asyncio.gather(*event_log._POSTHOG_TASKS)

    async with transaction() as conn:
        row = (
            await conn.execute(
                text("SELECT source, endpoint, event_type, delivery_id, payload FROM event_log")
            )
        ).one()
    assert tuple(row) == (
        "slack",
        "/webhooks/slack/commands",
        "/oswe",
        "trigger-1",
        {"command": "/oswe", "text": "hello there"},
    )


async def test_slack_event_log_reuses_directory_without_fetching_permissions(
    registry_db: None,
    slack_api,
) -> None:
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/webhooks/slack",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
        }
    )
    refs = EventRefs(slack_channel_id="CLOG")
    await SlackChannel.save_all(
        {
            "id": "CLOG",
            "is_channel": True,
            "is_private": False,
            "is_member": True,
            "is_im": False,
            "is_mpim": False,
        }
    )
    assert await EventLog.record(request, b"{}", "slack", refs=refs)
    assert slack_api.calls == []
    async with transaction() as conn:
        count = await conn.scalar(text("SELECT count(*) FROM event_log"))
    assert count == 1


async def test_record_links_a_github_pr_comment_to_its_rows(registry_db: None) -> None:
    ids = {name: uuid4() for name in ("user", "repository", "pull_request")}
    async with transaction() as conn:
        for statement in (
            "INSERT INTO users (id, display_name) VALUES (:user, 'Ada')",
            "INSERT INTO user_identity (user_id, provider, external_id) "
            "VALUES (:user, 'github', '42')",
            "UPDATE user_identity SET login = 'ada-gh' WHERE user_id = :user",
            "INSERT INTO repository (id, key, full_name) "
            "VALUES (:repository, 'acme/widgets', 'acme/widgets')",
            "INSERT INTO pull_request (id, repository_id, number, owner, repo) "
            "VALUES (:pull_request, :repository, 7, 'acme', 'widgets')",
        ):
            await conn.execute(text(statement), ids)
    body = json.dumps(
        {
            "repository": {"full_name": "Acme/Widgets"},
            "sender": {"id": 42},
            "issue": {"number": 7, "pull_request": {"url": "https://example.test/pulls/7"}},
        }
    ).encode()
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/mda/channel-api/record_github_delivery",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
        }
    )

    await EventLog.record(request, body, "github", refs=EventRefs.github(body))

    async with transaction() as conn:
        row = (
            await conn.execute(
                text("SELECT user_id, workspace_id, repository_id, pull_request_id FROM event_log")
            )
        ).one()
    assert tuple(row) == (ids["user"], None, ids["repository"], ids["pull_request"])
    now = datetime.now(UTC)
    page = await EventLog.search(
        EventLogQuery(start_time=now - timedelta(hours=1), end_time=now, user_id=ids["user"])
    )
    (event,) = page.items
    assert (
        event.user_name,
        event.repository_name,
        event.pull_request_name,
    ) == ("Ada", "acme/widgets", "acme/widgets#7")
    assert [user.id for user in await EventLog.users("ada-g")] == [ids["user"]]
    assert await EventLog.users("%") == []


async def test_a_delivery_asked_about_again_is_logged_and_wakes_threads_once(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openswe.webhooks.event_subscriptions import EventSubscription

    wake = AsyncMock(return_value=True)
    monkeypatch.setattr(EventSubscription, "deliver", wake)
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/mda/channel-api/record_linear_delivery",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
        }
    )
    body = json.dumps({"type": "Comment", "action": "create"}).encode()

    for _ in range(2):
        assert await EventLog.record_once(
            request, body, "linear", event_type="Comment", delivery_id="delivery-1"
        )

    async with transaction() as conn:
        count = await conn.scalar(text("SELECT count(*) FROM event_log"))
    assert count == 1
    assert wake.await_count == 1


@pytest.mark.parametrize("kind", ["message", "me_message", "edit", "multiple", "unknown"])
async def test_slack_event_links_a_single_known_pr_without_dispatching(
    registry_db: None,
    monkeypatch: pytest.MonkeyPatch,
    kind: Literal["message", "me_message", "edit", "multiple", "unknown"],
) -> None:
    monkeypatch.setattr(
        "openswe.slack.channels.SlackChannel.load",
        AsyncMock(
            return_value=SlackChannel.from_payload(
                {
                    "id": "CPUBLIC",
                    "is_channel": True,
                    "is_member": True,
                    "is_private": False,
                    "is_im": False,
                    "is_mpim": False,
                }
            )
        ),
    )
    monkeypatch.setattr(common, "verify_slack_signature", lambda **kwargs: True)
    monkeypatch.setattr(
        "openswe.routing.channel_rules.handle_slack_event", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        common,
        "resolve_slack_channel_context",
        AsyncMock(return_value=SlackChannelContext(is_ext_shared=True)),
    )
    dispatch = AsyncMock()
    monkeypatch.setattr(common, "resolve_slack_thread_id", dispatch)
    ids = {name: uuid4() for name in ("user", "repository", "pull_request")}
    async with transaction() as conn:
        for statement in (
            "INSERT INTO users (id) VALUES (:user)",
            "INSERT INTO user_identity (user_id, provider, external_id) VALUES (:user, 'slack', 'U1')",
            "INSERT INTO repository (id, key, full_name) VALUES (:repository, 'acme/widgets', 'acme/widgets')",
            "INSERT INTO pull_request (id, repository_id, number, owner, repo) VALUES (:pull_request, :repository, 7, 'acme', 'widgets')",
        ):
            await conn.execute(text(statement), ids)
    message = {
        "ts": "1786573369.551099",
        "thread_ts": "1786573300.000000",
        "user": "U1",
        "text": "<http://www.github.com/Acme/Widgets/pull/7/files|PR> https://github.com/acme/widgets/pull/7",
    }
    if kind == "multiple":
        message["text"] += " https://github.com/acme/widgets/pull/8"
    elif kind == "unknown":
        message["text"] = "https://github.com/acme/widgets/pull/99"
    event = (
        {
            "type": "message",
            "channel": "C1",
            "subtype": "message_changed",
            "message": {
                **message,
                "text": "",
                "blocks": [{"type": "section", "text": message["text"]}],
            },
            "previous_message": {**message, "text": "https://github.com/acme/widgets/pull/8"},
        }
        if kind == "edit"
        else {"type": "message", "channel": "C1", **message}
    )
    if kind == "me_message":
        event["subtype"] = "me_message"
    payload = {"type": "event_callback", "team_id": "T1", "event_id": "Ev1", "event": event}
    body = json.dumps(payload).encode()

    async def receive() -> Message:
        return {"type": "http.request", "body": body, "more_body": False}

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/webhooks/slack",
            "query_string": b"",
            "headers": [],
        },
        receive,
    )
    tasks = BackgroundTasks()
    response = await routes.slack_webhook(request, tasks)
    await tasks()
    assert response["status"] == "ignored"
    dispatch.assert_not_awaited()
    async with transaction() as conn:
        row = (
            await conn.execute(
                text("SELECT user_id, repository_id, pull_request_id FROM event_log")
            )
        ).one()
    assert tuple(row) == (
        ids["user"],
        None if kind == "multiple" else ids["repository"],
        ids["pull_request"] if kind in {"message", "me_message", "edit"} else None,
    )
    if kind == "me_message":
        async with transaction() as conn:
            link = (
                await conn.execute(text("SELECT thread_ts, pr_url FROM slack_pull_request_link"))
            ).one()
        assert tuple(link) == ("1786573300.000000", "https://github.com/acme/widgets/pull/7")


async def test_dropped_events_are_not_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    from openswe.webhooks import event_log

    monkeypatch.setattr(event_log, "DROPPED_EVENTS", frozenset({"slack:message"}))
    append = AsyncMock()
    monkeypatch.setattr(event_log.EventLog, "append", append)

    assert await event_log.EventLog.record_once(
        MagicMock(), b"{}", "slack", event_type="message", delivery_id="d-1"
    )
    assert await event_log.EventLog.record(MagicMock(), b"{}", "slack", event_type="message")
    append.assert_not_awaited()


async def test_dropped_events_match_their_action(monkeypatch: pytest.MonkeyPatch) -> None:
    from openswe.webhooks import event_log

    monkeypatch.setattr(event_log, "DROPPED_EVENTS", frozenset({"github:check_run.completed"}))

    assert event_log.EventLog.dropped("github", "check_run", action="completed")
    assert not event_log.EventLog.dropped("github", "check_run", action="created")
    assert await event_log.EventLog.record(
        MagicMock(headers={}), b'{"action": "completed"}', "github", event_type="check_run"
    )


class TestConcurrentEventStorage:
    async def test_retry_waits_for_failed_insert_then_stores(
        self, registry_db: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from contextlib import asynccontextmanager

        entered, release, concurrent = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original = event_log.transaction
        calls = 0

        @asynccontextmanager
        async def failing_transaction():
            nonlocal calls
            calls += 1
            first = calls == 1
            async with original() as conn:
                if not first:
                    concurrent.set()
                yield conn
                if first:
                    entered.set()
                    await release.wait()
                    raise RuntimeError("insert rolled back")

        await EventLog.ensure_partitions()
        monkeypatch.setattr(event_log, "transaction", failing_transaction)
        request = Request({"type": "http", "path": "/webhooks/rollout", "headers": []})
        first = asyncio.create_task(
            EventLog.record_once(
                request, b"{}", "deployment", event_type="deployed", delivery_id="concurrent"
            )
        )
        await entered.wait()
        second = asyncio.create_task(
            EventLog.record_once(
                request, b"{}", "deployment", event_type="deployed", delivery_id="concurrent"
            )
        )
        await concurrent.wait()
        assert not second.done()
        release.set()
        assert await first is False
        assert await second is True
        async with original() as conn:
            assert await conn.scalar(text("SELECT count(*) FROM event_log")) == 1


async def test_historical_internal_events_remain_admin_only_robin_history(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(event_log, "_ROTATED_AT", None)
    since = datetime.now(UTC) - timedelta(hours=1)
    assert await EventLog.append(
        "robin", {"current": True}, event_type="history", delivery_id="current"
    )
    async with transaction() as conn:
        await conn.execute(
            text(
                "INSERT INTO event_log (source, endpoint, event_type, delivery_id, payload) "
                "VALUES ('workspace', '', 'history', 'historical', '{\"old\": true}'::jsonb)"
            )
        )
    assert await EventLog.kinds(since, source="robin", event_type="history") == []
    (kind,) = await EventLog.kinds(since, source="robin", event_type="history", admin=True)
    assert kind.count == 2
    assert kind.payload_shape == {"old": "boolean"}
    page = await EventLog.search(
        EventLogQuery(start_time=since, end_time=datetime.now(UTC), source="robin")
    )
    assert len(page.items) == 2
    assert {item.source for item in page.items} == {"robin"}


async def test_check_in_reads_what_others_did_on_a_persons_pull_requests(
    registry_db: None,
) -> None:
    ids = {name: uuid4() for name in ("user", "other", "repository", "pull_request")}
    async with transaction() as conn:
        for statement in (
            "INSERT INTO users (id, display_name) VALUES (:user, 'Ada'), (:other, 'Bo')",
            "INSERT INTO user_identity (user_id, provider, external_id, login) "
            "VALUES (:user, 'github', '42', 'ada-gh')",
            "INSERT INTO repository (id, key, full_name) "
            "VALUES (:repository, 'acme/widgets', 'acme/widgets')",
            "INSERT INTO pull_request (id, repository_id, number, owner, repo) "
            "VALUES (:pull_request, :repository, 7, 'acme', 'widgets')",
        ):
            await conn.execute(text(statement), ids)
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/mda/channel-api/record_github_delivery",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
        }
    )
    since = datetime.now(UTC) - timedelta(minutes=1)

    async def deliver(event_type: str, payload: dict[str, object], **kwargs: object) -> None:
        body = json.dumps(
            {"repository": {"full_name": "acme/widgets"}, "pull_request": {"number": 7}, **payload}
        ).encode()
        await EventLog.record(
            request, body, "github", event_type=event_type, refs=EventRefs.github(body), **kwargs
        )

    await deliver("pull_request_review", {"action": "submitted", "sender": {"id": 99}})
    await deliver("pull_request_review", {"action": "submitted", "sender": {"id": 42}})
    await deliver(
        "pull_request_review",
        {"action": "dismissed", "sender": {"id": 99}},
        visibility="private",
        visible_to_user_id=ids["other"],
    )
    await deliver("issue_comment", {"action": "created", "sender": {"id": 7, "type": "Bot"}})
    await deliver(
        "pull_request",
        {"action": "review_requested", "requested_reviewer": {"login": "Ada-GH"}},
    )

    events = await EventLog.on_pull_requests(
        [ids["pull_request"]], viewer_id=ids["user"], since=since, per_pull_request=10, limit=10
    )
    assert sorted(event.event_type for event in events) == [
        "pull_request.review_requested",
        "pull_request_review.submitted",
    ]
    (newest,) = await EventLog.on_pull_requests(
        [ids["pull_request"]], viewer_id=ids["user"], since=since, per_pull_request=1, limit=10
    )
    assert newest.event_type == "pull_request.review_requested"
    (requested,) = await EventLog.review_requests(
        "ada-gh", viewer_id=ids["user"], since=since, limit=10
    )
    assert requested.pull_request_id == ids["pull_request"]
    assert (
        await EventLog.on_pull_requests(
            [], viewer_id=ids["user"], since=since, per_pull_request=10, limit=10
        )
        == []
    )
