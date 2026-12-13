"""Machine principals on the one command endpoint the dashboard also uses."""

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid7

import pytest
from fastapi import HTTPException

from openswe.dashboard.langsmith_api_keys import LangSmithApiKey
from openswe.dispatch import TURN_ATTRIBUTION_FIELDS
from openswe.tasks import activity
from openswe.tasks.routes import api_thread_workers
from openswe.threads import index, runs, runtimes
from openswe.threads.index import ThreadStatus
from openswe.threads.machine_reads import machine_thread, machine_threads
from openswe.threads.principals import STARTED_BY_ID, Principal
from openswe.threads.runtimes import RUNTIMES, ChannelWrite, MdaRun, MdaRuntime, RunStatus
from openswe.threads.start_request import StartRequest
from tests.support.models import TestModels


class _FakeThreads:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> None:
        self.created.append(kwargs)

    async def get(self, thread_id: str) -> dict[str, Any]:
        record = next(item for item in self.created if item["thread_id"] == thread_id)
        return {"thread_id": thread_id, "status": "idle", "metadata": record["metadata"]}


class _FakeRuns:
    async def list(self, thread_id: str, **kwargs: object) -> list[dict[str, object]]:
        return []


class _FakeClient:
    def __init__(self) -> None:
        self.threads = _FakeThreads()
        self.runs = _FakeRuns()


def _command(prompt: str, **configurable: Any) -> dict[str, Any]:
    return {
        "id": 1,
        "method": "run.start",
        "params": {
            "input": {"messages": [{"type": "human", "content": prompt}]},
            "config": {"configurable": configurable},
        },
    }


@pytest.fixture
async def machine(monkeypatch: pytest.MonkeyPatch, registry_db: None) -> _FakeClient:
    client = _FakeClient()
    monkeypatch.setattr(runs, "langgraph_client", lambda: client)

    async def fake_repo_access(full_name: str) -> str:
        return "app-token"

    monkeypatch.setattr(runs, "require_repo_access_for_system", fake_repo_access)
    return client


def _bot_caller(workspace_id: str = "ws") -> Principal:
    key = LangSmithApiKey(
        kind="service",
        fingerprint="0123456789abcdef",
        organization_id="org",
        workspace_id=workspace_id,
        audit_id="langsmith:key-1",
    )
    return Principal.of_bot(key)


async def test_the_bot_starts_a_system_thread_with_no_person_on_it(machine: _FakeClient) -> None:
    principal = _bot_caller()
    tags = {"eval_job": "job-1", "eval_trial": "trial-1", "eval_task": "task-1"}
    reserved = dict.fromkeys(
        TURN_ATTRIBUTION_FIELDS
        | {
            "queued_by",
            "agent_model_id",
            "prepare_run_id",
            "visibility",
            "owner_type",
            "owner_login",
            "owner_user_id",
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
        },
        "spoofed",
    )
    command = _command("Upgrade the linter", thread_type="system", repo="acme/api")
    command["params"]["metadata"] = {
        **tags,
        **reserved,
        "origin": "spoofed",
        "invocation_id": "spoofed",
        "invocation_started_at": "2099-01-01T00:00:00Z",
    }
    request = StartRequest.of_command(command["params"])
    started = datetime.now(UTC)

    enriched = await runs._enrich_system_run_start_command(
        "thread-1",
        principal,
        command,
        metadata={},
        creating=True,
    )

    metadata = machine.threads.created[0]["metadata"]
    assert metadata["source"] == "api"
    assert metadata["owner_type"] == "system"
    assert metadata["visibility"] == "public"
    assert metadata["created_by"] == "bot"
    assert metadata["started_by_name"] == "Robin bot"
    assert metadata["started_by_id"] == "bot:ws"
    assert (metadata["repo_owner"], metadata["repo_name"]) == ("acme", "api")
    assert "owner_login" not in metadata

    configurable = enriched["params"]["config"]["configurable"]
    assert configurable["source"] == "api"
    assert configurable["repo"] == {"owner": "acme", "name": "api"}
    assert configurable["invocation_id"]
    assert configurable["origin"] == "api"
    built = request.built_from(enriched)
    run_metadata = built.metadata
    assert run_metadata["invocation_started_at"] == configurable["invocation_started_at"]
    invocation_started_at = datetime.fromisoformat(configurable["invocation_started_at"])
    assert invocation_started_at.tzinfo is not None
    assert started <= invocation_started_at <= datetime.now(UTC)
    assert MdaRuntime.run_body("thread-1", built, write=ChannelWrite())["metadata"] == run_metadata
    assert run_metadata.items() >= tags.items()
    assert not reserved.keys() & run_metadata.keys()
    assert run_metadata["origin"] == "api"
    assert run_metadata["invocation_id"] == configurable["invocation_id"]
    assert run_metadata["invocation_id"] != "spoofed"
    assert "github_login" not in configurable
    assert "user_email" not in configurable
    assert "admin_thread" not in configurable
    assert "agent_model_id" not in configurable


async def test_a_machine_run_uses_the_model_its_client_names(machine: _FakeClient) -> None:
    enriched = await runs._enrich_system_run_start_command(
        "thread-model",
        _bot_caller(),
        _command(
            "Upgrade the linter",
            thread_type="system",
            agent_model_id=TestModels.PERFORMANCE,
            agent_effort="medium",
        ),
        metadata={},
        creating=True,
    )

    configurable = enriched["params"]["config"]["configurable"]
    assert configurable["agent_model_id"] == TestModels.PERFORMANCE
    assert configurable["agent_effort"] == "medium"
    assert configurable["model_selection"] == "explicit"
    assert configurable["model_selection_changed"] is True


@pytest.mark.parametrize(
    "choice",
    [
        {"agent_model_id": TestModels.PERFORMANCE},
        {"agent_model_id": TestModels.PERFORMANCE, "agent_effort": "turbo"},
        {"agent_model_id": "acme:unknown-model", "agent_effort": "medium"},
        {"agent_effort": "medium"},
    ],
)
async def test_a_machine_run_refuses_a_model_it_cannot_run(
    machine: _FakeClient, choice: dict[str, str]
) -> None:
    with pytest.raises(HTTPException) as refused:
        await runs._enrich_system_run_start_command(
            "thread-bad-model",
            _bot_caller(),
            _command("Upgrade the linter", thread_type="system", **choice),
            metadata={},
            creating=True,
        )

    assert refused.value.status_code == 422
    assert machine.threads.created == []


async def test_a_machine_run_keeps_the_message_id_its_client_minted(machine: _FakeClient) -> None:
    command = _command("Upgrade the linter", thread_type="system", repo="acme/api")
    command["params"]["input"]["messages"][-1]["id"] = "prompt-1"

    enriched = await runs._enrich_system_run_start_command(
        "thread-ids", _bot_caller(), command, metadata={}, creating=True
    )

    assert enriched["params"]["input"]["messages"][-1]["id"] == "prompt-1"


async def test_a_machine_run_drops_a_message_id_the_thread_already_holds(
    machine: _FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    principal = _bot_caller()

    class _State:
        async def state(
            self, thread_id: str, *, select: list[str] | None = None
        ) -> dict[str, object]:
            return {"values": {"messages": [{"id": "prompt-1", "type": "human", "content": "x"}]}}

    monkeypatch.setattr(runs, "THREADS", _State())
    command = _command("Upgrade the linter", thread_type="system")
    command["params"]["input"]["messages"][-1]["id"] = "prompt-1"

    enriched = await runs._enrich_system_run_start_command(
        "thread-ids",
        principal,
        command,
        metadata={STARTED_BY_ID: principal.started_by_id, "repo_owner": "acme", "repo_name": "api"},
    )

    assert "id" not in enriched["params"]["input"]["messages"][-1]


async def test_the_bot_can_use_another_repository_the_app_can_reach(machine: _FakeClient) -> None:
    principal = _bot_caller()

    await runs._enrich_system_run_start_command(
        "thread-3",
        principal,
        _command("Upgrade the linter", thread_type="system", repo="acme/oss"),
        metadata={},
        creating=True,
    )

    assert machine.threads.created[0]["metadata"]["repo_name"] == "oss"


@pytest.mark.parametrize("requested", ["workspace", "private"])
async def test_a_machine_cannot_start_a_person_thread(machine: _FakeClient, requested: str) -> None:
    principal = _bot_caller()

    with pytest.raises(HTTPException) as refused:
        await runs._enrich_system_run_start_command(
            "thread-4",
            principal,
            _command("Upgrade the linter", thread_type=requested),
            metadata={},
            creating=True,
        )

    assert refused.value.status_code == 403
    assert machine.threads.created == []


async def test_the_thread_kind_has_to_be_named(machine: _FakeClient) -> None:
    principal = _bot_caller()

    with pytest.raises(HTTPException) as refused:
        await runs._enrich_system_run_start_command(
            "thread-5",
            principal,
            _command("Upgrade the linter"),
            metadata={},
            creating=True,
        )

    assert refused.value.status_code == 422


def test_only_an_admin_may_ask_for_a_system_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONFIGURED_ADMINS", "admin")

    Principal.of_login("admin").authorize("system")
    Principal.of_login("intern").authorize("workspace")
    Principal.of_login("intern").authorize("private")

    with pytest.raises(HTTPException) as refused:
        Principal.of_login("intern").authorize("system")
    assert refused.value.status_code == 403


async def _machine_started_thread(principal: Principal, status: ThreadStatus) -> str:
    thread_id = str(uuid7())
    await index.create(
        thread_id,
        runtime="mda",
        status=status,
        metadata={
            "source": "api",
            STARTED_BY_ID: principal.started_by_id,
            "latest_run_status": "pending",
        },
    )
    return thread_id


def _latest_run(monkeypatch: pytest.MonkeyPatch, status: RunStatus) -> AsyncMock:
    monkeypatch.setenv("MDA_RUNTIME_URL", "http://127.0.0.1:2025")
    monkeypatch.setenv("REMOTE_RUNTIME_TOKEN_SECRET", "test-runtime-secret")
    latest = AsyncMock(
        return_value=MdaRun(run_id="run-1", status=status, created_at=datetime.now(UTC))
    )
    monkeypatch.setattr(runtimes._MdaThreads, "latest_run", latest)
    return latest


async def test_a_machine_reads_back_only_what_it_started(
    machine: _FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(type(RUNTIMES.local), "indexed", AsyncMock(return_value=None))
    mine = _bot_caller()
    theirs = _bot_caller("other-ws")
    thread_id = await _machine_started_thread(mine, "busy")

    assert (await machine_thread(thread_id, mine))["thread_id"] == thread_id
    for reader, read_id in ((theirs, thread_id), (mine, str(uuid7()))):
        with pytest.raises(HTTPException) as refused:
            await machine_thread(read_id, reader)
        assert refused.value.status_code == 404


async def test_a_machine_lists_only_the_threads_it_started(machine: _FakeClient) -> None:
    mine = _bot_caller()
    theirs = _bot_caller("other-ws")
    started = await _machine_started_thread(mine, "idle")
    await _machine_started_thread(theirs, "idle")

    assert [view["thread_id"] for view in await machine_threads(mine)] == [started]


@pytest.mark.parametrize(
    ("run_status", "status"),
    [("success", "finished"), ("error", "error"), ("interrupted", "interrupted")],
)
async def test_a_machine_reads_how_its_run_ended_though_no_one_opened_the_thread(
    machine: _FakeClient, monkeypatch: pytest.MonkeyPatch, run_status: RunStatus, status: str
) -> None:
    # The run-complete webhook set the index idle but left the send's ``pending`` behind.
    principal = _bot_caller()
    thread_id = await _machine_started_thread(principal, "idle")
    _latest_run(monkeypatch, run_status)

    assert (await machine_thread(thread_id, principal))["status"] == status


async def test_a_machine_reads_how_a_run_no_send_recorded_ended(
    machine: _FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A background command's continuation starts without a send, so the index keeps the
    # earlier run's outcome.
    principal = _bot_caller()
    thread_id = await _machine_started_thread(principal, "idle")
    await index.update(thread_id, {"latest_run_id": "run-0", "latest_run_status": "success"})
    _latest_run(monkeypatch, "error")

    assert (await machine_thread(thread_id, principal))["status"] == "error"


async def test_a_machine_reads_a_busy_thread_as_running_without_asking_its_runtime(
    machine: _FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    principal = _bot_caller()
    thread_id = await _machine_started_thread(principal, "busy")
    latest = _latest_run(monkeypatch, "success")

    assert (await machine_thread(thread_id, principal))["status"] == "running"
    latest.assert_not_awaited()


async def test_a_machine_reads_the_workers_of_only_the_thread_it_started(
    machine: _FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = _bot_caller()
    theirs = _bot_caller("other-ws")
    thread_id = str(uuid7())
    await index.create(
        thread_id, runtime="mda", metadata={"source": "api", STARTED_BY_ID: mine.started_by_id}
    )
    monkeypatch.setattr(activity, "langgraph_client", lambda: machine)

    assert (await api_thread_workers(thread_id, mine)).settled
    with pytest.raises(HTTPException) as refused:
        await api_thread_workers(thread_id, theirs)
    assert refused.value.status_code == 404

    # A background command's completion wakes the thread, so the CLI keeps serving until then.
    await index.update(thread_id, {"running_background_tasks": ["cmd-1"]})
    assert not (await api_thread_workers(thread_id, mine)).settled
    await index.update(thread_id, {"running_background_tasks": []})
    assert (await api_thread_workers(thread_id, mine)).settled


async def test_external_sandbox_requires_bot_and_enforces_unique_binding(
    machine: _FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx2

    from openswe.sandboxes.providers.langsmith_api import SandboxAPI

    sandboxes: dict[str, dict[str, object]] = {
        "robin-stopped": {"name": "robin-stopped"},
        "tb-task-1": {"name": "tb-task-1", "labels": {"robin.external": "true"}},
    }

    async def fake_request(
        self: SandboxAPI, method: str, path: str, *, json: object = None, timeout: float = 10.0
    ) -> httpx2.Response:
        name = path.removeprefix("/boxes/")
        req = httpx2.Request(method, f"{self.endpoint}{path}")
        if name not in sandboxes:
            resp = httpx2.Response(404, request=req, json={"detail": "not found"})
            self.raise_for_status(resp)
        return httpx2.Response(200, request=req, json=sandboxes[name])

    monkeypatch.setattr(SandboxAPI, "request", fake_request)
    with pytest.raises(HTTPException) as missing_refused:
        await runs._enrich_system_run_start_command(
            str(uuid7()),
            _bot_caller(),
            _command("Solve task", thread_type="system", sandbox_id="missing-box"),
            metadata={},
            creating=True,
        )
    assert missing_refused.value.status_code == 404

    with pytest.raises(HTTPException) as unlabeled_refused:
        await runs._enrich_system_run_start_command(
            str(uuid7()),
            _bot_caller(),
            _command("Solve task", thread_type="system", sandbox_id="robin-stopped"),
            metadata={},
            creating=True,
        )
    assert unlabeled_refused.value.status_code == 403

    thread_id = str(uuid7())
    await runs._enrich_system_run_start_command(
        thread_id,
        _bot_caller(),
        _command("Solve task", thread_type="system", sandbox_id="tb-task-1", work_dir="/app"),
        metadata={},
        creating=True,
    )
    created = machine.threads.created[-1]["metadata"]
    assert created["sandbox_id"] == "tb-task-1"
    assert created["sandbox_owner"] == "external"
    assert created["sandbox_work_dir"] == "/app"
    assert created["repo_explicitly_none"] is True

    await index.create(thread_id, runtime="mda", metadata=created)
    same = await index.create(thread_id, runtime="mda", metadata=created, if_exists="do_nothing")
    assert same.thread_id == thread_id

    with pytest.raises(HTTPException) as duplicate_refused:
        await runs._enrich_system_run_start_command(
            str(uuid7()),
            _bot_caller(),
            _command("Solve again", thread_type="system", sandbox_id="tb-task-1"),
            metadata={},
            creating=True,
        )
    assert duplicate_refused.value.status_code == 409
    with pytest.raises(index.SandboxAlreadyBoundError):
        await index.create(
            str(uuid7()),
            runtime="mda",
            metadata={"sandbox_id": "tb-task-1", "sandbox_owner": "external"},
        )
