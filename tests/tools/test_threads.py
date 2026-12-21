import importlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Literal, get_args
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from langchain_core.messages import HumanMessage, convert_to_messages
from runtime_api.tool_messages import MessageView

from openswe import run_config
from openswe.dashboard.options import SUPPORTED_MODELS
from openswe.input_messages import human_input, input_message_timestamps, person_introduction
from openswe.message_queue import QueuedMessage
from openswe.slack import allowed_bots
from openswe.threads.index import IndexedThread
from openswe.utils.dashboard_handoff import dashboard_input_context
from tests.support.models import TestModels

threads_tool = importlib.import_module("openswe.tools.threads")
slack_channels = importlib.import_module("openswe.slack.tools.channels")
delivery = importlib.import_module("openswe.schedules.delivery")


def _actor(*, login: str = "octocat", admin: bool = False) -> object:
    actor = threads_tool._Actor(login=login, email=f"{login}@example.com", name=login)
    if admin:
        return SimpleNamespace(
            login=actor.login,
            email=actor.email,
            name=actor.name,
            session=actor.session,
            admin=True,
            automation=actor.automation,
        )
    return actor


@pytest.mark.parametrize(
    (
        "sender",
        "surface",
        "context_id",
        "context_login",
        "stored_login",
        "lookup_fails",
        "expected",
    ),
    [
        ("github:123", "github", "github:123", "reviewer", None, False, "reviewer"),
        ("github:123", "github", "github:456", "other", None, False, None),
        ("github:123", "github", "github:123", None, "reviewer", False, "reviewer"),
        ("github:123", "github", "github:123", None, None, False, None),
        ("github:123", "github", "github:123", None, None, True, None),
        ("github:123", "web", "github:456", "other", None, False, "123"),
        ("github:123", "web", "github:456", "other", "different-user", False, "123"),
        ("github:123", "automation", "github:456", "other", None, False, "123"),
        ("github:reviewer", "github", "github:456", "other", None, False, "reviewer"),
        ("slack:U123", "github", "github:123", "reviewer", None, False, "thread-owner"),
    ],
)
async def test_actor_uses_latest_resolvable_github_sender(
    monkeypatch: pytest.MonkeyPatch,
    sender: str,
    surface: Literal["github", "web", "automation"],
    context_id: str,
    context_login: str | None,
    stored_login: str | None,
    lookup_fails: bool,
    expected: str | None,
) -> None:
    monkeypatch.setattr(
        threads_tool,
        "get_config",
        lambda: {
            "configurable": {
                "github_login": "thread-owner",
                "user_email": "owner@example.com",
            }
        },
    )
    monkeypatch.setattr(
        threads_tool.User,
        "for_identity",
        AsyncMock(
            return_value=SimpleNamespace(github_login=stored_login) if stored_login else None,
            side_effect=RuntimeError("store unavailable") if lookup_fails else None,
        ),
    )

    async def gate(login: str) -> None:
        if login not in {"thread-owner", expected}:
            raise HTTPException(403, "not authorized")

    monkeypatch.setattr(threads_tool, "enforce_github_login_gate", gate)
    person = person_introduction({"id": context_id, "github_login": context_login or ""})
    state = {
        "messages": [
            human_input(
                "Earlier request",
                {"sender_id": "github:earlier", "surface": "github", "kind": "human"},
            ),
            person,
            human_input(
                "Delete the thread",
                {"sender_id": sender, "surface": surface, "kind": "human"},
            ),
            person,
        ]
    }

    actor = await threads_tool.resolve_thread_actor(state)
    compact = MessageView.SENDER.select(
        convert_to_messages(state["messages"]), input_timestamps=input_message_timestamps
    )
    assert await threads_tool.resolve_thread_actor({"messages": compact}) == actor

    if expected is None:
        assert actor is None
        return
    assert actor == threads_tool._Actor(
        login=expected,
        email="owner@example.com" if expected == "thread-owner" else None,
        name=expected,
    )


@pytest.mark.usefixtures("detail_client")
@pytest.mark.parametrize("authorized", [True, False])
async def test_github_sender_can_use_thread_tools_only_when_authorized(
    monkeypatch: pytest.MonkeyPatch, authorized: bool
) -> None:
    monkeypatch.setenv(
        "ALLOWED_GITHUB_USERS", "thread-owner,reviewer" if authorized else "thread-owner"
    )
    monkeypatch.setattr(
        threads_tool, "get_config", lambda: {"configurable": {"github_login": "thread-owner"}}
    )
    state = {
        "messages": [
            person_introduction({"id": "github:123", "github_login": "reviewer"}),
            human_input(
                "Send the author a confirmation",
                {
                    "sender_id": "github:123",
                    "surface": "github",
                    "kind": "human",
                },
            ),
        ]
    }
    monkeypatch.setattr(
        threads_tool,
        "list_dashboard_threads_page",
        AsyncMock(return_value={"items": [{"id": "thread-1"}]}),
    )
    monkeypatch.setattr(
        threads_tool, "get_dashboard_thread", AsyncMock(return_value={"id": "thread-1"})
    )
    for name, value in (
        ("get_plan_content", {}),
        ("list_plan_comments", []),
        ("get_workflow_push_approvals", {}),
        ("_queued_message_count", 0),
        ("get_langsmith_thread_cost", None),
    ):
        monkeypatch.setattr(threads_tool, name, AsyncMock(return_value=value))
    monkeypatch.setattr(
        threads_tool,
        "proxy_dashboard_thread_commands",
        AsyncMock(
            return_value=(
                200,
                b'{"id": 1, "type": "success", "result": {"run_id": "run-2"}}',
                "application/json",
            )
        ),
    )

    listed = await threads_tool.list_threads(state=state)
    detail = await threads_tool.get_thread("thread-1", state=state)
    sent = await threads_tool.manage_thread(
        "thread-1", "send_message", message="Please confirm", state=state
    )

    assert listed["success"] is authorized
    assert detail["success"] is authorized
    assert sent["success"] is authorized
    if authorized:
        assert listed["items"][0]["id"] == "thread-1"
        assert detail["thread"]["id"] == "thread-1"
        assert sent["run_id"] == "run-2"


@pytest.mark.parametrize("authorized", [True, False])
async def test_langsmith_thread_actor_requires_current_authorization(
    monkeypatch: pytest.MonkeyPatch, authorized: bool
) -> None:
    user_id = "01900000-0000-7000-8000-000000000001"
    monkeypatch.setattr(
        threads_tool,
        "get_config",
        lambda: {"configurable": {"github_linked": False, "user_id": user_id}},
    )
    monkeypatch.setattr(
        threads_tool.ThreadIdentity,
        "authorize",
        AsyncMock(side_effect=None if authorized else HTTPException(403, "Membership revoked")),
    )
    monkeypatch.setattr(
        threads_tool.ThreadIdentity,
        "user",
        AsyncMock(return_value=SimpleNamespace(display_name="Member")),
    )
    actor = await threads_tool.resolve_thread_actor()
    assert actor == (
        threads_tool._Actor(login=f"user:{user_id}", email=None, name="Member")
        if authorized
        else None
    )


async def test_list_threads_denies_actor_outside_allowed_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        threads_tool,
        "get_config",
        lambda: {"configurable": {"github_login": "external-user"}},
    )
    monkeypatch.setattr(
        threads_tool,
        "enforce_github_login_gate",
        AsyncMock(side_effect=HTTPException(403, "not an org member")),
    )
    page = AsyncMock()
    monkeypatch.setattr(threads_tool, "list_dashboard_threads_page", page)

    result = await threads_tool.list_threads()

    assert result == {
        "success": False,
        "error": "Thread lookup was unavailable. No verified triggering user is available",
    }
    page.assert_not_awaited()


async def test_list_threads_intersects_participant_and_admin_filters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = AsyncMock(return_value={"items": [], "limit": 25, "offset": 0, "hasMore": False})
    monkeypatch.setattr(threads_tool, "_actor", AsyncMock(return_value=_actor(admin=True)))
    monkeypatch.setattr(threads_tool, "list_dashboard_threads_page", page)

    result = await threads_tool.list_threads(participant="other-user", admin_threads=True)

    assert result["success"] is True
    awaited = page.await_args
    assert awaited is not None
    assert awaited.kwargs["include_all"] is False
    assert awaited.kwargs["filter_participant_login"] == "other-user"
    assert awaited.kwargs["admin_threads"] is True


@pytest.mark.parametrize(
    ("scope", "summary_only", "compact"),
    [
        ("automation", None, True),
        ("automation", False, False),
        ("interactive", None, False),
        ("all", None, False),
        ("interactive", True, True),
    ],
)
async def test_list_threads_outcomes_and_pagination(
    monkeypatch: pytest.MonkeyPatch,
    scope: threads_tool.ThreadScope,
    summary_only: bool | None,
    compact: bool,
) -> None:
    outcome = "Backport investigation. " * 30 + (
        "source=org/repo#123 target=release-2 attempts=3 "
        "last_attempt=2026-10-23T08:00:00Z status=terminal"
    )
    records = [
        {
            "id": f"thread-{index}",
            "status": "idle",
            "title": "Backport",
            "createdAt": "2026-10-23T07:00:00Z",
            "updatedAt": "2026-10-23T08:00:00Z",
            "messages": [],
            "plan": {"content": "large dashboard detail" * 200},
            "pr": {
                "url": "https://github.com/org/repo/pull/123",
                "number": 123,
                "state": "merged",
                "title": "Extra PR metadata",
            },
        }
        for index in range(50)
    ]

    async def page(*args: object, **kwargs: object) -> dict[str, object]:
        offset = kwargs["offset"]
        limit = kwargs["limit"]
        assert isinstance(offset, int) and isinstance(limit, int)
        return {
            "items": records[offset : offset + limit],
            "limit": limit,
            "offset": offset,
            "hasMore": offset + limit < len(records),
        }

    records[0]["finalMessage"] = outcome
    records[4]["finalMessage"] = "Recorded when the run settled."
    records[1]["messages"] = [{"role": "assistant", "content": outcome}]

    seen_select: list[list[str] | None] = []

    async def get_state(
        thread_id: str, *, select: list[str] | None = None
    ) -> dict[str, object] | None:
        assert thread_id not in {"thread-0", "thread-1", "thread-4"}
        seen_select.append(select)
        if thread_id == "thread-48":
            return None
        return {
            "values": {
                "messages": [
                    {
                        "role": "assistant",
                        "content": outcome if thread_id == "thread-2" else "No eligible backports.",
                    },
                    {"role": "assistant", "content": "", "tool_calls": [{"name": "read_file"}]},
                    {"role": "tool", "content": "tool output"},
                ]
                if thread_id != "thread-49"
                else []
            }
        }

    monkeypatch.setattr(threads_tool, "_actor", AsyncMock(return_value=_actor()))
    monkeypatch.setattr(threads_tool, "list_dashboard_threads_page", page)
    monkeypatch.setattr(threads_tool.THREADS, "state", get_state)
    result = await threads_tool.list_threads(scope=scope, summary_only=summary_only, limit=50)
    assert result["success"] is True
    assert result["offset"] == 0
    assert result["limit"] == 50
    assert result["has_more"] is False
    collected = result["items"]
    assert len(collected) == 50
    if compact:
        assert seen_select and all(s == ["values.messages"] for s in seen_select)
        assert len(json.dumps(result)) < 20_000
        assert collected[0] == {
            **{key: records[0][key] for key in ("id", "status", "createdAt", "updatedAt", "title")},
            "webUrl": threads_tool.dashboard_thread_url("thread-0"),
            "pr": {"url": "https://github.com/org/repo/pull/123", "number": 123, "state": "merged"},
            "final_message": outcome[:500],
        }
        assert collected[1]["final_message"] == outcome[:500]
        assert collected[2]["final_message"] == outcome[:500]
        assert collected[3]["final_message"] == "No eligible backports."
        assert collected[4]["final_message"] == "Recorded when the run settled."
        assert collected[-2]["final_message"] is None
        assert collected[-1]["final_message"] is None
    else:
        assert collected[0]["plan"] == records[0]["plan"]
        assert collected[0]["pr"] == records[0]["pr"]
        assert collected[0]["finalMessage"] == outcome
        assert "finalMessage" not in collected[2]


_AUTOMATION_ID = "706242c0-edba-4ab7-a342-154c354f9946"


def _automation_run(
    monkeypatch: pytest.MonkeyPatch,
    thread_metadata: dict[str, object],
    *,
    creator: str = "octocat",
) -> AsyncMock:
    config = {
        "configurable": {
            "source": "schedule",
            "schedule_id": _AUTOMATION_ID,
            "thread_id": "automation-thread",
        }
    }
    monkeypatch.setattr(threads_tool, "get_config", lambda: config)
    monkeypatch.setattr(run_config, "get_config", lambda: config)
    monkeypatch.setattr(
        threads_tool.schedules.THREADS,
        "get",
        AsyncMock(return_value=SimpleNamespace(metadata=thread_metadata)),
    )
    monkeypatch.setattr(
        threads_tool.schedules,
        "get_agent_schedule",
        AsyncMock(return_value={"id": _AUTOMATION_ID, "name": "CI watch", "created_by": creator}),
    )
    page = AsyncMock(return_value={"items": [], "limit": 25, "offset": 0, "hasMore": False})
    monkeypatch.setattr(threads_tool, "list_dashboard_threads_page", page)
    return page


async def test_automation_run_reads_public_threads_but_cannot_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = _automation_run(
        monkeypatch,
        {"owner_type": "system", "visibility": "public", "schedule_id": _AUTOMATION_ID},
    )

    listed = await threads_tool.list_threads(scope="automation", automation_id=_AUTOMATION_ID)
    sent = await threads_tool.manage_thread(
        action="send_message", thread_id="dm-thread", message="digest"
    )
    started = await threads_tool.start_thread(title="Digest", instructions="digest")

    assert listed["success"] is True
    awaited = page.await_args
    assert awaited is not None
    assert awaited.kwargs["include_all"] is True
    assert awaited.kwargs["include_private"] is False
    for refused in (sent, started):
        assert refused["success"] is False
        assert "cannot message" in refused["error"]


def _creator_dm(
    monkeypatch: pytest.MonkeyPatch,
    *,
    gate: HTTPException | None = None,
    langsmith: HTTPException | None = None,
) -> tuple[AsyncMock, AsyncMock]:
    monkeypatch.setattr(delivery, "enforce_github_login_gate", AsyncMock(side_effect=gate))
    monkeypatch.setattr(delivery.ThreadIdentity, "authorize", AsyncMock(side_effect=langsmith))
    monkeypatch.setattr(
        delivery.User,
        "for_login",
        AsyncMock(return_value=SimpleNamespace(slack_user_id="U_CREATOR")),
    )
    recorded = AsyncMock()
    monkeypatch.setattr(delivery, "record_run_error", recorded)
    post = AsyncMock(return_value=("D_CREATOR", "1.2"))
    monkeypatch.setattr(delivery, "post_dm", post)
    return post, recorded


@pytest.mark.parametrize("dashboard_url", ["https://robin.example.com/", ""])
async def test_automation_run_delivers_only_to_its_creator(
    monkeypatch: pytest.MonkeyPatch, dashboard_url: str
) -> None:
    monkeypatch.setenv("DASHBOARD_BASE_URL", dashboard_url)
    monkeypatch.setenv("DASHBOARD_DEV_SERVER_URL", "")
    monkeypatch.setenv("DASHBOARD_STATIC_DIR", "/nonexistent-dashboard-build")
    _automation_run(
        monkeypatch,
        {"owner_type": "system", "visibility": "public", "schedule_id": _AUTOMATION_ID},
    )
    post, _ = _creator_dm(monkeypatch)

    other = await slack_channels.slack_post_message("U_OTHER", "digest")
    post.assert_not_awaited()
    result = await slack_channels.slack_post_message("U_CREATOR", "**12** PRs need review")

    assert other == {
        "success": False,
        "error": "An automation run can DM only the automation's creator.",
    }
    assert result == {"success": True, "channel_id": "D_CREATOR", "message_ts": "1.2"}
    awaited = post.await_args
    assert awaited is not None
    assert awaited.args[0] == "U_CREATOR"
    assert "12" in awaited.args[1]
    footer = "From the automation *CI watch*"
    if dashboard_url:
        footer = (
            f"From the automation *<https://robin.example.com/agents/automations/"
            f"{_AUTOMATION_ID}|CI watch>* · "
            "<https://robin.example.com/agents/automation-thread|Web thread>"
        )
    assert awaited.args[1].endswith(footer)
    assert awaited.kwargs["blocks"][-1] == {
        "type": "context",
        "elements": [{"type": "mrkdwn", "text": footer}],
    }


async def test_automation_delivery_refuses_creator_failing_login_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _automation_run(
        monkeypatch,
        {"owner_type": "system", "visibility": "public", "schedule_id": _AUTOMATION_ID},
    )
    post, recorded = _creator_dm(
        monkeypatch, gate=HTTPException(403, "your GitHub account is not authorized")
    )

    result = await slack_channels.slack_post_message("U_CREATOR", "digest")

    assert result["success"] is False
    assert "octocat is no longer authorized" in result["error"]
    delivery.enforce_github_login_gate.assert_awaited_once_with("octocat")
    delivery.ThreadIdentity.authorize.assert_not_awaited()
    post.assert_not_awaited()
    recorded.assert_awaited_once()


async def test_automation_delivery_checks_langsmith_only_creator_without_github_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    creator = "user:0193c3a4-5b6c-7d8e-9f00-112233445566"
    _automation_run(
        monkeypatch,
        {"owner_type": "system", "visibility": "public", "schedule_id": _AUTOMATION_ID},
        creator=creator,
    )
    post, recorded = _creator_dm(monkeypatch)

    result = await slack_channels.slack_post_message("U_CREATOR", "digest")

    assert result == {"success": True, "channel_id": "D_CREATOR", "message_ts": "1.2"}
    delivery.enforce_github_login_gate.assert_not_awaited()
    delivery.ThreadIdentity.authorize.assert_awaited_once()
    delivery.User.for_login.assert_awaited_once_with("github", creator)
    recorded.assert_not_awaited()


@pytest.mark.parametrize("status", [401, 403])
async def test_automation_delivery_refuses_langsmith_only_creator_failing_sign_in(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    creator = "user:0193c3a4-5b6c-7d8e-9f00-112233445566"
    _automation_run(
        monkeypatch,
        {"owner_type": "system", "visibility": "public", "schedule_id": _AUTOMATION_ID},
        creator=creator,
    )
    post, recorded = _creator_dm(
        monkeypatch, langsmith=HTTPException(status, "Sign in with LangSmith to use Robin")
    )

    result = await slack_channels.slack_post_message("U_CREATOR", "digest")

    assert result["success"] is False
    assert f"{creator} is no longer authorized" in result["error"]
    assert "GitHub" not in result["error"]
    delivery.enforce_github_login_gate.assert_not_awaited()
    post.assert_not_awaited()
    recorded.assert_awaited_once()


@pytest.mark.parametrize("rate_limited", [False, True])
async def test_automation_delivery_reports_unverified_creator_without_sending(
    monkeypatch: pytest.MonkeyPatch, rate_limited: bool
) -> None:
    _automation_run(
        monkeypatch,
        {"owner_type": "system", "visibility": "public", "schedule_id": _AUTOMATION_ID},
    )
    detail = "GitHub organization membership could not be verified."
    if rate_limited:
        detail += " GitHub rate-limited a membership check."
    post, recorded = _creator_dm(monkeypatch, gate=HTTPException(503, detail))

    result = await slack_channels.slack_post_message("U_CREATOR", "digest")

    assert result["success"] is False
    assert "Could not verify" in result["error"]
    assert "no longer authorized" not in result["error"]
    assert ("rate-limited" in result["error"]) is rate_limited
    assert "Nothing was delivered" in result["error"]
    post.assert_not_awaited()
    recorded.assert_awaited_once()
    assert recorded.await_args.args[1] in result["error"]


async def test_automation_delivery_refuses_unrelated_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _automation_run(
        monkeypatch,
        {"owner_type": "system", "visibility": "public", "schedule_id": _AUTOMATION_ID},
    )
    monkeypatch.setattr(
        run_config,
        "get_config",
        lambda: {"configurable": {"source": "dashboard", "thread_id": "some-thread"}},
    )
    post, _ = _creator_dm(monkeypatch)

    result = await slack_channels.slack_post_message("U_CREATOR", "digest")

    assert result["success"] is False
    assert "Only an automation run" in result["error"]
    post.assert_not_awaited()


@pytest.mark.parametrize(
    "thread_metadata",
    [
        {"owner_type": "system", "visibility": "public", "schedule_id": "another-automation"},
        {"owner_type": "user", "visibility": "public", "schedule_id": _AUTOMATION_ID},
        {"owner_type": "system", "visibility": "private", "schedule_id": _AUTOMATION_ID},
    ],
)
async def test_automation_reader_requires_the_automations_own_thread(
    monkeypatch: pytest.MonkeyPatch, thread_metadata: dict[str, object]
) -> None:
    page = _automation_run(monkeypatch, thread_metadata)

    result = await threads_tool.list_threads(scope="automation")

    assert result == {
        "success": False,
        "error": "Thread lookup was unavailable. No verified triggering user is available",
    }
    page.assert_not_awaited()


_SLACK_BOT = {
    "channel_id": "C123",
    "thread_ts": "123.456",
    "team_id": "T123",
    "triggering_bot_id": "B123",
    "triggering_bot_app_id": "A123",
    "triggering_user_id": "U123",
}


def _slack_bot_run(
    monkeypatch: pytest.MonkeyPatch,
    *,
    metadata_override: dict[str, object] | None = None,
    config_override: dict[str, object] | None = None,
) -> tuple[dict[str, object], AsyncMock, AsyncMock]:
    metadata = {
        "owner_type": "system",
        "visibility": "public",
        "trigger_kind": "slack_bot",
        "triggering_bot": "T123:B123",
        "source_context": {"slack_thread": _SLACK_BOT},
        **(metadata_override or {}),
    }
    page = _automation_run(monkeypatch, metadata)
    monkeypatch.setattr(
        allowed_bots.THREADS,
        "get",
        AsyncMock(return_value=SimpleNamespace(metadata=metadata)),
    )
    allowed = AsyncMock(
        return_value=allowed_bots.AllowedSlackBot(
            team_id="T123",
            bot_id="B123",
            user_id="U123",
            app_id="A123",
            name="Engine",
            created_at=datetime(2026, 9, 9, tzinfo=UTC),
        )
    )
    monkeypatch.setattr(allowed_bots.AllowedSlackBot, "get", allowed)
    configurable: dict[str, object] = {
        "source": "slack",
        "thread_id": "automation-thread",
        "slack_thread": _SLACK_BOT,
        **(config_override or {}),
    }
    monkeypatch.setattr(threads_tool, "get_config", lambda: {"configurable": configurable})
    return configurable, page, allowed


_SLACK_BOT_READER = "system:slack-bot:T123:B123"


@pytest.mark.parametrize("wakeup", [False, True])
async def test_allowed_slack_bot_finds_pr_work_without_write_privileges(
    monkeypatch: pytest.MonkeyPatch, wakeup: bool
) -> None:
    configurable, page, _ = _slack_bot_run(monkeypatch)
    if wakeup:
        wakeup_tool = importlib.import_module("openswe.tools.schedule_thread_wakeup")
        monkeypatch.setattr(
            wakeup_tool.RunConfig,
            "from_runtime",
            lambda: threads_tool.RunConfig.parse(configurable),
        )
        monkeypatch.setattr(wakeup_tool, "get_client", lambda **kwargs: object())
        monkeypatch.setattr(
            wakeup_tool,
            "get_active_slack_thread",
            AsyncMock(return_value=configurable["slack_thread"]),
        )
        monkeypatch.setattr(wakeup_tool, "_purge_expired_wakeups_best_effort", AsyncMock())
        monkeypatch.setattr(wakeup_tool.THREAD_WAKEUPS, "used", AsyncMock(return_value=("g", 0)))
        monkeypatch.setattr(wakeup_tool.THREAD_WAKEUPS, "record", AsyncMock())
        scheduled = AsyncMock(return_value={"success": True})
        monkeypatch.setattr(wakeup_tool, "_schedule_wakeup", scheduled)
        await wakeup_tool.schedule_thread_wakeup(1)
        assert scheduled.await_args is not None
        configurable = scheduled.await_args.kwargs["configurable"]
        monkeypatch.setattr(threads_tool, "get_config", lambda: {"configurable": configurable})
    pr = "https://github.com/org/repo/pull/42"
    monkeypatch.setattr(
        threads_tool.PullRequest,
        "load",
        AsyncMock(return_value=SimpleNamespace(linked_threads=AsyncMock(return_value=[]))),
    )
    page.return_value = {
        "items": [{"id": "implementation", "pr": {"url": pr}}],
        "hasMore": False,
    }

    result = await threads_tool.list_threads(query=pr)

    assert result["success"] is True
    assert result["items"][0]["id"] == "implementation"
    assert page.await_args is not None
    assert page.await_args.args == (_SLACK_BOT_READER,)
    assert page.await_args.kwargs["include_all"] is True
    assert page.await_args.kwargs["include_private"] is False
    actor = await threads_tool._reader()
    assert actor == threads_tool._Actor(
        login=_SLACK_BOT_READER, email=None, name="Engine", automation=True
    )
    assert actor.admin is False
    for action in get_args(threads_tool.ThreadAction):
        denied = await threads_tool.manage_thread("implementation", action, message="fix")
        assert denied == {"success": False, "error": threads_tool._NO_WRITER}
    started = await threads_tool.start_thread(title="Fix", instructions="fix", repos=["org/repo"])
    assert started == {"success": False, "error": threads_tool._NO_WRITER}


@pytest.mark.parametrize(
    ("limit", "offset", "expected", "safe_limit", "safe_offset", "has_more"),
    [
        (25, 0, ["opened", "commented"], 25, 0, False),
        (0, -1, ["opened"], 1, 0, True),
        (1, 1, ["commented"], 1, 1, False),
        (1000, 10, [], 100, 10, False),
    ],
)
async def test_everyones_threads_on_a_pr_come_from_the_pr_record_not_a_search(
    monkeypatch: pytest.MonkeyPatch,
    limit: int,
    offset: int,
    expected: list[str],
    safe_limit: int,
    safe_offset: int,
    has_more: bool,
) -> None:
    _, page, _ = _slack_bot_run(monkeypatch)
    metadata = {
        "opened": {},
        "commented": {},
        "hidden": {},
        "unlisted": {"unlisted": True},
        "review-chat": {"review_chat": True},
        "internal": {"source": "internal"},
    }
    linked = AsyncMock(return_value=["opened", *metadata])
    monkeypatch.setattr(
        threads_tool.PullRequest,
        "load",
        AsyncMock(return_value=SimpleNamespace(linked_threads=linked)),
    )
    monkeypatch.setattr(
        threads_tool.THREADS,
        "get_many",
        AsyncMock(
            return_value={key: SimpleNamespace(metadata=value) for key, value in metadata.items()}
        ),
    )

    async def thread(thread_id: str, login: str, *, email: str | None) -> dict[str, object]:
        if thread_id == "hidden":
            raise HTTPException(404, "thread not found")
        return {"id": thread_id, "visibility": "public"}

    monkeypatch.setattr(threads_tool, "get_dashboard_thread", thread)

    result = await threads_tool.list_threads(
        query="https://github.com/org/repo/pull/42", limit=limit, offset=offset
    )

    linked.assert_awaited_once_with(backfill=False)
    page.assert_not_awaited()
    assert result["success"] is True
    assert [item["id"] for item in result["items"]] == expected
    assert result["limit"] == safe_limit
    assert result["offset"] == safe_offset
    assert result["has_more"] is has_more


@pytest.mark.parametrize("failure", ["registry", "details", "compact"])
async def test_pr_thread_listing_returns_tool_failure(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    _slack_bot_run(monkeypatch)
    monkeypatch.setattr(
        threads_tool.PullRequest,
        "load",
        AsyncMock(
            side_effect=RuntimeError("unavailable") if failure == "registry" else None,
            return_value=SimpleNamespace(linked_threads=AsyncMock(return_value=["opened"])),
        ),
    )
    monkeypatch.setattr(
        threads_tool.THREADS,
        "get_many",
        AsyncMock(return_value={"opened": SimpleNamespace(metadata={})}),
    )
    monkeypatch.setattr(
        threads_tool,
        "get_dashboard_thread",
        AsyncMock(
            side_effect=RuntimeError("unavailable") if failure == "details" else None,
            return_value={"id": "opened", "visibility": "public"},
        ),
    )
    monkeypatch.setattr(
        threads_tool, "_compact_list_item", AsyncMock(side_effect=RuntimeError("unavailable"))
    )

    result = await threads_tool.list_threads(
        query="https://github.com/org/repo/pull/42", summary_only=True
    )

    assert result == {"success": False, "error": "Could not list threads"}


@pytest.mark.parametrize(
    ("metadata_override", "config_override", "allowlisted"),
    [
        ({"owner_type": "user"}, {}, True),
        ({"visibility": "private"}, {}, True),
        ({"trigger_kind": "user"}, {}, True),
        ({"triggering_bot": "T123:B999"}, {}, True),
        ({"source_context": {}}, {}, True),
        ({}, {"slack_thread": {**_SLACK_BOT, "channel_id": "C999"}}, True),
        ({}, {"slack_thread": {**_SLACK_BOT, "triggering_bot_app_id": "A999"}}, True),
        ({}, {"slack_thread": {**_SLACK_BOT, "triggering_user_id": "U999"}}, True),
        ({}, {"github_login": "rejected-user"}, True),
        ({}, {"thread_id": None}, True),
        ({}, {}, False),
    ],
)
async def test_slack_bot_reader_requires_allowed_bot_on_its_own_public_thread(
    monkeypatch: pytest.MonkeyPatch,
    metadata_override: dict[str, object],
    config_override: dict[str, object],
    allowlisted: bool,
) -> None:
    _, page, allowed = _slack_bot_run(
        monkeypatch, metadata_override=metadata_override, config_override=config_override
    )
    if not allowlisted:
        allowed.return_value = None
    monkeypatch.setattr(
        threads_tool,
        "enforce_github_login_gate",
        AsyncMock(side_effect=HTTPException(403, "denied")),
    )

    for result in (await threads_tool.list_threads(), await threads_tool.get_thread("target")):
        assert result == {"success": False, "error": threads_tool._NO_READER}
    page.assert_not_awaited()


class _DetailClient:
    def __init__(self) -> None:
        self.threads = SimpleNamespace(
            get_state=AsyncMock(
                return_value={
                    "values": {
                        "messages": [
                            {
                                "type": "human",
                                "content": (
                                    '<input-message sender="github:octocat" surface="web" '
                                    'kind="human">\nFix the race\n</input-message>'
                                ),
                                "created_at": "2026-08-20T12:00:00Z",
                            }
                        ]
                    }
                }
            ),
        )

        async def _list_runs(*args: object, **kwargs: object) -> list[dict[str, object]]:
            if kwargs.get("status") == "pending":
                return []
            return [
                {
                    "run_id": "run-1",
                    "status": "success",
                    "created_at": "2026-08-20T12:00:00Z",
                    "updated_at": "2026-08-20T12:01:00Z",
                    "metadata": {"prepare_run_id": "prepare-1"},
                }
            ]

        self.runs = SimpleNamespace(list=AsyncMock(side_effect=_list_runs))


@pytest.fixture
def detail_client(monkeypatch: pytest.MonkeyPatch) -> _DetailClient:
    client = _DetailClient()
    monkeypatch.setattr(threads_tool, "langgraph_client", lambda: client)
    now = datetime.now(UTC)
    monkeypatch.setattr(
        threads_tool.THREADS,
        "get",
        AsyncMock(
            return_value=IndexedThread(
                thread_id="thread-1",
                runtime="mda",
                metadata={"participant_logins": ["octocat", "reviewer"]},
                status="idle",
                created_at=now,
                updated_at=now,
            )
        ),
    )
    return client


@pytest.mark.parametrize("visibility", ["public", "private"])
async def test_allowed_slack_bot_inspects_only_public_threads(
    monkeypatch: pytest.MonkeyPatch, visibility: str
) -> None:
    _slack_bot_run(monkeypatch)
    client = _DetailClient()
    monkeypatch.setattr(threads_tool, "langgraph_client", lambda: client)
    monkeypatch.setattr(
        threads_tool,
        "get_dashboard_thread",
        AsyncMock(return_value={"id": "thread-1", "visibility": visibility, "status": "finished"}),
    )
    monkeypatch.setattr(threads_tool, "get_plan_content", AsyncMock(return_value={}))
    monkeypatch.setattr(threads_tool, "list_plan_comments", AsyncMock(return_value=[]))
    monkeypatch.setattr(threads_tool, "get_workflow_push_approvals", AsyncMock(return_value={}))
    monkeypatch.setattr(threads_tool, "_queued_message_count", AsyncMock(return_value=0))
    monkeypatch.setattr(threads_tool, "_thread_cost", AsyncMock(return_value=None))

    result = await threads_tool.get_thread("thread-1")

    if visibility == "public":
        assert result["success"] is True
        assert result["transcript"]["messages"][0]["text"] == "Fix the race"
        assert result["available_actions"] == []
    else:
        assert result == {
            "success": False,
            "error": "this private thread can only be reached from its owner's private conversation",
            "status_code": 403,
        }
        client.threads.get_state.assert_not_awaited()


async def test_get_thread_counts_pending_run_outside_history_window(
    monkeypatch: pytest.MonkeyPatch, registry_db: None, detail_client: _DetailClient
) -> None:
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://dashboard.example")
    await QueuedMessage.put("thread-1", "queued")
    client = detail_client

    async def _list_runs(*args: object, **kwargs: object) -> list[dict[str, object]]:
        if kwargs.get("status") == "pending":
            return [{"run_id": "old-pending", "status": "pending"}]
        return [
            {
                "run_id": "run-1",
                "status": "success",
                "created_at": "2026-08-20T12:00:00Z",
                "updated_at": "2026-08-20T12:01:00Z",
                "metadata": {"prepare_run_id": "prepare-1"},
            }
        ]

    client.runs.list = AsyncMock(side_effect=_list_runs)
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://smith.example/api")
    monkeypatch.setattr(threads_tool, "_actor", AsyncMock(return_value=_actor()))
    monkeypatch.setattr(
        threads_tool,
        "get_dashboard_thread",
        AsyncMock(
            return_value={
                "id": "thread-1",
                "title": "Fix race",
                "status": "finished",
                "messages": [],
            }
        ),
    )
    monkeypatch.setattr(threads_tool, "get_plan_content", AsyncMock(return_value={}))
    monkeypatch.setattr(threads_tool, "list_plan_comments", AsyncMock(return_value=[]))
    monkeypatch.setattr(threads_tool, "get_workflow_push_approvals", AsyncMock(return_value={}))
    monkeypatch.setattr(threads_tool, "get_langsmith_thread_cost", AsyncMock(return_value=None))

    result = await threads_tool.get_thread("thread-1")

    # The recent-history fetch (bounded to _MAX_RUNS + 1) has no pending run
    # in it, but the thread still has one pending, counted via the
    # independent status="pending" fetch. The message queue also has one, so
    # the total is 2.
    assert result["queued_message_count"] == 2


async def test_list_threads_resolves_slack_reply_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(threads_tool, "_actor", AsyncMock(return_value=_actor()))
    lookup = AsyncMock(return_value="thread-1")
    monkeypatch.setattr(threads_tool, "lookup_slack_link_thread_id", lookup)
    monkeypatch.setattr(threads_tool, "langgraph_client", lambda: object())
    get_dashboard_thread = AsyncMock(return_value={"id": "thread-1", "messages": []})
    monkeypatch.setattr(threads_tool, "get_dashboard_thread", get_dashboard_thread)
    locator = (
        "<https://workspace.slack.com/archives/C123/p1788431248678809"
        "?thread_ts=1788425314.774339&cid=C123|message>"
    )

    result = await threads_tool.list_threads(query=locator)

    assert result["items"][0]["id"] == "thread-1"
    assert result["items"][0]["slack"] == {
        "url": locator,
        "channel_id": "C123",
        "thread_ts": "1788425314.774339",
    }
    lookup.assert_awaited_once_with(locator)
    get_dashboard_thread.assert_awaited_once_with(
        "thread-1", "octocat", email="octocat@example.com"
    )


async def test_get_thread_rejects_untrusted_dashboard_url_before_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    get_dashboard_thread = AsyncMock()
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://dev.open-swe.langchain.dev")
    monkeypatch.setattr(threads_tool, "_actor", AsyncMock(return_value=_actor()))
    monkeypatch.setattr(threads_tool, "get_dashboard_thread", get_dashboard_thread)

    result = await threads_tool.get_thread("https://evil.example/agents/thread-1")

    assert result == {
        "success": False,
        "error": (
            "thread_id must be an exact thread ID, Robin dashboard URL, Slack link, or LangSmith trace URL"
        ),
    }
    get_dashboard_thread.assert_not_awaited()


def test_transcript_filters_private_and_tool_content() -> None:
    state = {
        "values": {
            "messages": [
                {"type": "system", "content": "secret system prompt"},
                {"type": "human", "content": "<dynamic-context>private</dynamic-context>"},
                {"type": "human", "content": "Visible request", "id": "user-1"},
                {
                    "type": "ai",
                    "content": [
                        {"type": "reasoning", "text": "hidden reasoning"},
                        {"type": "text", "text": "Visible answer"},
                    ],
                    "id": "assistant-1",
                },
                {"type": "tool", "content": "sensitive tool result"},
            ]
        }
    }

    transcript = threads_tool._transcript(state)

    assert [message["text"] for message in transcript["messages"]] == [
        "Visible request",
        "Visible answer",
    ]
    assert transcript["message_count"] == 5
    assert transcript["omitted_count"] == 3
    assert transcript["truncated"] is True


@pytest.mark.parametrize("role", ["ai", "assistant"])
@pytest.mark.parametrize("outcome", ["Done", "x" * 5_000 + "\nretry ledger: complete"])
async def test_get_thread_exposes_latest_outcome(
    monkeypatch: pytest.MonkeyPatch, role: str, outcome: str, detail_client: _DetailClient
) -> None:
    client = detail_client
    timestamp = "2026-08-20T12:01:00Z"
    client.threads.get_state.return_value = {
        "values": {
            "messages": [
                {"type": "human", "content": "instructions" * 1_000},
                {"type": "ai", "content": "Older outcome"},
                {"role": role, "content": outcome, "created_at": timestamp},
                {"type": "ai", "content": [{"type": "reasoning", "text": "hidden"}]},
                {"type": "tool", "content": "tool output"},
            ]
        }
    }
    monkeypatch.setattr(threads_tool, "_reader", AsyncMock(return_value=_actor()))
    monkeypatch.setattr(
        threads_tool,
        "_authorized_locator",
        AsyncMock(return_value=("thread-1", {"id": "thread-1", "status": "finished"})),
    )
    monkeypatch.setattr(threads_tool, "get_plan_content", AsyncMock(return_value={}))
    monkeypatch.setattr(threads_tool, "list_plan_comments", AsyncMock(return_value=[]))
    monkeypatch.setattr(threads_tool, "get_workflow_push_approvals", AsyncMock(return_value={}))
    monkeypatch.setattr(threads_tool, "_queued_message_count", AsyncMock(return_value=0))
    monkeypatch.setattr(threads_tool, "get_langsmith_thread_cost", AsyncMock(return_value=None))

    result = await threads_tool.get_thread("thread-1")

    assert result["last_assistant_message"] == {
        "text": outcome[-4_000:],
        "truncated": len(outcome) > 4_000,
        "timestamp": timestamp,
    }


def test_latest_outcome_without_nonempty_assistant_message() -> None:
    state = {
        "values": {
            "messages": [
                {"type": "human", "content": "request"},
                {"type": "ai", "content": "   "},
                {"type": "assistant", "content": [{"type": "reasoning", "text": "hidden"}]},
            ]
        }
    }

    assert threads_tool._last_assistant_message(state) is None


@pytest.mark.parametrize("count, width, retained", [(105, 10, 100), (15, 4_000, 13)])
def test_transcript_budgets_keep_newest_messages(count: int, width: int, retained: int) -> None:
    messages = [
        {"type": "ai", "id": str(index), "content": str(index).zfill(width)}
        for index in range(count)
    ]

    transcript = threads_tool._transcript({"values": {"messages": messages}})
    returned = transcript["messages"]

    assert [message["id"] for message in returned] == [
        str(index) for index in range(count - retained, count)
    ]
    assert returned[-1]["text"] == messages[-1]["content"]
    assert transcript["omitted_count"] == count - retained
    assert transcript["returned_count"] == retained
    assert transcript["message_count"] == count
    assert transcript["truncated"] is True
    assert sum(len(message["text"]) for message in returned) <= 50_000
    if width == 4_000:
        assert returned[0]["truncated"] is True
        assert returned[0]["text"] == messages[count - retained]["content"][-2_000:]
        assert all(not message["truncated"] for message in returned[1:])


@pytest.mark.usefixtures("detail_client")
@pytest.mark.parametrize(
    ("runtime", "trigger_kind", "admin_thread", "admin", "can_send"),
    [
        ("mda", None, False, False, True),
        ("local", None, False, True, False),
        ("mda", "slack_bot", False, True, False),
        ("mda", None, True, False, False),
        ("mda", None, True, True, True),
    ],
)
async def test_get_thread_only_offers_handoffs_to_writable_threads(
    monkeypatch: pytest.MonkeyPatch,
    runtime: Literal["local", "mda"],
    trigger_kind: str | None,
    admin_thread: bool,
    admin: bool,
    can_send: bool,
) -> None:
    monkeypatch.setenv("CONFIGURED_ADMINS", "octocat" if admin else "other")
    monkeypatch.setattr(threads_tool, "_reader", AsyncMock(return_value=_actor()))
    monkeypatch.setattr(
        threads_tool, "get_dashboard_thread", AsyncMock(return_value={"id": "thread-1"})
    )
    now = datetime.now(UTC)
    monkeypatch.setattr(
        threads_tool.THREADS,
        "get",
        AsyncMock(
            return_value=IndexedThread(
                thread_id="thread-1",
                runtime=runtime,
                metadata={
                    "source": "slack",
                    "trigger_kind": trigger_kind,
                    "admin_thread": admin_thread,
                },
                status="idle",
                created_at=now,
                updated_at=now,
            )
        ),
    )
    monkeypatch.setattr(threads_tool, "get_plan_content", AsyncMock(return_value={}))
    monkeypatch.setattr(threads_tool, "list_plan_comments", AsyncMock(return_value=[]))
    monkeypatch.setattr(threads_tool, "get_workflow_push_approvals", AsyncMock(return_value={}))
    monkeypatch.setattr(threads_tool, "_queued_message_count", AsyncMock(return_value=0))
    monkeypatch.setattr(threads_tool, "get_langsmith_thread_cost", AsyncMock(return_value=None))

    result = await threads_tool.get_thread("thread-1")

    assert result["success"] is True
    assert ("send_message" in result["available_actions"]) is can_send


async def test_manage_thread_renames_with_dashboard_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = threads_tool._Actor(login="octocat", email=None, name="Octocat")
    monkeypatch.setattr(threads_tool, "_actor", AsyncMock(return_value=actor))
    summary = {"id": "thread-1", "title": "[TASK-1] Summary"}
    monkeypatch.setattr(threads_tool, "get_dashboard_thread", AsyncMock(return_value=summary))
    rename = AsyncMock(return_value=summary)
    monkeypatch.setattr(threads_tool.thread_routes, "api_rename_thread", rename)
    result = await threads_tool.manage_thread("thread-1", "rename", title="  [TASK-1] Summary  ")
    assert result["success"] is True
    assert result["thread"]["title"] == summary["title"]
    rename.assert_awaited_once_with(
        "thread-1",
        threads_tool.thread_routes.ThreadRenameBody(title=summary["title"]),
        session=actor.session,
    )
    rename.reset_mock()
    assert not (await threads_tool.manage_thread("thread-1", "rename", title=" "))["success"]
    rename.assert_not_awaited()


async def test_manage_thread_uses_followup_sender_for_owner_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        threads_tool,
        "get_config",
        lambda: {
            "configurable": {
                "github_login": "thread-owner",
                "user_email": "owner@example.com",
            }
        },
    )
    cancel = AsyncMock(side_effect=HTTPException(404, "thread not found"))
    monkeypatch.setattr(threads_tool, "cancel_dashboard_thread", cancel)
    monkeypatch.setattr(
        threads_tool, "get_dashboard_thread", AsyncMock(return_value={"id": "thread-1"})
    )
    state = {
        "messages": [
            {
                "type": "human",
                "content": (
                    '<input-message sender="github:reviewer" surface="web" kind="human">\n'
                    "Cancel it\n</input-message>"
                ),
            }
        ]
    }

    result = await threads_tool.manage_thread("thread-1", "cancel", state=state)

    assert result == {"success": False, "error": "thread not found", "status_code": 404}
    cancel.assert_awaited_once_with("thread-1", "reviewer", email=None)


@pytest.mark.parametrize("action", ["approve_workflow_push", "reject_workflow_push"])
async def test_manage_thread_cannot_decide_workflow_approval(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    monkeypatch.setattr(threads_tool, "_actor", AsyncMock(return_value=_actor()))

    result = await threads_tool.manage_thread("thread-1", action, fingerprint="fp")

    assert result == {
        "success": False,
        "error": f"Unexpected arguments for {action}: fingerprint",
    }


async def test_manage_thread_rechecks_admin_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    cancel = AsyncMock()
    monkeypatch.setattr(threads_tool, "_actor", AsyncMock(return_value=_actor()))
    monkeypatch.setattr(threads_tool, "admin_cancel_dashboard_thread", cancel)

    result = await threads_tool.manage_thread("thread-1", "admin_cancel")

    assert result == {
        "success": False,
        "error": "Only workspace admins can cancel another user's thread",
    }
    cancel.assert_not_awaited()


@pytest.mark.parametrize(
    ("result", "mode"),
    [
        ({"run_id": "run-2", "queued": True}, "queued"),
        ({"run_id": "run-1", "message_id": "m-1", "steered": True}, "steered"),
    ],
)
async def test_manage_thread_sends_to_busy_thread_like_the_dashboard(
    monkeypatch: pytest.MonkeyPatch, result: dict[str, object], mode: str
) -> None:
    from openswe.slack.routed_work import RoutedWork

    reply = json.dumps({"id": 1, "type": "success", "result": result}).encode()
    proxy = AsyncMock(return_value=(200, reply, "application/json"))
    monkeypatch.setattr(threads_tool, "_actor", AsyncMock(return_value=_actor()))
    monkeypatch.setattr(
        threads_tool,
        "get_dashboard_thread",
        AsyncMock(return_value={"id": "thread-1", "planMode": False}),
    )
    monkeypatch.setattr(threads_tool, "proxy_dashboard_thread_commands", proxy)
    monkeypatch.setattr(threads_tool, "_config", lambda: {"configurable": {"thread_id": "origin"}})
    handed_off: list[tuple[str, str, str | None]] = []

    async def hand_off(self: RoutedWork, destination: str, run_id: str | None) -> None:
        handed_off.append((self.thread_id, destination, run_id))

    monkeypatch.setattr(RoutedWork, "hand_off", hand_off)

    sent = await threads_tool.manage_thread("thread-1", "send_message", message="Continue")

    assert sent["success"] is True
    assert sent["mode"] == mode
    assert sent["run_id"] == result["run_id"]
    assert sent["recipient_thread_id"] == "thread-1"
    # A steerable message may still run on its own, so its queued run owes a report.
    assert handed_off == [("origin", "thread-1", result["run_id"])]
    assert ("note" in sent) is (mode == "steered")


@pytest.mark.parametrize(
    ("caller_config", "origin"),
    [
        ({"origin": "slack", "source": "dashboard"}, "slack"),
        ({"source": "github_push"}, "github"),
        ({}, "automation"),
    ],
)
async def test_manage_thread_starts_idle_message_with_fixed_command(
    monkeypatch: pytest.MonkeyPatch,
    caller_config: dict[str, str],
    origin: str,
) -> None:
    proxy = AsyncMock(
        return_value=(
            200,
            b'{"id":1,"type":"success","result":{"run_id":"run-1"}}',
            "application/json",
        )
    )
    monkeypatch.setattr(threads_tool, "_actor", AsyncMock(return_value=_actor()))
    monkeypatch.setattr(
        threads_tool,
        "get_dashboard_thread",
        AsyncMock(return_value={"id": "thread-1", "planMode": True}),
    )
    monkeypatch.setattr(threads_tool, "proxy_dashboard_thread_commands", proxy)
    monkeypatch.setattr(
        threads_tool,
        "_config",
        lambda: {"configurable": {"thread_id": "coordinator", **caller_config}},
    )

    result = await threads_tool.manage_thread("thread-1", "send_message", message="Continue")

    assert result["success"] is True
    assert result["mode"] == "started"
    assert result["run_id"] == "run-1"
    awaited = proxy.await_args
    assert awaited is not None
    command = json.loads(awaited.args[2])
    assert isinstance(command["id"], int)
    assert command["method"] == "run.start"
    assert "plan_mode" not in command["params"]["config"]["configurable"]
    # A busy thread may take it into its live run.
    assert "multitask_strategy" not in command["params"]
    assert awaited.kwargs["relayed_from"] == "coordinator"
    assert awaited.kwargs["relayed_origin"] == origin

    # One that picks its model waits for a run of its own, which answers on that model.
    await threads_tool.manage_thread(
        "thread-1",
        "send_message",
        message="Continue",
        model_id="anthropic:claude-fable-5-2",
        effort="high",
    )
    awaited = proxy.await_args
    assert awaited is not None
    assert json.loads(awaited.args[2])["params"]["multitask_strategy"] == "enqueue"


async def test_manage_thread_reports_run_start_error_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(threads_tool, "_actor", AsyncMock(return_value=_actor()))
    monkeypatch.setattr(
        threads_tool, "get_dashboard_thread", AsyncMock(return_value={"id": "thread-1"})
    )
    monkeypatch.setattr(
        threads_tool,
        "proxy_dashboard_thread_commands",
        AsyncMock(
            return_value=(200, b'{"type":"error","message":"Cannot post"}', "application/json")
        ),
    )

    result = await threads_tool.manage_thread("thread-1", "send_message", message="Reply")

    assert result == {"success": False, "error": "Cannot post"}


async def test_manage_thread_rejects_plan_format_conversion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    update = AsyncMock()
    monkeypatch.setattr(threads_tool, "_actor", AsyncMock(return_value=_actor()))
    monkeypatch.setattr(
        threads_tool,
        "get_dashboard_thread",
        AsyncMock(return_value={"id": "thread-1", "isOwner": True}),
    )
    monkeypatch.setattr(
        threads_tool,
        "get_plan_content",
        AsyncMock(return_value={"status": "ready", "html": "<html>old</html>"}),
    )
    monkeypatch.setattr(threads_tool.plan_api, "update_plan", update)

    result = await threads_tool.manage_thread(
        "thread-1",
        "update_plan",
        content="# New plan",
        content_format="markdown",
    )

    assert result == {"success": False, "error": "existing plan format is html"}
    update.assert_not_awaited()


def _taken(relayed_from: str | None, *, kwargs: bool) -> HumanMessage:
    """A person's web message as a run holds it once it took the message in: with its
    provenance, or with only its envelope, as a message whose provenance was lost reads."""
    built = human_input("Pushed the fix", dashboard_input_context("github:octocat", relayed_from))
    return HumanMessage.model_validate(
        {
            "content": built["content"],
            "additional_kwargs": built.get("additional_kwargs", {}) if kwargs else {},
        }
    )


@pytest.mark.parametrize(
    ("login", "relayed_from", "action", "taken", "allowed"),
    [
        ("octocat", "coordinator", "send_message", None, True),
        ("other-user", "coordinator", "send_message", None, False),
        ("octocat", "unrelated", "send_message", None, False),
        ("octocat", "coordinator", "cancel", None, False),
        # Relayed into a run that was already going, which took the message in.
        ("octocat", "coordinator", "send_message", ["coordinator"], True),
        # Text alone never vouches for a relay: a message can say anything.
        ("octocat", "coordinator", "send_message", ["envelope:coordinator"], False),
        # A person wrote since: the turn is theirs, no longer the relay's.
        ("octocat", "coordinator", "send_message", ["coordinator", None], False),
        ("octocat", None, "send_message", [None], False),
    ],
)
async def test_public_worker_can_only_reply_to_its_owners_relaying_private_thread(
    monkeypatch: pytest.MonkeyPatch,
    login: str,
    relayed_from: str | None,
    action: str,
    taken: list[str | None] | None,
    allowed: bool,
) -> None:
    monkeypatch.setattr(threads_tool, "_actor", AsyncMock(return_value=_actor(login=login)))
    monkeypatch.setattr(
        threads_tool,
        "_config",
        lambda: {
            "configurable": {
                "thread_id": "worker",
                "run_id": "worker-run",
                "relayed_from_thread_id": relayed_from if taken is None else None,
            }
        },
    )
    monkeypatch.setattr(
        threads_tool,
        "langgraph_client",
        lambda: SimpleNamespace(
            threads=SimpleNamespace(get=AsyncMock(return_value={"metadata": {}}))
        ),
    )
    monkeypatch.setattr(
        threads_tool,
        "get_dashboard_thread",
        AsyncMock(
            return_value={"id": "coordinator", "visibility": "private", "ownerLogin": "octocat"}
        ),
    )
    proxy = AsyncMock(return_value=(200, b'{"result":{"run_id":"report-run"}}', "application/json"))
    monkeypatch.setattr(threads_tool, "proxy_dashboard_thread_commands", proxy)
    state = (
        {
            "messages": [
                _taken(
                    entry.removeprefix("envelope:") if entry else None,
                    kwargs=not (entry or "").startswith("envelope:"),
                )
                for entry in taken
            ]
        }
        if taken is not None
        else None
    )

    result = await threads_tool.manage_thread(
        "coordinator",
        action,
        message="Pushed the fix" if action == "send_message" else None,
        state=state,
    )

    if allowed:
        assert result == {
            "success": True,
            "mode": "started",
            "run_id": "report-run",
            "recipient_thread_id": "coordinator",
            "web_url": None,
        }
    else:
        assert result == {
            "success": False,
            "error": "this private thread can only be reached from its owner's private conversation",
            "status_code": 403,
        }
        proxy.assert_not_awaited()


@pytest.mark.parametrize(
    ("preference", "expected_model"),
    [
        ("anthropic:claude-opus-5-5", "anthropic:claude-opus-5-5"),
        ("google_genai:gemini-4-neon", "google_genai:gemini-4-neon"),
        ("", None),
        ("example:retired-model", None),
    ],
)
async def test_start_thread_uses_personal_model_on_the_first_handed_off_run(
    monkeypatch: pytest.MonkeyPatch,
    preference: str,
    expected_model: str | None,
) -> None:
    from openswe.dashboard.settings import Settings
    from openswe.slack.routed_work import RoutedWork
    from openswe.threads import runs as thread_runs
    from openswe.threads.identity import ThreadIdentity
    from openswe.users.preferences import UserPreferences

    monkeypatch.setattr(threads_tool, "_actor", AsyncMock(return_value=_actor()))
    monkeypatch.setattr(threads_tool, "_config", lambda: {"configurable": {"thread_id": "origin"}})
    monkeypatch.setattr(thread_runs, "_ensure_dashboard_github_token", AsyncMock())
    monkeypatch.setattr(
        ThreadIdentity,
        "user",
        AsyncMock(
            return_value=SimpleNamespace(
                typed_preferences=UserPreferences(
                    default_thread_model=preference, default_thread_effort="medium"
                )
            )
        ),
    )
    monkeypatch.setattr(
        thread_runs,
        "get_settings",
        AsyncMock(return_value=Settings({"model_selection_enabled": True})),
    )
    create = AsyncMock(return_value={"thread_id": "started", "metadata": {}})
    monkeypatch.setattr(thread_runs, "create_dashboard_thread_record", create)
    monkeypatch.setattr(thread_runs, "_build_dashboard_configurable", AsyncMock(return_value={}))
    dispatch = AsyncMock(return_value={"run_id": "first-run"})
    monkeypatch.setattr(thread_runs, "dispatch_agent_run", dispatch)
    handed_off: list[tuple[str, str, str | None]] = []

    async def hand_off(self: RoutedWork, destination: str, run_id: str | None) -> None:
        handed_off.append((self.thread_id, destination, run_id))

    monkeypatch.setattr(RoutedWork, "hand_off", hand_off)

    started = await threads_tool.start_thread("Deflake", "Fix the flaky login test")

    assert started["thread_id"] == "started"
    assert handed_off == [("origin", "started", "first-run")]
    assert create.call_args.kwargs["model_selection"] == ("explicit" if expected_model else "auto")
    assert create.call_args.kwargs["model_id"] == expected_model
    assert dispatch.call_args.args[2].get("agent_model_id") == expected_model
    assert dispatch.call_args.args[2].get("agent_effort") == ("medium" if expected_model else None)


_DEFAULT_OPTION = next(m for m in SUPPORTED_MODELS if m["id"] == TestModels.ANTHROPIC_ALT)


@pytest.mark.parametrize(
    ("pick", "pinned"),
    [
        ((TestModels.FIREWORKS, "high"), (TestModels.FIREWORKS, "high")),
        # Not the workspace's effort for its default model, which differs here.
        (
            (TestModels.ANTHROPIC_ALT, None),
            (TestModels.ANTHROPIC_ALT, _DEFAULT_OPTION["default_effort"]),
        ),
    ],
    ids=["picked", "model-only"],
)
async def test_start_thread_runs_on_the_picked_model_from_its_first_run(
    monkeypatch: pytest.MonkeyPatch,
    pick: tuple[str, str | None],
    pinned: tuple[str, str],
) -> None:
    from openswe.dashboard.settings import Settings
    from openswe.slack.routed_work import RoutedWork
    from openswe.tasks import service
    from openswe.threads import runs as thread_runs
    from openswe.threads.identity import ThreadIdentity
    from openswe.users.preferences import UserPreferences

    workspace_effort = next(
        e for e in _DEFAULT_OPTION["efforts"] if e != _DEFAULT_OPTION["default_effort"]
    )
    settings = Settings(
        {
            "default_agent_model": TestModels.ANTHROPIC_ALT,
            "default_agent_reasoning_effort": workspace_effort,
            "model_selection_enabled": True,
        }
    )
    monkeypatch.setattr(service, "get_settings", AsyncMock(return_value=settings))
    monkeypatch.setattr(thread_runs, "get_settings", AsyncMock(return_value=settings))
    # The pick wins over the person's own default model.
    monkeypatch.setattr(
        ThreadIdentity,
        "user",
        AsyncMock(
            return_value=SimpleNamespace(
                typed_preferences=UserPreferences(default_thread_model=TestModels.ANTHROPIC)
            )
        ),
    )
    monkeypatch.setattr(threads_tool, "_actor", AsyncMock(return_value=_actor()))
    monkeypatch.setattr(threads_tool, "_config", lambda: {"configurable": {"thread_id": "origin"}})
    monkeypatch.setattr(thread_runs, "_ensure_dashboard_github_token", AsyncMock())
    record = AsyncMock(return_value={"thread_id": "started", "metadata": {}})
    monkeypatch.setattr(thread_runs, "create_dashboard_thread_record", record)
    monkeypatch.setattr(thread_runs, "_build_dashboard_configurable", AsyncMock(return_value={}))
    dispatch = AsyncMock(return_value={"run_id": "first-run"})
    monkeypatch.setattr(thread_runs, "dispatch_agent_run", dispatch)
    monkeypatch.setattr(RoutedWork, "hand_off", AsyncMock())

    started = await threads_tool.start_thread(
        "Deflake", "Fix the flaky login test", model_id=pick[0], effort=pick[1]
    )

    assert started["success"] is True
    created = record.await_args.kwargs
    assert (created["model_id"], created["effort"]) == pinned
    assert created["model_selection"] == "explicit"
    assert dispatch.await_args.args[2] == {"agent_model_id": pinned[0], "agent_effort": pinned[1]}


async def test_start_thread_refuses_an_unavailable_model_before_creating_a_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openswe.dashboard.settings import Settings
    from openswe.tasks import service
    from openswe.threads import runs as thread_runs

    monkeypatch.setattr(service, "get_settings", AsyncMock(return_value=Settings({})))
    monkeypatch.setattr(threads_tool, "_actor", AsyncMock(return_value=_actor()))
    record = AsyncMock()
    monkeypatch.setattr(thread_runs, "create_dashboard_thread_record", record)

    started = await threads_tool.start_thread("Deflake", "Fix it", model_id="unsupported-model")

    assert started["success"] is False
    assert "choose one of" in started["error"]
    record.assert_not_awaited()


@pytest.mark.usefixtures("detail_client")
async def test_get_thread_compacts_html_plan_styles_scripts_and_inline_data_uris(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    css = ":root { --gray-25: #fcfcfc; }\n" + ("/* token */\n" * 4_500)
    png_b64 = ("iVBORw0KGgo" * 3_000) + "\n" + ("AAAA" * 3_000)
    svg_b64 = "PHN2Zz48L3N2Zz4=" * 500
    webp_b64 = "UklGRg==" * 500
    html_plan = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<title>Rollout Plan</title>"
        f'<style type="text/css">{css}</style>'
        f'<script type="module">console.log("{"x" * 1_000}");</script>'
        "</head><body><main>"
        "<h2>Milestone 1</h2>"
        f'<img alt="Errors tab" src="data:image/png;base64,{png_b64}">'
        f"<img alt='Chart' src='data:image/svg+xml;base64,{svg_b64}'>"
        f'<div style="background:url(data:image/webp;base64,{webp_b64})"></div>'
        "<h2>Milestone 2</h2><p>Keep literal <code>&lt;style&gt;</code> docs.</p>"
        "</main></body></html>"
    )
    assert len(css) > threads_tool._MAX_INSPECTION_CONTENT_CHARS
    monkeypatch.setattr(threads_tool, "_actor", AsyncMock(return_value=_actor()))
    monkeypatch.setattr(
        threads_tool,
        "get_dashboard_thread",
        AsyncMock(return_value={"id": "thread-1", "visibility": "public", "status": "finished"}),
    )
    monkeypatch.setattr(
        threads_tool,
        "get_plan_content",
        AsyncMock(return_value={"status": "shared", "html": html_plan}),
    )
    monkeypatch.setattr(threads_tool, "list_plan_comments", AsyncMock(return_value=[]))
    monkeypatch.setattr(threads_tool, "get_workflow_push_approvals", AsyncMock(return_value={}))
    monkeypatch.setattr(threads_tool, "_queued_message_count", AsyncMock(return_value=0))
    monkeypatch.setattr(threads_tool, "_thread_cost", AsyncMock(return_value=None))

    result = await threads_tool.get_thread("thread-1")

    assert result["success"] is True
    plan = result["plan"]
    assert plan["format"] == "html"
    assert plan["content_truncated"] is False
    content = plan["content"]
    assert "<title>Rollout Plan</title>" in content
    assert "<h2>Milestone 1</h2>" in content
    assert "<h2>Milestone 2</h2>" in content
    assert "<code>&lt;style&gt;</code>" in content
    assert 'alt="Errors tab"' in content
    assert 'src="data:image/png;base64,[omitted]"' in content
    assert "src='data:image/svg+xml;base64,[omitted]'" in content
    assert "url(data:image/webp;base64,[omitted])" in content
    assert "--gray-25" not in content
    assert "console.log" not in content
    assert "iVBORw0KGgo" not in content
    assert "PHN2Zz4" not in content
    assert "UklGRg==" not in content


@pytest.mark.usefixtures("detail_client")
async def test_get_thread_marks_large_plan_body_truncated_and_preserves_markdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(threads_tool, "_actor", AsyncMock(return_value=_actor()))
    monkeypatch.setattr(
        threads_tool,
        "get_dashboard_thread",
        AsyncMock(return_value={"id": "thread-1", "visibility": "public", "status": "finished"}),
    )
    monkeypatch.setattr(threads_tool, "list_plan_comments", AsyncMock(return_value=[]))
    monkeypatch.setattr(threads_tool, "get_workflow_push_approvals", AsyncMock(return_value={}))
    monkeypatch.setattr(threads_tool, "_queued_message_count", AsyncMock(return_value=0))
    monkeypatch.setattr(threads_tool, "_thread_cost", AsyncMock(return_value=None))

    large_body = "<p>" + ("word " * 12_000) + "</p>"
    monkeypatch.setattr(
        threads_tool,
        "get_plan_content",
        AsyncMock(
            return_value={"status": "shared", "html": f"<html><body>{large_body}</body></html>"}
        ),
    )
    html_result = await threads_tool.get_thread("thread-1")
    assert html_result["plan"]["content_truncated"] is True
    assert len(html_result["plan"]["content"]) == threads_tool._MAX_INSPECTION_CONTENT_CHARS

    md_plan = "# Plan\n\n```html\n<style>body{}</style>\n```\n\ndata:image/png;base64,AAAA"
    monkeypatch.setattr(
        threads_tool,
        "get_plan_content",
        AsyncMock(return_value={"status": "shared", "markdown": md_plan}),
    )
    md_result = await threads_tool.get_thread("thread-1")
    assert md_result["plan"]["format"] == "markdown"
    assert md_result["plan"]["content_truncated"] is False
    assert md_result["plan"]["content"] == md_plan
