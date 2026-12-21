import asyncio
import time
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from mcp.types import CallToolResult, TextContent, Tool
from runtime_api.catalog import ToolSpec
from runtime_api.operations import RunOperation, RunRequest
from runtime_api.tool_search import ToolLookup

from openswe import server
from openswe.agent_api.agent import AgentKind
from openswe.agent_api.run_calls import TokenRun
from openswe.agent_api.tokens import AgentTurnSettings, RemoteRun, RunSettings
from openswe.agent_api.tool_sets import ToolSet
from openswe.mcp import MCPConnection, runtime
from openswe.run_config import RunConfig
from openswe.sandboxes.tool_runtime import ToolSurface
from tests.mcp_helpers import fake_mcp_server


def keeps(patch: pytest.MonkeyPatch, kept: ToolSet) -> None:
    """Every run's tools are ``kept``, read whole or one tool at a time."""

    async def resolved(_digest: str, name: str) -> ToolSpec | None:
        return kept.resolve(name)

    patch.setattr(ToolSet, "kept", AsyncMock(return_value=kept))
    patch.setattr(ToolSet, "resolved", resolved)


def record(name="linear", **fields):
    return MCPConnection(
        **{
            "name": name,
            "url": f"https://{name}.example/mcp",
            "allowed_tools": ["search"],
            "revision": "same-revision",
            **fields,
        }
    )


def source(namespace, records):
    async def list_connections():
        return list(records.values())

    async def get_connection(name):
        return records.get(name)

    return runtime.MCPSource(namespace, list_connections, get_connection, scope="managed")


@pytest.fixture
def remote(monkeypatch):
    async def discover(record):
        return [
            Tool(name=name, description=record.url, input_schema={"type": "object"})
            for name in record.allowed_tools
        ]

    async def call(transport, name, arguments):
        return CallToolResult(content=[TextContent(type="text", text=transport.url)])

    monkeypatch.setattr(runtime, "_discover_tools", discover)
    fake_mcp_server(monkeypatch, call=call)


async def test_sources_combine_distinct_connections_and_replace_matching_names(remote):
    shared = source(
        ("bot_kit",),
        {
            "linear": record(allowed_tools=["search", "delete"]),
            "incident": record("incident"),
        },
    )
    kit = source(
        ("managed_tools", "alice"),
        {"linear": record(url="https://personal.example/mcp")},
    )
    tools = await runtime.load_mcp_tools(shared, kit)
    assert len(tools) == 2
    assert len({tool.name for tool in tools}) == 2
    assert [(await tool.ainvoke({}))[0]["text"] for tool in tools] == [
        "https://incident.example/mcp",
        "https://personal.example/mcp",
    ]


@pytest.mark.parametrize("personal_override", [False, True])
async def test_each_tier_replaces_the_same_named_connection_from_the_tier_before(
    remote, personal_override
):
    shared = source(
        ("bot_kit", "oss"),
        {"linear": record(), "docs": record("docs"), "incident": record("incident")},
    )
    kit = source(
        ("managed_tools", "alice"),
        {
            "docs": record(
                "docs", url="https://personal-docs.example/mcp", allowed_tools=["search", "fetch"]
            ),
            **(
                {"linear": record(url="https://personal-linear.example/mcp")}
                if personal_override
                else {}
            ),
        },
    )
    tools = await runtime.load_mcp_tools(shared, kit)
    assert sorted([(await tool.ainvoke({}))[0]["text"] for tool in tools]) == sorted(
        [
            "https://personal-docs.example/mcp",
            "https://personal-docs.example/mcp",
            "https://incident.example/mcp",
            "https://personal-linear.example/mcp"
            if personal_override
            else "https://linear.example/mcp",
        ]
    )
    catalog = ToolSurface(tools={tool.name: tool for tool in tools}).catalog()
    assert all(
        entry.mcp_provenance is not None
        and entry.description.endswith(f"\n\n{entry.mcp_provenance.note()}")
        for entry in catalog
    )
    assert [entry.model_dump()["mcp_provenance"] for entry in catalog] == [
        {"connection_name": "docs", "scope": "managed", "overridden_scopes": ["managed"]},
        {"connection_name": "docs", "scope": "managed", "overridden_scopes": ["managed"]},
        {"connection_name": "incident", "scope": "managed", "overridden_scopes": []},
        {
            "connection_name": "linear",
            "scope": "managed",
            "overridden_scopes": ["managed"] if personal_override else [],
        },
    ]


@pytest.mark.parametrize("override", [{"enabled": False}, {"allowed_tools": []}])
async def test_disabled_or_empty_override_never_falls_back_to_the_source_before(remote, override):
    shared = source(("bot_kit",), {"linear": record()})
    kit = source(("managed_tools", "alice"), {"linear": record(**override)})
    assert await runtime.load_mcp_tools(shared, kit) == []


async def test_catalogs_are_isolated_by_owner_even_with_identical_revisions(remote):
    alice = source(("managed_tools", "alice"), {"linear": record(allowed_tools=["search"])})
    bob = source(("managed_tools", "bob"), {"linear": record(allowed_tools=["delete"])})
    alice_tools = await runtime.load_mcp_tools(alice)
    bob_tools = await runtime.load_mcp_tools(bob)
    assert len(alice_tools) == len(bob_tools) == 1
    assert "search" in alice_tools[0].name
    assert "delete" in bob_tools[0].name


@pytest.mark.parametrize("had_override", [False, True])
async def test_loaded_tool_cannot_switch_scope_when_override_changes(remote, had_override):
    shared = source(("bot_kit",), {"linear": record()})
    personal = {"linear": record()} if had_override else {}
    kit = source(("managed_tools", "alice"), personal)
    tool = (await runtime.load_mcp_tools(shared, kit))[0]
    if had_override:
        personal.clear()
    else:
        personal["linear"] = record()
    assert "changed" in await tool.ainvoke({})


async def test_unavailable_source_does_not_expose_lower_precedence_tools(remote, caplog):
    shared = source(("bot_kit",), {"linear": record()})

    async def unavailable(*args):
        raise ValueError("private store details")

    kit = runtime.MCPSource(("managed_tools", "alice"), unavailable, unavailable, scope="managed")
    assert await runtime.load_mcp_tools(shared, kit) == []
    assert "private store details" not in caplog.text


async def test_failed_lookup_blocks_loaded_tool_without_falling_back(remote, caplog):
    shared = source(("bot_kit",), {"linear": record()})

    async def list_connections():
        return [record()]

    async def unavailable(name):
        raise ValueError("private store details")

    kit = runtime.MCPSource(
        ("managed_tools", "alice"), list_connections, unavailable, scope="managed"
    )
    tool = (await runtime.load_mcp_tools(shared, kit))[0]
    assert "MCP call failed" in await tool.ainvoke({})
    assert "private store details" not in caplog.text


async def test_a_slow_listing_never_holds_up_a_run(remote, monkeypatch):
    """A run starts at once on a cached listing, even a stale one being listed again, and
    with nothing cached waits no longer than ``_LISTING_WAIT`` for the listing."""
    gate = asyncio.Event()
    allowed = ["search"]

    async def discover(record):
        await gate.wait()
        return [Tool(name=name, input_schema={"type": "object"}) for name in allowed]

    async def eventually(count):
        async with asyncio.timeout(5):
            while len(await runtime.load_mcp_tools(kit)) != count:
                await asyncio.sleep(0.01)

    monkeypatch.setattr(runtime, "_discover_tools", discover)
    monkeypatch.setattr(runtime, "_LISTING_WAIT", 0.05)
    kit = source(
        ("managed_tools", str(uuid4())),
        {"lmt": record("lmt", allowed_tools=["search", "delete"])},
    )

    # Nothing cached, and the listing outlasts the wait: the run starts without its tools.
    assert len(await runtime.load_mcp_tools(kit)) == 0
    gate.set()
    await eventually(1)

    # A stale listing is served while it is listed again in the background.
    monkeypatch.setattr(runtime, "_CATALOG_TTL", timedelta(0))
    gate.clear()
    allowed.append("delete")
    tools = await runtime.load_mcp_tools(kit)
    assert len(tools) == 1
    assert not tools.reusable
    gate.set()
    await eventually(2)


async def test_deferred_discovery_is_resolved_and_called_under_the_same_run_grant(
    remote, monkeypatch
):
    owner = AsyncMock(return_value="alice")
    monkeypatch.setattr(server, "private_credential_login", owner)
    monkeypatch.setattr(AgentKind, "credentials", AsyncMock())
    monkeypatch.setenv("REMOTE_RUNTIME_TOKEN_SECRET", "test-signing-secret")
    startup_tool = ToolSpec(
        name="startup", description="Startup tool", parameters={}, code_name="mcpLmtFetch"
    )
    kept = ToolSet([startup_tool])
    keeps(monkeypatch, kept)

    gate = asyncio.Event()
    connection = record("lmt", allowed_tools=["search", "fetch"])
    original = source(("managed_tools", str(uuid4())), {"lmt": connection})

    async def list_connections():
        await gate.wait()
        return [connection]

    kit = runtime.MCPSource(
        original.namespace, list_connections, original.get_connection, scope="managed"
    )
    monkeypatch.setattr(server.PersonalTools, "source", lambda self: kit)
    discovery = asyncio.create_task(
        server.AgentMcpCatalog.discover(
            "thread",
            {},
            RunConfig.parse({}),
            server._credential_scope({}),
            listing_wait=1,
            connectable=False,
        )
    )
    started = await runtime.MCPTools.within(discovery, 0)
    assert started.pending and not started
    run = RemoteRun(
        thread_id="thread",
        assistant_id="agent",
        configurable={},
        settings=RunSettings(
            tools=kept.digest,
            agent=AgentTurnSettings(
                credential_login="alice",
                title_model_id="openai:gpt-5.6-sol",
                mcp_pending=started.pending,
                mcp_from_code=True,
            ),
        ),
    )
    call = TokenRun(AgentKind(), run, "run")
    gate.set()
    late = await call.late_tools(RunRequest())
    assert not late.pending
    assert [spec.name for spec in late.tools] == ["mcp_lmt_search"]
    assert (await call.tool_set(RunRequest())).tools == [startup_tool]
    assert (await call.resolve_tool(ToolLookup(name="mcp_lmt_fetch"))).tool is None
    spec = (await call.resolve_tool(ToolLookup(name="mcpLmtSearch"))).tool
    assert spec is not None and spec.name == "mcp_lmt_search" and spec.grant is not None
    # A lookup that waited on discovery says so, apart from one the kept set answered.
    from langgraph_api.logging import worker_config

    assert (worker_config.get() or {})["resolve_tool_path"] == "late_mcp"
    operation = RunOperation(name=spec.name, grant=spec.grant, request_id="tool-call")
    pending = runtime.MCPTools()
    pending.discovery_pending = True
    with monkeypatch.context() as scoped:
        scoped.setattr(server.AgentMcpCatalog, "late", AsyncMock(return_value=pending))
        unresolved = await call.resolve_tool(ToolLookup(name=spec.name))
        assert unresolved.pending and unresolved.tool is None
        deferred = await call.operation(operation)
        assert deferred.status == "error" and "still loading" in deferred.content

    result = await call.operation(operation)
    assert result.status == "success"
    assert isinstance(result.content, list) and len(result.content) == 1
    assert isinstance(block := result.content[0], dict)
    assert block["text"] == "https://lmt.example/mcp"

    owner.return_value = "bob"
    assert (await call.late_tools(RunRequest())).tools == []
    assert (await call.resolve_tool(ToolLookup(name=spec.name))).tool is None
    denied = await call.operation(operation)
    assert denied.status == "error" and "no longer available" in denied.content
    await discovery


@pytest.mark.parametrize("replica", ["warm", "cold", "late"])
async def test_an_older_run_never_calls_a_replacement_server(remote, monkeypatch, replica):
    monkeypatch.setattr(server, "_integrations", {})
    monkeypatch.setattr(server, "private_credential_login", AsyncMock(return_value="alice"))
    monkeypatch.setattr(AgentKind, "credentials", AsyncMock())
    monkeypatch.setenv("REMOTE_RUNTIME_TOKEN_SECRET", "test-signing-secret")
    records = {"docs": record("docs")}
    kit = source(("managed_tools", str(uuid4())), records)
    monkeypatch.setattr(server.PersonalTools, "source", lambda self: kit)
    sent = AsyncMock(return_value=CallToolResult(content=[]))
    fake_mcp_server(monkeypatch, call=sent)

    async def discover():
        return await server.AgentMcpCatalog.discover(
            "thread",
            {},
            RunConfig.parse({}),
            server._credential_scope({}),
            listing_wait=1,
            connectable=False,
        )

    original = await discover()
    run = RemoteRun(
        thread_id="thread",
        assistant_id="agent",
        configurable={},
        settings=RunSettings(
            tools="kept",
            mcp_targets=True,
            agent=AgentTurnSettings(
                credential_login="alice",
                title_model_id="model",
                mcp_pending=replica == "late",
            ),
        ),
    )
    caller = TokenRun(AgentKind(), run, "run")
    kept = ToolSet([]) if replica == "late" else caller._late_set(original)
    keeps(monkeypatch, kept)
    lookup = ToolLookup(name="mcp_docs_search")
    spec = (await caller.resolve_tool(lookup)).tool
    assert spec and spec.mcp_target and spec.grant
    assert "docs.example" not in spec.grant
    operation = RunOperation(name=spec.name, grant=spec.grant, request_id="one")
    assert (await caller.operation(operation)).status == "success"
    sent.assert_awaited_once()
    sent.reset_mock()

    if replica == "warm":
        # An old saved tool set has no target. Only a run started before the
        # rollout can still use such a grant, even after another lookup.
        legacy_spec = spec.model_copy(update={"mcp_target": None, "grant": None})
        legacy = run.model_copy(update={"settings": RunSettings(tools="old"), "grant_id": "old"})
        with monkeypatch.context() as patch:
            keeps(patch, ToolSet([legacy_spec]))
            for current in (run, legacy):
                calls = TokenRun(AgentKind(), current, "run")
                saved = (await calls.resolve_tool(lookup)).tool
                assert saved and saved.mcp_target is None
                answer = await calls.operation(operation.model_copy(update={"grant": saved.grant}))
                assert answer.status == ("success" if current is legacy else "error")
        sent.assert_awaited_once()
        sent.reset_mock()

    records["docs"] = record("docs", url="https://replacement.example/mcp", revision="new")
    replacement = await discover()
    if replica == "cold":
        server._integrations.clear()
    denied = await caller.operation(operation)
    assert denied.status == "error" and "connection changed" in denied.content
    sent.assert_not_awaited()

    # A run that started with the replacement may use it.
    keeps(monkeypatch, caller._late_set(replacement))
    new_run = TokenRun(AgentKind(), run.model_copy(update={"grant_id": "new-run"}), "next")
    updated = (await new_run.resolve_tool(lookup)).tool
    assert updated and updated.mcp_target != spec.mcp_target
    result = await new_run.operation(
        RunOperation(name=updated.name, grant=updated.grant, request_id="two")
    )
    assert result.status == "success"
    sent.assert_awaited_once()
    assert sent.await_args.args[0].url == records["docs"].url


async def test_a_parameter_added_since_this_replica_listed_the_tool_is_accepted(monkeypatch):
    monkeypatch.setattr(server, "_integrations", {})
    monkeypatch.setattr(server, "private_credential_login", AsyncMock(return_value="alice"))
    monkeypatch.setattr(AgentKind, "credentials", AsyncMock())
    monkeypatch.setattr(runtime, "_CATALOG_TTL", timedelta(0))
    monkeypatch.setenv("REMOTE_RUNTIME_TOKEN_SECRET", "test-signing-secret")
    kit = source(("managed_tools", str(uuid4())), {"docs": record("docs")})
    monkeypatch.setattr(server.PersonalTools, "source", lambda self: kit)
    parameters = ["query"]

    async def discover(record):
        return [
            Tool(
                name="search",
                input_schema={
                    "type": "object",
                    "properties": {name: {"type": "string"} for name in parameters},
                    "additionalProperties": False,
                },
            )
        ]

    monkeypatch.setattr(runtime, "_discover_tools", discover)
    sent = AsyncMock(return_value=CallToolResult(content=[]))
    fake_mcp_server(monkeypatch, call=sent)
    config = {"configurable": {"thread_id": "thread"}}

    # This replica lists the tool; then its server adds ``project``, and another replica
    # shows a new run the tool with it.
    listed_before = dict(await server.integration_tools(config))
    parameters.append("project")

    async def another_replica_lists():
        return await server.AgentMcpCatalog.discover(
            "thread",
            {},
            RunConfig.parse({}),
            server._credential_scope({}),
            listing_wait=1,
            connectable=False,
        )

    # The shared listing is served as it was once more while it is replaced.
    await another_replica_lists()
    async with asyncio.timeout(5):
        while "project" not in (shown := await another_replica_lists())[0].args:
            await asyncio.sleep(0.01)
    monkeypatch.setattr(runtime, "_CATALOG_TTL", timedelta(minutes=5))
    run = RemoteRun(
        thread_id="thread",
        assistant_id="agent",
        configurable={},
        settings=RunSettings(
            tools="kept",
            mcp_targets=True,
            agent=AgentTurnSettings(credential_login="alice", title_model_id="model"),
        ),
    )
    caller = TokenRun(AgentKind(), run, "run")
    keeps(monkeypatch, caller._late_set(shown))
    spec = (await caller.resolve_tool(ToolLookup(name="mcp_docs_search"))).tool
    assert spec and spec.grant
    assert spec.parameters["properties"] == {
        "query": {"type": "string"},
        "project": {"type": "string"},
    }
    past_ttl = time.monotonic() - server._INTEGRATIONS_TTL_SECONDS - 1
    server._integrations["alice"] = (past_ttl, listed_before)
    listings = AsyncMock(side_effect=server._run_mcp_tools)
    monkeypatch.setattr(server, "_run_mcp_tools", listings)

    # The call waits for the listing the old one started rather than refuse ``project``.
    accepted = await caller.operation(
        RunOperation(
            name=spec.name,
            grant=spec.grant,
            request_id="one",
            arguments={"query": "robin", "project": "open-swe"},
        )
    )
    assert accepted.status == "success"
    assert sent.await_args.args[2] == {"query": "robin", "project": "open-swe"}
    assert listings.await_count == 1

    # An argument the tool still does not take is refused, without another listing.
    refused = await caller.operation(
        RunOperation(
            name=spec.name, grant=spec.grant, request_id="two", arguments={"team": "robin"}
        )
    )
    assert refused.status == "error" and "Unexpected arguments" in refused.content
    assert listings.await_count == 1
    sent.assert_awaited_once()
