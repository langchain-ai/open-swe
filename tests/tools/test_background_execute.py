import base64
import importlib
import json
import os
import re
import subprocess
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from deepagents.backends import LocalShellBackend
from fastapi import FastAPI
from langgraph_sdk.errors import NotFoundError

from openswe import background_tasks
from openswe.background_tasks import monitor_background_tasks, reconcile_background_tasks
from openswe.sandboxes import state, tool_access, tool_routes
from openswe.sandboxes.scripts import source
from openswe.slack import thinking as slack_thinking
from openswe.tasks import schemas
from openswe.tasks import service as task_service
from openswe.tools import threads
from openswe.tools.background_execute import background_execute, current_backend
from openswe.utils.background_task_state import update_background_task_state
from tests.conftest import serve_runs_from, serve_threads_from

TOOLS_URL = "https://agent.example.test/dashboard/api/sandbox-tools"
FAKE_CURL = """#!/usr/bin/env python3
import pathlib, sys
root = pathlib.Path(__file__).parent
with (root / "calls").open("a") as handle:
    handle.write(sys.stdin.read())
codes = (root / "codes").read_text().split() if (root / "codes").exists() else []
(root / "codes").write_text("\\n".join(codes[1:]))
print(codes[0] if codes else "204", end="")
"""

pytestmark = pytest.mark.usefixtures("memory_event_claims", "registry_db")


@pytest.fixture
def fake_curl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A curl on PATH that records each callback and answers with queued status codes."""
    curl = tmp_path / "curl"
    curl.write_text(FAKE_CURL)
    curl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("OPEN_SWE_TOOLS_URL", TOOLS_URL)
    return tmp_path


def _script(root: Path, **constants: str) -> Path:
    """The real background-task script, with ``constants`` replaced; its tasks live beside it in
    ``root``, not in the sandbox's task root."""
    text = source("background_task.py")
    for name, value in constants.items():
        text, count = re.subn(rf"^{name} = .*$", f"{name} = {value}", text, flags=re.M)
        assert count == 1, name
    path = root / "tasks" / "background_task.py"
    path.parent.mkdir()
    path.write_text(text)
    return path


def _run(script: Path, action: str, **fields: object) -> dict:
    request = base64.b64encode(json.dumps({"action": action, **fields}).encode()).decode()
    result = subprocess.run(
        ["python3", str(script), request], capture_output=True, text=True, timeout=10
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


def _launch(script: Path, task_id: str, command: str, timeout: int, *, callback: bool) -> dict:
    return _run(
        script,
        "launch",
        task_id=task_id,
        command=command,
        timeout=timeout,
        callback=callback,
        owner_thread_id="thread-a",
        origin="github",
        tools_url_env=tool_access.TOOLS_URL_ENV,
        tools_url_file=tool_access.TOOLS_URL_FILE,
    )


def _finished(script: Path, task_id: str) -> dict:
    deadline = time.monotonic() + 5
    while (state := _run(script, "status", task_id=task_id))["status"] == "running":
        assert time.monotonic() < deadline
        time.sleep(0.1)
    return state


@pytest.mark.parametrize(
    ("callback", "codes", "calls"),
    [(True, ["503", "000", "204"], 3), (True, ["401"], 1), (False, [], 0)],
)
def test_runner_calls_back_on_completion_until_accepted(
    fake_curl: Path, callback: bool, codes: list[str], calls: int
) -> None:
    (fake_curl / "codes").write_text("\n".join(codes))
    script = _script(fake_curl, CALLBACK_RETRY_DELAYS="(0, 0, 0, 0)")
    task_id = f"test-{uuid.uuid4().hex}"
    _launch(script, task_id, "echo hi", 10, callback=callback)
    state = _finished(script, task_id)

    assert state["status"] == "completed"
    assert state["owner_thread_id"] == "thread-a"
    assert state["origin"] == "github"
    url = f"{TOOLS_URL}/background-tasks/{task_id}/complete"
    calls_file = fake_curl / "calls"
    deadline = time.monotonic() + 5
    while calls and len(calls_file.read_text().splitlines() if calls_file.exists() else []) < calls:
        assert time.monotonic() < deadline
        time.sleep(0.05)
    time.sleep(0.2)
    recorded = calls_file.read_text().splitlines() if calls_file.exists() else []
    assert recorded == [f'url = "{url}"'] * calls


def test_listing_reports_a_dead_runner_lost_when_its_state_cant_be_saved(tmp_path: Path) -> None:
    script = _script(tmp_path)
    task_dir = script.parent / "cmd-dead"
    task_dir.mkdir()
    state_path = task_dir / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "task_id": "cmd-dead",
                "status": "running",
                "runner_pid": 2**22 + 1,
                "started_at": time.time() - 60,
                "output_path": str(task_dir / "output.log"),
            }
        )
    )
    os.utime(state_path, (time.time() - 60, time.time() - 60))
    # A directory where the new state would be written fails the save, as a full disk does.
    (task_dir / "state.json.tmp").mkdir()

    request = base64.b64encode(json.dumps({"action": "list"}).encode()).decode()
    # Merged as LangSmith returns it, with stderr after stdout.
    result = subprocess.run(
        ["python3", str(script), request],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=10,
    )
    (task,) = json.loads(result.stdout.strip().splitlines()[-1])["tasks"]

    assert (task["task_id"], task["status"]) == ("cmd-dead", "lost")
    assert "Is a directory" in task["save_error"]


def test_background_launch_requires_callback_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    if Path(tool_access.TOOLS_URL_FILE).exists():
        pytest.skip("this host has a provisioned sandbox tools URL")
    monkeypatch.delenv("OPEN_SWE_TOOLS_URL", raising=False)
    script = _script(tmp_path)
    task_id = f"test-{uuid.uuid4().hex}"
    result = _launch(script, task_id, "true", 10, callback=True)
    assert "callback URL" in result["error"] or "curl" in result["error"]
    assert not (script.parent / task_id).exists()


def test_background_command_returns_while_running_then_caps_output(fake_curl: Path) -> None:
    script = _script(fake_curl)
    task_id = f"test-{uuid.uuid4().hex}"
    command = "python3 -c \"print('x' * 1200000)\"; sleep .5; echo done"
    started = time.monotonic()
    launched = _launch(script, task_id, command, 10, callback=True)
    assert time.monotonic() - started < 2
    assert launched["status"] == "running"
    assert launched["owner_thread_id"] == "thread-a"

    state = _finished(script, task_id)

    assert state["status"] == "completed"
    assert state["exit_code"] == 0
    assert "bytes omitted" in state["output"]
    assert state["output"].endswith("done\n")
    assert len(state["output"].encode()) < 65_600


def test_background_command_timeout_and_stop(fake_curl: Path) -> None:
    script = _script(fake_curl)
    for timeout, stop, expected in ((1, False, "timed_out"), (10, True, "stopped")):
        task_id = f"test-{uuid.uuid4().hex}"
        _launch(script, task_id, "sleep 30", timeout, callback=False)
        if stop:
            assert _run(script, "stop", task_id=task_id)["status"] == "stopped"
        assert _finished(script, task_id)["status"] == expected
    silent_id = f"test-{uuid.uuid4().hex}"
    _launch(script, silent_id, "sleep 30", 10, callback=True)
    stopped = _run(script, "stop", task_id=silent_id, notify=False)
    assert (stopped["status"], stopped["notification"]) == ("stopped", "done")
    done_id = f"test-{uuid.uuid4().hex}"
    _launch(script, done_id, "true", 10, callback=False)
    assert _finished(script, done_id)["status"] == "completed"
    already_done = _run(script, "stop", task_id=done_id, notify=False)
    assert (already_done["status"], already_done["notification"]) == ("completed", "pending")


async def _callback_client(monkeypatch: pytest.MonkeyPatch) -> tuple[httpx.AsyncClient, str]:
    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "test-tools-signing-key")
    monkeypatch.setenv("DASHBOARD_API_BASE_URL", "https://agent.example.test")
    client = MagicMock()
    client.threads.get = AsyncMock(return_value={"metadata": {"sandbox_id": "sandbox-a"}})
    serve_threads_from(monkeypatch, client.threads.get)
    issued = await tool_access.issue_tool_access("thread-a", "sandbox-a")
    assert issued is not None
    app = FastAPI()
    app.include_router(tool_routes.router)
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test")
    return http, issued[1]


@pytest.mark.parametrize("dispatch_fails", [False, True])
async def test_completion_callback_asks_runner_to_retry_until_delivered(
    monkeypatch: pytest.MonkeyPatch, dispatch_fails: bool
) -> None:
    client = AsyncMock()
    client.threads.get.return_value = {
        "metadata": {
            "sandbox_id": "sandbox-a",
            "sandbox_host_thread_id": "thread-a",
            "running_background_tasks": ["cmd-1"],
        }
    }
    task = {
        "task_id": "cmd-1",
        "owner_thread_id": "thread-b",
        "status": "completed",
        "notification": "pending",
        "origin": "github",
    }
    backend = AsyncMock()
    backend.aexecute.return_value = SimpleNamespace(exit_code=0)
    dispatch = AsyncMock(side_effect=RuntimeError("unavailable") if dispatch_fails else None)
    monkeypatch.setattr(background_tasks, "_client", lambda: client)
    serve_runs_from(monkeypatch, client)
    monkeypatch.setattr(background_tasks, "connect_sandbox", AsyncMock(return_value=backend))
    monkeypatch.setattr(background_tasks, "_list_tasks", AsyncMock(return_value=[task]))
    monkeypatch.setattr(background_tasks, "dispatch_agent_run", dispatch)
    http, token = await _callback_client(monkeypatch)
    async with http:
        response = await http.post(
            "/dashboard/api/sandbox-tools/background-tasks/cmd-1/complete",
            headers={tool_access.TOOLS_HEADER: token},
        )
    assert response.status_code == (503 if dispatch_fails else 204)
    assert dispatch.await_args is not None
    assert dispatch.await_args.args[0] == "thread-b"
    assert task["notification"] == ("pending" if dispatch_fails else "done")


@pytest.mark.parametrize(
    ("sandbox_id", "host_id"),
    [("another-sandbox", "thread-a"), ("sandbox-a", "another-host")],
)
async def test_completion_callback_cannot_route_outside_its_shared_sandbox(
    monkeypatch: pytest.MonkeyPatch, sandbox_id: str, host_id: str
) -> None:
    client = AsyncMock()
    client.threads.get.return_value = {
        "metadata": {"sandbox_id": sandbox_id, "sandbox_host_thread_id": host_id}
    }
    monkeypatch.setattr(background_tasks, "_client", lambda: client)
    serve_runs_from(monkeypatch, client)
    monkeypatch.setattr(background_tasks, "connect_sandbox", AsyncMock())
    monkeypatch.setattr(
        background_tasks,
        "_list_tasks",
        AsyncMock(return_value=[{"task_id": "cmd-1", "owner_thread_id": "thread-b"}]),
    )
    dispatch = AsyncMock()
    monkeypatch.setattr(background_tasks, "dispatch_agent_run", dispatch)
    http, token = await _callback_client(monkeypatch)
    async with http:
        response = await http.post(
            "/dashboard/api/sandbox-tools/background-tasks/cmd-1/complete",
            headers={tool_access.TOOLS_HEADER: token},
        )
    assert response.status_code == 403
    dispatch.assert_not_awaited()


@pytest.mark.parametrize(
    ("tasks", "status_code"),
    [
        ([{"task_id": "cmd-1", "status": "running"}], 204),
        ([{"task_id": "cmd-1", "status": "completed"}], 409),
        ([{"task_id": "cmd-other", "status": "running"}], 404),
    ],
)
async def test_heartbeat_keeps_the_sandbox_alive_only_for_a_running_task(
    monkeypatch: pytest.MonkeyPatch, tasks: list[dict[str, str]], status_code: int
) -> None:
    create_sandbox = AsyncMock(return_value=object())
    monkeypatch.setattr(background_tasks, "connect_sandbox", create_sandbox)
    monkeypatch.setattr(background_tasks, "_list_tasks", AsyncMock(return_value=tasks))
    http, token = await _callback_client(monkeypatch)
    async with http:
        unauthenticated = await http.post(
            "/dashboard/api/sandbox-tools/background-tasks/cmd-1/heartbeat"
        )
        response = await http.post(
            "/dashboard/api/sandbox-tools/background-tasks/cmd-1/heartbeat",
            headers={tool_access.TOOLS_HEADER: token},
        )
    assert unauthenticated.status_code == 401
    assert response.status_code == status_code
    create_sandbox.assert_awaited_once_with("sandbox-a")


@pytest.mark.parametrize(
    ("status", "has_sandbox", "tracked", "relisted", "deleted"),
    [
        ("missing_sandbox", False, True, [], True),
        ("idle", True, True, [], True),
        ("idle", True, False, [], False),
        ("running", True, True, [], False),
        ("idle", True, True, [{"task_id": "cmd-new", "status": "running"}], False),
    ],
)
async def test_cron_tick_deletes_its_cron_only_once_nothing_is_left(
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    has_sandbox: bool,
    tracked: bool,
    relisted: list[dict[str, str]],
    deleted: bool,
) -> None:
    backend = AsyncMock()
    backend.aexecute.return_value = SimpleNamespace(exit_code=0)
    reconciled = background_tasks._Reconciled(
        {"status": status}, backend if has_sandbox else None, tracked
    )
    monkeypatch.setattr(background_tasks, "_reconcile", AsyncMock(return_value=reconciled))
    monkeypatch.setattr(background_tasks, "_list_tasks", AsyncMock(return_value=relisted))
    delete_crons = AsyncMock()
    monkeypatch.setattr(background_tasks, "_stop_polling", delete_crons)

    assert await monitor_background_tasks("thread-1") == {"status": status}

    assert delete_crons.await_count == int(deleted)


async def test_shared_sandbox_monitors_deliver_only_their_own_completions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored: dict[str, dict[str, object]] = {
        "host": {"sandbox_id": "shared"},
        "worker-a": {"sandbox_id": "shared", "sandbox_host_thread_id": "host"},
        "worker-b": {"sandbox_id": "shared", "sandbox_host_thread_id": "host"},
    }
    tasks = [
        {"task_id": "cmd-a", "owner_thread_id": "worker-a", "status": "completed"},
        {"task_id": "cmd-a-running", "owner_thread_id": "worker-a", "status": "running"},
        {"task_id": "cmd-b", "owner_thread_id": "worker-b", "status": "completed"},
        {"task_id": "cmd-legacy", "status": "completed"},
    ]

    async def get(thread_id: str) -> dict[str, object]:
        return {"metadata": dict(stored[thread_id])}

    async def update(thread_id: str, *, metadata: dict[str, object]) -> None:
        stored[thread_id].update(metadata)

    client = AsyncMock()
    client.threads.get.side_effect = get
    client.threads.update.side_effect = update
    backend = AsyncMock()
    backend.aexecute.return_value = SimpleNamespace(exit_code=0)
    dispatch = AsyncMock()
    delete_crons = AsyncMock()
    monkeypatch.setattr(background_tasks, "_client", lambda: client)
    serve_runs_from(monkeypatch, client)
    monkeypatch.setattr(background_tasks, "connect_sandbox", AsyncMock(return_value=backend))
    monkeypatch.setattr(background_tasks, "_list_tasks", AsyncMock(return_value=tasks))
    monkeypatch.setattr(background_tasks, "dispatch_agent_run", dispatch)
    monkeypatch.setattr(background_tasks, "_stop_polling", delete_crons)

    assert await monitor_background_tasks("worker-b") == {
        "status": "idle",
        "delivered": 1,
        "pending": 0,
    }
    assert "notification" not in tasks[0]
    assert "notification" not in tasks[3]
    assert not stored["worker-b"].get("running_background_tasks")
    delete_crons.assert_awaited_once_with("worker-b")

    assert await monitor_background_tasks("worker-a") == {
        "status": "running",
        "delivered": 1,
        "pending": 0,
    }
    assert stored["worker-a"]["running_background_tasks"] == ["cmd-a-running"]
    delete_crons.assert_awaited_once_with("worker-b")

    assert await monitor_background_tasks("host") == {
        "status": "idle",
        "delivered": 1,
        "pending": 0,
    }
    assert [call.args[0] for call in dispatch.await_args_list] == ["worker-b", "worker-a", "host"]
    for call, task_id in zip(
        dispatch.await_args_list, ("cmd-b", "cmd-a", "cmd-legacy"), strict=True
    ):
        assert task_id in call.args[1]


@pytest.mark.parametrize(
    ("login", "profile", "enabled"),
    [
        ("alice", {"experimental_background_callbacks": True}, True),
        ("alice", {"experimental_background_callbacks": False}, False),
        ("alice", {"default_model": "openai:test"}, False),
        ("alice", None, False),
        (None, {"experimental_background_callbacks": True}, False),
    ],
)
async def test_callbacks_follow_the_triggering_persons_flag(
    login: str | None, profile: dict[str, object] | None, enabled: bool
) -> None:
    module = importlib.import_module("openswe.tools.background_execute")
    get_profile = AsyncMock(return_value=profile)
    with (
        patch.object(module, "get_profile", get_profile),
        patch.object(
            module.RunConfig, "from_runtime", return_value=SimpleNamespace(github_login=login)
        ),
    ):
        assert await module.uses_completion_callback() is enabled
    if login:
        get_profile.assert_awaited_once_with(login)


@pytest.mark.parametrize("callback", [False, True])
async def test_background_execute_schedules_a_cron_only_without_callbacks(callback: bool) -> None:
    backend = AsyncMock()
    backend.aexecute.return_value = SimpleNamespace(exit_code=0)
    launches = [{"task_id": "cmd-1", "status": "running"}]
    with (
        patch(
            "openswe.tools.background_execute.RunConfig.from_runtime",
            return_value=SimpleNamespace(origin="github"),
        ),
        patch(
            "openswe.tools.background_execute.uses_completion_callback",
            AsyncMock(return_value=callback),
        ),
        patch(
            "openswe.tools.background_execute.current_backend", return_value=("thread-1", backend)
        ),
        patch(
            "openswe.tools.background_execute.execute",
            AsyncMock(side_effect=launches if callback else [{"tasks": []}, *launches]),
        ),
        patch("openswe.tools.background_execute.update_background_task_state", AsyncMock()),
        patch(
            "openswe.background_tasks.ensure_background_task_polling", AsyncMock()
        ) as ensure_cron,
        patch(
            "openswe.tools.background_execute.Topic.THREAD_BACKGROUND_WORK.invalidate", AsyncMock()
        ) as invalidate,
    ):
        result = await background_execute("make test")

    assert result == {"success": True, "task_id": "cmd-1", "status": "running"}
    assert ensure_cron.await_count == int(not callback)
    # A callback launch is tracked before it runs, so the dashboard must re-read once it does.
    assert invalidate.await_count == int(callback)


async def test_background_execute_reports_monitor_scheduling_failure() -> None:
    backend = AsyncMock()
    backend.aexecute.return_value = SimpleNamespace(exit_code=0)

    with (
        patch(
            "openswe.tools.background_execute.RunConfig.from_runtime",
            return_value=SimpleNamespace(origin="github"),
        ),
        patch(
            "openswe.tools.background_execute.uses_completion_callback",
            AsyncMock(return_value=False),
        ),
        patch("openswe.tools.background_execute.update_background_task_state", AsyncMock()),
        patch(
            "openswe.tools.background_execute.current_backend", return_value=("thread-1", backend)
        ),
        patch(
            "openswe.tools.background_execute.execute",
            AsyncMock(side_effect=[{"tasks": []}, {"task_id": "task-1", "status": "running"}]),
        ),
        patch(
            "openswe.background_tasks.ensure_background_task_polling",
            AsyncMock(side_effect=RuntimeError("invalid assistant ID")),
        ),
    ):
        result = await background_execute("make test")

    assert result == {
        "success": False,
        "task_id": "task-1",
        "status": "running",
        "error": "command started, but automatic completion monitoring could not be scheduled",
    }


@pytest.mark.parametrize(
    ("tracking_failure", "worker", "private", "unlinked_owner"),
    [
        (False, False, False, False),
        (True, False, False, False),
        (False, True, False, False),
        (False, False, True, False),
        (False, False, False, True),
    ],
)
async def test_reconcile_enqueues_one_claimed_completion(
    monkeypatch: pytest.MonkeyPatch,
    tracking_failure: bool,
    worker: bool,
    private: bool,
    unlinked_owner: bool,
) -> None:
    task = {
        "task_id": "task-1",
        "owner_thread_id": "thread-1",
        "status": "completed",
        "exit_code": 0,
        "duration_seconds": 1,
        "output_path": "/tmp/output.log",
        "notification": "pending",
        "origin": "github",
    }
    # Whoever started the command in a shared thread, so its completion can open their PR.
    requester = SimpleNamespace(id=uuid.uuid4(), github_login="requester")
    backend = AsyncMock()
    backend.aexecute.return_value = SimpleNamespace(exit_code=0)
    client = AsyncMock()
    client.threads.get.return_value = {
        "metadata": {
            "sandbox_id": "sandbox-1",
            "source": "slack",
            "source_context": {"slack_thread": {"channel_id": "C123", "thread_ts": "123.45"}},
            "running_background_tasks": ["task-1"],
            "background_task_requesters": {"task-1": str(requester.id)},
        }
    }
    if unlinked_owner:
        client.threads.get.return_value["metadata"]["owner_login"] = f"user:{uuid.uuid4()}"
    if worker or private:
        client.threads.get.return_value["metadata"].update(
            source="dashboard",
            source_context={},
            visibility="private" if private else "public",
            owner_type="user",
            owner_login="worker-owner",
        )
        if worker:
            client.threads.get.return_value["metadata"].update(
                task_id=str(uuid.uuid4()), sandbox_host_thread_id="coordinator"
            )
        monkeypatch.setattr(task_service, "langgraph_client", lambda: client)
        monkeypatch.setattr(task_service, "enforce_github_login_gate", AsyncMock())
        monkeypatch.setattr(
            task_service.ThreadMetadata,
            "owner",
            AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4(), github_login="worker-owner")),
        )
        monkeypatch.setattr(task_service, "get_profile", AsyncMock(return_value={}))
        monkeypatch.setattr(task_service, "resolve_run_email", AsyncMock(return_value=None))
        monkeypatch.setattr(threads, "enforce_github_login_gate", AsyncMock())
    else:
        monkeypatch.setattr(schemas.User, "get", AsyncMock(return_value=requester))

    with (
        patch("openswe.background_tasks._client", return_value=client),
        patch(
            "openswe.background_tasks.update_background_task_state",
            AsyncMock(
                side_effect=RuntimeError("metadata unavailable") if tracking_failure else None
            ),
        ),
        patch("openswe.background_tasks.connect_sandbox", AsyncMock(return_value=backend)),
        patch("openswe.background_tasks._list_tasks", AsyncMock(return_value=[task])),
        patch("openswe.background_tasks._claim", AsyncMock(return_value=True)),
        patch("openswe.background_tasks._mark_delivered", AsyncMock()),
        patch("openswe.background_tasks.dispatch_agent_run", AsyncMock()) as dispatch,
    ):
        result = await reconcile_background_tasks("thread-1")

    assert result == {"status": "idle", "delivered": 1, "pending": 0}
    dispatch.assert_awaited_once()
    assert dispatch.await_args is not None
    configurable = dispatch.await_args.args[2]
    source = "dashboard" if worker or private else "slack"
    assert configurable["source"] == source
    assert configurable["background_task_completion"] is True
    assert dispatch.await_args.kwargs["source"] == source
    assert dispatch.await_args.kwargs["origin"] == "github"
    if not worker and not private:
        from openswe.dispatch import prepare_durable_run
        from openswe.run_config import RunConfig

        prepared = await prepare_durable_run(
            "agent", {"configurable": configurable}, {}, source=source
        )
        resumed = RunConfig.parse(prepared["configurable"])
        assert resumed.github_login == "requester"
        assert resumed.github_linked is True
        assert resumed.user_id is None
        assert resumed.background_requester_id == requester.id
    if private:
        from openswe.credential_scope import private_owner_login
        from openswe.run_config import RunConfig

        assert (
            private_owner_login(
                RunConfig.parse(configurable), client.threads.get.return_value["metadata"]
            )
            == "worker-owner"
        )
    if worker:
        config = {"configurable": configurable}
        monkeypatch.setattr(threads, "get_config", lambda: config)
        monkeypatch.setattr(task_service, "get_config", lambda: config)
        assert await task_service.Actor.resolve({}) == task_service.Actor(
            thread_id="thread-1", login="worker-owner"
        )
    assert dispatch.await_args.kwargs["context"] == {
        "sender_id": "system:background-task",
        "surface": "automation",
        "kind": "system",
    }
    assert dispatch.await_args.kwargs["systems"] == [
        {
            "id": "system:background-task",
            "display_name": "Background task",
            "platform": "open-swe",
        }
    ]
    assert dispatch.await_args.kwargs["multitask_strategy"] == "enqueue"


async def test_reconcile_releases_claim_when_dispatch_fails() -> None:
    task = {"task_id": "task-1", "status": "completed", "notification": "pending"}
    client = AsyncMock()
    client.threads.get.return_value = {
        "metadata": {"sandbox_id": "sandbox-1", "running_background_tasks": []}
    }

    with (
        patch("openswe.background_tasks._client", return_value=client),
        patch("openswe.background_tasks.connect_sandbox", AsyncMock(return_value=AsyncMock())),
        patch("openswe.background_tasks._list_tasks", AsyncMock(return_value=[task])),
        patch("openswe.background_tasks._claim", AsyncMock(return_value=True)),
        patch("openswe.background_tasks._unclaim", AsyncMock()) as unclaim,
        patch("openswe.background_tasks._mark_delivered", AsyncMock()) as mark_delivered,
        patch(
            "openswe.background_tasks.dispatch_agent_run",
            AsyncMock(side_effect=RuntimeError("langgraph unavailable")),
        ),
    ):
        result = await reconcile_background_tasks("thread-1")

    assert result == {"status": "running", "delivered": 0, "pending": 1}
    unclaim.assert_awaited_once()
    mark_delivered.assert_not_awaited()


async def test_task_metadata_preserves_concurrent_launch() -> None:
    client = AsyncMock()
    client.threads.get.return_value = {
        "metadata": {"running_background_tasks": ["cmd-old", "cmd-concurrent"], "source": "slack"}
    }
    await update_background_task_state(client, "thread-1", finished=["cmd-old"])
    client.threads.update.assert_awaited_once_with(
        "thread-1", metadata={"running_background_tasks": ["cmd-concurrent"]}
    )


@pytest.mark.parametrize("tracking_failure", [False, True])
async def test_reconcile_uses_fresh_state_for_concurrent_launch(
    monkeypatch: pytest.MonkeyPatch, tracking_failure: bool
) -> None:
    client = AsyncMock()
    requester_id = str(uuid.uuid4())
    metadata: dict[str, object] = {
        "sandbox_id": "sandbox-1",
        "running_background_tasks": ["cmd-old"],
        "background_task_requesters": {"cmd-old": requester_id},
        "source_context": {"slack_thread": {"channel_id": "C1", "thread_ts": "1.0"}},
    }
    current = {
        **metadata,
        "running_background_tasks": ["cmd-old", "cmd-concurrent"],
        "background_task_requesters": {
            "cmd-old": requester_id,
            "cmd-concurrent": requester_id,
        },
    }
    reads: list[object] = [{"metadata": metadata}, {"metadata": current}]
    if tracking_failure:
        reads.insert(1, RuntimeError("metadata unavailable"))
    client.threads.get.side_effect = reads
    client.runs.list.return_value = []
    backend = AsyncMock()
    backend.aexecute.return_value = SimpleNamespace(exit_code=0)
    monkeypatch.setattr(background_tasks, "_client", lambda: client)
    serve_runs_from(monkeypatch, client)
    monkeypatch.setattr(background_tasks, "connect_sandbox", AsyncMock(return_value=backend))
    monkeypatch.setattr(background_tasks, "_list_tasks", AsyncMock(return_value=[]))
    set_status = AsyncMock()
    monkeypatch.setattr(slack_thinking, "set_slack_thread_status", set_status)

    await reconcile_background_tasks("thread-1")

    set_status.assert_awaited_once_with("C1", "1.0", "Waiting for background tasks…")
    assert client.threads.get.await_count == (3 if tracking_failure else 2)
    if tracking_failure:
        client.threads.update.assert_not_awaited()
    else:
        client.threads.update.assert_awaited_once_with(
            "thread-1",
            metadata={"running_background_tasks": ["cmd-concurrent"]},
        )


@pytest.mark.parametrize("slack", [False, True])
@pytest.mark.parametrize("run_active", [False, True])
async def test_reconcile_refreshes_task_state_after_completion_dispatch(
    monkeypatch: pytest.MonkeyPatch, slack: bool, run_active: bool
) -> None:
    from openswe import dispatch

    client = AsyncMock()
    stored: dict[str, object] = {
        "sandbox_id": "sandbox-1",
        "running_background_tasks": ["cmd-old"],
    }
    if slack:
        stored["source_context"] = {"slack_thread": {"channel_id": "C1", "thread_ts": "1.0"}}

    async def get(thread_id: str) -> dict[str, object]:
        return {"metadata": dict(stored)}

    async def update(thread_id: str, *, metadata: dict[str, object]) -> None:
        stored.update(metadata)

    async def create(*args: object, **kwargs: object) -> dict[str, str]:
        # Tracked until its completion run exists, so the thread never looks settled between.
        assert stored["running_background_tasks"] == ["cmd-old"]
        stored["running_background_tasks"] = ["cmd-followup"]
        return {"run_id": "run-followup"}

    client.threads.get.side_effect = get
    client.threads.update.side_effect = update
    client.runs.create.side_effect = create
    client.runs.list.return_value = [{"run_id": "run-followup"}] if run_active else []
    backend = AsyncMock()
    backend.aexecute.return_value = SimpleNamespace(exit_code=0)
    monkeypatch.setattr(background_tasks, "_client", lambda: client)
    serve_runs_from(monkeypatch, client)
    monkeypatch.setattr(dispatch, "dispatch_client", lambda: client)
    monkeypatch.setattr(background_tasks, "connect_sandbox", AsyncMock(return_value=backend))
    monkeypatch.setattr(
        background_tasks,
        "_list_tasks",
        AsyncMock(
            return_value=[{"task_id": "cmd-old", "status": "completed", "notification": "pending"}]
        ),
    )
    monkeypatch.setattr(background_tasks, "_claim", AsyncMock(return_value=True))
    monkeypatch.setattr(background_tasks, "_mark_delivered", AsyncMock())
    set_status = AsyncMock()
    monkeypatch.setattr(slack_thinking, "set_slack_thread_status", set_status)

    result = await reconcile_background_tasks("thread-1")

    assert result["delivered"] == 1
    assert stored["running_background_tasks"] == ["cmd-followup"]
    # Only an idle Slack settlement needs another snapshot after the run was created.
    assert client.threads.get.await_count == (4 if slack and not run_active else 2)
    # Untracking the delivered command leaves the follow-up's own command tracked.
    client.threads.update.assert_not_awaited()
    if slack:
        assert set_status.await_args is not None
        assert set_status.await_args.args == (
            "C1",
            "1.0",
            "Thinking..." if run_active else "Waiting for background tasks…",
        )
    else:
        set_status.assert_not_awaited()
        client.runs.list.assert_not_awaited()


async def test_monitor_deletes_crons_for_missing_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    client = AsyncMock()
    client.threads.get.side_effect = NotFoundError(
        "not found",
        response=httpx.Response(404, request=httpx.Request("GET", "http://test")),
        body=None,
    )
    delete_crons = AsyncMock()
    monkeypatch.setattr(background_tasks, "_client", lambda: client)
    serve_runs_from(monkeypatch, client)
    monkeypatch.setattr(background_tasks, "_stop_polling", delete_crons)

    assert await monitor_background_tasks("thread-1") == {"status": "missing_thread"}
    delete_crons.assert_awaited_once_with("thread-1")


async def test_monitor_stops_polling_a_this_mac_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    metadata = {"sandbox_id": "bridge:abc", "running_background_tasks": ["cmd-1"]}
    client = AsyncMock()
    client.threads.get.return_value = {"metadata": metadata}
    reset = AsyncMock(return_value={})
    connect = AsyncMock()
    delete_crons = AsyncMock()
    monkeypatch.setattr(background_tasks, "_client", lambda: client)
    serve_runs_from(monkeypatch, client)
    monkeypatch.setattr(background_tasks, "update_background_task_state", reset)
    monkeypatch.setattr(background_tasks, "refresh_slack_background_status", AsyncMock())
    monkeypatch.setattr(background_tasks, "connect_sandbox", connect)
    monkeypatch.setattr(background_tasks, "_stop_polling", delete_crons)

    assert await monitor_background_tasks("thread-1") == {"status": "missing_sandbox"}

    connect.assert_not_awaited()
    reset.assert_awaited_once_with(client, "thread-1", reset=True)
    delete_crons.assert_awaited_once_with("thread-1")


@pytest.mark.parametrize(
    ("launch_fails", "status_after_launch"),
    [(False, "running"), (False, "completed"), (True, "running")],
)
async def test_a_callback_launch_is_tracked_exactly_while_it_runs(
    launch_fails: bool, status_after_launch: str
) -> None:
    """A reconcile during launch untracks the unknown task; a fast task's callback may
    untrack it before launch returns. Either way it is tracked only while it runs."""
    tracked: set[str] = set()

    async def update(
        client: object,
        thread_id: str,
        *,
        running: Sequence[str] = (),
        finished: Sequence[str] = (),
        settled: Sequence[str] = (),
        requested_by: object = None,
    ) -> None:
        tracked.update(running)
        tracked.difference_update([*finished, *settled])

    async def launch(backend: object, action: str, **fields: object) -> dict[str, object]:
        if action == "status":
            return {"task_id": fields["task_id"], "status": status_after_launch}
        await update(None, "thread-1", finished=list(tracked))
        if launch_fails:
            raise RuntimeError("active task limit reached")
        return {"task_id": fields["task_id"], "status": "running"}

    with (
        patch(
            "openswe.tools.background_execute.RunConfig.from_runtime",
            return_value=SimpleNamespace(origin="github"),
        ),
        patch(
            "openswe.tools.background_execute.uses_completion_callback",
            AsyncMock(return_value=True),
        ),
        patch(
            "openswe.tools.background_execute.current_backend", return_value=("thread-1", object())
        ),
        patch("openswe.tools.background_execute.execute", side_effect=launch),
        patch("openswe.tools.background_execute.update_background_task_state", side_effect=update),
        patch("openswe.tools.background_execute.langgraph_client"),
    ):
        result = await background_execute("make test")

    assert result["success"] is not launch_fails
    assert bool(tracked) is (not launch_fails and status_after_launch == "running")


async def test_reattach_reconciles_tracked_tasks() -> None:
    """A reconnect, to the sandbox the thread kept or to the one MDA opened after, finds lost tasks."""
    import asyncio

    from openswe.sandboxes.lifecycle import ensure_sandbox_for_thread
    from openswe.sandboxes.state import SANDBOX_BACKENDS

    SANDBOX_BACKENDS.clear()
    sandbox = MagicMock()
    sandbox.id = "sandbox-mda"
    reconcile = AsyncMock()
    with (
        patch(
            "openswe.sandboxes.lifecycle.get_sandbox_metadata",
            AsyncMock(
                return_value={"sandbox_id": "sandbox-mda", "running_background_tasks": ["cmd-1"]}
            ),
        ),
        patch(
            "openswe.sandboxes.lifecycle._connect_existing_sandbox",
            AsyncMock(return_value=sandbox),
        ),
        patch("openswe.sandboxes.lifecycle.client.threads.update", AsyncMock()),
        patch(
            "openswe.sandboxes.lifecycle.thread_token_repositories", AsyncMock(return_value=None)
        ),
        patch.object(background_tasks, "reconcile_background_tasks", reconcile),
    ):
        await ensure_sandbox_for_thread("thread-1")
        await asyncio.sleep(0)

    reconcile.assert_awaited_once_with("thread-1")
    SANDBOX_BACKENDS.clear()


async def test_background_tools_reconnect_on_a_replica_without_a_binding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = importlib.import_module("openswe.tools.background_execute")
    backend = LocalShellBackend(root_dir=str(tmp_path), inherit_env=True)
    monkeypatch.setattr(
        module.RunConfig, "from_runtime", lambda: SimpleNamespace(thread_id="thread-mda")
    )
    monkeypatch.setattr(
        state,
        "get_sandbox_metadata",
        AsyncMock(return_value={"sandbox_id": "mda-sandbox", "sandbox_owner": "mda"}),
    )

    async def connect(sandbox_id: str) -> LocalShellBackend:
        assert sandbox_id == "mda-sandbox"
        return backend

    monkeypatch.setattr("openswe.sandboxes.connect.connect_sandbox", connect)
    monkeypatch.setattr(state, "SANDBOX_BACKENDS", {})

    thread_id, proxy = current_backend()
    result = await proxy.aexecute("printf reconnected")

    assert thread_id == "thread-mda"
    assert result.exit_code == 0
    assert result.output == "reconnected"


async def test_background_execute_rejects_a_thread_without_sandbox_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = importlib.import_module("openswe.tools.background_execute")
    monkeypatch.setattr(
        module.RunConfig, "from_runtime", lambda: SimpleNamespace(thread_id="unprepared")
    )
    monkeypatch.setattr(module, "uses_completion_callback", AsyncMock(return_value=False))
    monkeypatch.setattr(state, "get_sandbox_metadata", AsyncMock(return_value={}))
    connect = AsyncMock(side_effect=AssertionError("connected without a sandbox id"))
    monkeypatch.setattr("openswe.sandboxes.connect.connect_sandbox", connect)
    state.SANDBOX_BACKENDS.clear()

    result = await background_execute("echo hello")

    assert result["success"] is False
    assert "Missing sandbox_id in thread metadata for unprepared" in result["error"]
    connect.assert_not_awaited()


@pytest.mark.parametrize("cancelled", [True, False])
async def test_a_cancelled_workers_completions_are_dropped_not_run(
    monkeypatch: pytest.MonkeyPatch, cancelled: bool
) -> None:
    """A cancelled worker refuses runs: delivering would fail every poll, for good."""
    task = {"task_id": "task-1", "status": "completed", "notification": "pending"}
    client = AsyncMock()
    client.threads.get.return_value = {
        "metadata": {"sandbox_id": "sandbox-1", "running_background_tasks": ["task-1"]}
    }
    delegation = SimpleNamespace(cancelled=cancelled)
    monkeypatch.setattr(background_tasks.TaskDelegation, "get", AsyncMock(return_value=delegation))

    with (
        patch("openswe.background_tasks._client", return_value=client),
        patch("openswe.background_tasks.connect_sandbox", AsyncMock(return_value=AsyncMock())),
        patch("openswe.background_tasks._list_tasks", AsyncMock(return_value=[task])),
        patch("openswe.background_tasks._claim", AsyncMock(return_value=True)),
        patch("openswe.background_tasks._mark_delivered", AsyncMock()) as mark_delivered,
        patch("openswe.background_tasks.completion_configurable", AsyncMock(return_value={})),
        patch("openswe.background_tasks.dispatch_agent_run", AsyncMock()) as dispatch,
        patch("openswe.background_tasks.update_background_task_state", AsyncMock()) as track,
        patch("openswe.background_tasks.refresh_slack_background_status", AsyncMock()),
    ):
        result = await reconcile_background_tasks("worker-1")

    # Settled either way, so the polling cron deletes itself on its next tick.
    assert result == {"status": "idle", "delivered": 0 if cancelled else 1, "pending": 0}
    assert dispatch.await_count == (0 if cancelled else 1)
    mark_delivered.assert_awaited_once()
    track.assert_awaited_with(client, "worker-1", settled=["task-1"])


async def test_no_worker_lookup_while_nothing_is_owed(monkeypatch: pytest.MonkeyPatch) -> None:
    client = AsyncMock()
    client.threads.get.return_value = {
        "metadata": {"sandbox_id": "sandbox-1", "running_background_tasks": ["task-1"]}
    }
    lookup = AsyncMock()
    monkeypatch.setattr(background_tasks.TaskDelegation, "get", lookup)
    running = {"task_id": "task-1", "status": "running"}

    with (
        patch("openswe.background_tasks._client", return_value=client),
        patch("openswe.background_tasks.connect_sandbox", AsyncMock(return_value=AsyncMock())),
        patch("openswe.background_tasks._list_tasks", AsyncMock(return_value=[running])),
        patch("openswe.background_tasks.refresh_slack_background_status", AsyncMock()),
    ):
        await reconcile_background_tasks("worker-1")

    lookup.assert_not_awaited()
