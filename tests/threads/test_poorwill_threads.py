"""A dashboard thread a person opted into poorwill for runs on the poorwill deployment, and stays."""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid7

import httpx
import httpx2
import pytest

from openswe import completion
from openswe.dashboard import user_preferences
from openswe.dashboard.langsmith_login import LANGSMITH_ORG_DISCOVERY
from openswe.dashboard.user_preferences import UserPreferencesUpdate
from openswe.jobs import kinds
from openswe.proactivity import heartbeat
from openswe.proactivity.proactivity_engine import ProactivityEngine
from openswe.slack.routed_work import Handoff, HandoffReport, RoutedWork
from openswe.threads import index, router, runs, runtimes
from openswe.threads.index import MDA_DEPLOYMENT_KEY, MDA_TENANT_KEY, POORWILL
from openswe.threads.store import THREADS, for_mda
from openswe.users import User, UserPreferencesPatch

pytestmark = pytest.mark.usefixtures("registry_db")

AGENT_SERVER = "agent-server.test"
POORWILL_HOST = "poorwill.test"
_TENANT = "x-mda-tenant-id"
# The runs each deployment lists for a thread, by (host, thread id).
_RUNS: dict[tuple[str, str], list[dict[str, object]]] = {}
# What each ended run left, as joining it answers, by (thread id, run id).
_OUTPUTS: dict[tuple[str, str], dict[str, object]] = {}
# Each thread's messages, oldest first, by thread id.
_MESSAGES: dict[str, list[dict[str, object]]] = {}
# Poorwill's state holds the newest messages only.
_WINDOW = 2


@pytest.fixture
def deployments(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
    """Both MDA deployments, answering every call; each call as (host, method, path)."""
    monkeypatch.setenv("REMOTE_RUNTIME_TOKEN_SECRET", "test-signing-key-0123456789abcdef")
    monkeypatch.setenv("MDA_RUNTIME_URL", f"https://{AGENT_SERVER}")
    monkeypatch.setenv("MDA_POORWILL_RUNTIME_URL", f"https://{POORWILL_HOST}")
    monkeypatch.setattr(runtimes, "RUNTIMES", runtimes.Runtimes())
    for module in (router, runs, completion):
        if hasattr(module, "RUNTIMES"):
            monkeypatch.setattr(module, "RUNTIMES", runtimes.RUNTIMES)
    from openswe.threads import store

    monkeypatch.setattr(store, "RUNTIMES", runtimes.RUNTIMES)
    calls: list[tuple[str, str, str]] = []
    _RUNS.clear()
    _MESSAGES.clear()
    _OUTPUTS.clear()

    def answer(request: httpx.Request | httpx2.Request) -> dict[str, object]:
        calls.append((request.url.host, request.method, request.url.path))
        if request.url.path == "/info":
            if request.url.host == POORWILL_HOST:
                return {"version": "0.1.0", "host": {"kind": "sandbox"}}
            return {"version": "0.1.0"}
        if request.method == "POST" and request.url.path == "/threads":
            body = json.loads(request.content or b"{}")
            metadata = dict(body.get("metadata", {}))
            # MDA scopes a thread its trusted backend names a tenant for; poorwill ignores it.
            if request.url.host == AGENT_SERVER and (tenant := request.headers.get(_TENANT)):
                metadata["ls_mda_tenant_id"] = tenant
            return {"thread_id": body.get("thread_id"), "metadata": metadata}
        if request.url.path.endswith("/join"):
            _, _, thread_id, _, run_id, _ = request.url.path.split("/")
            return _OUTPUTS.get((thread_id, run_id), {})
        if request.url.path.endswith("/runs"):
            thread_id = request.url.path.split("/")[2]
            return _RUNS.get((request.url.host, thread_id), [])  # type: ignore[return-value]
        if request.url.path.endswith("/state"):
            messages = _MESSAGES.get(request.url.path.split("/")[2], [])
            if request.url.host != POORWILL_HOST:
                return {"values": {"messages": messages}}
            window = {"has_more": len(messages) > _WINDOW}
            return {"values": {"messages": messages[-_WINDOW:], "messages_window": window}}
        if request.url.host == POORWILL_HOST and request.url.path.endswith("/messages"):
            # Oldest first from after, a page of limit, and the cursor of the next.
            messages = _MESSAGES.get(request.url.path.split("/")[2], [])
            start = int(request.url.params.get("after") or 0)
            end = start + int(request.url.params["limit"])
            items = [{"seq": seq, "message": m} for seq, m in enumerate(messages)][start:end]
            return {"items": items, "next": str(end) if end < len(messages) else None}
        return {}

    def httpx2_transport(*_args: object, **_kwargs: object) -> httpx2.MockTransport:
        return httpx2.MockTransport(lambda request: httpx2.Response(200, json=answer(request)))

    def httpx_transport(*_args: object, **_kwargs: object) -> httpx.MockTransport:
        return httpx.MockTransport(lambda request: httpx.Response(200, json=answer(request)))

    monkeypatch.setattr(runtimes, "pooled_transport", httpx2_transport)
    monkeypatch.setattr(runtimes, "pooled_httpx_transport", httpx_transport)
    return calls


def _hosts(calls: list[tuple[str, str, str]], keep: Callable[[str], bool]) -> set[str]:
    return {host for host, _, path in calls if keep(path)}


async def test_a_thread_made_on_poorwill_is_written_and_read_there(
    deployments: list[tuple[str, str, str]],
) -> None:
    pinned = await THREADS.create(
        "t-poorwill", title="On poorwill", metadata={}, poorwill=True, if_exists="raise"
    )
    assert pinned.metadata.get(MDA_DEPLOYMENT_KEY) == POORWILL
    other = await THREADS.create(
        "t-agent-server", title="On the Agent Server", metadata={}, if_exists="raise"
    )
    assert MDA_DEPLOYMENT_KEY not in other.metadata
    assert _hosts(deployments, lambda path: path == "/threads") == {POORWILL_HOST, AGENT_SERVER}

    deployments.clear()
    await (await runtimes.RUNTIMES.mda_of("t-poorwill")).latest_run("t-poorwill")
    await runtimes.RUNTIMES.runs_on(pinned.runtime, pinned.metadata).latest_run("t-poorwill")
    assert _hosts(deployments, lambda path: path.startswith("/threads/")) == {POORWILL_HOST}

    deployments.clear()
    await (await runtimes.RUNTIMES.mda_of("t-agent-server")).latest_run("t-agent-server")
    assert _hosts(deployments, lambda path: path.startswith("/threads/")) == {AGENT_SERVER}


async def test_a_thread_stays_on_its_deployment_whatever_an_update_or_its_creator_sends(
    deployments: list[tuple[str, str, str]],
) -> None:
    await THREADS.create(
        "t-poorwill", title="On poorwill", metadata={}, poorwill=True, if_exists="raise"
    )
    await THREADS.update("t-poorwill", {MDA_DEPLOYMENT_KEY: "elsewhere", "title": "Renamed"})
    kept = await index.get("t-poorwill", fresh=True)
    assert kept is not None
    assert kept.metadata[MDA_DEPLOYMENT_KEY] == POORWILL
    assert kept.metadata["title"] == "Renamed"

    # Only the backend's own code puts a thread on poorwill, not the metadata it was sent.
    asked = await THREADS.create(
        "t-asked", title="Asked", metadata={MDA_DEPLOYMENT_KEY: POORWILL}, if_exists="raise"
    )
    assert MDA_DEPLOYMENT_KEY not in asked.metadata
    # MDA's copy of the metadata never carries it.
    assert MDA_DEPLOYMENT_KEY not in for_mda(kept.metadata)


async def test_a_poorwill_thread_has_no_tenant_and_is_written_with_the_backend_key(
    deployments: list[tuple[str, str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MDA_TENANT_SCOPED_THREADS", "true")
    monkeypatch.setenv("MDA_SERVICE_SECRET", "ingress-secret")
    monkeypatch.setenv("MDA_WORKSPACE_ID", "workspace-1")

    made = await THREADS.create(
        "t-poorwill",
        title="On poorwill",
        metadata={MDA_TENANT_KEY: "workspace-1"},
        poorwill=True,
        if_exists="raise",
    )

    assert MDA_TENANT_KEY not in made.metadata
    assert ("poorwill.test", "POST", "/threads") in deployments
    poorwill = runtimes.RUNTIMES.poorwill_runtime
    assert poorwill is not None
    write = await poorwill.backend_write("t-poorwill")
    assert dict(write.headers) == {}


@pytest.mark.usefixtures("user_records")
async def test_a_new_dashboard_thread_goes_on_poorwill_only_for_who_turned_it_on(
    deployments: list[tuple[str, str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not await runtimes.RUNTIMES.puts_on_poorwill("alice")
    saved = await user_preferences.set_user_preferences(
        "alice", UserPreferencesUpdate(default_visibility="private", poorwill_runtime=True)
    )
    assert saved["poorwill_runtime"] is True
    assert await runtimes.RUNTIMES.puts_on_poorwill("alice")
    assert not await runtimes.RUNTIMES.puts_on_poorwill("bob")

    # Changing another preference keeps it.
    kept = await user_preferences.set_user_preferences(
        "alice", UserPreferencesUpdate(default_visibility="public")
    )
    assert kept["poorwill_runtime"] is True

    # Without a poorwill deployment, it has no effect.
    monkeypatch.delenv("MDA_POORWILL_RUNTIME_URL")
    assert not await runtimes.RUNTIMES.puts_on_poorwill("alice")


@pytest.mark.usefixtures("user_records")
async def test_check_ins_keep_one_hidden_thread_for_someone_on_poorwill(
    deployments: list[tuple[str, str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MDA_TENANT_SCOPED_THREADS", "true")
    monkeypatch.setenv("MDA_SERVICE_SECRET", "ingress-secret")
    monkeypatch.setenv("MDA_WORKSPACE_ID", "workspace-1")
    await user_preferences.set_user_preferences(
        "alice", UserPreferencesUpdate(default_visibility="private", poorwill_runtime=True)
    )
    user = User(id=uuid7(), preferences={"experimental_proactivity": True})
    dispatched: list[str] = []

    async def workspace() -> tuple[str, str]:
        return "org-1", "workspace-1"

    async def dispatch(thread_id: str, *_args: object, **_kwargs: object) -> dict[str, str]:
        dispatched.append(thread_id)
        return {"run_id": f"run-{len(dispatched)}"}

    async def no_token(_login: str) -> None:
        return None

    async def configurable(*_args: object, **_kwargs: object) -> dict[str, object]:
        return {}

    async def merge(self: User, patch: UserPreferencesPatch) -> None:
        self.preferences = {**self.preferences, **patch.model_dump(exclude_none=True)}

    monkeypatch.setattr(LANGSMITH_ORG_DISCOVERY, "resolve", workspace)
    for module in (runs, heartbeat):
        monkeypatch.setattr(module, "dispatch_agent_run", dispatch)
    monkeypatch.setattr(runs, "_ensure_dashboard_github_token", no_token)
    monkeypatch.setattr(runs, "_build_dashboard_configurable", configurable)
    monkeypatch.setattr(User, "merge_preferences", merge)
    engine = ProactivityEngine(user, "alice")

    async def check_in(at: datetime) -> str:
        thread = await engine.own_thread(
            user.typed_preferences.proactive_thread_id or "", unlisted=True
        )
        return await heartbeat.ProactiveHeartbeat(engine, at)._check_in("Check in", thread)

    now = datetime(2026, 12, 14, 10, tzinfo=UTC)
    assert await check_in(now) == "started"
    first = user.typed_preferences.proactive_thread_id
    assert first is not None
    assert await check_in(now + timedelta(hours=1)) == "checking_in"
    assert user.typed_preferences.proactive_thread_id == first
    assert dispatched == [first, first]
    hidden = await index.get(first, fresh=True)
    assert hidden is not None and MDA_DEPLOYMENT_KEY not in hidden.metadata


async def test_a_handoff_to_a_poorwill_thread_reports_back_once_its_run_ends(
    deployments: list[tuple[str, str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Poorwill sends no completion webhook: the status job completes each ended run, with
    what that run left, even after a newer run changed the thread."""
    delivered: dict[str, str] = {}

    async def deliver(report: HandoffReport, origin: str) -> None:
        delivered[report.ended.run_id] = report.result

    monkeypatch.setattr(HandoffReport, "deliver", deliver)
    await THREADS.create("t-origin", title="Origin", metadata={}, if_exists="raise")
    started = (datetime.now(UTC) - timedelta(minutes=3)).isoformat()
    ended = datetime.now(UTC).isoformat()
    runs = [
        {"run_id": "run-3", "status": "running", "created_at": ended, "metadata": {}},
        {"run_id": "run-2", "status": "error", "created_at": started, "updated_at": ended},
        {"run_id": "run-1", "status": "success", "created_at": started, "updated_at": ended},
    ]
    for thread_id, poorwill in (("t-handed", True), ("t-agent-server", False)):
        await THREADS.create(
            thread_id, title="Handed", metadata={}, poorwill=poorwill, if_exists="raise"
        )
        for run_id in ("run-1", "run-2"):
            await RoutedWork(thread_id).owe(Handoff(origin="t-origin", run_id=run_id))
        await index.set_status(thread_id, "busy")
        _RUNS[(POORWILL_HOST if poorwill else AGENT_SERVER, thread_id)] = (
            [{**run, "status": "running"} for run in runs] if poorwill else runs
        )
    _OUTPUTS[("t-handed", "run-1")] = {
        "messages": [{"type": "ai", "content": "The flake is a race in the cache test."}]
    }
    _OUTPUTS[("t-handed", "run-2")] = {
        "__error__": {"error": "QuotaExceeded", "message": "The sandbox quota is full."}
    }

    # The runs end as the job's reconcile marks the thread idle.
    async def reconcile() -> int:
        _RUNS[(POORWILL_HOST, "t-handed")] = runs
        await index.set_status("t-handed", "idle")
        return 1

    monkeypatch.setattr(kinds, "reconcile_busy_threads", reconcile)
    monkeypatch.setattr(kinds, "fail_stalled_runs", AsyncMock(return_value=0))
    await kinds._thread_status_reconcile(SimpleNamespace(id=uuid7()))
    assert "The flake is a race in the cache test." in delivered["run-1"]
    assert "The sandbox quota is full." in delivered["run-2"]
    handed = await index.get("t-handed", fresh=True)
    assert handed is not None
    assert Handoff.owed_by(handed.metadata) == []
    # The Agent Server sends its webhook, which completes its runs.
    kept = await index.get("t-agent-server", fresh=True)
    assert kept is not None
    assert len(Handoff.owed_by(kept.metadata)) == 2

    # Each run is completed once.
    await index.set_status("t-handed", "busy")
    busy = await index.busy_since(datetime.now(UTC))
    assert "t-handed" in {thread.thread_id for thread in busy}
    assert await completion.complete_unannounced_runs(busy) == 0


async def test_a_poorwill_thread_is_read_whole_beyond_the_newest_messages_its_state_holds(
    deployments: list[tuple[str, str, str]],
) -> None:
    """Sharing a thread or continuing it privately copies every message, on every runtime."""
    messages = [{"type": "human", "content": f"message {n}"} for n in range(250)]
    for thread_id, poorwill in (("t-poorwill", True), ("t-agent-server", False)):
        thread = await THREADS.create(
            thread_id, title="Long", metadata={}, poorwill=poorwill, if_exists="raise"
        )
        _MESSAGES[thread_id] = messages
        assert await THREADS.transcript_of(thread) == messages
