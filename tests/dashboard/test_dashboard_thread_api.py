import asyncio
import base64
import contextlib
import hashlib
import json
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Literal, NamedTuple, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid7

import httpx
import httpx2
import pytest
from deepagents.backends.protocol import FileDownloadResponse
from fastapi import FastAPI, HTTPException
from langgraph_sdk import get_client
from langgraph_sdk.errors import APIStatusError
from pydantic import JsonValue
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from openswe.agent_api.client import MDA_RUNTIME, RUNTIME_METADATA_KEY
from openswe.agent_api.connections import ACTING_USER_KEY, SENDER_USER_KEY
from openswe.dashboard import deps, oauth, profiles
from openswe.dashboard.settings import (
    Settings,
    SettingsUpdate,
    upsert_instance_settings,
)
from openswe.database import postgres
from openswe.github.pull_requests import PullRequest
from openswe.input_messages import dynamic_context_hash, person_introduction
from openswe.sandboxes import connect as sandbox_connect
from openswe.sandboxes.errors import SandboxDeletedError
from openswe.slack import routed_work
from openswe.slack.staged_files import StagedSlackFile
from openswe.tasks.store import SidebarTaskMembership
from openswe.threads import diffs as thread_diffs
from openswe.threads import handlers, runtimes
from openswe.threads import index as thread_index
from openswe.threads import listing as thread_listing
from openswe.threads import proxy as thread_proxy
from openswe.threads import routes as thread_routes
from openswe.threads import runs as thread_runs
from openswe.threads import store as thread_store
from openswe.threads.attachments import PendingAttachment
from openswe.threads.index import Runtime
from openswe.threads.principals import STARTED_BY_ID, Principal, require_principal
from openswe.threads.runtimes import RUNTIMES, MdaRun
from openswe.threads.start_request import RunRefused, SentRun, StartRequest
from openswe.threads.store import SANDBOX_DELETED
from openswe.trace_metadata import TRACE_PROJECT_KEY, RunOrigin
from openswe.users import User
from openswe.users.models import UserIdentity
from openswe.utils.tracing import default_trace_project
from tests.conftest import LangSmithUsers, ThreadStoreOverClient, patch_thread_module
from tests.support.models import TestModels

pytestmark = pytest.mark.usefixtures("registry_db")

_TEXT_ONLY_MODEL = TestModels.ALT
_VISION_MODEL = TestModels.DEFAULT
_FABLE = TestModels.FABLE
_PAIR = (TestModels.DEFAULT, TestModels.DEFAULT_EFFORT)


@asynccontextmanager
async def _unlocked(*args, **kwargs):
    yield


@pytest.fixture(autouse=True)
def _threads_kept_by_the_fake_client(monkeypatch) -> None:
    patch_thread_module(monkeypatch, "THREADS", ThreadStoreOverClient())


@pytest.fixture(autouse=True)
def _empty_thread_pins(monkeypatch, langsmith_users) -> None:
    langsmith_users.add("octocat")

    async def empty_pins(login: str) -> list[str]:
        return []

    patch_thread_module(monkeypatch, "list_thread_pin_ids", empty_pins)


@pytest.mark.parametrize(
    ("thread_id", "resolved", "failure", "expected"),
    [
        ("parent", True, None, {"parent", "worker"}),
        ("parent", False, None, {"worker", "private"}),
        ("worker", True, None, {"worker"}),
        ("parent", True, "lookup", {"parent"}),
        ("parent", True, "update", {"parent", "worker"}),
    ],
)
async def test_archive_cascades_only_to_readable_task_workers(
    monkeypatch, thread_id: str, resolved: bool, failure: str | None, expected: set[str]
) -> None:
    from openswe.analytics import emitter

    initial = not resolved
    metadata: dict[str, dict[str, object]] = {
        key: {"resolved": initial, "owner_login": "octocat", "visibility": "public"}
        for key in ("parent", "worker", "private", "unrelated")
    }
    metadata["private"].update(owner_login="someone-else", visibility="private")
    metadata["unrelated"]["resolved"] = False

    async def get(key: str) -> dict[str, object]:
        return {"thread_id": key, "metadata": dict(metadata[key])}

    async def update(*, thread_id: str, metadata: dict[str, object]) -> None:
        if failure == "update" and thread_id == "failing":
            raise RuntimeError("worker update unavailable")
        for key, value in metadata.items():
            state[thread_id][key] = value

    state = metadata
    if failure == "update":
        state["failing"] = dict(state["worker"])
    client = SimpleNamespace(threads=SimpleNamespace(get=get, update=update))
    patch_thread_module(monkeypatch, "langgraph_client", lambda: client)
    monkeypatch.setattr(handlers, "agent_thread_pr_state_lock", _unlocked)
    monkeypatch.setattr(thread_store, "agent_thread_pr_state_lock", _unlocked)
    monkeypatch.setattr(handlers, "_thread_summary", AsyncMock(return_value={}))
    monkeypatch.setattr(emitter, "task_marked_complete", AsyncMock())
    monkeypatch.setattr(emitter, "task_accepted", AsyncMock())
    memberships = {
        key: SidebarTaskMembership(key, "task", "worker", "parent")
        for key in (
            ("failing", "worker", "private") if failure == "update" else ("worker", "private")
        )
    }
    monkeypatch.setattr(
        thread_store,
        "sidebar_memberships",
        AsyncMock(
            return_value=memberships if thread_id == "parent" else {},
            side_effect=RuntimeError("worker lookup unavailable") if failure == "lookup" else None,
        ),
    )

    await handlers.resolve_dashboard_thread(thread_id, "octocat", resolved=resolved)

    assert {key for key, value in state.items() if value["resolved"]} == expected
    if resolved and thread_id == "parent" and failure != "lookup":
        assert state["worker"]["resolved_at_ms"] == state["parent"]["resolved_at_ms"]


@pytest.mark.parametrize("start", [True, False])
async def test_create_session_starts_only_when_requested(monkeypatch, start: bool) -> None:
    create = AsyncMock(return_value="new-thread")
    dispatch = AsyncMock(
        return_value=(200, b'{"type":"success","result":{"run_id":"run-1"}}', "application/json")
    )
    monkeypatch.setattr(thread_routes, "create_dashboard_session", create)
    monkeypatch.setattr(thread_routes, "proxy_dashboard_thread_commands", dispatch)
    result = await thread_routes.api_create_session(
        thread_runs.SessionCreateBody(prompt="Fix login", start=start),
        {"sub": "octocat", "email": "octocat@example.com"},
    )
    assert result == {"thread_id": "new-thread"}
    if start:
        command = json.loads(dispatch.call_args.args[2])
        assert command["params"]["input"]["messages"] == [{"type": "human", "content": "Fix login"}]
    else:
        dispatch.assert_not_awaited()


async def test_langsmith_cloud_session_is_private_and_has_no_repository(monkeypatch) -> None:
    from openswe.threads.identity import ThreadIdentity

    subject = f"user:{uuid7()}"
    monkeypatch.setattr(
        thread_runs, "get_profile", AsyncMock(return_value={"default_repo": "acme/private"})
    )
    monkeypatch.setattr(thread_runs, "_ensure_dashboard_github_token", AsyncMock())
    create = AsyncMock(return_value={"thread_id": "cloud-thread"})
    monkeypatch.setattr(thread_runs, "create_dashboard_thread_record", create)
    result = await thread_runs.create_dashboard_session(
        thread_runs.SessionCreateBody(prompt="Research", visibility="public"), subject
    )
    assert result == "cloud-thread"
    assert create.call_args.kwargs["visibility"] == "private"
    assert create.call_args.kwargs["repo_config"] == {}
    assert create.call_args.kwargs["repo_explicitly_none"] is True
    assert ThreadIdentity(subject).github_login is None
    with pytest.raises(HTTPException) as rejected:
        await thread_runs.create_dashboard_session(
            thread_runs.SessionCreateBody(prompt="Clone", repo="acme/private"), subject
        )
    assert rejected.value.status_code == 403


async def test_create_session_uses_saved_defaults(monkeypatch, registry_db) -> None:
    created: dict[str, object] = {}
    _patch_new_thread_deps(monkeypatch, profile={"default_repo": "acme/oss"})
    patch_thread_module(monkeypatch, "langgraph_client", lambda: _new_thread_client(created))
    access = AsyncMock()
    monkeypatch.setattr(thread_runs, "require_repo_access_for_user", access)
    thread_id = await thread_runs.create_dashboard_session(
        thread_runs.SessionCreateBody(prompt="Fix login", start=False), "octocat"
    )
    assert thread_id == created["thread_id"]
    metadata = created["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["owner_login"] == "octocat"
    assert metadata["repo_owner"] == "acme"
    assert metadata["repo_name"] == "oss"
    access.assert_awaited_once_with("octocat", "acme/oss")


@pytest.mark.parametrize("explicit_repo", [None, "acme/explicit"])
async def test_create_session_ignores_historical_scoped_personal_default(
    monkeypatch, registry_db, explicit_repo: str | None
) -> None:
    created: dict[str, object] = {}
    _patch_new_thread_deps(
        monkeypatch,
        profile={
            "default_repo": "acme/oss",
            "workspace_default_repos": {"selected": "acme/scoped"},
        },
    )
    patch_thread_module(monkeypatch, "langgraph_client", lambda: _new_thread_client(created))
    monkeypatch.setattr(thread_runs, "require_repo_access_for_user", AsyncMock())
    await thread_runs.create_dashboard_session(
        thread_runs.SessionCreateBody(prompt="Fix login", repo=explicit_repo),
        "octocat",
    )
    metadata = created["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["repo_name"] == ("explicit" if explicit_repo else "oss")


def _image() -> thread_runs.DashboardImageBody:
    return thread_runs.DashboardImageBody(
        base64=base64.b64encode(b"image").decode("ascii"),
        mimeType="image/png",
    )


def _new_thread_client(created: dict[str, object]) -> object:
    class FakeThreads:
        async def create(
            self, *, thread_id: str, metadata: dict[str, object], if_exists: str
        ) -> None:
            created["thread_id"] = thread_id
            created["metadata"] = dict(metadata)

        async def update(self, *, thread_id: str, metadata: dict[str, object]) -> None:
            created.setdefault("metadata", {})
            assert isinstance(created["metadata"], dict)
            created["metadata"].update(metadata)

        async def get(self, thread_id: str) -> dict[str, object]:
            return {"thread_id": thread_id, "metadata": created.get("metadata", {})}

    class FakeClient:
        threads = FakeThreads()

    return FakeClient()


def _patch_new_thread_deps(monkeypatch, *, profile: dict[str, object]) -> None:
    async def fake_profile(login: str) -> dict[str, object]:
        return dict(profile)

    async def fake_team_default() -> Settings:
        return Settings(
            {"default_agent_model": _VISION_MODEL, "default_agent_reasoning_effort": "medium"}
        )

    async def fake_ensure_token(login: str) -> None:
        return None

    async def fake_resolve_email(login: str, prof: dict[str, object]) -> str:
        return f"{login}@example.com"

    patch_thread_module(monkeypatch, "get_profile", fake_profile)
    patch_thread_module(monkeypatch, "get_settings", fake_team_default)
    monkeypatch.setattr("openswe.webhooks.common.account_link_reason", AsyncMock(return_value=None))
    patch_thread_module(monkeypatch, "_ensure_dashboard_github_token", fake_ensure_token)
    monkeypatch.setattr(
        "openswe.dashboard.profiles.get_valid_access_token", AsyncMock(return_value="token")
    )
    patch_thread_module(monkeypatch, "resolve_run_email", fake_resolve_email)


async def test_failed_run_start_drains_prefetches(monkeypatch: pytest.MonkeyPatch) -> None:
    history_started, profile_started = asyncio.Event(), asyncio.Event()
    history_finished, profile_finished = asyncio.Event(), asyncio.Event()
    blocked = asyncio.Event()

    seen_select: list[list[str] | None] = []

    async def read_history(thread_id: str, *, select: list[str] | None = None) -> dict[str, object]:
        seen_select.append(select)
        history_started.set()
        try:
            await blocked.wait()
            return {}
        finally:
            await asyncio.sleep(0)
            history_finished.set()

    async def read_profile(login: str) -> dict[str, object]:
        profile_started.set()
        try:
            await blocked.wait()
            return {}
        finally:
            await asyncio.sleep(0)
            profile_finished.set()

    error = HTTPException(401)

    async def reject_start(login: str) -> None:
        await profile_started.wait()
        await history_started.wait()
        raise error

    monkeypatch.setattr(thread_runs.THREADS, "state", read_history)
    monkeypatch.setattr(thread_runs, "get_profile", read_profile)
    monkeypatch.setattr(thread_runs, "_ensure_dashboard_github_token", reject_start)

    try:
        with pytest.raises(HTTPException) as raised:
            await thread_runs._enrich_run_start_command(
                "tid", "octocat", {"method": "run.start"}, metadata={}
            )
        assert raised.value is error
        assert profile_finished.is_set()
        assert history_finished.is_set()
        assert seen_select == [["values.messages"]]
    finally:
        blocked.set()
        await profile_finished.wait()
        await history_finished.wait()


@pytest.mark.parametrize("langsmith", [False, True])
async def test_desktop_thread_keeps_authenticated_identity_on_resume(
    monkeypatch: pytest.MonkeyPatch,
    registry_db: None,
    langsmith: bool,
    langsmith_users,
) -> None:
    monkeypatch.setattr(thread_runs, "_requested_visibility", AsyncMock(return_value="public"))
    created: dict[str, object] = {}
    _patch_new_thread_deps(monkeypatch, profile={"default_repo": "acme/default"})
    patch_thread_module(monkeypatch, "langgraph_client", lambda: _new_thread_client(created))
    subject = f"user:{uuid7()}" if langsmith else "octocat"
    if langsmith:
        langsmith_users.add(subject, user_id=UUID(subject.removeprefix("user:")))
    command = {
        "method": "run.start",
        "params": {
            "input": {"messages": [{"type": "human", "content": "Research this topic"}]},
            "config": {"configurable": {}},
        },
    }
    first = await thread_runs._enrich_run_start_command(
        "new-tid", subject, command, metadata={}, creating=True
    )
    config = first["params"]["config"]["configurable"]
    if langsmith:
        assert config["github_linked"] is False
        assert config["auth_provider"] == "langsmith"
        assert config["user_id"] == subject.removeprefix("user:")
        assert "github_login" not in config
        assert "repo" not in config
    else:
        assert config["github_login"] == subject
        assert "github_linked" not in config
    metadata = created["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["owner_login"] == subject
    if langsmith:
        assert metadata["owner_user_id"] == subject.removeprefix("user:")
    assert metadata["visibility"] == ("private" if langsmith else "public")
    assert metadata.get("sandbox_id") is None
    followup = {
        "method": "run.start",
        "params": {
            "input": {"messages": [{"type": "human", "content": "Continue"}]},
            "config": {
                "configurable": {
                    "github_login": "admin",
                    "github_linked": True,
                }
            },
        },
    }
    _patch_new_thread_deps(monkeypatch, profile={})
    next_run = await thread_runs._enrich_run_start_command(
        "new-tid", subject, followup, metadata=metadata
    )
    resumed = next_run["params"]["config"]["configurable"]
    if langsmith:
        assert resumed["github_linked"] is False
        assert resumed["auth_provider"] == "langsmith"
        assert resumed["user_id"] == subject.removeprefix("user:")
        assert "github_login" not in resumed
    else:
        assert resumed["github_login"] == subject
        assert "github_linked" not in resumed


async def test_enrich_run_start_command_keeps_explicit_repository(monkeypatch, registry_db) -> None:
    created: dict[str, object] = {}
    _patch_new_thread_deps(monkeypatch, profile={})
    patch_thread_module(monkeypatch, "langgraph_client", lambda: _new_thread_client(created))

    command = {
        "method": "run.start",
        "params": {
            "input": {"messages": [{"type": "human", "content": "Fix the flaky test"}]},
            "config": {"configurable": {"repo": "acme/oss"}},
        },
    }

    await thread_runs._enrich_run_start_command(
        "new-tid",
        "octocat",
        command,
        metadata={},
        creating=True,
    )

    created_metadata = created["metadata"]
    assert isinstance(created_metadata, dict)
    assert created_metadata["repo_owner"] == "acme"
    assert created_metadata["repo_name"] == "oss"


@pytest.mark.parametrize(
    ("parent_owner", "flag", "refusal"),
    [("octocat", True, None), ("someone-else", True, 404), ("octocat", False, 403)],
)
async def test_a_side_chat_attaches_the_transcript_of_a_thread_its_sender_can_post_in(
    monkeypatch, registry_db, parent_owner: str, flag: bool, refusal: int | None
) -> None:
    created: dict[str, object] = {}
    _patch_new_thread_deps(monkeypatch, profile={"experimental_side_chat": flag})
    new_threads = _new_thread_client(created).threads
    parent_metadata = {"owner_login": parent_owner, "visibility": "private", "title": "Fix CI"}
    held = [
        {
            "type": "human",
            "id": "guidance",
            "content": '<dynamic-context kind="run" id="source">Reply in Slack</dynamic-context>',
            "additional_kwargs": {
                "open_swe_provenance": {"kind": "context", "sender": "run:source"}
            },
        },
        {"type": "human", "id": "ask", "content": "Why is CI red?"},
        {"type": "ai", "id": "answer", "content": "The lockfile is stale."},
    ]

    class Threads:
        create = new_threads.create
        update = new_threads.update

        async def get(self, thread_id: str) -> dict[str, object]:
            if thread_id == "parent":
                return {"thread_id": thread_id, "metadata": parent_metadata}
            return await new_threads.get(thread_id)

        async def get_state(self, thread_id: str) -> dict[str, object]:
            assert thread_id == "parent"
            return {"values": {"messages": held}}

    patch_thread_module(monkeypatch, "langgraph_client", lambda: SimpleNamespace(threads=Threads()))
    stored = AsyncMock()
    monkeypatch.setattr(thread_runs.PendingAttachment, "store", stored)
    monkeypatch.setattr(
        thread_runs,
        "queue_slack_files",
        AsyncMock(
            side_effect=lambda _, entries, *, directory: [
                StagedSlackFile(entry.name, f"{directory}/{entry.name}") for entry in entries
            ]
        ),
    )
    command = {
        "method": "run.start",
        "params": {
            "input": {"messages": [{"type": "human", "content": "Which lockfile?"}]},
            "config": {"configurable": {"side_of": "parent", "thread_type": "workspace"}},
        },
    }

    if refusal:
        with pytest.raises(HTTPException) as refused:
            await thread_runs._enrich_run_start_command(
                "side", "octocat", command, metadata={}, creating=True
            )
        assert refused.value.status_code == refusal
        assert "metadata" not in created
        return
    enriched = await thread_runs._enrich_run_start_command(
        "side", "octocat", command, metadata={}, creating=True
    )

    messages = enriched["params"]["input"]["messages"]
    assert not {"ask", "answer", "guidance"} & {message.get("id") for message in messages}
    notice, question = messages[-2:]
    assert notice["additional_kwargs"]["open_swe_provenance"]["sender"] == "system:side-chat"
    assert "Fix CI" not in json.dumps(notice["content"])
    assert "Which lockfile?" in json.dumps(question["content"])
    assert "thread-parent.md" in json.dumps(question["content"])
    (transcript,) = stored.await_args.args[1]
    assert b"The lockfile is stale." in transcript.data
    assert b"Reply in Slack" not in transcript.data
    metadata = created["metadata"]
    assert isinstance(metadata, dict)
    assert (metadata["side_of"], metadata["unlisted"], metadata["visibility"]) == (
        "parent",
        True,
        "private",
    )


@pytest.mark.parametrize(
    "configurable", [{"sandbox_bridge_id": "bridge-1"}, {"sandbox_target": "cloud"}]
)
async def test_an_old_desktop_asking_for_this_mac_is_told_it_is_gone(
    monkeypatch, registry_db, configurable: dict[str, str]
) -> None:
    created: dict[str, object] = {}
    _patch_new_thread_deps(monkeypatch, profile={})
    patch_thread_module(monkeypatch, "langgraph_client", lambda: _new_thread_client(created))
    command = {
        "method": "run.start",
        "params": {
            "input": {"messages": [{"type": "human", "content": "Fix the flaky test"}]},
            "config": {"configurable": {"thread_type": "workspace", **configurable}},
        },
    }

    with pytest.raises(HTTPException) as refused:
        await thread_runs._enrich_run_start_command(
            "new-tid", "octocat", command, metadata={}, creating=True
        )

    assert refused.value.status_code == 410
    assert "metadata" not in created


@pytest.mark.parametrize(
    "personal_default", [None, True, False], ids=["legacy", "personal", "auto"]
)
async def test_enrich_run_start_command_resolves_new_thread_model(
    monkeypatch, registry_db, langsmith_users, personal_default
) -> None:
    created: dict[str, object] = {}

    async def fake_profile(login: str) -> dict[str, object]:
        return {}

    async def fake_ensure_token(login: str) -> None:
        return None

    async def fake_resolve_email(login: str, prof: dict[str, object]) -> str:
        return f"{login}@example.com"

    patch_thread_module(monkeypatch, "get_profile", fake_profile)
    patch_thread_module(monkeypatch, "_ensure_dashboard_github_token", fake_ensure_token)
    monkeypatch.setattr(
        "openswe.dashboard.profiles.get_valid_access_token", AsyncMock(return_value="token")
    )
    patch_thread_module(monkeypatch, "resolve_run_email", fake_resolve_email)
    patch_thread_module(monkeypatch, "langgraph_client", lambda: _new_thread_client(created))

    preferred = TestModels.pick(exclude=frozenset({TestModels.PERFORMANCE}))
    user = next(user for user in langsmith_users.people.values() if user.github_login == "octocat")
    user.preferences = {"default_thread_model": preferred}
    await upsert_instance_settings(
        SettingsUpdate(
            model_selection_enabled=True,
            default_agent_model=TestModels.PERFORMANCE,
            default_agent_reasoning_effort="high",
        )
    )

    configurable: dict[str, object] = {"repo": "acme/oss"}
    if personal_default is True:
        configurable["use_personal_model"] = True
    elif personal_default is False:
        configurable["model_selection"] = "auto"
    command = {
        "method": "run.start",
        "params": {
            "input": {"messages": [{"type": "human", "content": "Fix the flaky test"}]},
            "config": {"configurable": configurable},
        },
    }

    enriched = await thread_runs._enrich_run_start_command(
        "new-tid",
        "octocat",
        command,
        metadata={},
        creating=True,
    )

    created_metadata = created["metadata"]
    assert isinstance(created_metadata, dict)
    assert created_metadata["repo_owner"] == "acme"
    assert created_metadata["repo_name"] == "oss"
    if personal_default:
        effort = TestModels.option(preferred)["default_effort"]
        assert created_metadata["model"] == preferred
        assert created_metadata["effort"] == effort
        assert created_metadata["model_selection"] == "explicit"
        first_run = enriched["params"]["config"]["configurable"]
        assert first_run["agent_model_id"] == preferred
        assert first_run["agent_effort"] == effort
    else:
        assert created_metadata["resolved_model"] == TestModels.PERFORMANCE
        assert created_metadata["resolved_effort"] == "high"
        assert created_metadata["model_selection"] == "auto"


@pytest.mark.parametrize(
    ("login", "visibility", "requested_admin", "expected_admin"),
    [
        ("workspace-admin", "private", False, True),
        ("workspace-admin", "public", True, False),
        ("teammate", "private", True, False),
    ],
)
async def test_private_threads_created_by_admins_get_admin_permissions(
    monkeypatch,
    login: str,
    visibility: str,
    requested_admin: bool,
    expected_admin: bool,
) -> None:
    created: dict[str, object] = {}
    monkeypatch.setenv("CONFIGURED_ADMINS", "workspace-admin")
    _patch_new_thread_deps(monkeypatch, profile={})
    patch_thread_module(monkeypatch, "langgraph_client", lambda: _new_thread_client(created))
    command = {
        "method": "run.start",
        "params": {
            "input": {"messages": [{"type": "human", "content": "Update settings"}]},
            "config": {
                "configurable": {
                    "visibility": visibility,
                    "admin_thread": requested_admin,
                }
            },
        },
    }

    enriched = await thread_runs._enrich_run_start_command(
        "new-tid",
        login,
        command,
        metadata={},
        creating=True,
        email=f"{login}@example.com",
    )

    stamped = created["metadata"]
    assert isinstance(stamped, dict)
    assert stamped["visibility"] == visibility
    assert (stamped.get("admin_thread") is True) is expected_admin
    configurable = enriched["params"]["config"]["configurable"]
    assert (configurable.get("admin_thread") is True) is expected_admin


@pytest.mark.parametrize("langsmith_only", [False, True])
async def test_dashboard_run_stamps_sender_not_original_slack_user(
    monkeypatch: pytest.MonkeyPatch,
    langsmith_users,
    langsmith_only: bool,
) -> None:
    first = uuid7()
    second = uuid7()
    login = f"user:{second}" if langsmith_only else "second-gh"
    sender = langsmith_users.add(login, user_id=second)

    async def by_login(provider: str, login: str) -> User | None:
        return (
            User(
                id=second,
                identities=[
                    sender.identities[0],
                    UserIdentity(
                        provider="github",
                        external_id="second",
                        login=login,
                        email="second@example.com",
                    ),
                ],
            )
            if (provider, login) == ("github", "second-gh")
            else None
        )

    async def canonical(person: dict[str, str]) -> dict[str, str]:
        return person

    monkeypatch.setattr(User, "for_login", by_login)
    monkeypatch.setattr(User, "canonical_person", canonical)
    created: dict[str, object] = {"metadata": {"source": "slack"}}
    _patch_new_thread_deps(monkeypatch, profile={})
    patch_thread_module(monkeypatch, "langgraph_client", lambda: _new_thread_client(created))
    command = {
        "method": "run.start",
        "params": {
            "input": {"messages": [{"type": "human", "content": "follow up"}]},
            "metadata": {
                "user_id": str(first),
                "user_email": "first@example.com",
                "ls_attribution_identifier": "first-gh",
                SENDER_USER_KEY: str(first),
                "origin": "slack",
            },
            "config": {
                "metadata": {
                    "user_id": str(first),
                    "user_email": "first@example.com",
                    "ls_attribution_identifier": "first-gh",
                }
            },
        },
    }
    enriched = await thread_runs._enrich_run_start_command(
        "existing-tid",
        login,
        command,
        metadata={
            "source": "slack",
            "visibility": "public",
            "owner_login": "first-gh",
            "source_context": {"slack_thread": {"triggering_user_id": "U123"}},
        },
        relayed_origin=RunOrigin.SLACK,
    )
    assert enriched["params"]["metadata"]["origin"] == "dashboard"
    assert enriched["params"]["config"]["configurable"]["origin"] == "dashboard"
    assert enriched["params"]["metadata"]["user_id"] == str(second)
    assert enriched["params"]["config"]["metadata"]["user_id"] == str(second)
    # Whoever sent it is whom its model calls bill, never whom the caller names.
    assert enriched["params"]["metadata"][SENDER_USER_KEY] == str(second)
    if langsmith_only:
        assert "ls_attribution_identifier" not in enriched["params"]["metadata"]
        assert "ls_attribution_identifier" not in enriched["params"]["config"]["metadata"]
        configurable = enriched["params"]["config"]["configurable"]
        assert configurable["github_linked"] is False
        assert "github_login" not in configurable
        assert "repo" not in configurable
        for source, visibility in [("dashboard", "public"), ("slack", "private")]:
            with pytest.raises(HTTPException) as blocked:
                await thread_runs._enrich_run_start_command(
                    "existing-tid",
                    login,
                    command,
                    metadata={
                        "source": source,
                        "visibility": visibility,
                        "owner_login": "first-gh",
                    },
                )
            assert blocked.value.status_code == 403
    else:
        assert enriched["params"]["metadata"]["ls_attribution_identifier"] == login
        assert enriched["params"]["config"]["metadata"]["ls_attribution_identifier"] == login
        assert enriched["params"]["metadata"]["user_email"] == "second@example.com"
        assert enriched["params"]["config"]["metadata"]["user_email"] == "second@example.com"


@pytest.mark.parametrize(
    ("relayed", "relayed_origin", "origin"),
    [
        (False, RunOrigin.GITHUB, "dashboard"),
        (True, RunOrigin.GITHUB, "github"),
        (True, None, "automation"),
    ],
)
async def test_only_a_person_on_web_moves_a_slack_thread_to_web(
    monkeypatch: pytest.MonkeyPatch,
    relayed: bool,
    relayed_origin: RunOrigin | None,
    origin: str,
) -> None:
    async def canonical(person: dict[str, str]) -> dict[str, str]:
        return person

    monkeypatch.setattr(User, "canonical_person", canonical)
    metadata = {"source": "slack", "source_context": {"slack_thread": {"thread_ts": "1.2"}}}
    created: dict[str, object] = {"metadata": dict(metadata)}
    _patch_new_thread_deps(monkeypatch, profile={})
    patch_thread_module(monkeypatch, "langgraph_client", lambda: _new_thread_client(created))
    params: dict[str, object] = {
        "input": {"messages": [{"type": "human", "content": "Pushed the fix"}]}
    }
    if relayed:
        params[thread_runs.RELAYED_FROM_KEY] = "coordinator-tid"

    enriched = await thread_runs._enrich_run_start_command(
        "existing-tid",
        "octocat",
        {"method": "run.start", "params": params},
        metadata=metadata,
        relayed_origin=relayed_origin,
    )

    texts = "".join(str(message["content"]) for message in enriched["params"]["input"]["messages"])
    assert ("system:dashboard-handoff" in texts) is not relayed
    assert ('surface="web"' in texts) is not relayed
    assert thread_runs.RELAYED_FROM_KEY not in enriched["params"]
    assert enriched["params"]["config"]["configurable"].get(thread_runs.RELAYED_FROM_KEY) == (
        "coordinator-tid" if relayed else None
    )
    source = "slack" if relayed else "dashboard"
    assert enriched["params"]["config"]["configurable"]["source"] == source
    assert cast(dict[str, object], created["metadata"])["source"] == source
    assert enriched["params"]["metadata"]["origin"] == origin
    assert enriched["params"]["config"]["metadata"]["origin"] == origin
    assert enriched["params"]["config"]["configurable"]["origin"] == origin


@pytest.mark.parametrize(
    ("relayed", "relayed_origin", "origin"),
    [
        (False, RunOrigin.GITHUB, "dashboard"),
        (True, RunOrigin.GITHUB, "github"),
        (True, None, "automation"),
    ],
)
@pytest.mark.parametrize("race", [False, True])
async def test_queued_web_follow_up_notifies_slack_only_for_a_person(
    monkeypatch: pytest.MonkeyPatch,
    relayed: bool,
    relayed_origin: RunOrigin | None,
    origin: str,
    race: bool,
) -> None:
    metadata = {
        "source": "slack",
        "source_context": {"slack_thread": {"channel_id": "C1", "thread_ts": "1.0"}},
    }
    created: dict[str, object] = {"metadata": dict(metadata)}
    _patch_new_thread_deps(monkeypatch, profile={})
    client = _new_thread_client(created)
    gets = 0
    follow_ups: list[StartRequest] = []

    class Threads(ThreadStoreOverClient):
        async def get(
            self, thread_id: str, *, fresh: bool = False
        ) -> thread_index.IndexedThread | None:
            nonlocal gets
            gets += 1
            thread = await super().get(thread_id)
            assert thread is not None
            thread.status = "idle" if race and gets == 1 else "busy"
            return thread

        async def start_run(
            self,
            thread_id: str,
            start: StartRequest,
            *,
            user_id: str | None = None,
            trace_headers: Mapping[str, str] | None = None,
        ) -> str:
            assert start.metadata["origin"] == origin
            if start.follow_up is None:
                # The run begun since the busy check holds the thread.
                raise RunRefused(409, "thread is busy", code="unknown_error")
            follow_ups.append(start)
            return "queued-run"

    patch_thread_module(monkeypatch, "THREADS", Threads())
    patch_thread_module(monkeypatch, "langgraph_client", lambda: client)
    monkeypatch.setattr("openswe.slack.thinking.sync_slack_background_status", AsyncMock())
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://dashboard.example")
    posted = AsyncMock(return_value=True)
    monkeypatch.setattr(thread_runs, "post_slack_thread_reply", posted)
    params = {
        "input": {"messages": [{"type": "human", "content": "Also fix this"}]},
        "multitask_strategy": "enqueue",
        thread_runs.RELAYED_FROM_KEY: "spoofed-thread",
        "metadata": {"origin": "schedule"},
        "config": {"configurable": {"origin": "schedule"}},
        "relayed_origin": "schedule",
    }
    status, body, _ = await thread_proxy.proxy_dashboard_thread_commands(
        "tid",
        "octocat",
        json.dumps({"method": "run.start", "params": params}).encode(),
        relayed_from="coordinator-tid" if relayed else None,
        relayed_origin=relayed_origin,
    )

    assert status == 200
    assert json.loads(body)["result"]["queued"] is True
    [run] = follow_ups
    assert run.follow_up == "wait"
    assert isinstance(run.input, dict) and isinstance(messages := run.input["messages"], list)
    queued = str(cast(dict[str, object], messages[-1])["content"])
    assert queued.count("Also fix this") == 1 and "&lt;input-message" not in queued, queued
    assert run.metadata["origin"] == origin
    assert run.configurable["origin"] == origin
    assert (SENDER_USER_KEY in run.metadata) is not relayed
    if relayed:
        posted.assert_not_awaited()
    elif not race:
        posted.assert_awaited_once()
        assert posted.call_args.args[:2] == ("C1", "1.0")
        assert "https://dashboard.example/agents/tid" in posted.call_args.args[2]


@pytest.mark.parametrize(
    ("live_acts_as", "follow_up"),
    [("user-ada", "steer"), ("user-ben", "wait"), (None, "wait")],
)
async def test_a_follow_up_on_a_channels_thread_steers_only_into_its_senders_own_run(
    monkeypatch: pytest.MonkeyPatch, live_acts_as: str | None, follow_up: str
) -> None:
    """MDA takes a queued run only from the live run's own principal, and on a channel's
    thread each person's runs have their own: anyone else's follow-up waits as a run of
    its own, with a turn of its own that its sender can withdraw."""
    metadata = {"source": "slack", "channel": "slack"}
    created: dict[str, object] = {"metadata": dict(metadata)}
    _patch_new_thread_deps(monkeypatch, profile={})
    client = _new_thread_client(created)
    started: list[StartRequest] = []

    class Threads(ThreadStoreOverClient):
        async def get(
            self, thread_id: str, *, fresh: bool = False
        ) -> thread_index.IndexedThread | None:
            thread = await super().get(thread_id)
            assert thread is not None
            thread.status = "busy"
            return thread

        async def start_run(
            self,
            thread_id: str,
            start: StartRequest,
            *,
            user_id: str | None = None,
            trace_headers: Mapping[str, str] | None = None,
        ) -> str:
            started.append(start)
            return "queued-run"

    live = MdaRun(
        run_id="live",
        status="running",
        created_at=datetime.now(UTC),
        metadata={ACTING_USER_KEY: live_acts_as} if live_acts_as else {},
    )
    monkeypatch.setenv("MDA_RUNTIME_URL", "http://127.0.0.1:2025")
    monkeypatch.setenv("REMOTE_RUNTIME_TOKEN_SECRET", "test-runtime-secret")
    monkeypatch.setattr(runtimes._MdaThreads, "latest_run", AsyncMock(return_value=live))
    monkeypatch.setattr(thread_proxy, "_sender_user_id", AsyncMock(return_value="user-ada"))
    patch_thread_module(monkeypatch, "THREADS", Threads())
    patch_thread_module(monkeypatch, "langgraph_client", lambda: client)
    params = {"input": {"messages": [{"type": "human", "content": "Also check logout"}]}}

    status, _, _ = await thread_proxy.proxy_dashboard_thread_commands(
        "tid", "octocat", json.dumps({"method": "run.start", "params": params}).encode()
    )

    assert status == 200
    [run] = started
    assert run.follow_up == follow_up


@pytest.mark.parametrize("selection_changed", [False, True])
async def test_enrich_run_start_command_preserves_explicit_auto_intent(
    monkeypatch: pytest.MonkeyPatch, selection_changed: bool
) -> None:
    metadata = {
        "model": _TEXT_ONLY_MODEL,
        "effort": "high",
        "model_selection": "auto",
        "model_selection_changed": True,
    }
    created: dict[str, object] = {"metadata": metadata}
    _patch_new_thread_deps(monkeypatch, profile={})
    patch_thread_module(monkeypatch, "langgraph_client", lambda: _new_thread_client(created))
    command = {
        "method": "run.start",
        "params": {
            "input": {"messages": [{"type": "human", "content": "Fix the typo"}]},
            "config": {
                "configurable": {
                    "model_selection": "auto",
                    **({"model_selection_changed": True} if selection_changed else {}),
                }
            },
        },
    }
    enriched = await thread_runs._enrich_run_start_command(
        "existing-tid", "octocat", command, metadata=metadata
    )
    configurable = enriched["params"]["config"]["configurable"]
    assert configurable["model_selection"] == "auto"
    assert configurable["model_selection_changed"] is selection_changed


async def test_enrich_run_start_command_inherits_explicit_model_without_picker_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metadata = {"model": _TEXT_ONLY_MODEL, "effort": "high", "model_selection": "explicit"}
    created: dict[str, object] = {"metadata": metadata}
    _patch_new_thread_deps(monkeypatch, profile={})
    patch_thread_module(monkeypatch, "langgraph_client", lambda: _new_thread_client(created))
    command = {
        "method": "run.start",
        "params": {"input": {"messages": [{"type": "human", "content": "Continue"}]}},
    }
    enriched = await thread_runs._enrich_run_start_command(
        "existing-tid", "octocat", command, metadata=metadata
    )
    configurable = enriched["params"]["config"]["configurable"]
    assert configurable["model_selection"] == "explicit"
    assert configurable["model_selection_changed"] is False


@pytest.mark.parametrize("creating", [False, True])
async def test_enrich_run_start_command_uses_vision_fallback_for_text_only_model(
    text_only_model: str,
    monkeypatch: pytest.MonkeyPatch,
    creating: bool,
) -> None:
    metadata = {
        "model": text_only_model,
        "effort": "high",
        "model_selection": "auto",
    }
    created: dict[str, object] = {} if creating else {"metadata": metadata}
    monkeypatch.setattr(thread_runs, "queue_slack_files", AsyncMock(return_value=[]))
    _patch_new_thread_deps(
        monkeypatch,
        profile={"default_model": text_only_model, "reasoning_effort": "high"},
    )
    patch_thread_module(monkeypatch, "langgraph_client", lambda: _new_thread_client(created))

    image = _image()
    command = {
        "method": "run.start",
        "params": {
            "input": {
                "messages": [
                    {
                        "type": "human",
                        "content": [
                            {
                                "type": "image",
                                "base64": image.base64,
                                "mime_type": image.mime_type,
                            },
                            {"type": "text", "text": "see attached"},
                        ],
                    }
                ]
            },
            "config": {"configurable": {}},
        },
    }

    enriched = await thread_runs._enrich_run_start_command(
        "new-tid",
        "octocat",
        command,
        metadata={} if creating else metadata,
        creating=creating,
    )

    stamped = created["metadata"]
    assert isinstance(stamped, dict)
    assert stamped["model"] == _VISION_MODEL
    assert stamped["effort"] == TestModels.DEFAULT_EFFORT
    assert stamped["resolved_model"] == _VISION_MODEL
    assert stamped["resolved_effort"] == TestModels.DEFAULT_EFFORT
    configurable = enriched["params"]["config"]["configurable"]
    assert configurable["agent_model_id"] == _VISION_MODEL
    assert configurable["agent_effort"] == TestModels.DEFAULT_EFFORT
    assert configurable["model_override_reason"] == "image_input"


async def test_recovery_patch_enforces_size_limit(monkeypatch) -> None:
    async def fake_authorized_thread(thread_id: str, login: str, *, email: str | None = None):
        return {"thread_id": thread_id, "metadata": {"sandbox_id": "sbx", "github_login": login}}

    class FakeSandbox:
        async def aexecute(self, command: str, *, timeout: int | None = None):
            return SimpleNamespace(
                output=json.dumps(
                    {
                        "ok": True,
                        "path": "/tmp/open-swe-tid.patch",
                        "size": thread_diffs._RECOVERY_PATCH_LIMIT_BYTES + 1,
                    }
                ),
                exit_code=0,
            )

    patch_thread_module(monkeypatch, "_authorized_thread", fake_authorized_thread)
    patch_thread_module(monkeypatch, "connect_sandbox", AsyncMock(return_value=FakeSandbox()))

    with pytest.raises(HTTPException) as exc_info:
        await thread_diffs.get_dashboard_thread_recovery_patch("tid", "octocat")

    assert exc_info.value.status_code == 413


async def test_enrich_run_start_command_allowlists_client_configurable(monkeypatch) -> None:
    updates: list[dict[str, object]] = []

    class FakeThreads:
        async def update(self, *, thread_id: str, metadata: dict[str, object]) -> None:
            assert thread_id == "tid"
            updates.append(metadata)

    class FakeClient:
        threads = FakeThreads()

    async def fake_get_profile(login: str) -> dict[str, object]:
        assert login == "octocat"
        return {}

    async def fake_ensure_token(login: str) -> None:
        assert login == "octocat"

    async def fake_resolve_email(login: str, profile: dict[str, object]) -> str:
        assert login == "octocat"
        return "octocat@example.com"

    patch_thread_module(monkeypatch, "langgraph_client", lambda: FakeClient())
    patch_thread_module(monkeypatch, "get_profile", fake_get_profile)
    patch_thread_module(monkeypatch, "_ensure_dashboard_github_token", fake_ensure_token)
    monkeypatch.setattr(
        "openswe.dashboard.profiles.get_valid_access_token", AsyncMock(return_value="token")
    )
    patch_thread_module(monkeypatch, "resolve_run_email", fake_resolve_email)

    command = {
        "method": "run.start",
        "params": {
            "metadata": {
                "owner_login": "attacker",
                "owner_user_id": "attacker-id",
                "automation_creator_user_id": "attacker-id",
                "automation_system": True,
                "automation_scope": "workspace",
                "schedule_id": "attacker-schedule",
                "thread_category": "automation",
                "source": "schedule",
                "origin": "schedule",
                "created_by": "attacker",
                "admin_thread": True,
                "workspace": "another-workspace",
                "environment": "another-environment",
                "owner_type": "system",
                "visibility": "private",
                "system_authorization": {
                    "schedule_id": "admin-schedule",
                    "invocation_id": "stolen",
                },
            },
            "config": {
                "configurable": {
                    "github_login": "attacker",
                    "user_email": "attacker@example.com",
                    "source": "github",
                    "invocation_id": "stolen",
                    "prepare_run_id": "stolen",
                    "repo": {"owner": "evil", "name": "repo"},
                    "agent_model_id": _VISION_MODEL,
                    "agent_effort": "medium",
                }
            },
        },
    }

    enriched = await thread_runs._enrich_run_start_command(
        "tid",
        "octocat",
        command,
        metadata={
            "source": "dashboard",
            "github_login": "octocat",
            "repo_owner": "octo",
            "repo_name": "repo",
        },
    )

    configurable = enriched["params"]["config"]["configurable"]
    assert configurable["github_login"] == "octocat"
    assert configurable["user_email"] == "octocat@example.com"
    assert configurable["source"] == "dashboard"
    assert configurable["invocation_id"] != "stolen"
    assert not (
        {
            "owner_login",
            "owner_user_id",
            "owner_type",
            "visibility",
            "system_authorization",
            "automation_creator_user_id",
            "automation_system",
            "automation_scope",
            "schedule_id",
            "thread_category",
            "source",
            "created_by",
            "admin_thread",
            "workspace",
            "environment",
        }
        & enriched["params"]["metadata"].keys()
    )
    assert enriched["params"]["metadata"]["origin"] == "dashboard"
    assert configurable["repo"] == {"owner": "octo", "name": "repo"}
    assert configurable["agent_model_id"] == _VISION_MODEL
    assert configurable["agent_effort"] == "medium"
    assert updates[-1]["model"] == _VISION_MODEL

    offloaded = await thread_runs._enrich_run_start_command(
        "tid",
        "octocat",
        {
            "method": "run.start",
            "params": {"config": {"configurable": {"offload_conversation": True}}},
        },
        metadata=updates[-1],
    )
    assert offloaded["params"]["config"]["configurable"]["model_selection"] == "explicit"
    assert updates[-1]["model_selection"] == "explicit"

    personal_config = await thread_runs._build_dashboard_configurable(
        "tid",
        "octocat",
        {"source": "schedule", "schedule_id": "personal-schedule", "owner_type": "user"},
    )
    assert personal_config["schedule_id"] == "personal-schedule"
    assert personal_config["github_login"] == "octocat"

    system_config = await thread_runs._build_dashboard_configurable(
        "tid",
        "octocat",
        {"source": "schedule", "schedule_id": "system-schedule", "owner_type": "system"},
    )
    assert system_config["schedule_id"] == "system-schedule"
    assert not {"github_login", "user_id", "user_email"} & system_config.keys()


@pytest.mark.parametrize("history_available", [True, False])
async def test_dashboard_context_hashes_replace_stale_metadata(
    monkeypatch: pytest.MonkeyPatch, history_available: bool
) -> None:
    person_id = f"user:{uuid7()}"
    linked = person_introduction({"id": person_id, "open_swe_account": "linked"})
    unlinked = person_introduction({"id": person_id, "open_swe_account": "unlinked"})
    linked_hash = dynamic_context_hash(linked["content"])
    unlinked_hash = dynamic_context_hash(unlinked["content"])
    assert linked_hash and unlinked_hash
    get_state = AsyncMock(return_value={"values": {"messages": [linked, unlinked]}})
    if not history_available:
        get_state.side_effect = RuntimeError("History unavailable")
    client = SimpleNamespace(threads=SimpleNamespace(get_state=get_state))
    patch_thread_module(monkeypatch, "langgraph_client", lambda: client)
    monkeypatch.setattr(User, "canonical_person", AsyncMock(return_value={"id": person_id}))

    _, injected = await thread_runs._attributed_run_messages(
        "octocat",
        metadata={"injected_dynamic_context_hashes": [linked_hash, unlinked_hash]},
        history=await thread_runs._ThreadHistory.of("tid"),
        content="Continue",
        email=None,
    )

    assert injected == ({unlinked_hash} if history_available else {linked_hash, unlinked_hash})


@pytest.mark.parametrize("status_code", [403, 503])
async def test_proxy_commands_preserves_thread_lookup_failure(
    monkeypatch, status_code: int
) -> None:
    error = APIStatusError(
        "thread lookup failed",
        response=httpx.Response(
            status_code, request=httpx.Request("GET", "http://api/threads/tid")
        ),
        body=None,
    )
    client = SimpleNamespace(threads=SimpleNamespace(get=AsyncMock(side_effect=error)))
    patch_thread_module(monkeypatch, "langgraph_client", lambda: client)

    with pytest.raises(APIStatusError) as exc_info:
        await thread_proxy.proxy_dashboard_thread_commands(
            "tid", "octocat", b'{"method": "run.start"}'
        )

    assert exc_info.value is error


@pytest.mark.parametrize(
    ("refusal", "status_code", "refused_with"),
    [
        pytest.param(httpx.ConnectError("MDA unreachable"), 500, 500, id="undeliverable"),
        pytest.param(httpx.PoolTimeout(""), 500, 500, id="pool-exhausted"),
        pytest.param(httpx2.ConnectError("MDA unreachable"), 500, 500, id="mda-undeliverable"),
        pytest.param(httpx2.PoolTimeout(""), 500, 500, id="mda-pool-exhausted"),
        pytest.param(RunRefused(410, "runtime unavailable"), 410, 410, id="http-refused"),
        pytest.param(
            SandboxDeletedError("tid", "box", "LangSmith can't find this thread's sandbox"),
            410,
            410,
            id="sandbox-deleted",
        ),
        # The runtime's own refusal is /commands' error envelope, its status only logged.
        pytest.param(
            RunRefused(422, "failed to create run", code="unknown_error"),
            200,
            422,
            id="runtime-refused",
        ),
    ],
)
async def test_proxy_commands_reports_a_start_that_did_not_start(
    monkeypatch,
    caplog,
    refusal: Exception,
    status_code: int,
    refused_with: int,
) -> None:

    class UndeliverableThreads(ThreadStoreOverClient):
        async def start_run(
            self,
            thread_id: str,
            start: StartRequest,
            *,
            user_id: str | None = None,
            trace_headers: Mapping[str, str] | None = None,
        ) -> str:
            raise refusal

    class IdleThreads:
        async def get(self, thread_id: str) -> dict[str, object]:
            return {"thread_id": thread_id, "status": "idle", "metadata": {"owner_login": "ada"}}

    async def enrich(thread_id: str, login: str, command: dict[str, object], **kwargs) -> dict:
        return {
            "method": "run.start",
            "params": {"config": {"configurable": {}}},
        }

    notify = AsyncMock()
    monkeypatch.setattr(thread_proxy.ThreadMentions, "notify", notify)
    patch_thread_module(
        monkeypatch, "langgraph_client", lambda: SimpleNamespace(threads=IdleThreads())
    )
    patch_thread_module(monkeypatch, "THREADS", UndeliverableThreads())
    monkeypatch.setattr(thread_proxy, "_enrich_run_start_command", enrich)

    status, body, _ = await thread_proxy.proxy_dashboard_thread_commands(
        "tid", "ada", b'{"method": "run.start", "params": {}}'
    )

    assert status == status_code
    record = next(r for r in caplog.records if r.message == "Dashboard run start failed")
    assert record.thread_id == "tid"
    assert record.status_code == refused_with
    if isinstance(refusal, RunRefused):
        assert refusal.detail not in caplog.text
        reply = json.loads(body)
        if refusal.code is None:
            assert reply == {"detail": refusal.detail}
        else:
            assert reply == {
                "type": "error",
                "id": 0,
                "error": refusal.code,
                "message": refusal.detail,
            }
    elif isinstance(refusal, SandboxDeletedError):
        assert json.loads(body) == {"detail": SANDBOX_DELETED}
    else:
        delivery = next(
            r for r in caplog.records if r.message == "Delivering a thread command failed"
        )
        assert delivery.error_type == type(refusal).__name__
        assert delivery.command_method == "run.start"
        if isinstance(refusal, (httpx.PoolTimeout, httpx2.PoolTimeout)):
            assert "No connection was available" in json.loads(body)["detail"]
    notify.assert_not_awaited()


async def test_proxy_commands_rejects_non_admin_on_admin_thread(monkeypatch) -> None:
    class AdminThreads:
        async def get(self, thread_id: str) -> dict[str, object]:
            return {
                "thread_id": thread_id,
                "metadata": {
                    "source": "dashboard",
                    "github_login": "workspace-admin",
                    "admin_thread": True,
                },
            }

    class AdminClient:
        threads = AdminThreads()

    monkeypatch.setenv("CONFIGURED_ADMINS", "workspace-admin")
    patch_thread_module(monkeypatch, "langgraph_client", lambda: AdminClient())

    with pytest.raises(HTTPException) as exc_info:
        await thread_proxy.proxy_dashboard_thread_commands(
            "tid", "teammate", b'{"method": "run.start"}'
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "only admins can send messages in this thread"


async def test_proxy_commands_preserves_admin_writes_and_owner_reads(monkeypatch) -> None:
    class AdminThreads:
        async def get(self, thread_id: str) -> dict[str, object]:
            return {
                "thread_id": thread_id,
                "metadata": {
                    "source": "dashboard",
                    "github_login": "workspace-admin",
                    "admin_thread": True,
                },
            }

    class FakeResponse:
        status_code = 200
        content = b"{}"
        headers: dict[str, str] = {}

    posted: list[bytes] = []

    class FakeHttpClient:
        async def post(self, url: str, *, content: bytes, headers: dict[str, str]) -> FakeResponse:
            posted.append(content)
            return FakeResponse()

    class AdminClient:
        threads = AdminThreads()
        http = SimpleNamespace(client=FakeHttpClient())

    monkeypatch.setenv("CONFIGURED_ADMINS", "workspace-admin,another-admin")
    patch_thread_module(monkeypatch, "langgraph_client", lambda: AdminClient())

    status_code, _, _ = await thread_proxy.proxy_dashboard_thread_commands(
        "tid", "another-admin", b'{"method": "input.inject"}'
    )

    assert status_code == 200

    monkeypatch.setenv("CONFIGURED_ADMINS", "another-admin")
    status_code, _, _ = await thread_proxy.proxy_dashboard_thread_commands(
        "tid", "workspace-admin", b'{"method": "agent.getTree"}'
    )

    assert status_code == 200
    assert posted == [
        b'{"method": "input.inject"}',
        b'{"method": "agent.getTree"}',
    ]


async def test_proxy_commands_sends_a_busy_threads_message_as_a_follow_up(monkeypatch) -> None:
    class BusyThreads:
        async def get(self, thread_id: str) -> dict[str, object]:
            return {
                "thread_id": thread_id,
                "status": "busy",
                "metadata": {
                    "source": "dashboard",
                    "github_login": "owner",
                    "latest_run_id": "run-0",
                },
            }

    class BusyClient:
        threads = BusyThreads()

    handled: list[bool] = []

    async def follow_up(self: object, *args: object, enqueue: bool, **kwargs: object) -> SentRun:
        handled.append(enqueue)
        return SentRun(run_id="run-1", steered=True)

    mentioned_as: list[str] = []
    patch_thread_module(monkeypatch, "langgraph_client", lambda: BusyClient())
    monkeypatch.setattr(thread_proxy.ThreadSend, "_follow_up", follow_up)
    monkeypatch.setattr(
        thread_proxy.ThreadMentions,
        "dispatch",
        lambda self: mentioned_as.append(self.message_id),
    )

    # Steering with a queued message keeps the identity its mentions were notified under.
    command = {
        "method": "run.start",
        "params": {
            "input": {"messages": [{"role": "user", "content": "and this", "id": "m1"}]},
            "config": {"configurable": {"promoted_message_id": "queued-1"}},
        },
    }
    status_code, _, _ = await thread_proxy.proxy_dashboard_thread_commands(
        "tid", "owner", json.dumps(command).encode()
    )

    assert status_code == 200
    assert handled == [False]
    assert mentioned_as == ["queued-1"]


async def test_run_cancel_lets_only_the_sender_withdraw_a_queued_follow_up(monkeypatch) -> None:
    class FakeThreads:
        async def get(self, thread_id: str) -> dict[str, object]:
            return {
                "thread_id": "tid",
                "metadata": {"source": "dashboard", "owner_login": "owner", "visibility": "public"},
            }

    class FakeRuns:
        async def get(self, thread_id: str, run_id: str) -> dict[str, object]:
            return {"run_id": run_id, "metadata": {"queued_by": "sender"}}

    class FakeClient:
        threads = FakeThreads()
        runs = FakeRuns()

    patch_thread_module(monkeypatch, "langgraph_client", lambda: FakeClient())

    with pytest.raises(HTTPException) as exc_info:
        await thread_proxy.proxy_dashboard_thread_run_cancel("tid", "run-2", "teammate")
    assert exc_info.value.status_code == 403
    assert "sender" in exc_info.value.detail

    # Steer now withdraws it only before it starts, never interrupting a started one.
    with pytest.raises(HTTPException) as exc_info:
        await thread_proxy.proxy_dashboard_thread_run_cancel(
            "tid", "run-2", "sender", pending_only=True
        )
    assert exc_info.value.status_code == 409


async def _read_thread_state(
    monkeypatch: pytest.MonkeyPatch,
    runtime: Runtime,
    agent_server: Callable[[httpx.Request | httpx2.Request], httpx.Response | httpx2.Response],
    *,
    select: list[str],
    metadata: dict[str, object] | None = None,
    reader: Principal | None = None,
    session: str | None = None,
    attachments: Sequence[PendingAttachment] = (),
) -> httpx.Response:
    """Read a thread's state through the dashboard, from a runtime whose Agent Server is faked,
    with ``attachments`` stored for the thread."""
    if runtime == "mda":
        threads = runtimes._MdaThreads(runtimes.MdaRuntime("http://mda.test"))
        monkeypatch.setattr(
            runtimes.MdaRuntime,
            "read_http",
            property(
                lambda self: httpx2.AsyncClient(
                    base_url="http://mda.test", transport=httpx2.MockTransport(agent_server)
                )
            ),
        )
    else:
        threads = RUNTIMES.local
        monkeypatch.setattr(
            threads.client.http,
            "client",
            httpx.AsyncClient(
                base_url="http://agent-server.test", transport=httpx.MockTransport(agent_server)
            ),
        )
    monkeypatch.setattr(RUNTIMES, "runs_on", lambda _runtime, _metadata: threads)
    patch_thread_module(monkeypatch, "THREADS", thread_store.THREADS)
    thread_id = "00000000-0000-4000-8000-0000000000a1"
    await thread_index.create(
        thread_id,
        runtime=runtime,
        metadata=metadata or {"source": "dashboard", "github_login": "owner"},
    )
    await PendingAttachment.store(thread_id, attachments)
    app = FastAPI()
    app.include_router(thread_routes.router, prefix="/dashboard/api")
    if session is None:
        app.dependency_overrides[require_principal] = lambda: reader or Principal.of_login("owner")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        cookies={oauth.COOKIE_NAME: session} if session else None,
    ) as client:
        return await client.get(
            f"/dashboard/api/threads/{thread_id}/state",
            params=[("select", field) for field in select],
        )


@pytest.mark.parametrize("select", [[], ["values.messages", "next"]])
async def test_thread_state_sends_select_to_the_threads_runtime_as_given(
    monkeypatch, select: list[str]
) -> None:
    sent: list[list[str]] = []

    def agent_server(request: httpx.Request | httpx2.Request) -> httpx.Response | httpx2.Response:
        response = httpx2.Response if isinstance(request, httpx2.Request) else httpx.Response
        if request.url.path.endswith("/state"):
            sent.append(request.url.params.get_list("select"))
            return response(200, json={"values": {"messages": []}, "next": []})
        return response(200, json=[])

    response = await _read_thread_state(monkeypatch, "mda", agent_server, select=select)

    assert response.status_code == 200
    assert sent == [select]


async def test_thread_state_reaches_a_client_without_provider_replay_data(
    monkeypatch,
) -> None:
    # Each provider's blocks as it returns them, and as LangChain's standard blocks.
    openai = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "gAAAAB"}
    openai_standard = {
        "type": "reasoning",
        "reasoning": "Checking the tests",
        "extras": {"content": [], "encrypted_content": "gAAAAB"},
    }
    thinking = {"type": "thinking", "thinking": "Reading the diff", "signature": "EqQBCkYI"}
    thinking_standard = {
        "type": "reasoning",
        "reasoning": "Reading the diff",
        "extras": {"signature": "EqQBCkYI"},
    }
    redacted = {"type": "redacted_thinking", "data": "EmwKAhgB"}
    answer = {"type": "text", "text": "Déjà fini"}

    def agent_server(request: httpx.Request | httpx2.Request) -> httpx.Response | httpx2.Response:
        response = httpx2.Response if isinstance(request, httpx2.Request) else httpx.Response
        if request.url.path.endswith("/state"):
            content = [openai, openai_standard, thinking, thinking_standard, redacted, answer]
            message = {"type": "ai", "content": content}
            return response(200, json={"values": {"messages": [message]}})
        return response(200, json=[])

    response = await _read_thread_state(
        monkeypatch, "mda", agent_server, select=["values.messages"]
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert '"text":"Déjà fini"'.encode() in response.content
    assert response.json()["values"]["messages"][0]["content"] == [
        {"type": "reasoning", "id": "rs_1", "summary": []},
        {"type": "reasoning", "reasoning": "Checking the tests", "extras": {"content": []}},
        {"type": "thinking", "thinking": "Reading the diff"},
        {"type": "reasoning", "reasoning": "Reading the diff", "extras": {}},
        {"type": "redacted_thinking"},
        answer,
    ]


async def test_thread_state_reaches_a_client_with_links_to_the_images_it_keeps(
    monkeypatch,
) -> None:
    photo, shot, icon, resized, unstored = (
        bytes(range(256)) * 24,
        b"\x89PNG" + bytes(range(256)) * 32,
        b"\x89PNG" + bytes(100),
        b"\x89PNG" + bytes(range(256)) * 40,
        b"\x89PNG" + bytes(range(256)) * 48,
    )

    def encoded(data: bytes) -> str:
        return base64.b64encode(data).decode()

    # A person's photo, and a tool's screenshots as MDA's browser and `read_file` return them.
    human = {
        "type": "human",
        "id": "human-1",
        "content": [
            {
                "type": "image",
                "base64": encoded(photo),
                "mime_type": "image/jpeg",
                "file_name": "a.jpg",
            },
            {"type": "text", "text": "What's wrong here?"},
        ],
    }
    small = {"type": "image", "url": f"data:image/png;base64,{encoded(icon)}"}
    changed = {"type": "image", "base64": encoded(resized), "mime_type": "image/png"}
    missing = {"type": "image", "base64": encoded(unstored), "mime_type": "image/png"}
    tool = {
        "type": "tool",
        "tool_call_id": "shot-1",
        "content": [
            {"type": "text", "text": "Screenshot of the page."},
            small,
            {"type": "image", "url": f"data:image/png;base64,{encoded(shot)}"},
            changed,
            missing,
        ],
    }
    ids = [uuid7() for _ in range(5)]
    stored = [
        PendingAttachment(
            attachment_id=attachment_id,
            message_id=message_id,
            position=position,
            mime_type=mime_type,
            file_name=file_name,
            data=data,
        )
        for attachment_id, (message_id, position, mime_type, file_name, data) in zip(
            ids,
            [
                ("human-1", 0, "image/jpeg", None, photo),
                ("shot-1", 0, "image/png", None, icon),
                ("shot-1", 1, "image/png", None, shot),
                ("shot-1", 2, "image/png", None, resized[:-1]),
                # A file the run read from the sandbox: the message in state holds no block.
                ("human-1", 1, "application/pdf", "report.pdf", b"%PDF-1.7"),
            ],
            strict=True,
        )
    ]

    def agent_server(request: httpx.Request | httpx2.Request) -> httpx.Response | httpx2.Response:
        response = httpx2.Response if isinstance(request, httpx2.Request) else httpx.Response
        if request.url.path.endswith("/state"):
            return response(200, json={"values": {"messages": [human, tool]}})
        return response(200, json=[])

    response = await _read_thread_state(
        monkeypatch, "mda", agent_server, select=["values.messages"], attachments=stored
    )

    assert response.status_code == 200
    links = "/dashboard/api/threads/00000000-0000-4000-8000-0000000000a1/attachments"
    [human_read, tool_read] = response.json()["values"]["messages"]
    assert human_read["content"] == [
        {
            "type": "image",
            "url": f"{links}/{ids[0]}",
            "mime_type": "image/jpeg",
            "file_name": "a.jpg",
        },
        {"type": "text", "text": "What's wrong here?"},
        {
            "type": "file",
            "url": f"{links}/{ids[4]}",
            "mime_type": "application/pdf",
            "file_name": "report.pdf",
        },
    ]
    assert tool_read["content"] == [
        {"type": "text", "text": "Screenshot of the page."},
        small,
        {"type": "image", "url": f"{links}/{ids[2]}", "mime_type": "image/png"},
        changed,
        missing,
    ]


async def test_an_attachment_is_served_only_to_whoever_may_read_its_thread() -> None:
    thread_id = "00000000-0000-4000-8000-0000000000a2"
    await thread_index.create(
        thread_id,
        runtime="mda",
        metadata={"source": "dashboard", "owner_login": "owner", "visibility": "private"},
    )
    attachment_id = uuid7()
    await PendingAttachment.store(
        thread_id,
        [
            PendingAttachment(
                attachment_id=attachment_id,
                message_id="human-1",
                position=0,
                mime_type="image/png",
                file_name="the shot.png",
                data=b"\x89PNG-bytes",
            )
        ],
    )
    app = FastAPI()
    app.include_router(thread_routes.router, prefix="/dashboard/api")
    url = f"/dashboard/api/threads/{thread_id}/attachments/{attachment_id}"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        app.dependency_overrides[require_principal] = lambda: Principal.of_login("owner")
        owned = await client.get(url)
        app.dependency_overrides[require_principal] = lambda: Principal.of_login("mallory")
        refused = await client.get(url)

    assert owned.status_code == 200
    assert owned.content == b"\x89PNG-bytes"
    assert owned.headers["content-type"] == "image/png"
    assert owned.headers["content-disposition"] == 'inline; filename="the_shot.png"'
    assert refused.status_code == 404
    assert refused.content != owned.content


async def test_thread_state_times_each_part_of_a_signed_in_read(
    monkeypatch, langsmith_users: LangSmithUsers
) -> None:
    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "thread-state-timing-test-secret-of-32-bytes")
    owner = langsmith_users.add("owner")

    def agent_server(request: httpx.Request | httpx2.Request) -> httpx.Response | httpx2.Response:
        response = httpx2.Response if isinstance(request, httpx2.Request) else httpx.Response
        if request.url.path.endswith("/state"):
            return response(200, json={"values": {"messages": []}})
        return response(200, json=[])

    response = await _read_thread_state(
        monkeypatch,
        "mda",
        agent_server,
        select=[],
        session=oauth.issue_session(
            login="owner", email=None, avatar_url=None, user_id=str(owner.id)
        ),
    )

    assert response.status_code == 200
    assert {entry.split(";")[0] for entry in response.headers["server-timing"].split(", ")} == {
        "auth",
        "thread_get",
        "mda",
        "parse",
        "get_state",
        "total",
        "encode",
    }


async def test_thread_state_refuses_a_select_the_threads_runtime_refuses(monkeypatch) -> None:
    def agent_server(request: httpx.Request | httpx2.Request) -> httpx.Response | httpx2.Response:
        response = httpx2.Response if isinstance(request, httpx2.Request) else httpx.Response
        if request.url.path.endswith("/state"):
            return response(422, json={"detail": "Invalid select columns: ['bogus']"})
        return response(200, json=[])

    response = await _read_thread_state(monkeypatch, "mda", agent_server, select=["bogus"])

    assert response.status_code == 422
    assert "Invalid select columns: ['bogus']" in response.text


async def test_thread_state_of_a_pre_mda_thread_is_not_found(
    monkeypatch,
) -> None:
    def agent_server(request: httpx.Request | httpx2.Request) -> httpx.Response | httpx2.Response:
        pytest.fail(f"Retired state read reached {request.url}")

    response = await _read_thread_state(monkeypatch, "local", agent_server, select=[])

    assert response.status_code == 404


@pytest.mark.parametrize(("started_by_id", "status_code"), [("bot:ws-1", 200), ("bot:ws-2", 404)])
async def test_a_machine_reads_the_state_of_only_the_threads_it_started(
    monkeypatch, started_by_id: str, status_code: int
) -> None:
    def agent_server(request: httpx.Request | httpx2.Request) -> httpx.Response | httpx2.Response:
        response = httpx2.Response if isinstance(request, httpx2.Request) else httpx.Response
        if request.url.path.endswith("/state"):
            return response(200, json={"values": {"messages": []}, "next": []})
        return response(200, json=[])

    response = await _read_thread_state(
        monkeypatch,
        "mda",
        agent_server,
        select=[],
        metadata={
            "source": "api",
            "owner_type": "system",
            "visibility": "public",
            STARTED_BY_ID: "bot:ws-1",
        },
        reader=Principal(kind="bot", started_by_id=started_by_id),
    )

    assert response.status_code == status_code


async def test_read_endpoints_reject_non_surfaced_source(monkeypatch) -> None:
    """Threads with an unknown source are not readable by anyone."""

    class FakeThreads:
        async def get(self, thread_id: str) -> dict[str, object]:
            return {
                "thread_id": "tid",
                "metadata": {"source": "unknown-source", "github_login": "owner"},
            }

        async def get_state(self, thread_id: str) -> dict[str, object]:
            return {"values": {"messages": []}}

    class FakeClient:
        threads = FakeThreads()

    patch_thread_module(monkeypatch, "langgraph_client", lambda: FakeClient())

    with pytest.raises(HTTPException) as exc_info:
        await handlers.get_dashboard_thread_state("tid", "owner")
    assert exc_info.value.status_code == 404


def _make_threads(count: int, *, resolved_before: int) -> list[dict[str, object]]:
    threads: list[dict[str, object]] = []
    for index in range(count):
        threads.append(
            {
                "thread_id": f"t{index}",
                "metadata": {
                    "source": "dashboard",
                    "participant_logins": {"octocat": True},
                    "title": f"Thread {index}",
                    "updated_at_ms": count - index,
                    "resolved": index < resolved_before,
                },
            }
        )
    return threads


async def _index_threads(threads: list[dict[str, object]]) -> None:
    for thread in threads:
        metadata = cast(dict[str, JsonValue], thread["metadata"])
        updated_at = datetime.fromtimestamp(cast(int, metadata["updated_at_ms"]) / 1000, UTC)
        await thread_index.create(
            str(thread["thread_id"]),
            runtime="mda",
            metadata=metadata,
            created_at=updated_at,
            updated_at=updated_at,
        )


def _recorded_searches(monkeypatch: pytest.MonkeyPatch) -> list[thread_index.ThreadSearch]:
    searches: list[thread_index.ThreadSearch] = []
    search = thread_listing.THREADS.search

    async def record(
        query: thread_index.ThreadSearch, *, conn: AsyncConnection | None = None
    ) -> list[thread_index.IndexedThread]:
        searches.append(query)
        return await search(query, conn=conn)

    monkeypatch.setattr(thread_listing.THREADS, "search", record)
    return searches


@pytest.mark.parametrize("readable", [True, False])
async def test_slack_link_search_checks_thread_access(monkeypatch, readable: bool) -> None:
    thread = {"thread_id": "linked", "metadata": {"visibility": "private"}}
    monkeypatch.setattr(
        thread_listing, "lookup_slack_link_thread_id", AsyncMock(return_value="linked")
    )
    monkeypatch.setattr(
        thread_listing,
        "langgraph_client",
        lambda: SimpleNamespace(threads=SimpleNamespace(get=AsyncMock(return_value=thread))),
    )
    monkeypatch.setattr(thread_listing, "thread_is_readable", lambda *args: readable)
    monkeypatch.setattr(
        thread_listing, "_summarize_thread", AsyncMock(return_value={"id": "linked"})
    )

    page = await thread_listing.list_dashboard_threads_page(
        "octocat",
        query="https://example.slack.com/archives/C123/p1788431248678809",
        scope="interactive",
    )

    assert page["items"] == ([{"id": "linked"}] if readable else [])
    assert page["hasMore"] is False


async def test_pr_link_search_finds_exact_associations_outside_participation(monkeypatch) -> None:
    threads = _make_threads(2, resolved_before=0)
    for thread, number in zip(threads, [42, 420], strict=True):
        metadata = cast(dict[str, object], thread["metadata"])
        metadata["pr_url"] = f"https://github.com/acme/repo/pull/{number}"
        metadata["latest_run_status"] = "success"
        metadata["participant_logins"] = {"someone-else": True}
    await _index_threads(threads)
    monkeypatch.setattr(
        thread_listing,
        "_summarize_threads",
        AsyncMock(
            side_effect=lambda client, rows, **kwargs: [{"id": row["thread_id"]} for row in rows]
        ),
    )

    page = await thread_listing.list_dashboard_threads_page(
        "octocat", query="https://github.com/acme/repo/pull/42/files#diff-123"
    )

    assert page["items"] == [{"id": threads[0]["thread_id"]}]


async def test_list_dashboard_threads_page_pages_by_last_activity_not_by_other_writes(
    monkeypatch,
) -> None:
    monkeypatch.setattr(thread_listing, "_THREADS_SEARCH_PAGE", 3)
    threads = _make_threads(6, resolved_before=0)
    for thread in threads:
        cast(dict[str, object], thread["metadata"])["latest_run_status"] = "success"
    await _index_threads(threads)
    for thread_id in ("t3", "t4", "t5"):
        await thread_index.update(thread_id, {"latest_run_id": f"run-{thread_id}"})

    page = await thread_listing.list_dashboard_threads_page("octocat", email=None, limit=2)

    assert [item["id"] for item in page["items"]] == ["t0", "t1"]


async def test_list_dashboard_threads_page_pages_beyond_first_search_batch(monkeypatch) -> None:
    page_size = thread_listing._THREADS_SEARCH_PAGE
    threads = _make_threads(page_size + 50, resolved_before=page_size)
    for thread in threads:
        cast(dict[str, object], thread["metadata"])["latest_run_status"] = "success"
    await _index_threads(threads)
    searches = _recorded_searches(monkeypatch)
    run_list_calls = 0

    class FakeThreads:
        async def update(self, *, thread_id, metadata):
            return None

    class FakeRuns:
        async def list(self, thread_id, limit=1):
            nonlocal run_list_calls
            run_list_calls += 1
            return []

    class FakeClient:
        threads = FakeThreads()
        runs = FakeRuns()

    patch_thread_module(monkeypatch, "langgraph_client", lambda: FakeClient())

    result = await thread_listing.list_dashboard_threads_page(
        "octocat", email=None, limit=25, offset=0, resolved=False
    )

    assert result["hasMore"] is True
    assert len(result["items"]) == 25
    assert all(item["resolved"] is False for item in result["items"])
    assert page_size in {search.offset for search in searches}
    assert run_list_calls == 0


class _PageCost(NamedTuple):
    runtime_calls: int
    statements: int


def _count_runtime_calls(monkeypatch: pytest.MonkeyPatch, *, ran: bool = True) -> list[str]:
    """Every request to an agent runtime, MDA's or this deployment's Agent Server; each
    thread has one finished run, traced into a routed project, or none without ``ran``."""
    calls: list[str] = []

    def runs(path: str) -> list[dict[str, JsonValue]] | None:
        parts = path.strip("/").split("/")
        if len(parts) != 3 or parts[0] != "threads" or parts[2] != "runs":
            return None
        if not ran:
            return []
        return [
            {
                "run_id": f"run-{parts[1]}",
                "thread_id": parts[1],
                "status": "success",
                "created_at": "2026-12-01T00:00:00Z",
                "metadata": {TRACE_PROJECT_KEY: "routed-traces"},
            }
        ]

    def mda(request: httpx2.Request) -> httpx2.Response:
        calls.append(f"{request.method} {request.url.path}")
        found = runs(request.url.path)
        return httpx2.Response(404) if found is None else httpx2.Response(200, json=found)

    def agent_server(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        found = runs(request.url.path)
        return httpx.Response(404) if found is None else httpx.Response(200, json=found)

    for pool in ("http", "read_http", "stream_http"):
        monkeypatch.setattr(
            runtimes.MdaRuntime,
            pool,
            property(
                lambda self: httpx2.AsyncClient(
                    base_url="http://mda.test", transport=httpx2.MockTransport(mda)
                )
            ),
        )
    mda_runtime = runtimes.MdaRuntime("http://mda.test")
    monkeypatch.setattr(runtimes.Runtimes, "mda_runtime", property(lambda _: mda_runtime))
    client = get_client(url="http://agent-server.test")
    monkeypatch.setattr(
        client.http,
        "client",
        httpx.AsyncClient(
            base_url="http://agent-server.test", transport=httpx.MockTransport(agent_server)
        ),
    )
    monkeypatch.setattr(
        runtimes.Runtimes, "local", property(lambda _: runtimes._SdkThreads(client))
    )
    patch_thread_module(monkeypatch, "langgraph_client", lambda: client)
    return calls


@contextlib.contextmanager
def _counted_statements() -> Generator[list[str]]:
    """The SQL statements Postgres runs while the block runs."""
    statements: list[str] = []

    def executed(conn: object, cursor: object, statement: str, *args: object) -> None:
        statements.append(statement)

    engine = postgres.engine().sync_engine
    event.listen(engine, "before_cursor_execute", executed)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", executed)


async def _thread_list_costs(monkeypatch: pytest.MonkeyPatch) -> dict[int, _PageCost]:
    """What one thread-list page of 5, and one of 20, settled threads costs to serve, after a
    first load has had the chance to fill any cache."""
    threads = _make_threads(20, resolved_before=0)
    for thread in threads:
        # A thread whose run may still be live rightly asks the runtime how it is doing.
        cast(dict[str, object], thread["metadata"])["latest_run_status"] = "success"
    await _index_threads(threads)
    calls = _count_runtime_calls(monkeypatch)
    await thread_listing.list_dashboard_threads_page("octocat", email=None, limit=20)

    costs: dict[int, _PageCost] = {}
    for limit in (5, 20):
        calls.clear()
        with _counted_statements() as statements:
            page = await thread_listing.list_dashboard_threads_page(
                "octocat", email=None, limit=limit
            )
        assert len(page["items"]) == limit
        costs[limit] = _PageCost(len(calls), len(statements))
    return costs


async def test_thread_list_queries_postgres_the_same_for_any_page_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    costs = await _thread_list_costs(monkeypatch)

    assert costs[20].statements == costs[5].statements


async def test_thread_list_calls_the_agent_runtime_the_same_for_any_page_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    costs = await _thread_list_costs(monkeypatch)

    assert costs[20].runtime_calls == costs[5].runtime_calls


@pytest.mark.parametrize("ran", [True, False])
async def test_thread_list_reads_each_unsettled_threads_runs_once(
    monkeypatch: pytest.MonkeyPatch, ran: bool
) -> None:
    from openswe.utils import langsmith as langsmith_utils

    async def project_url(project: str | None) -> str:
        return f"https://smith.langchain.com/projects/{project}"

    monkeypatch.setattr(langsmith_utils, "_compose_langsmith_project_url", project_url)
    threads = _make_threads(5, resolved_before=0)
    for thread in threads:
        cast(dict[str, object], thread["metadata"])[RUNTIME_METADATA_KEY] = MDA_RUNTIME
    await _index_threads(threads)
    calls = _count_runtime_calls(monkeypatch, ran=ran)

    page = await thread_listing.list_dashboard_threads_page("octocat", email=None, limit=5)

    # The read that says how each thread is doing also names the project its link opens.
    reads = sorted(call for call in calls if call.startswith("GET "))
    assert reads == sorted(f"GET /threads/t{index}/runs" for index in range(5))
    project = "routed-traces" if ran else default_trace_project()
    assert {item["traceUrl"] for item in page["items"]} == {
        f"https://smith.langchain.com/projects/{project}/t/t{index}" for index in range(5)
    }


async def test_cold_hierarchy_sidebar_with_settled_workers_makes_no_runtime_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    threads = _make_threads(20, resolved_before=0)
    for index_pos, thread in enumerate(threads):
        cast(dict[str, object], thread["metadata"]).update(
            latest_run_id=f"run-{index_pos}",
            latest_run_status="success",
            latest_run_trace_project="",
            latest_run_trace_project_run_id=f"run-{index_pos}",
        )
    await _index_threads(threads)
    memberships: dict[str, SidebarTaskMembership] = {}
    for parent_idx in range(0, 10, 2):
        coordinator, worker = f"t{parent_idx}", f"t{parent_idx + 1}"
        memberships[coordinator] = SidebarTaskMembership(
            coordinator, f"task-{parent_idx}", "coordinator", coordinator
        )
        memberships[worker] = SidebarTaskMembership(
            worker, f"task-{parent_idx}", "worker", coordinator, "Delegated work"
        )

    async def membership_lookup(
        ids: list[str], *, workers_of: bool = False, session: AsyncSession | None = None
    ) -> dict[str, SidebarTaskMembership]:
        return {
            key: member
            for key, member in memberships.items()
            if (
                member.role == "worker" and member.coordinator_thread_id in ids
                if workers_of
                else key in ids
            )
        }

    calls = _count_runtime_calls(monkeypatch)
    monkeypatch.setattr(thread_listing, "sidebar_memberships", membership_lookup)
    monkeypatch.setattr(routed_work, "sidebar_memberships", membership_lookup)

    costs: dict[int, _PageCost] = {}
    for limit in (5, 15):
        calls.clear()
        with _counted_statements() as statements:
            page = await thread_listing.list_dashboard_threads_page(
                "octocat", email=None, hierarchy=True, limit=limit
            )
        assert len(page["items"]) == limit
        costs[limit] = _PageCost(len(calls), len(statements))

    assert costs[5].runtime_calls == 0
    assert costs[15].runtime_calls == 0
    assert costs[15].statements == costs[5].statements


async def test_flat_status_filter_stops_scanning_at_page_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(thread_listing, "_THREADS_SEARCH_PAGE", 2)
    threads = _make_threads(10, resolved_before=0)
    for index_pos, thread in enumerate(threads):
        cast(dict[str, object], thread["metadata"]).update(
            latest_run_id=f"run-{index_pos}",
            latest_run_status="success",
            latest_run_trace_project="",
            latest_run_trace_project_run_id=f"run-{index_pos}",
        )
    await _index_threads(threads)
    searches = _recorded_searches(monkeypatch)

    page = await thread_listing.list_dashboard_threads_page(
        "octocat", email=None, status="finished", limit=1
    )

    assert [item["id"] for item in page["items"]] == ["t0"]
    assert page["hasMore"] is True
    assert max(search.offset for search in searches) < len(threads) - 2


async def test_flat_filtered_text_search_pages_consistently_across_title_and_branch_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(thread_listing, "_THREADS_SEARCH_PAGE", 2)
    threads = _make_threads(4, resolved_before=0)
    for index_pos, thread in enumerate(threads):
        metadata = cast(dict[str, object], thread["metadata"])
        metadata.update(
            latest_run_id=f"run-{index_pos}",
            latest_run_status="success",
            latest_run_trace_project="",
            latest_run_trace_project_run_id=f"run-{index_pos}",
        )
        if index_pos == 0:
            metadata["title"] = "Unrelated"
            metadata["branch_name"] = "feat/release-cut"
        else:
            metadata["title"] = f"Release {index_pos}"
    await _index_threads(threads)

    page1 = await thread_listing.list_dashboard_threads_page(
        "octocat", email=None, query="release", status="finished", limit=2, offset=0
    )
    page2 = await thread_listing.list_dashboard_threads_page(
        "octocat", email=None, query="release", status="finished", limit=2, offset=2
    )

    assert [item["id"] for item in page1["items"]] == ["t0", "t1"]
    assert [item["id"] for item in page2["items"]] == ["t2", "t3"]


async def test_followup_run_does_not_reuse_previous_runs_stored_trace_project(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openswe.utils import langsmith as langsmith_utils

    async def project_url(project: str | None) -> str:
        return f"https://smith.langchain.com/projects/{project}"

    monkeypatch.setattr(langsmith_utils, "_compose_langsmith_project_url", project_url)
    thread = {
        "thread_id": "t-followup",
        "status": "busy",
        "metadata": {
            "source": "dashboard",
            "owner_login": "octocat",
            "participant_logins": {"octocat": True},
            "latest_run_id": "run-b",
            "latest_run_status": "pending",
            "latest_run_trace_project": "project-a",
            "latest_run_trace_project_run_id": "run-a",
        },
    }
    run = MdaRun.model_validate(
        {
            "run_id": "run-b",
            "status": "running",
            "created_at": "2026-12-01T00:00:00Z",
            "metadata": {TRACE_PROJECT_KEY: "project-b"},
        }
    )
    runs = SimpleNamespace(latest_run=AsyncMock(return_value=run))
    monkeypatch.setattr(RUNTIMES, "runs_on", lambda _runtime, _metadata: runs)
    client = SimpleNamespace(threads=SimpleNamespace(update=AsyncMock()))

    summaries = await thread_listing._summarize_threads(client, [thread], viewer_login="octocat")
    assert summaries[0]["traceUrl"] == "https://smith.langchain.com/projects/project-b/t/t-followup"


async def test_task_hierarchy_opt_in_visibility_and_idle_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(thread_listing, "_THREADS_SEARCH_PAGE", 2)
    threads = _make_threads(5, resolved_before=0)
    for number, thread in enumerate(threads, start=1):
        cast(dict[str, object], thread["metadata"]).update(
            latest_run_status="success",
            pull_requests=[
                {
                    "repo_full_name": "acme/repo",
                    "number": number,
                    "url": f"https://github.com/acme/repo/pull/{number}",
                    "diff_stats": {"files": 1, "additions": 1, "deletions": 1},
                }
            ],
        )
        await PullRequest(
            owner="acme",
            repo="repo",
            number=number,
            changed_files=number,
            additions=10 * number,
            deletions=0,
        ).save()
    await _index_threads(threads)
    memberships = {
        "t0": SidebarTaskMembership("t0", "task", "worker", "t3", "Thread 0"),
        "t1": SidebarTaskMembership("t1", "task", "worker", "t3", "Thread 1"),
        "t3": SidebarTaskMembership("t3", "task", "coordinator", "t3"),
    }

    async def membership_lookup(
        ids: list[str], *, workers_of: bool = False, session: AsyncSession | None = None
    ) -> dict[str, SidebarTaskMembership]:
        return {
            key: member
            for key, member in memberships.items()
            if (
                member.role == "worker" and member.coordinator_thread_id in ids
                if workers_of
                else key in ids
            )
        }

    client = SimpleNamespace(runs=SimpleNamespace(list=AsyncMock(return_value=[])))
    monkeypatch.setattr(thread_listing, "langgraph_client", lambda: client)
    monkeypatch.setattr(thread_listing, "sidebar_memberships", membership_lookup)
    first = await thread_listing.list_dashboard_threads_page("octocat", hierarchy=True, limit=1)
    assert [item["id"] for item in first["items"]] == ["t3"]
    parent = first["items"][0]
    assert parent["status"] == "finished"
    assert [worker["id"] for worker in parent["taskWorkers"]] == ["t0", "t1"]
    assert parent["diffStats"] == {"files": 4, "additions": 40, "deletions": 0}
    assert parent["taskWorkers"][0]["diffStats"] == {"files": 1, "additions": 10, "deletions": 0}
    await thread_index.update("t1", {"visibility": "private", "owner_login": "someone-else"})
    await thread_index.set_status("t0", "busy")
    running = await thread_listing.list_dashboard_threads_page("octocat", hierarchy=True)
    assert [worker["id"] for worker in running["items"][0]["taskWorkers"]] == ["t0"]
    assert running["items"][0]["taskWorkers"][0]["status"] == "running"
    assert running["items"][0]["status"] == "finished"
    await thread_index.set_status("t0", "idle")
    memberships["t2"] = SidebarTaskMembership("t2", "task", "worker", "t3")
    refreshed = await thread_listing.list_dashboard_threads_page("octocat", hierarchy=True)
    assert [worker["id"] for worker in refreshed["items"][0]["taskWorkers"]] == ["t0", "t2"]
    assert refreshed["items"][0]["taskWorkers"][0]["status"] == "finished"
    await thread_index.update("t0", {"resolved": True})
    archived = await thread_listing.list_dashboard_threads_page(
        "octocat", hierarchy=True, resolved=False
    )
    assert [worker["id"] for worker in archived["items"][0]["taskWorkers"]] == ["t2"]
    await thread_index.update("t3", {"resolved": True})
    unresolved = await thread_listing.list_dashboard_threads_page(
        "octocat", hierarchy=True, resolved=False, limit=1
    )
    assert [item["id"] for item in unresolved["items"]] == ["t2"]
    assert unresolved["hasMore"] is True
    resolved = await thread_listing.list_dashboard_threads_page(
        "octocat", hierarchy=True, resolved=True
    )
    assert [item["id"] for item in resolved["items"]] == ["t3"]
    assert [worker["id"] for worker in resolved["items"][0]["taskWorkers"]] == ["t0"]
    all_threads = await thread_listing.list_dashboard_threads_page("octocat", hierarchy=True)
    assert [item["id"] for item in all_threads["items"]] == ["t3", "t4"]
    assert [worker["id"] for worker in all_threads["items"][0]["taskWorkers"]] == ["t0", "t2"]
    await thread_index.update("t3", {"visibility": "private", "owner_login": "someone-else"})
    standalone = await thread_listing.list_dashboard_threads_page(
        "octocat", hierarchy=True, query="Thread 0"
    )
    assert [item["id"] for item in standalone["items"]] == ["t0"]
    assert standalone["items"][0]["taskMembership"]["coordinatorThreadId"] is None


async def test_task_hierarchy_stops_at_distinct_root_target_or_scan_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(thread_listing, "_THREADS_SEARCH_PAGE", 2)
    threads = _make_threads(12, resolved_before=0)
    for index, thread in enumerate(threads):
        metadata = cast(dict[str, object], thread["metadata"])
        metadata["latest_run_status"] = "error" if index == 4 else "success"
        if index in (0, 5, 8):
            metadata["title"] = "Needle"
    await _index_threads(threads)
    memberships = {
        f"t{index}": SidebarTaskMembership(f"t{index}", "task", "worker", "t9")
        for index in range(4)
    }
    memberships["t9"] = SidebarTaskMembership("t9", "task", "coordinator", "t9")
    searches = _recorded_searches(monkeypatch)

    async def membership_lookup(
        ids: list[str], *, workers_of: bool = False, session: AsyncSession | None = None
    ) -> dict[str, SidebarTaskMembership]:
        return {
            key: member
            for key, member in memberships.items()
            if (
                member.role == "worker" and member.coordinator_thread_id in ids
                if workers_of
                else key in ids
            )
        }

    client = SimpleNamespace(runs=SimpleNamespace(list=AsyncMock(return_value=[])))
    monkeypatch.setattr(thread_listing, "langgraph_client", lambda: client)
    monkeypatch.setattr(thread_listing, "sidebar_memberships", membership_lookup)
    first = await thread_listing.list_dashboard_threads_page(
        "octocat", hierarchy=True, limit=1, status="finished"
    )
    assert [item["id"] for item in first["items"]] == ["t9"]
    assert first["hasMore"] is True
    assert max(search.offset for search in searches) < len(threads)
    assert [worker["id"] for worker in first["items"][0]["taskWorkers"]] == ["t0", "t1", "t2", "t3"]
    second = await thread_listing.list_dashboard_threads_page(
        "octocat", hierarchy=True, limit=1, offset=1, status="finished"
    )
    assert [item["id"] for item in second["items"]] == ["t5"]
    memberships["t8"] = SidebarTaskMembership("t8", "task", "worker", "t9")
    filtered = await thread_listing.list_dashboard_threads_page(
        "octocat", hierarchy=True, limit=1, query="Needle"
    )
    assert [worker["id"] for worker in filtered["items"][0]["taskWorkers"]] == ["t0", "t8"]

    monkeypatch.setattr(thread_listing, "_THREADS_PAGE_SCAN_CAP", 4)
    searches.clear()
    no_matches = await thread_listing.list_dashboard_threads_page(
        "octocat", hierarchy=True, include_all=True, repo="langchain-ai/another-repo"
    )
    assert no_matches["items"] == []
    assert max(search.offset for search in searches) < 4


async def test_list_dashboard_threads_page_scopes_search_to_requested_participant(
    monkeypatch,
) -> None:
    threads = [
        {
            "thread_id": "surfaced",
            "metadata": {
                "source": "dashboard",
                "participant_logins": {"other-user": True},
                "latest_run_status": "success",
                "updated_at_ms": 2,
            },
        },
        {
            "thread_id": "internal",
            "metadata": {
                "source": "reviewer",
                "participant_logins": {"other-user": True},
                "latest_run_status": "success",
                "updated_at_ms": 1,
            },
        },
    ]
    await _index_threads(threads)
    searches = _recorded_searches(monkeypatch)

    class FakeThreads:
        async def update(self, *, thread_id, metadata):
            return None

    class FakeRuns:
        async def list(self, thread_id, limit=1):
            return []

    class FakeClient:
        threads = FakeThreads()
        runs = FakeRuns()

    patch_thread_module(monkeypatch, "langgraph_client", lambda: FakeClient())

    result = await thread_listing.list_dashboard_threads_page(
        "admin-user",
        email="admin@example.com",
        filter_participant_login="other-user",
        surfaced_only=True,
    )

    assert [search.metadata for search in searches] == [
        {"participant_logins": {"other-user": True}}
    ]
    assert [item["id"] for item in result["items"]] == ["surfaced"]


async def test_list_dashboard_threads_page_filters_ownerless_threads(monkeypatch) -> None:
    threads = _make_threads(3, resolved_before=0)
    for thread in threads:
        cast(dict[str, object], thread["metadata"])["latest_run_status"] = "success"
    cast(dict[str, object], threads[0]["metadata"]).update(
        {"repo_owner": "langchain-ai", "repo_name": "open-swe"}
    )
    cast(dict[str, object], threads[1]["metadata"])["repo"] = {
        "owner": "langchain-ai",
        "name": "langgraph",
    }
    await _index_threads(threads)

    class FakeRuns:
        async def list(self, thread_id, limit=1):
            return []

    patch_thread_module(monkeypatch, "langgraph_client", lambda: SimpleNamespace(runs=FakeRuns()))

    result = await thread_listing.list_dashboard_threads_page("octocat", email=None, ownerless=True)

    assert [item["id"] for item in result["items"]] == ["t2"]


async def test_pin_dashboard_thread_rejects_unreadable_thread(monkeypatch) -> None:
    class FakeThreads:
        async def get(self, thread_id):
            return {"thread_id": thread_id, "metadata": {"source": "internal"}}

    patch_thread_module(
        monkeypatch,
        "langgraph_client",
        lambda: SimpleNamespace(threads=FakeThreads()),
    )

    with pytest.raises(HTTPException) as exc_info:
        await thread_listing.pin_dashboard_thread("private-thread", "octocat")

    assert exc_info.value.status_code == 404


@pytest.mark.parametrize("user_requested", [False, True])
async def test_pin_dashboard_thread_only_accepts_requested_workers(
    monkeypatch: pytest.MonkeyPatch, user_requested: bool
) -> None:
    [worker] = _make_threads(1, resolved_before=0)
    metadata = cast(dict[str, object], worker["metadata"])
    metadata["trigger_kind"] = "task_delegation"
    if user_requested:
        metadata["user_requested_worker"] = True
    client = SimpleNamespace(threads=SimpleNamespace(get=AsyncMock(return_value=worker)))
    pin = AsyncMock()
    unpin = AsyncMock()
    monkeypatch.setattr(thread_listing, "langgraph_client", lambda: client)
    monkeypatch.setattr(thread_listing, "pin_thread", pin)
    monkeypatch.setattr(thread_listing, "unpin_thread", unpin)

    if user_requested:
        await thread_listing.pin_dashboard_thread("t0", "octocat")
        pin.assert_awaited_once_with("octocat", "t0")
    else:
        with pytest.raises(HTTPException) as exc_info:
            await thread_listing.pin_dashboard_thread("t0", "octocat")
        assert exc_info.value.status_code == 409
        pin.assert_not_awaited()
        unpin.assert_not_awaited()
        await thread_listing.unpin_dashboard_thread("t0", "octocat")
        unpin.assert_awaited_once_with("octocat", "t0")


async def test_status_filter_refreshes_threads_missing_run_status(monkeypatch) -> None:
    threads = _make_threads(2, resolved_before=0)
    for thread in threads:
        cast(dict[str, object], thread["metadata"])["source"] = "slack"
    await _index_threads(threads)
    run_statuses = {"t0": "success", "t1": "error"}
    run_list_thread_ids: list[str] = []

    class FakeThreads:
        async def update(self, *, thread_id, metadata):
            return None

    class FakeClient:
        threads = FakeThreads()

    async def latest_run(thread_id: str) -> MdaRun:
        run_list_thread_ids.append(thread_id)
        return MdaRun.model_validate(
            {
                "run_id": f"run-{thread_id}",
                "status": run_statuses[thread_id],
                "created_at": "2026-12-01T00:00:00Z",
            }
        )

    patch_thread_module(monkeypatch, "langgraph_client", lambda: FakeClient())
    monkeypatch.setattr(
        RUNTIMES, "runs_on", lambda _runtime, _metadata: SimpleNamespace(latest_run=latest_run)
    )

    result = await thread_listing.list_dashboard_threads_page(
        "octocat", email=None, limit=25, offset=0, status="finished"
    )

    assert {item["id"] for item in result["items"]} == {"t0"}
    assert result["items"][0]["status"] == "finished"
    assert set(run_list_thread_ids) == {"t0", "t1"}


async def test_running_filter_reads_only_threads_that_can_run(monkeypatch) -> None:
    threads = _make_threads(3, resolved_before=0)
    threads[2]["metadata"] = {
        **cast(dict[str, object], threads[2]["metadata"]),
        "source": "review_chat",
        "github_login": "octocat",
        "repo_owner": "acme",
        "repo_name": "widgets",
        "pr_number": 7,
        "walkthrough_state": "building",
    }
    await _index_threads(threads)
    await thread_index.set_status("t1", "busy")
    run_list_thread_ids: list[str] = []

    class FakeThreads:
        async def update(self, *, thread_id, metadata):
            return None

    class FakeClient:
        threads = FakeThreads()

    async def latest_run(thread_id: str) -> MdaRun:
        run_list_thread_ids.append(thread_id)
        return MdaRun.model_validate(
            {
                "run_id": f"run-{thread_id}",
                "status": "running",
                "created_at": "2026-12-01T00:00:00Z",
            }
        )

    patch_thread_module(monkeypatch, "langgraph_client", lambda: FakeClient())
    monkeypatch.setattr(
        RUNTIMES, "runs_on", lambda _runtime, _metadata: SimpleNamespace(latest_run=latest_run)
    )

    result = await thread_listing.list_dashboard_threads_page(
        "octocat", email=None, include_all=True, status="running"
    )

    assert {item["id"] for item in result["items"]} == {"t1", "t2"}
    assert "t0" not in run_list_thread_ids
    expected_run_started_ms = int(datetime(2026, 12, 1, 0, 0, tzinfo=UTC).timestamp() * 1000)
    by_id = {item["id"]: item for item in result["items"]}
    assert by_id["t1"]["latestRunStartedAt"] == expected_run_started_ms


async def test_running_all_page_redacts_other_users_private_threads(monkeypatch) -> None:
    monkeypatch.setenv("CONFIGURED_ADMINS", "admin")
    threads = _make_threads(3, resolved_before=0)
    threads[0]["metadata"] = {
        **cast(dict[str, object], threads[0]["metadata"]),
        "owner_login": "alice",
        "visibility": "private",
        "title": "Alice secret",
        "repo_owner": "acme",
        "repo_name": "secret-only",
        "final_message": "Secret response",
    }
    threads[1]["metadata"] = {
        **cast(dict[str, object], threads[1]["metadata"]),
        "owner_login": "admin",
        "visibility": "private",
        "title": "Admin private",
        "repo_owner": "acme",
        "repo_name": "admin-only",
    }
    threads[2]["metadata"] = {
        **cast(dict[str, object], threads[2]["metadata"]),
        "owner_login": "bob",
        "visibility": "public",
        "title": "Bob public",
        "repo_owner": "acme",
        "repo_name": "public-repo",
    }
    await _index_threads(threads)
    for thread_id in ("t0", "t1", "t2"):
        await thread_index.set_status(thread_id, "busy")

    class FakeThreads:
        async def update(self, *, thread_id, metadata):
            return None

    class FakeClient:
        threads = FakeThreads()

    async def latest_run(thread_id: str) -> MdaRun:
        return MdaRun.model_validate(
            {
                "run_id": f"run-{thread_id}",
                "status": "running",
                "created_at": "2026-12-21T08:53:17Z",
            }
        )

    patch_thread_module(monkeypatch, "langgraph_client", lambda: FakeClient())
    monkeypatch.setattr(
        RUNTIMES, "runs_on", lambda _runtime, _metadata: SimpleNamespace(latest_run=latest_run)
    )

    result = await thread_listing.list_dashboard_threads_page(
        "admin",
        email=None,
        include_all=True,
        redact_other_private=True,
        status="running",
    )

    by_id = {item["id"]: item for item in result["items"]}
    expected_run_started_ms = int(datetime(2026, 12, 21, 8, 53, 17, tzinfo=UTC).timestamp() * 1000)

    assert by_id["t0"]["privateRedacted"] is True
    assert by_id["t0"]["title"] == "Private thread"
    assert by_id["t0"]["repoFullName"] == ""
    assert by_id["t0"]["ownerLogin"] is None
    assert by_id["t0"]["finalMessage"] is None
    assert by_id["t0"]["latestRunStartedAt"] == expected_run_started_ms

    assert by_id["t1"].get("privateRedacted") is not True
    assert by_id["t1"]["title"] == "Admin private"
    assert by_id["t1"]["latestRunStartedAt"] == expected_run_started_ms

    assert by_id["t2"]["title"] == "Bob public"
    assert by_id["t2"]["latestRunStartedAt"] == expected_run_started_ms

    # Search, repo, and source filters must not act as an oracle for redacted private threads.
    for filter_kwargs in (
        {"query": "Alice secret"},
        {"repo": "acme/secret-only"},
        {"source": "dashboard"},
    ):
        filtered = await thread_listing.list_dashboard_threads_page(
            "admin",
            email=None,
            include_all=True,
            redact_other_private=True,
            status="running",
            **filter_kwargs,
        )
        assert "t0" not in {item["id"] for item in filtered["items"]}

    repos = await thread_listing.list_dashboard_thread_repos(
        "admin",
        email=None,
        include_all=True,
        redact_other_private=True,
    )
    repo_names = {entry["repoFullName"] for entry in repos}
    assert "acme/secret-only" not in repo_names
    assert {"acme/admin-only", "acme/public-repo"} <= repo_names


@pytest.mark.parametrize("status", ["interrupted", "error"])
async def test_flat_status_filter_applies_task_overrides_before_paging(
    monkeypatch: pytest.MonkeyPatch, status: Literal["interrupted", "error"]
) -> None:
    threads = _make_threads(3, resolved_before=0)
    for thread in threads:
        cast(dict[str, object], thread["metadata"])["latest_run_status"] = "success"
    await _index_threads(threads)
    memberships = {
        thread_id: SidebarTaskMembership(
            thread_id,
            "task",
            "worker",
            "coordinator",
            cancelled=status == "interrupted",
            launch_error=status == "error",
        )
        for thread_id in ("t0", "t1")
    }

    async def membership_lookup(
        ids: list[str], *, session: AsyncSession | None = None
    ) -> dict[str, SidebarTaskMembership]:
        return {key: member for key, member in memberships.items() if key in ids}

    monkeypatch.setattr(thread_listing, "sidebar_memberships", membership_lookup)

    finished = await thread_listing.list_dashboard_threads_page(
        "octocat", status="finished", limit=1
    )
    assert [item["id"] for item in finished["items"]] == ["t2"]
    assert finished["items"][0]["status"] == "finished"
    assert finished["hasMore"] is False

    first = await thread_listing.list_dashboard_threads_page("octocat", status=status, limit=1)
    assert [item["id"] for item in first["items"]] == ["t0"]
    assert first["items"][0]["status"] == status
    assert first["hasMore"] is True

    second = await thread_listing.list_dashboard_threads_page(
        "octocat", status=status, limit=1, offset=1
    )
    assert [item["id"] for item in second["items"]] == ["t1"]
    assert second["items"][0]["status"] == status
    assert second["hasMore"] is False


async def test_branch_diff_rejects_an_unsafe_branch_name(monkeypatch) -> None:
    metadata = {
        "repo_owner": "langchain-ai",
        "repo_name": "open-swe",
        "base_branch": "main",
        "branch_name": "../../etc/passwd",
    }
    patch_thread_module(monkeypatch, "_readable_thread_metadata", AsyncMock(return_value=metadata))
    monkeypatch.setattr(profiles, "get_valid_access_token", AsyncMock(return_value="token"))
    build_compare = AsyncMock()
    patch_thread_module(monkeypatch, "build_compare_diff_files", build_compare)

    with pytest.raises(HTTPException) as excinfo:
        await thread_diffs.get_dashboard_thread_branch_diff("thread-1", "owner")

    assert excinfo.value.status_code == 404
    build_compare.assert_not_awaited()


async def test_cancel_dashboard_thread_rejects_non_owner(monkeypatch) -> None:
    cancelled = False

    class FakeThreads:
        async def get(self, thread_id: str) -> dict[str, object]:
            return {
                "thread_id": thread_id,
                "status": "busy",
                "metadata": {"github_login": "owner"},
            }

        async def update(self, **kwargs: object) -> None:
            raise AssertionError("must not update")

    class FakeRuns:
        async def cancel_many(self, **kwargs: object) -> None:
            nonlocal cancelled
            cancelled = True

    class FakeClient:
        threads = FakeThreads()
        runs = FakeRuns()

    patch_thread_module(monkeypatch, "langgraph_client", lambda: FakeClient())

    with pytest.raises(HTTPException):
        await handlers.cancel_dashboard_thread("thread-1", "someone-else")

    assert cancelled is False


async def test_admin_cancel_dashboard_thread_does_not_update_on_cancel_failure(monkeypatch) -> None:
    updated = False

    class FakeThreads:
        async def get(self, thread_id: str) -> dict[str, object]:
            return {"thread_id": thread_id, "status": "busy", "metadata": {}}

        async def update(self, **kwargs: object) -> None:
            nonlocal updated
            updated = True

    class FakeRuns:
        async def list(self, thread_id: str, **kwargs: object) -> list[dict[str, str]]:
            return [{"run_id": f"{kwargs['status']}-run"}]

        async def cancel_many(self, **kwargs: object) -> None:
            raise RuntimeError("runtime unavailable")

    class FakeClient:
        threads = FakeThreads()
        runs = FakeRuns()

    patch_thread_module(monkeypatch, "langgraph_client", lambda: FakeClient())

    with pytest.raises(HTTPException) as exc_info:
        await handlers.admin_cancel_dashboard_thread("thread-1")

    assert exc_info.value.status_code == 502
    assert updated is False


def test_admin_cancel_thread_dependency_rejects_non_admin(monkeypatch) -> None:
    monkeypatch.setenv("CONFIGURED_ADMINS", "admin")

    with pytest.raises(HTTPException) as exc_info:
        deps.require_admin({"sub": "not-admin", "email": "user@example.com"})

    assert exc_info.value.status_code == 403


async def test_proxy_commands_leaves_a_sends_timing_for_the_run_it_started(monkeypatch) -> None:
    sent: list[StartRequest] = []
    updates: list[Mapping[str, object]] = []

    class StartingThreads(ThreadStoreOverClient):
        async def start_run(
            self,
            thread_id: str,
            start: StartRequest,
            *,
            user_id: str | None = None,
            trace_headers: Mapping[str, str] | None = None,
        ) -> str:
            sent.append(start)
            return "run-1"

        async def update(
            self,
            thread_id: str,
            metadata: Mapping[str, object],
            *,
            previous: Mapping[str, object] | None = None,
        ) -> None:
            updates.append(metadata)

    class IdleThreads:
        async def get(self, thread_id: str) -> dict[str, object]:
            return {"thread_id": thread_id, "status": "idle", "metadata": {"owner_login": "ada"}}

    async def enrich(thread_id: str, login: str, command: dict[str, object], **kwargs) -> dict:
        return {"method": "run.start", "params": {"metadata": {}}}

    monkeypatch.setattr(thread_proxy.ThreadMentions, "notify", AsyncMock())
    monkeypatch.setattr(thread_proxy._SlackWebHandoff, "notify", AsyncMock())
    monkeypatch.setattr(thread_proxy, "_now_ms", lambda: 1_000_000)
    patch_thread_module(
        monkeypatch, "langgraph_client", lambda: SimpleNamespace(threads=IdleThreads())
    )
    patch_thread_module(monkeypatch, "THREADS", StartingThreads())
    monkeypatch.setattr(thread_proxy, "_enrich_run_start_command", enrich)

    status, _, _ = await thread_proxy.proxy_dashboard_thread_commands(
        "tid",
        "ada",
        b'{"method": "run.start", "params": {}}',
        client=thread_proxy.DashboardClient.WEB,
        submitted_at="999700",
    )

    assert status == 200
    (start,) = sent
    assert start.metadata == {
        "dashboard_ttft_started_at_ms": 1_000_000,
        "dashboard_client": "web",
        "dashboard_submitted_at_ms": 999_700,
    }
    # The run's completion times the send only if it is this run, not a later one that
    # inherited the send's metadata.
    assert any(update.get("dashboard_send_runs") == {"1000000": "run-1"} for update in updates)


async def test_proxy_commands_closes_the_send_trace_when_the_run_cannot_be_built(
    monkeypatch,
) -> None:
    class Trace:
        def __init__(self) -> None:
            self.failed: list[str] = []

        def stage(self, name: str) -> contextlib.AbstractContextManager[object]:
            return contextlib.nullcontext()

        def fail(self, error: str) -> None:
            self.failed.append(error)

    class IdleThreads:
        async def get(self, thread_id: str) -> dict[str, object]:
            return {"thread_id": thread_id, "status": "idle", "metadata": {"owner_login": "ada"}}

    async def refuse(*_: object, **__: object) -> dict[str, object]:
        raise HTTPException(401, "Sign in with LangSmith to use Robin")

    trace = Trace()
    monkeypatch.setattr(thread_proxy.DashboardSendTrace, "open", AsyncMock(return_value=trace))
    patch_thread_module(
        monkeypatch, "langgraph_client", lambda: SimpleNamespace(threads=IdleThreads())
    )
    patch_thread_module(monkeypatch, "THREADS", ThreadStoreOverClient())
    monkeypatch.setattr(thread_proxy, "_enrich_run_start_command", refuse)

    with pytest.raises(HTTPException):
        await thread_proxy.proxy_dashboard_thread_commands(
            "tid", "ada", b'{"method": "run.start", "params": {}}'
        )

    # A trace left open would show the send as still running.
    assert trace.failed == ["The run could not be built (HTTPException)"]


_BLOB_DIGEST = "a" * 64


async def _read_thread_blob(
    monkeypatch: pytest.MonkeyPatch,
    mda: Callable[[httpx2.Request], httpx2.Response],
    *,
    runtime: Runtime = "mda",
    reader: Principal | None = None,
    digest: str = _BLOB_DIGEST,
    headers: dict[str, str] | None = None,
    metadata: Mapping[str, JsonValue] | None = None,
) -> httpx.Response:
    """Read an offloaded image of ``owner``'s private thread through the dashboard, from a
    faked MDA."""
    monkeypatch.setattr(runtimes, "mda_runtime_url", lambda: "http://mda.test")
    monkeypatch.setattr(
        runtimes.MdaRuntime,
        "blob_http",
        property(
            lambda self: httpx2.AsyncClient(
                base_url="http://mda.test", transport=httpx2.MockTransport(mda)
            )
        ),
    )
    patch_thread_module(monkeypatch, "THREADS", thread_store.THREADS)
    thread_id = "00000000-0000-4000-8000-0000000000b1"
    await thread_index.create(
        thread_id,
        runtime=runtime,
        metadata={"source": "dashboard", "github_login": "owner", **(metadata or {})},
    )
    await thread_index.update(thread_id, {"visibility": "private", "owner_login": "owner"})
    app = FastAPI()
    app.include_router(thread_routes.router, prefix="/dashboard/api")
    app.dependency_overrides[require_principal] = lambda: reader or Principal.of_login("owner")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.get(
            f"/dashboard/api/threads/{thread_id}/blobs/{digest}", headers=headers
        )


async def test_thread_blob_reaches_a_reader_from_mda(monkeypatch) -> None:
    asked: list[str] = []

    def mda(request: httpx2.Request) -> httpx2.Response:
        asked.append(request.url.path)
        return httpx2.Response(200, content=b"\x89PNG bytes", headers={"content-type": "image/png"})

    response = await _read_thread_blob(monkeypatch, mda)

    assert response.status_code == 200
    assert response.content == b"\x89PNG bytes"
    assert response.headers["content-type"] == "image/png"
    assert response.headers["cache-control"] == "private, no-cache"
    assert response.headers["etag"] == f'"{_BLOB_DIGEST}"'
    assert (
        response.headers["vary"] == "Cookie, Authorization, X-Api-Key, X-Service-Key, X-Tenant-Id"
    )
    assert asked == [f"/threads/00000000-0000-4000-8000-0000000000b1/blobs/{_BLOB_DIGEST}"]


@pytest.mark.parametrize(("reader", "served"), [("owner", (304,)), ("stranger", (403, 404))])
async def test_thread_blob_copy_is_revalidated_against_thread_access(
    monkeypatch, reader: str, served: tuple[int, ...]
) -> None:
    def mda(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError(f"asked MDA for {request.url.path}")

    # Whoever may still read the thread keeps the copy their browser holds; anyone else gets
    # the refusal, not a nod to their copy.
    response = await _read_thread_blob(
        monkeypatch,
        mda,
        reader=Principal.of_login(reader),
        headers={"If-None-Match": f'"{_BLOB_DIGEST}"'},
    )

    assert response.status_code in served


async def test_thread_blob_is_refused_to_someone_who_cannot_read_the_thread(monkeypatch) -> None:
    def mda(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError(f"asked MDA for {request.url.path}")

    response = await _read_thread_blob(monkeypatch, mda, reader=Principal.of_login("stranger"))

    assert response.status_code in (403, 404)


@pytest.mark.parametrize(("runtime", "mda_status"), [("mda", 404), ("local", 200)])
async def test_thread_blob_not_found(monkeypatch, runtime: Runtime, mda_status: int) -> None:
    def mda(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(mda_status, content=b"bytes")

    response = await _read_thread_blob(monkeypatch, mda, runtime=runtime)

    assert response.status_code == 404


@pytest.mark.parametrize("held", [b"\x89PNG\r\n\x1a\n image", b"other bytes"])
async def test_thread_blob_on_a_sandbox_deployment_comes_from_the_threads_sandbox(
    monkeypatch, held: bytes
) -> None:
    image = b"\x89PNG\r\n\x1a\n image"
    digest = hashlib.sha256(image).hexdigest()
    connects: list[str] = []

    async def connect(sandbox_id: str) -> SimpleNamespace:
        connects.append(sandbox_id)

        # A sandbox is agent-writable: this one holds the same bytes at every path.
        async def adownload_files(paths: list[str]) -> list[FileDownloadResponse]:
            return [FileDownloadResponse(path=path, content=held) for path in paths]

        return SimpleNamespace(adownload_files=adownload_files)

    async def on_sandbox(_self: runtimes.MdaRuntime) -> bool:
        return True

    monkeypatch.setattr(runtimes.MdaRuntime, "on_sandbox", on_sandbox)
    monkeypatch.setattr(sandbox_connect, "connect_sandbox", connect)

    def mda(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError(f"asked the deployment for {request.url.path}")

    # The sandbox the thread's run reported (``bind_sandbox``), as Robin records it.
    response = await _read_thread_blob(
        monkeypatch, mda, digest=digest, metadata={"sandbox_id": "box"}
    )

    # Bytes that don't hash to the digest are another file, whatever the sandbox holds.
    if held == image:
        assert (response.status_code, response.content) == (200, image)
        assert response.headers["content-type"] == "image/png"
    else:
        assert response.status_code == 404
    assert connects == ["box"]

    # A copy reads every image it carries at once, so a stopped sandbox starts once.
    connects.clear()
    thread = await thread_index.get("00000000-0000-4000-8000-0000000000b1")
    assert thread is not None
    other = hashlib.sha256(b"other bytes").hexdigest()
    found = await thread_store.THREADS.sandbox_blobs(thread, [digest, other, "0" * 64])
    assert found == (
        {digest: (image, "image/png")}
        if held == image
        else {other: (b"other bytes", "application/octet-stream")}
    )
    assert connects == ["box"]


async def test_thread_blob_reaches_mda_only_for_a_digest(monkeypatch) -> None:
    def mda(request: httpx2.Request) -> httpx2.Response:
        raise AssertionError(f"asked MDA for {request.url.path}")

    response = await _read_thread_blob(monkeypatch, mda, digest="state%3Fselect%3Dx")

    assert response.status_code == 422
