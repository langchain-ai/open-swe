"""The backend reads MDA as LangSmith Studio does, and writes only as itself."""

import asyncio
import json
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import httpx2
import pytest
from httpcore._async import http11 as httpx_http11
from httpcore2._async import http11
from pydantic import JsonValue

from openswe.agent_api.client import MDA_GRAPH_METADATA_KEY, MDA_WORKER_GRAPH_ID
from openswe.agent_api.connections import TENANT_RUN_KEY
from openswe.dashboard.langsmith_login import LANGSMITH_ORG_DISCOVERY
from openswe.dispatch import CHANNEL_METADATA_KEY
from openswe.threads import runtimes
from openswe.threads.index import MDA_TENANT_KEY
from openswe.threads.store import for_mda
from openswe.utils.http_pool import close_pool


@pytest.fixture
def mda(monkeypatch: pytest.MonkeyPatch) -> runtimes.MdaRuntime:
    monkeypatch.setenv("MDA_RUNTIME_API_KEY", "lsv2_test")
    return runtimes.MdaRuntime("http://mda.test", sandbox=False)


async def test_reads_say_studio_and_writes_do_not(mda: runtimes.MdaRuntime) -> None:
    assert mda.read_http.headers["x-auth-scheme"] == "langsmith"
    assert mda.read_http.headers["x-api-key"] == "lsv2_test"
    assert "x-auth-scheme" not in mda.http.headers
    assert mda.http.headers["x-api-key"] == "lsv2_test"


async def test_the_sdk_writes_as_the_backend(mda: runtimes.MdaRuntime) -> None:
    writes = mda.sdk().http.client.headers
    assert "x-auth-scheme" not in writes
    assert writes["x-api-key"] == "lsv2_test"


async def test_thread_reads_and_writes_take_their_own_clients(
    mda: runtimes.MdaRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str, str | None]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append((request.method, request.url.path, request.headers.get("x-auth-scheme")))
        if request.url.path in {"/threads/search", "/threads/t1/runs"}:
            return httpx2.Response(200, json=[])
        return httpx2.Response(200, json={"thread_id": "t1", "metadata": {}, "values": {}})

    def write(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.headers.get("x-auth-scheme")))
        assert request.headers["Prefer"] == "return=minimal"
        return httpx.Response(204)

    headers = mda.read_http.headers
    threads = runtimes._MdaThreads(mda)
    monkeypatch.setattr(
        runtimes.MdaRuntime,
        "read_http",
        property(
            lambda self: httpx2.AsyncClient(
                base_url=mda.url, headers=headers, transport=httpx2.MockTransport(handler)
            )
        ),
    )
    threads.client.http.client = httpx.AsyncClient(
        base_url=mda.url,
        headers=threads.client.http.client.headers,
        transport=httpx.MockTransport(write),
    )

    async def indexed_thread(thread_id: str) -> SimpleNamespace:
        return SimpleNamespace(metadata={})

    monkeypatch.setattr(runtimes.index, "get", indexed_thread)

    await threads.get("t1")
    await threads.indexed("t1")
    await threads.state("t1")
    assert not await threads.has_active_run("t1")
    await threads.update("t1", {"title": "x"})

    assert seen == [
        ("GET", "/threads/t1", "langsmith"),
        ("POST", "/threads/search", "langsmith"),
        ("GET", "/threads/t1/state", "langsmith"),
        ("GET", "/threads/t1/runs", "langsmith"),
        ("GET", "/threads/t1/runs", "langsmith"),
        ("PATCH", "/threads/t1", None),
    ]


async def test_reads_a_channel_owned_run(
    mda: runtimes.MdaRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if (
            request.url.path != "/threads/channel-thread/runs/finished-run"
            or request.headers.get("x-auth-scheme") != "langsmith"
        ):
            return httpx2.Response(404)
        return httpx2.Response(
            200,
            json={
                "run_id": "finished-run",
                "status": "success",
                "created_at": "2026-12-06T12:00:00Z",
            },
        )

    monkeypatch.setattr(
        runtimes, "pooled_transport", lambda *args, **kwargs: httpx2.MockTransport(handler)
    )
    run = await mda.run("channel-thread", "finished-run")
    assert run is not None and run.status == "success"


async def test_a_tenant_scoped_thread_is_written_in_its_tenant_as_its_sender(
    mda: runtimes.MdaRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MDA_SERVICE_SECRET", "secret")
    indexed: dict[str, dict[str, JsonValue]] = {
        "scoped": {MDA_TENANT_KEY: "ws-robin"},
        "unscoped": {"tenant_id": "ws-robin"},
        "elsewhere": {MDA_TENANT_KEY: "ws-other"},
    }

    async def indexed_thread(thread_id: str) -> SimpleNamespace:
        return SimpleNamespace(metadata=indexed[thread_id])

    async def principal(self: runtimes.MdaRuntime, user_id: str) -> str:
        raise AssertionError("MDA resolves a tenant-scoped write's principal itself")

    async def deployment_workspace() -> str:
        return "ws-robin"

    monkeypatch.setattr(runtimes.index, "get", indexed_thread)
    monkeypatch.setattr(runtimes.MdaRuntime, "user_principal", principal)
    monkeypatch.setattr(runtimes.MdaRuntime, "_workspace", staticmethod(deployment_workspace))

    # The user's id, as resolve-user names a channel's sender, so MDA resolves the same
    # principal; MDA drops a principal header off a channel's thread.
    sender = await mda.backend_write("scoped", user_id="u1")
    assert dict(sender.headers) == {
        "x-mda-ingress-secret": "secret",
        "x-mda-user-id": "u1",
        "x-mda-tenant-id": "ws-robin",
    }
    assert sender.acting({"acting_user_id": "someone-else", TENANT_RUN_KEY: False}) == {
        "acting_user_id": "u1",
        TENANT_RUN_KEY: True,
    }
    no_one = await mda.backend_write("scoped")
    assert no_one.headers["x-mda-user-id"] == runtimes.CHANNEL_SERVICE_USER
    assert no_one.acting({"acting_user_id": "u1"}) == {TENANT_RUN_KEY: True}
    # Only the index's tenant scopes a thread, never a tenant_id it names.
    assert not (await mda.backend_write("unscoped", user_id="u1")).headers
    # Metadata the caller already read stands in for the index.
    passed = await mda.write_for("unindexed", {MDA_TENANT_KEY: "ws-robin"}, user_id="u1")
    assert passed.tenant == "ws-robin"
    # A principal resolved in the deployment's workspace never acts in another tenant.
    with pytest.raises(runtimes.ChannelThreadError):
        await mda.backend_write("elsewhere", user_id="u1")
    # A deployment that ignores the tenant header leaves the thread unscoped.
    with pytest.raises(runtimes.ChannelThreadError):
        mda.created("made", sender, {"metadata": {"owner": runtimes.CHANNEL_SERVICE_USER}})
    mda.created("made", sender, {"metadata": {"ls_mda_tenant_id": "ws-robin"}})
    # Turning the flag off never strands a thread already scoped.
    monkeypatch.setenv("MDA_TENANT_SCOPED_THREADS", "false")
    assert (await mda.backend_write("scoped")).tenant == "ws-robin"
    monkeypatch.delenv("MDA_SERVICE_SECRET")
    with pytest.raises(runtimes.ChannelThreadError):
        await mda.backend_write("scoped")


async def test_a_new_thread_is_created_in_its_callers_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def sign_in_workspace() -> tuple[str, str]:
        return "org", "ws-robin"

    deployment = "ws-robin"

    async def deployment_workspace() -> str:
        return deployment

    monkeypatch.setattr(LANGSMITH_ORG_DISCOVERY, "resolve", sign_in_workspace)
    monkeypatch.setattr(runtimes.MdaRuntime, "_workspace", staticmethod(deployment_workspace))
    monkeypatch.setenv("MDA_SERVICE_SECRET", "secret")
    named = {"title": "t", MDA_TENANT_KEY: "ws-robin"}

    assert await runtimes.MdaRuntime.new_thread_metadata(named) == {"title": "t"}
    monkeypatch.setenv("MDA_TENANT_SCOPED_THREADS", "true")
    assert (await runtimes.MdaRuntime.new_thread_metadata(named))[MDA_TENANT_KEY] == "ws-robin"
    # With no caller, Robin's sign-in workspace.
    assert (await runtimes.MdaRuntime.new_thread_metadata({}))[MDA_TENANT_KEY] == "ws-robin"
    # Refused before it is indexed when MDA resolves people in another workspace.
    deployment = "ws-other"
    with pytest.raises(runtimes.ChannelThreadError):
        await runtimes.MdaRuntime.new_thread_metadata(named)
    deployment = "ws-robin"
    # MDA scopes a channel's thread to its conversation instead.
    channel = {CHANNEL_METADATA_KEY: "slack", MDA_TENANT_KEY: "ws-caller"}
    assert MDA_TENANT_KEY not in await runtimes.MdaRuntime.new_thread_metadata(channel)
    # MDA created an async worker's thread where its coordinator's run launched it: the
    # index keeps that scope, owner-scoped included, whatever the flag says.
    worker = {MDA_GRAPH_METADATA_KEY: MDA_WORKER_GRAPH_ID}
    assert MDA_TENANT_KEY not in await runtimes.MdaRuntime.new_thread_metadata(worker)
    launched_in = {**worker, MDA_TENANT_KEY: "ws-robin"}
    assert (await runtimes.MdaRuntime.new_thread_metadata(launched_in))[
        MDA_TENANT_KEY
    ] == "ws-robin"
    monkeypatch.setenv("MDA_TENANT_SCOPED_THREADS", "false")
    assert (await runtimes.MdaRuntime.new_thread_metadata(launched_in))[
        MDA_TENANT_KEY
    ] == "ws-robin"
    monkeypatch.setenv("MDA_TENANT_SCOPED_THREADS", "true")
    # MDA keeps its own tenant key, never the index's.
    assert MDA_TENANT_KEY not in for_mda({MDA_TENANT_KEY: "ws-caller"})
    monkeypatch.delenv("MDA_SERVICE_SECRET")
    with pytest.raises(runtimes.ChannelThreadError):
        await runtimes.MdaRuntime.new_thread_metadata({})


async def test_a_missing_thread_reads_as_none(
    mda: runtimes.MdaRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    threads = runtimes._MdaThreads(mda)
    monkeypatch.setattr(
        runtimes.MdaRuntime,
        "read_http",
        property(
            lambda self: httpx2.AsyncClient(
                base_url=mda.url, transport=httpx2.MockTransport(lambda _: httpx2.Response(404))
            )
        ),
    )

    assert await threads.get("t1") is None
    assert await threads.latest_run("t1") is None


@pytest.mark.parametrize("queued_status", ["pending", "interrupted"])
async def test_latest_work_run_keeps_the_live_run_ahead_of_a_queued_follow_up(
    mda: runtimes.MdaRuntime, queued_status: runtimes.RunStatus, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = runtimes.MdaRun(run_id="live", status="running", created_at=datetime.now(UTC))
    queued = runtimes.MdaRun(run_id="follow-up", status=queued_status, created_at=datetime.now(UTC))
    selected: list[list[str]] = []

    def runs(request: httpx2.Request) -> httpx2.Response:
        selected.append(request.url.params.get_list("select"))
        run = live if request.url.params.get("status") == "running" else queued
        return httpx2.Response(200, json=[run.model_dump(mode="json")])

    threads = runtimes._MdaThreads(mda)
    monkeypatch.setattr(
        runtimes.MdaRuntime,
        "read_http",
        property(
            lambda self: httpx2.AsyncClient(base_url=mda.url, transport=httpx2.MockTransport(runs))
        ),
    )
    run = await threads.latest_run("work")
    assert run is not None and run.run_id == "live" and run.active
    # MDA lists a run whole, kwargs included, unless asked for fields.
    assert selected == [list(runtimes.MdaRun.model_fields)] * 2


async def test_a_follow_up_the_run_took_never_stands_for_how_the_thread_ended(
    mda: runtimes.MdaRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    taken = [
        runtimes.MdaRun(
            run_id=f"taken-{index}",
            status="interrupted",
            created_at=now,
            cancel_reason="taken: input absorbed for steering",
        )
        for index in range(2)
    ]
    ended = runtimes.MdaRun(run_id="ended", status="error", created_at=now)

    def runs(request: httpx2.Request) -> httpx2.Response:
        listed = [] if request.url.params.get("status") == "running" else [*taken, ended]
        return httpx2.Response(200, json=[run.model_dump(mode="json") for run in listed])

    threads = runtimes._MdaThreads(mda)
    monkeypatch.setattr(
        runtimes.MdaRuntime,
        "read_http",
        property(
            lambda self: httpx2.AsyncClient(base_url=mda.url, transport=httpx2.MockTransport(runs))
        ),
    )

    run = await threads.latest_run("work")

    assert run is not None and (run.run_id, run.status) == ("ended", "error")


@pytest.mark.parametrize(
    ("pending", "queued"),
    [
        ([{"workflow_push_retry": True}], True),
        ([{"slack_trigger_ts": "171.1"}], False),
        ([{}], False),
        ([], False),
    ],
)
async def test_a_queued_run_is_found_by_its_metadata_mark(
    mda: runtimes.MdaRuntime,
    monkeypatch: pytest.MonkeyPatch,
    pending: list[dict[str, JsonValue]],
    queued: bool,
) -> None:
    params: list[httpx2.QueryParams] = []

    def runs(request: httpx2.Request) -> httpx2.Response:
        params.append(request.url.params)
        return httpx2.Response(
            200,
            json=[
                runtimes.MdaRun(
                    run_id=f"r{index}",
                    status="pending",
                    created_at=datetime.now(UTC),
                    metadata=metadata,
                ).model_dump(mode="json")
                for index, metadata in enumerate(pending)
            ],
        )

    monkeypatch.setattr(
        runtimes.MdaRuntime,
        "read_http",
        property(
            lambda self: httpx2.AsyncClient(base_url=mda.url, transport=httpx2.MockTransport(runs))
        ),
    )

    assert await mda.has_queued_run("t1", marked="workflow_push_retry") is queued
    assert [(p["status"], p["limit"]) for p in params] == [("pending", "10")]


async def test_an_unreadable_queue_has_no_queued_run(
    mda: runtimes.MdaRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        runtimes.MdaRuntime,
        "read_http",
        property(
            lambda self: httpx2.AsyncClient(
                base_url=mda.url, transport=httpx2.MockTransport(lambda _: httpx2.Response(503))
            )
        ),
    )

    assert await mda.has_queued_run("t1", marked="workflow_push_retry") is False


@pytest.mark.parametrize("bypass", ["127.0.0.1", "*.0.0.1"])
async def test_mda_pools_reuse_isolated_connections_until_shutdown(
    monkeypatch: pytest.MonkeyPatch, bypass: str
) -> None:
    monkeypatch.setenv("NO_PROXY", bypass)
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    accepted = 0
    closed: asyncio.Queue[None] = asyncio.Queue()

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal accepted
        accepted += 1
        try:
            while await reader.readuntil(b"\r\n\r\n"):
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
                await writer.drain()
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()
            await writer.wait_closed()
            closed.put_nowait(None)

    # httpx2's and the SDK's httpx connections measure their idle time by this clock.
    idle = SimpleNamespace(seconds=0.0)
    clock = SimpleNamespace(monotonic=lambda: time.monotonic() + idle.seconds)
    monkeypatch.setattr(http11, "time", clock)
    monkeypatch.setattr(httpx_http11, "time", clock)

    async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
        runtime = runtimes.MdaRuntime(f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
        try:
            # The second round comes after httpx2's own 5 s keep-alive would have closed them.
            for seconds in (0.0, 10.0):
                idle.seconds = seconds
                async with runtime.http as client:
                    assert (await client.get("/")).status_code == 200
                async with runtime.read_http as client:
                    assert (await client.get("/")).status_code == 200
                async with runtime.stream_http as client:
                    async with client.stream("GET", "/") as response:
                        assert await response.aread() == b"{}"
                async with runtime.sdk().http.client as client:
                    assert (await client.get("/")).status_code == 200
            assert accepted == 4
            await close_pool()
            for _ in range(4):
                await asyncio.wait_for(closed.get(), 2)
            async with runtime.http as client:
                assert (await client.get("/")).status_code == 200
            assert accepted == 5
        finally:
            await close_pool()
            await asyncio.wait_for(closed.get(), 2)


async def test_mda_state_forwards_select_and_rejects_non_object_json(
    mda: runtimes.MdaRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_selects: list[list[str]] = []
    payloads: list[bytes] = [
        b'{"values":{"messages":[{"id":"m1"}]}}',
        b"[1, 2, 3]",
    ]

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_selects.append(request.url.params.get_list("select"))
        return httpx2.Response(
            200, content=payloads.pop(0), headers={"content-type": "application/json"}
        )

    threads = runtimes._MdaThreads(mda)
    monkeypatch.setattr(
        runtimes.MdaRuntime,
        "read_http",
        property(
            lambda self: httpx2.AsyncClient(
                base_url=mda.url, transport=httpx2.MockTransport(handler)
            )
        ),
    )

    timings: dict[str, float] = {}
    state = await threads.state("t1", select=["values.messages"], timings=timings)
    assert state == {"values": {"messages": [{"id": "m1"}]}}
    assert seen_selects == [["values.messages"]]
    assert "mda" in timings and "parse" in timings

    with pytest.raises(ValueError, match="Expected JSON object"):
        await threads.state("t1")


def _serve(monkeypatch: pytest.MonkeyPatch, handler: object) -> None:
    """Answer every call to MDA, reads and writes, with ``handler``."""
    monkeypatch.setattr(
        runtimes, "pooled_transport", lambda *args, **kwargs: httpx2.MockTransport(handler)
    )


def _info(kind: str) -> httpx2.Response:
    return httpx2.Response(200, json={"version": "0.1.0", "host": {"kind": kind}})


async def test_a_deployment_is_a_sandbox_one_when_its_info_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers = [httpx2.Response(503), _info("sandbox")]
    _serve(monkeypatch, lambda request: answers.pop(0))
    mda = runtimes.MdaRuntime("http://mda.test")
    # Unreadable, it counts as an Agent Server, and is read again.
    assert not await mda.on_sandbox()
    assert await mda.on_sandbox()

    _serve(monkeypatch, lambda request: _info("saas"))
    assert not await runtimes.MdaRuntime("http://mda.test").on_sandbox()


async def test_a_run_on_a_sandbox_deployment_has_its_thread_made_and_sends_only_what_it_takes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: list[str] = []

    async def ensure_remote_thread(self: runtimes.MdaRuntime, thread_id: str) -> None:
        made.append(thread_id)

    monkeypatch.setattr(runtimes.MdaRuntime, "ensure_remote_thread", ensure_remote_thread)
    run: dict[str, JsonValue] = {
        "assistant_id": "open-swe",
        "input": {"messages": []},
        "on_completion": "keep",
        "if_not_exists": "create",
        "multitask_strategy": "reject",
        "webhook": "https://backend.test/webhooks/run-complete",
    }
    sandbox = runtimes.MdaRuntime("http://mda.test", sandbox=True)

    fitted = await sandbox.fit_run("t1", run, thread_metadata={})
    assert fitted == {"assistant_id": "agent", "input": {"messages": []}}
    assert made == ["t1"]

    follow_up = await sandbox.fit_run(
        "t2",
        {**run, "multitask_strategy": "enqueue"},
        thread_metadata={CHANNEL_METADATA_KEY: "slack"},
    )
    assert follow_up["multitask_strategy"] == "enqueue"
    # An MDA channel made its own thread.
    assert made == ["t1"]

    # A graph the deployment doesn't run goes as named, for it to refuse.
    worker = await sandbox.fit_run(
        "t1",
        {**run, "assistant_id": "open-swe--general-purpose"},
        thread_metadata={CHANNEL_METADATA_KEY: "slack"},
    )
    assert worker["assistant_id"] == "open-swe--general-purpose"

    agent_server = runtimes.MdaRuntime("http://mda.test", sandbox=False)
    assert await agent_server.fit_run("t3", run, thread_metadata={}) == run
    assert made == ["t1"]


async def test_reads_on_a_sandbox_deployment_select_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, object]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/threads/search":
            seen.append(("search", json.loads(request.content)))
            return httpx2.Response(200, json=[])
        seen.append(("state", request.url.params.get_list("select")))
        return httpx2.Response(
            200, json={"values": {"messages": [], "todos": []}, "metadata": {}, "next": []}
        )

    _serve(monkeypatch, handler)
    threads = runtimes._MdaThreads(runtimes.MdaRuntime("http://mda.test", sandbox=True))

    assert await threads.indexed("t1") is None
    # The fields asked for, selected here.
    assert await threads.state("t1", select=["values.messages"]) == {"values": {"messages": []}}
    assert await threads.state("t1", select=["values", "next"]) == {
        "values": {"messages": [], "todos": []},
        "next": [],
    }
    assert seen == [("search", {"ids": ["t1"], "limit": 1}), ("state", []), ("state", [])]


async def test_a_runs_checkpoint_on_a_sandbox_deployment_is_its_state_while_the_run_is_its_latest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = {"values": {"messages": [{"id": "m1"}]}, "metadata": {"run_id": "r2"}}

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert (request.method, request.url.path) == ("GET", "/threads/t1/state")
        return httpx2.Response(200, json=state)

    _serve(monkeypatch, handler)
    mda = runtimes.MdaRuntime("http://mda.test", sandbox=True)
    assert await mda.run_checkpoint("t1", "r2") == state
    assert await mda.run_checkpoint("t1", "r1") == {}


@pytest.mark.parametrize(
    ("status", "cancelled"), [("success", True), ("running", False), ("unknown", False)]
)
async def test_cancelling_a_run_that_already_ended_succeeds(
    mda: runtimes.MdaRuntime, monkeypatch: pytest.MonkeyPatch, status: str, cancelled: bool
) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/cancel"):
            return httpx2.Response(
                409, json={"detail": f"The run is not running (status {status})."}
            )
        return httpx2.Response(
            200, json={"run_id": "r1", "status": status, "created_at": "2026-12-11T12:00:00Z"}
        )

    async def indexed_thread(thread_id: str) -> None:
        return None

    monkeypatch.setattr(runtimes.index, "get", indexed_thread)
    _serve(monkeypatch, handler)
    assert await mda.cancel("t1", "r1") is cancelled


async def test_a_run_started_on_a_sandbox_deployment_goes_to_a_thread_it_made(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: list[str] = []
    sent: list[object] = []

    async def ensure_remote_thread(self: runtimes.MdaRuntime, thread_id: str) -> None:
        made.append(thread_id)

    async def indexed_thread(thread_id: str, *, fresh: bool = False) -> None:
        return None

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content))
        return httpx2.Response(200, json={"run_id": "r1"})

    monkeypatch.setattr(runtimes.MdaRuntime, "ensure_remote_thread", ensure_remote_thread)
    monkeypatch.setattr(runtimes.index, "get", indexed_thread)
    _serve(monkeypatch, handler)
    run_id = await runtimes.MdaRuntime("http://mda.test", sandbox=True).create_run(
        "t1",
        {"assistant_id": "agent", "if_not_exists": "create", "multitask_strategy": "reject"},
        starting_ms=0,
        write=runtimes.ChannelWrite(),
        thread_metadata={},
    )
    assert run_id == "r1"
    assert made == ["t1"]
    assert sent == [{"assistant_id": "agent"}]
