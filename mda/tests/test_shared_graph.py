import asyncio
import gc
import json
import logging
import re
import threading
import weakref
from collections import OrderedDict
from collections.abc import Iterator, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Annotated, Final, Literal, cast
from unittest.mock import AsyncMock, MagicMock

import agent
import httpx
import httpx2
import pytest
from deepagents.backends import StateBackend
from deepagents.backends.local_shell import LocalShellBackend
from deepagents.backends.protocol import ExecuteResponse, SandboxBackendProtocol
from deepagents.middleware.summarization import DEEPAGENTS_DEFAULT_SUMMARY_PROMPT
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain.tools import ToolRuntime
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, BaseCallbackHandler
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolCall,
    ToolMessage,
)
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables.config import var_child_runnable_config
from langchain_core.tools import BaseTool, InjectedToolCallId, tool
from langchain_core.tracers.langchain import LangChainTracer
from langchain_core.utils.function_calling import convert_to_openai_tool
from langchain_quickjs._repl import _Slot, _SlotConfig
from langchain_quickjs.middleware import REPLState
from langgraph.config import get_config
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime
from langgraph.store.memory import InMemoryStore
from langgraph.types import Command
from langgraph_sdk.auth.types import AuthContext, BaseUser, ThreadsCreate, ThreadsRead
from langgraph_sdk.runtime import _ExecutionRuntime, _ReadRuntime
from langsmith import Client, tracing_context
from langsmith.run_trees import RunTree
from langsmith.sandbox import (
    ResourceCreationError,
    ResourceNameConflictError,
    ResourceNotFoundError,
    SandboxAPIError,
    SandboxAuthenticationError,
    SandboxClientError,
)
from managed_deepagents import (
    DeepAgentDefinition,
    ManagedServerRuntime,
    cached_agent,
    define_deep_agent,
)
from managed_deepagents import _identity_auth as mda_identity_auth
from managed_deepagents import _sandbox_proxy as mda_sandbox_proxy
from managed_deepagents import browser as mda_browser
from managed_deepagents import runtime as mda_runtime
from managed_deepagents.runtime import ManagedRunConfig, compile_managed_agent_async
from managed_deepagents.sandbox import SandboxDefinition, SandboxMissingError
from pydantic import BaseModel, JsonValue
from rt import local_results, run_tools, search_tools
from rt.backend import OpenSweBackend, Run, current_run
from rt.managed_sandbox import (
    EXECUTE_TIMEOUT_SECONDS,
    definition,
    opened_sandbox,
)
from rt.outbox import Outbox
from rt.prompts import prompt
from rt.run_tools import ModelHandler, RunCodeInterpreter
from rt.sandbox_setup import SandboxUnavailableError
from runtime_api.catalog import (
    BrowserSpec,
    Catalog,
    LoopRules,
    ModelSpec,
    RunModels,
    SandboxCreate,
    SandboxSpec,
    SubagentSpec,
    ToolSpec,
)
from runtime_api.endpoint import Endpoint
from runtime_api.loop import SANDBOX_UNREACHABLE
from runtime_api.operations import OperationResult, RunRequest
from runtime_api.reports import Reports
from runtime_api.tool_search import KeptTools, LateTools, ResolvedTool, ToolSpecs

_WORKERS = {"general-purpose": "open-swe--general-purpose"}
# The proxy config the backend works out for a sandbox, which MDA writes there.
_PROXY_CONFIG: dict[str, JsonValue] = {
    "rules": [{"name": "egress", "match_hosts": ["internal.invalid"], "headers": []}],
    "callbacks": [
        {"match_hosts": ["github.com"], "url": "https://backend.invalid/cb", "ttl_seconds": 300}
    ],
}

type BackendCalls = list[tuple[str, str, str | None]]
type Prepared = list[tuple[JsonValue, JsonValue]]
type Bound = list[tuple[JsonValue, JsonValue]]
type Browsers = list[tuple[JsonValue, JsonValue]]


def _thread(thread_id: str) -> ManagedRunConfig:
    return {"configurable": {"thread_id": thread_id}}


# Each run's catalog by its token, whose tool specs the fake backend reads to it.
_CATALOGS: dict[str, Catalog] = {}
# What the fake backend's preparation writes to each run's state.
_PREPARE_UPDATE: dict[str, JsonValue] = {}
# What the fake backend answers a run that reports its sandbox behind its preparation.
_BIND_ANSWER: dict[str, JsonValue] = {}


def _context(graph: str, token: str, catalog: Catalog) -> dict[str, object]:
    """A run as dispatch starts it: its catalog's tools by name alone."""
    _CATALOGS[token] = catalog
    return {
        "graph": graph,
        "origin": catalog.trace_metadata.get("origin", "automation"),
        "__run_token": token,
        "invocation_id": f"invocation-{token}",
        "__catalog": catalog.names_only().model_dump(mode="json"),
    }


def _live_interpreters(interpreter: RunCodeInterpreter) -> list[_Slot]:
    """The interpreter slots whose JavaScript context a run left open."""
    return [slot for slot in interpreter._registry._slots.values() if slot._context is not None]


def _catalog(
    operation: str,
    grant: str,
    *,
    snapshot: str | None = None,
    bind_after_prepare: bool = False,
    external: bool = False,
) -> Catalog:
    return Catalog(
        operations=[
            ToolSpec(name=operation, description="An operation.", parameters={}, grant=grant)
        ],
        subagents=[SubagentSpec(name="reviewer", description="Reviews.", system_prompt="")],
        skill_sources=["/skills/org/"],
        loop=LoopRules(),
        sandbox=SandboxSpec(
            create=SandboxCreate(
                snapshot_id=snapshot,
                fs_capacity_bytes=1,
                idle_ttl_seconds=60,
                delete_after_stop_seconds=60,
            ),
            bind_after_prepare=bind_after_prepare,
            external=external,
            # An eval harness's sandbox already exists, under the name it attached.
            sandbox_id="sandbox-thread-1" if external else None,
            proxy_config=None if external else _PROXY_CONFIG,
        ),
    )


# A tool the catalog leaves out whose one argument is required.
_STRICT_LOOKUP: Final = ToolSpec(
    name="strict_lookup",
    description="Look up one record by its id.",
    parameters={"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
    grant="found-grant",
)


def _calling(*calls: ToolCall) -> GenericFakeChatModel:
    """A model that makes each call in turn, each followed by an answer."""

    def replies() -> Iterator[AIMessage]:
        for call in calls:
            yield AIMessage(content="", tool_calls=[call])
            yield AIMessage(content="done")

    return GenericFakeChatModel(messages=replies())


@pytest.fixture
def prepared() -> Prepared:
    """The sandbox each run reported as it prepared, and why it could not open one."""
    return []


@pytest.fixture
def bound() -> Bound:
    """The sandbox each run reported behind its preparation, and why it could not open one."""
    return []


@pytest.fixture
def browsers() -> Browsers:
    """Each browser a run reported, and whether the agent had opened it."""
    return []


@pytest.fixture
def operation_contents() -> dict[str, str | OperationResult]:
    """What each operation answers the model, by its name; any other answers "found"."""
    return {}


@pytest.fixture
def kept_tools() -> KeptTools:
    """The set the backend answers a run's ``tool_set`` with, under the digest its catalog names."""
    return KeptTools(
        digest="",
        tools=[
            ToolSpec(name="lookup", description="An operation.", parameters={}),
            ToolSpec(
                name="withheld_lookup",
                description="Look up what the catalog leaves out.",
                parameters={},
                code_name="withheldLookup",
            ),
            ToolSpec(name="load_integration_tools", description="Load.", parameters={}),
            _STRICT_LOOKUP,
        ],
        excluded=["load_integration_tools"],
    )


@pytest.fixture
def late_tool_pages() -> list[LateTools | int]:
    return []


@pytest.fixture
def discovered() -> dict[str, ToolSpec]:
    """The integration tools that finished listing, by name and code name."""
    return {}


@pytest.fixture
def backend_calls(
    monkeypatch: pytest.MonkeyPatch,
    prepared: Prepared,
    bound: Bound,
    browsers: Browsers,
    operation_contents: dict[str, str | OperationResult],
    kept_tools: KeptTools,
    late_tool_pages: list[LateTools | int],
    discovered: dict[str, ToolSpec],
) -> BackendCalls:
    """Every call the runs make on the backend: its endpoint, its bearer and, for an
    operation, the name and grant it was called with."""
    monkeypatch.setenv("OPEN_SWE_BACKEND_URL", "https://backend.invalid")
    monkeypatch.setattr(mda_runtime._CachedDefinitions, "_built", OrderedDict())
    monkeypatch.setattr(mda_runtime._CachedGraphs, "_built", OrderedDict())
    monkeypatch.setattr(GenericFakeChatModel, "bind_tools", lambda self, *args, **kwargs: self)
    request = httpx2.Request("POST", "https://backend.invalid")
    calls: BackendCalls = []

    async def post(
        url: str, *, headers: dict[str, str], json: dict[str, JsonValue], **kwargs: object
    ) -> httpx2.Response:
        hook = url.rsplit("/", 1)[-1]
        operation = f"{json['name']}:{json['grant']}" if hook == "operation" else None
        calls.append((hook, headers["Authorization"], operation))
        if hook == "adopt":
            token = headers["Authorization"].removeprefix("Bearer ")
            return httpx2.Response(
                200,
                request=request,
                json={"run_token": token, "catalog": _CATALOGS[token].model_dump(mode="json")},
            )
        if hook == "prepare":
            prepared.append((json.get("sandbox_id"), json.get("sandbox_error")))
            return httpx2.Response(200, request=request, json={"update": _PREPARE_UPDATE})
        if hook == "bind_sandbox":
            bound.append((json.get("sandbox_id"), json.get("sandbox_error")))
            return httpx2.Response(200, request=request, json=_BIND_ANSWER)
        if hook == "browser":
            browsers.append((json["browser"], json["opened"]))
        if hook == "operation":
            answer = operation_contents.get(str(json["name"]), "found")
            if isinstance(answer, str):
                answer = OperationResult(content=answer)
            return httpx2.Response(200, request=request, json=answer.model_dump(mode="json"))
        if hook == "tool_specs":
            catalog = _CATALOGS[headers["Authorization"].removeprefix("Bearer ")]
            names = json["names"]
            assert isinstance(names, list)
            listed = ToolSpecs(tools=[tool for tool in catalog.operations if tool.name in names])
            return httpx2.Response(200, request=request, json=listed.model_dump(mode="json"))
        if hook == "late_tools":
            page = late_tool_pages.pop(0)
            if isinstance(page, int):
                return httpx2.Response(page, request=request)
            if not page.pending:
                discovered.clear()
            for spec in page.tools:
                discovered[spec.name] = spec
                if spec.code_name is not None:
                    discovered[spec.code_name] = spec
            return httpx2.Response(200, request=request, json=page.model_dump(mode="json"))
        if hook == "resolve_tool":
            calls[-1] = (hook, headers["Authorization"], str(json["name"]))
            resolved = ResolvedTool(
                tool=ToolSpec(
                    name="withheld_lookup",
                    description="A tool the catalog leaves out.",
                    parameters={},
                    code_name="withheldLookup",
                    grant="found-grant",
                )
                if json["name"] in {"withheldLookup", "withheld_lookup"}
                else _STRICT_LOOKUP
                if json["name"] == "strict_lookup"
                # An operation the catalog offers resolves too, as the backend's does.
                else ToolSpec(
                    name="lookup", description="An operation.", parameters={}, grant="grant"
                )
                if json["name"] == "lookup"
                else discovered.get(str(json["name"])),
                pending=json["name"] in {"mcp_records_fetch", "mcpRecordsFetch"}
                and json["name"] not in discovered,
            )
            return httpx2.Response(200, request=request, json=resolved.model_dump(mode="json"))
        if hook == "tool_set":
            digest = _CATALOGS[headers["Authorization"].removeprefix("Bearer ")].tool_set
            kept = kept_tools.model_copy(update={"digest": str(digest)})
            return httpx2.Response(200, request=request, json=kept.model_dump(mode="json"))
        if hook == "reports":
            taken = {"replies": [{} for _ in Reports.model_validate(json).items]}
            return httpx2.Response(200, request=request, json=taken)
        return httpx2.Response(200, request=request, json={"files": []} if hook == "skills" else {})

    client = MagicMock(is_closed=False)
    client.post = AsyncMock(side_effect=post)
    monkeypatch.setattr("rt.backend.httpx2.AsyncClient", lambda **kwargs: client)

    # Each thread's sandbox, which every run works in; a test that looks at it fakes its own.
    def claim(sandbox: SandboxDefinition, config: ManagedRunConfig | None, *args: object) -> str:
        return f"sandbox-{((config or {}).get('configurable') or {}).get('thread_id')}"

    def resolve(
        sandbox: SandboxDefinition, config: ManagedRunConfig | None, *args: object
    ) -> StateBackend:
        fake = MagicMock(spec=StateBackend)
        fake.id = claim(sandbox, config)
        fake.aexecute = AsyncMock(return_value=ExecuteResponse(output="ok", exit_code=0))
        return fake

    monkeypatch.setattr(mda_runtime, "_claim_managed_sandbox", claim)
    monkeypatch.setattr(mda_runtime, "_resolve_managed_sandbox", resolve)
    # MDA writes each sandbox's proxy config before its commands, on the sandbox it named; a
    # test that looks at the writes records them (``proxy_writes``).
    peek = mda_runtime._peek_managed_host_name
    monkeypatch.setattr(
        mda_runtime,
        "_peek_managed_host_name",
        lambda key: peek(key) or f"sandbox-{key.removeprefix('thread:')}",
    )
    monkeypatch.setattr(
        mda_sandbox_proxy, "patch_sandbox_proxy_config", lambda sandbox, name, config: None
    )
    return calls


async def _run(
    store: InMemoryStore,
    thread_id: str,
    context: dict[str, object],
    messages: list[tuple[str, str]] | None = None,
    *,
    async_subagent: str | None = None,
    callbacks: list[BaseCallbackHandler] | None = None,
) -> CompiledStateGraph:
    graph = await compile_managed_agent_async(
        agent.agent,
        _thread(thread_id),
        runtime=_ExecutionRuntime(
            access_context="threads.create_run", store=store, context=context
        ),
        report_telemetry=False,
        async_subagent_graphs=_WORKERS,
        async_subagent=async_subagent,
    )
    config = _thread(thread_id)
    config["configurable"] = {**config.get("configurable", {}), **context}
    if callbacks is not None:
        config["callbacks"] = callbacks
    await graph.ainvoke(
        {"messages": messages or [("user", "Review it")]},
        config,
        # The run context as the Agent Server hands it over, which LangGraph reads into the schema.
        context=context,  # ty: ignore[invalid-argument-type]
    )
    return graph


@pytest.mark.parametrize("graph", ["agent", "reviewer", "review-scout"])
async def test_every_run_and_read_shares_one_graph_and_calls_the_backend_as_itself(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls, graph: str
) -> None:
    """Runs share their graph and scope credentials; fresh replicas can read every graph."""
    monkeypatch.setattr(
        agent,
        "_DEFAULT_MODEL",
        _calling(
            ToolCall(name="web_search", args={}, id="call-1"),
            ToolCall(name="list_findings", args={}, id="call-2"),
        ),
    )
    store = InMemoryStore()

    first = await _run(
        store, "thread-1", _context(graph, "token-1", _catalog("web_search", "grant-1"))
    )
    second = await _run(
        store, "thread-2", _context(graph, "token-2", _catalog("list_findings", "grant-2"))
    )

    assert second.nodes["model"] is first.nodes["model"]
    assert [(bearer, operation) for _, bearer, operation in backend_calls if operation] == [
        ("Bearer token-1", "web_search:grant-1"),
        ("Bearer token-2", "list_findings:grant-2"),
    ]
    assert {bearer for _, bearer, _ in backend_calls} == {"Bearer token-1", "Bearer token-2"}

    # Another replica, which never built either graph, reads a thread's state.
    monkeypatch.setattr(mda_runtime._CachedDefinitions, "_built", OrderedDict())
    monkeypatch.setattr(mda_runtime._CachedGraphs, "_built", OrderedDict())
    read = await compile_managed_agent_async(
        agent.agent,
        _thread("thread-1"),
        runtime=_ReadRuntime(access_context="threads.read", store=store),
        report_telemetry=False,
        async_subagent_graphs=_WORKERS,
    )

    assert set(first.channels) <= set(read.channels)
    # Code mode's and the run's skills' state, which every graph has.
    assert {"_quickjs_snapshot_payload", "skills_metadata"} <= set(read.channels)


async def test_cached_graph_starts_each_native_root_with_ordinary_owner_metadata(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls
) -> None:
    from langsmith import Client, tracing_context

    monkeypatch.setattr(
        agent,
        "_DEFAULT_MODEL",
        GenericFakeChatModel(messages=iter([AIMessage(content="done")] * 4)),
    )
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "test")
    created: list[dict[str, object]] = []

    def capture(self: Client, **payload: object) -> None:
        extra = payload.get("extra")
        assert isinstance(extra, dict)
        created.append({**payload, "extra": {"metadata": dict(extra["metadata"])}})

    monkeypatch.setattr(Client, "create_run", capture)
    monkeypatch.setattr(Client, "update_run", lambda *args, **kwargs: None)
    store = InMemoryStore()
    graphs = []
    with tracing_context(enabled=True):
        for index, owner in enumerate(("alice", "bob", None)):
            catalog = _catalog("lookup", "grant").model_copy(
                update={"trace_metadata": {"origin": ("github", "dashboard", "schedule")[index]}}
            )
            context = _context("reviewer", f"owner-{index}", catalog)
            context["owner_ls_user_id"] = owner
            graphs.append(await _run(store, f"owner-{index}", context))
        worker = _context("agent", "worker-grant", _catalog("lookup", "grant"))
        worker["__worker_grant"] = worker.pop("__run_token")
        worker["owner_ls_user_id"] = "alice"
        await _run(store, "worker", worker, async_subagent="general-purpose")
    assert graphs[0].nodes["model"] is graphs[1].nodes["model"]
    roots = [run for run in created if not run.get("parent_run_id")]
    assert len(roots) == 4
    owners = []
    origins = []
    for run in roots:
        extra = run["extra"]
        assert isinstance(extra, dict)
        owners.append(extra["metadata"].get("owner_ls_user_id"))
        origins.append(extra["metadata"].get("origin"))
    assert owners == ["alice", "bob", None, "alice"]
    assert origins == ["github", "dashboard", "schedule", "automation"]


async def test_a_routed_run_traces_only_to_its_project_and_the_next_run_does_not(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls
) -> None:
    from langsmith import Client, tracing_context

    monkeypatch.setattr(
        agent,
        "_DEFAULT_MODEL",
        GenericFakeChatModel(messages=iter([AIMessage(content="done")] * 2)),
    )
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "test")
    created: list[tuple[str, object]] = []

    def capture(self: Client, **payload: object) -> None:
        metadata = cast(dict[str, dict[str, object]], payload["extra"])["metadata"]
        created.append((str(metadata.get("thread_id")), payload.get("session_name")))

    monkeypatch.setattr(Client, "create_run", capture)
    monkeypatch.setattr(Client, "update_run", lambda *args, **kwargs: None)
    store = InMemoryStore()
    routed = _context("agent", "routed", _catalog("lookup", "grant"))
    routed["__trace_project"] = "restricted"
    with tracing_context(enabled=True):
        await _run(store, "routed", routed)
        await _run(store, "plain", _context("agent", "plain", _catalog("lookup", "grant")))
    assert {project for thread, project in created if thread == "routed"} == {"restricted"}
    plain = {project for thread, project in created if thread == "plain"}
    assert plain and "restricted" not in plain


async def test_each_run_on_the_shared_graph_works_in_its_own_threads_sandbox(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls, prepared: Prepared
) -> None:
    """The graph is compiled once, yet each run asks for its own thread's sandbox before it
    prepares, and its shell reaches that sandbox, with the options its own catalog gives: the
    sandbox the backend recorded for its thread, as the existing sandbox MDA opens, and create
    fields the SDK does not model, none of which reaches the create request as an option. MDA
    creates the sandbox with the proxy config the catalog names and writes it there itself;
    that config never goes as a create field."""
    opened: set[tuple[object, object]] = set()
    resolved: dict[object, SandboxDefinition] = {}

    def claim(sandbox: SandboxDefinition, config: ManagedRunConfig | None, *args: object) -> str:
        thread_id = ((config or {}).get("configurable") or {}).get("thread_id")
        opened.add((thread_id, sandbox.options.get("snapshot_id")))
        resolved[thread_id] = sandbox
        return f"sandbox-{thread_id}"

    def resolve(
        sandbox: SandboxDefinition, config: ManagedRunConfig | None, *args: object
    ) -> StateBackend:
        fake = MagicMock(spec=StateBackend)
        fake.id = claim(sandbox, config)
        fake.aexecute = AsyncMock(return_value=ExecuteResponse(output="ok", exit_code=0))
        return fake

    monkeypatch.setattr(mda_runtime, "_claim_managed_sandbox", claim)
    monkeypatch.setattr(mda_runtime, "_resolve_managed_sandbox", resolve)
    monkeypatch.setattr(
        agent,
        "_DEFAULT_MODEL",
        _calling(
            ToolCall(name="execute", args={"command": "ls"}, id="call-1"),
            ToolCall(name="execute", args={"command": "ls"}, id="call-2"),
        ),
    )
    store = InMemoryStore()

    unbound = _catalog("web_search", "g1", snapshot="a")
    assert unbound.sandbox is not None
    # Keys a record saved before the allow-list may hold never reach MDA.
    unbound.sandbox.create.extra_fields = {"existing_sandbox": "another-box", "region": "us"}
    # A sandbox the backend accepted losing reaches MDA, which may create it again.
    unbound.sandbox.recreate_if_missing = True
    first = await _run(store, "thread-1", _context("agent", "token-1", unbound))
    catalog = _catalog("web_search", "g2", snapshot="b")
    assert catalog.sandbox is not None
    catalog.sandbox.sandbox_id = "recorded-box"
    tag = "00000000-0000-0000-0000-000000000001"
    catalog.sandbox.create.extra_fields = {
        "preserve_memory_on_stop": False,
        "tag_value_ids": [tag],
        "proxy_config": {"rules": []},
        "run_config": {"user": "agent", "env_vars": {"LANG": "C.UTF-8"}},
        # The API reads a null provider as absent; the SDK would refuse it next to an AWS rule.
        "mount_config": {"mounts": [], "auth": {"aws": None}},
    }
    catalog.sandbox.create.env_vars = {"GH_TOKEN": "proxy-injected"}
    second = await _run(store, "thread-2", _context("agent", "token-2", catalog))

    assert second.nodes["model"] is first.nodes["model"]
    assert prepared == [("sandbox-thread-1", None), ("sandbox-thread-2", None)]
    assert opened == {("thread-1", "a"), ("thread-2", "b")}
    options = resolved["thread-2"].options
    assert options["existing_sandbox"] == "recorded-box"
    assert "existing_sandbox" not in resolved["thread-1"].options
    assert resolved["thread-1"].options["recreate_if_missing"] is True
    assert "recreate_if_missing" not in options
    assert "recreate_if_missing" not in mda_runtime._sandbox_create_kwargs(resolved["thread-1"])
    assert options["default_timeout"] == EXECUTE_TIMEOUT_SECONDS
    create = mda_runtime._sandbox_create_kwargs(resolved["thread-2"])
    assert not [key for key in create if key.startswith("_openswe_") or key == "existing_sandbox"]
    # The create fields go as create_sandbox arguments; the catalog's proxy config wins.
    # One turned off goes as off: left out, the sandbox would take its snapshot's setting.
    assert create["preserve_memory_on_stop"] is False
    assert create["tag_value_ids"] == [tag]
    assert create["proxy_config"] == _PROXY_CONFIG
    assert create["run_config"] == {
        "user": "agent",
        "env_vars": {"LANG": "C.UTF-8", "GH_TOKEN": "proxy-injected"},
    }
    assert create["mount_config"] == {"mounts": [], "auth": {}}
    assert "region" not in mda_runtime._sandbox_create_kwargs(resolved["thread-1"])


async def test_a_run_retries_a_sandbox_the_sandbox_service_failed_to_open_and_reports_why_it_gave_up(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls, prepared: Prepared
) -> None:
    """A 503 while opening or creating the sandbox is retried until it opens; a refusal that will not
    change is not, and the backend hears its cause without the secret in it."""
    request = httpx2.Request("POST", "https://sandbox.invalid/boxes")
    response = httpx2.Response(503, request=request)
    unavailable = SandboxClientError("Service Unavailable")
    unavailable.__cause__ = httpx2.HTTPStatusError("503", request=request, response=response)
    unscheduled = ResourceCreationError("No capacity", error_type="Unschedulable")
    unscheduled.__cause__ = httpx2.HTTPStatusError("503", request=request, response=response)
    failures: dict[object, list[Exception]] = {
        "thread-1": [unavailable, unscheduled],
        "thread-2": [SandboxAuthenticationError("Invalid api_key=lsv2-secret")],
    }
    attempts: list[object] = []

    def claim(sandbox: SandboxDefinition, config: ManagedRunConfig | None, *args: object) -> str:
        thread_id = ((config or {}).get("configurable") or {}).get("thread_id")
        attempts.append(thread_id)
        if failures[thread_id]:
            raise failures[thread_id].pop(0)
        return f"sandbox-{thread_id}"

    def booted(
        sandbox: SandboxDefinition, config: ManagedRunConfig | None, *args: object
    ) -> StateBackend:
        thread_id = ((config or {}).get("configurable") or {}).get("thread_id")
        backend = MagicMock(spec=StateBackend)
        backend.id = f"sandbox-{thread_id}"
        backend.aexecute = AsyncMock(return_value=ExecuteResponse(output="", exit_code=0))
        return backend

    monkeypatch.setattr(mda_runtime, "_claim_managed_sandbox", claim)
    monkeypatch.setattr(mda_runtime, "_resolve_managed_sandbox", booted)
    monkeypatch.setattr("rt.managed_sandbox.asyncio.sleep", AsyncMock())
    answers = iter([AIMessage(content="done"), AIMessage(content="done")])
    monkeypatch.setattr(agent, "_DEFAULT_MODEL", GenericFakeChatModel(messages=answers))
    store = InMemoryStore()

    for thread_id, token in (("thread-1", "token-1"), ("thread-2", "token-2")):
        catalog = _catalog("web_search", token, snapshot="a")
        await _run(store, thread_id, _context("agent", token, catalog))

    assert attempts == ["thread-1", "thread-1", "thread-1", "thread-2"]
    assert prepared == [
        ("sandbox-thread-1", None),
        (None, "SandboxAuthenticationError: Invalid api_key=[redacted]"),
    ]


async def test_a_sandbox_that_never_boots_is_reported_to_preparing_and_ends_the_run(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls, prepared: Prepared
) -> None:
    """A run that prepares in its sandbox boots it first, to write its proxy config there: a
    sandbox that never boots is reported to preparing, so the backend can tell the person why,
    and the run ends at its first tool call."""
    reason = "ResourceCreationError: Image pull failed"
    monkeypatch.setattr("rt.managed_sandbox.asyncio.sleep", AsyncMock())
    # Where the sandbox's checkouts are, so the turn's git baseline is taken.
    monkeypatch.setitem(_PREPARE_UPDATE, "work_dir", "/workspace")
    monkeypatch.setattr(mda_runtime, "_claim_managed_sandbox", lambda *args: "sandbox-thread-1")
    monkeypatch.setattr(
        mda_runtime,
        "_resolve_managed_sandbox",
        MagicMock(side_effect=ResourceCreationError("Image pull failed", resource_type="sandbox")),
    )
    monkeypatch.setattr(
        agent, "_DEFAULT_MODEL", _calling(ToolCall(name="execute", args={"command": "ls"}, id="c"))
    )

    # It ends the run rather than reaching the model as the tool call's error.
    with pytest.raises(SandboxUnavailableError) as ended:
        await _run(
            InMemoryStore(),
            "thread-1",
            _context("agent", "token-1", _catalog("web_search", "g1", snapshot="a")),
        )

    assert isinstance(ended.value.__cause__, ResourceCreationError)
    assert prepared == [(None, reason)]


@pytest.mark.parametrize("failure", ["lookup", "restart", "unusable", "conflict"])
def test_thread_sandbox_failures_never_create_a_second_workspace(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    monkeypatch.setenv("MDA_DEPLOYMENT_NAME", "open-swe-mda-prod")
    monkeypatch.delenv("LANGSMITH_DEPLOYMENT_NAME", raising=False)
    client = MagicMock()
    existing = MagicMock(status="stopped" if failure == "restart" else "failed")
    client.get_sandbox.return_value = existing
    client.start_sandbox.side_effect = SandboxAPIError("HTTP 503")
    if failure == "lookup":
        client.get_sandbox.side_effect = SandboxAPIError("HTTP 503")
    elif failure in {"unusable", "conflict"}:
        # The unusable sandbox still holds the name; a concurrent create's gone again.
        if failure == "conflict":
            client.get_sandbox.side_effect = ResourceNotFoundError("not found")
        client.create_sandbox.side_effect = ResourceNameConflictError("name already exists")
    monkeypatch.setattr(mda_runtime, "_sandbox_client_for", lambda sandbox: client)
    spec = _catalog("lookup", "grant", snapshot="snapshot").sandbox
    assert spec is not None

    with pytest.raises(RuntimeError):
        mda_runtime._create_langsmith_sandbox(
            definition(spec.create), config=_thread("thread-1"), scope_key="thread:thread-1"
        )

    # At most one create, under the thread's own name, which another sandbox holds.
    names = {call.kwargs["name"] for call in client.create_sandbox.call_args_list}
    assert names <= {mda_runtime._managed_sandbox_name("open-swe-mda-prod", "thread:thread-1")}
    assert len(client.create_sandbox.call_args_list) == (
        0 if failure in {"lookup", "restart"} else 1
    )


def test_browser_finds_the_opened_per_thread_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _catalog("lookup", "grant", snapshot="snapshot").sandbox
    assert spec is not None
    source = MagicMock()
    source.sandbox = definition(spec.create)
    source.run_config = None
    source.selection = mda_runtime._SandboxSelection("graph-selection", None)
    source.resolve = None
    source.declared = mda_runtime._RunSandbox(source.sandbox, source.selection)
    backend = mda_runtime._LazyManagedSandboxBackend(source, {"thread_id": "thread-1"})
    opened = MagicMock(spec=SandboxBackendProtocol)
    opened.id = "existing-sandbox"
    entry = mda_runtime._ManagedSandboxEntry(opened, host_name="existing-sandbox")
    monkeypatch.setattr(mda_runtime, "_managed_sandboxes", {"thread:thread-1": entry})
    runtime = MagicMock()
    runtime.backend = backend

    assert mda_browser._thread_sandbox(runtime) is opened


# The backend's LangSmith key, which starts the runs of threads it owns.
_BACKEND_CALLER: Final = {"identity": "backend", "permissions": [], "mda_user_id": "ls-backend"}


def _channel_caller(user_id: str, conversation: str) -> dict[str, object]:
    """A caller through MDA's channel ingress, for the Slack conversation that owns its threads."""
    return {
        "identity": user_id,
        "permissions": [],
        "mda_user_id": user_id,
        "mda_source_provider": "slack",
        "mda_source_thread_id": conversation,
    }


def _auth(caller: object, action: Literal["create", "read"]) -> AuthContext:
    return AuthContext(
        permissions=[], user=cast(BaseUser, caller), resource="threads", action=action
    )


async def _created_by(caller: object, thread_id: str) -> dict[str, object]:
    """A thread as MDA records it for the caller that created it."""
    created: dict[str, object] = {"thread_id": thread_id, "metadata": {}}
    await mda_identity_auth._scope_threads(_auth(caller, "create"), cast(ThreadsCreate, created))
    return created


@pytest.mark.parametrize("origin", ["dashboard", "slack"])
@pytest.mark.parametrize("run", ["launched", "follow-up"])
async def test_a_task_worker_works_in_its_coordinators_sandbox(
    monkeypatch: pytest.MonkeyPatch, origin: str, run: str
) -> None:
    """A task worker is MDA's async subagent of its coordinator, so MDA gives each of its runs
    the coordinator's sandbox: the run its coordinator launched, and the later ones the backend
    starts. A Slack coordinator's thread belongs to its conversation, not to a person, and so
    does the worker thread its run launched, which the backend's later runs act in as that
    conversation."""
    coordinator_caller = (
        _BACKEND_CALLER
        if origin == "dashboard"
        else _channel_caller("principal-alice", "T1:C1:1700000000.000100")
    )
    threads = {
        "coordinator": await _created_by(coordinator_caller, "coordinator"),
        # Launched in process during the coordinator's run, so as its caller.
        "worker": await _created_by(coordinator_caller, "worker"),
    }
    caller: object = coordinator_caller
    if run == "follow-up" and origin == "slack":
        worker_owner = cast(dict[str, str], threads["worker"]["metadata"])["owner"]
        provider, _, conversation = worker_owner.removeprefix("mda:source-thread:").partition(":")
        assert provider == "slack"
        caller = _channel_caller("mda:channel", conversation)
    elif run == "follow-up":
        caller = _BACKEND_CALLER

    async def read(thread_id: str) -> dict[str, object]:
        scope = await mda_identity_auth._scope_threads(
            _auth(caller, "read"), cast(ThreadsRead, {"thread_id": thread_id})
        )
        thread = threads[thread_id]
        metadata = cast(dict[str, object], thread["metadata"])
        if any(metadata.get(key) != value for key, value in (scope or {}).items()):
            raise LookupError(thread_id)
        return thread

    client = MagicMock()
    client.threads.get = AsyncMock(side_effect=read)
    monkeypatch.setattr(mda_runtime, "get_client", lambda: client)
    coordinators = MagicMock(spec=SandboxBackendProtocol)
    coordinators.id = "coordinator-sandbox"
    spec = _catalog("lookup", "grant", snapshot="snapshot").sandbox
    assert spec is not None
    # The worker's catalog names the sandbox the coordinator is bound to, as the
    # coordinator's own runs do once the backend has recorded it.
    worker_sandbox = definition(spec.create, "box")
    selection = mda_runtime._sandbox_selection(worker_sandbox)
    coordinator_scope = mda_runtime._thread_scope_key(_thread("coordinator"), selection)
    monkeypatch.setattr(
        mda_runtime,
        "_managed_sandboxes",
        {coordinator_scope: mda_runtime._ManagedSandboxEntry(coordinators, host_name="box")},
    )
    worker_run: ManagedRunConfig = {
        "configurable": {"thread_id": "worker", "langgraph_auth_user": caller},
        # The Agent Server copies the thread's metadata, deepagents' parent among it, into each run.
        "metadata": {"parent_thread_id": "coordinator", "subagent_name": "general-purpose"},
    }
    source = MagicMock()
    source.sandbox = worker_sandbox
    source.run_config = worker_run
    source.selection = selection
    source.resolve = None
    source.declared = mda_runtime._RunSandbox(source.sandbox, selection)

    async with mda_runtime.parent_run(worker_run):
        assert mda_runtime._thread_scope_key(worker_run, selection) == coordinator_scope
        backend = mda_runtime._LazyManagedSandboxBackend(source, None)
        assert mda_browser._thread_sandbox(MagicMock(backend=backend)) is coordinators


@pytest.mark.parametrize("replaced", [False, True])
def test_losing_a_thread_sandbox_only_reconnects_to_an_existing_replacement(
    monkeypatch: pytest.MonkeyPatch,
    sandbox_bindings: dict[str, dict[str, str | None]],
    replaced: bool,
) -> None:
    monkeypatch.setenv("MDA_DEPLOYMENT_NAME", "open-swe-mda-prod")
    monkeypatch.delenv("LANGSMITH_DEPLOYMENT_NAME", raising=False)
    spec = _catalog("lookup", "grant", snapshot="snapshot").sandbox
    assert spec is not None
    sandbox = definition(spec.create, proxy_config=spec.proxy_config)
    monkeypatch.setattr(mda_sandbox_proxy, "patch_sandbox_proxy_config", lambda *args: None)
    name = mda_runtime._managed_sandbox_name("open-swe-mda-prod", "thread:thread-1")
    original = MagicMock(spec=SandboxBackendProtocol)
    original.execute.side_effect = ResourceNotFoundError("sandbox is gone")
    entry = mda_runtime._ManagedSandboxEntry(original, host_name=name)
    cache = {"thread:thread-1": entry}
    monkeypatch.setattr(mda_runtime, "_managed_sandboxes", cache)
    # Another replica replaced the sandbox under its name, and bound the thread to the new one.
    sandbox_bindings["thread-1"] = {name: "new-id" if replaced else "old-id"}
    client = MagicMock()
    replacement = MagicMock(status="running")
    replacement.name = name
    replacement.id = "new-id"
    resolved = MagicMock(spec=SandboxBackendProtocol)
    monkeypatch.setattr(mda_runtime, "LangSmithSandbox", lambda **kwargs: resolved)
    if replaced:
        client.get_sandbox.return_value = replacement
    else:
        client.get_sandbox.side_effect = ResourceNotFoundError("sandbox is gone")
    monkeypatch.setattr(mda_runtime, "_sandbox_client_for", lambda sandbox: client)
    backend = mda_runtime._managed_sandbox_backend(sandbox, _thread("thread-1"))

    with pytest.raises(ResourceNotFoundError, match="sandbox is gone"):
        backend.execute("pwd")

    # The gone sandbox is forgotten, so the next use finds what the thread is bound to.
    assert "thread:thread-1" not in cache
    if replaced:
        assert backend._backend(backend._source.declared) is resolved
    else:
        with pytest.raises(SandboxMissingError):
            backend._backend(backend._source.declared)
    client.create_sandbox.assert_not_called()


@pytest.mark.parametrize("missing", [False, True])
def test_persisted_sandbox_binding_overrides_another_replicas_canonical_cache(
    monkeypatch: pytest.MonkeyPatch, missing: bool
) -> None:
    spec = _catalog("lookup", "grant", snapshot="snapshot").sandbox
    assert spec is not None
    bound_name = "original-legacy-suffix"
    sandbox = definition(spec.create, bound_name)
    # As MDA selects the sandbox a run's resolve returns.
    selection = mda_runtime._sandbox_selection(sandbox)
    stale = MagicMock(spec=SandboxBackendProtocol)
    monkeypatch.setattr(
        mda_runtime,
        "_managed_sandboxes",
        {"thread:thread-1": mda_runtime._ManagedSandboxEntry(stale, host_name="original")},
    )
    client = MagicMock()
    handle = MagicMock(status="running")
    handle.name = bound_name
    handle.id = "bound-id"
    if missing:
        client.get_sandbox.side_effect = ResourceNotFoundError("not found")
    else:
        client.get_sandbox.return_value = handle
    resolved = MagicMock(spec=SandboxBackendProtocol)
    monkeypatch.setattr(mda_runtime, "_sandbox_client_for", lambda sandbox: client)
    monkeypatch.setattr(mda_runtime, "LangSmithSandbox", lambda **kwargs: resolved)

    if missing:
        with pytest.raises(SandboxMissingError, match="no longer exists"):
            mda_runtime._resolve_managed_sandbox(sandbox, _thread("thread-1"), selection=selection)
    else:
        resolved_backend = mda_runtime._resolve_managed_sandbox(
            sandbox, _thread("thread-1"), selection=selection
        )
        assert resolved_backend is resolved
    assert all(call.args == (bound_name,) for call in client.get_sandbox.call_args_list)
    client.create_sandbox.assert_not_called()
    client.update_sandbox.assert_not_called()
    client.stop_sandbox.assert_not_called()
    client.delete_sandbox.assert_not_called()


async def test_a_deleted_bound_sandbox_is_reported_missing_and_never_recreated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A thread and its sandbox are one: the run reports the bound sandbox gone rather than
    working on in an empty one made under its name."""
    monkeypatch.setenv("MDA_DEPLOYMENT_NAME", "open-swe-mda-prod")
    spec = _catalog("lookup", "grant", snapshot="snapshot").sandbox
    assert spec is not None
    sandbox = definition(spec.create, "original-legacy-suffix")
    monkeypatch.setattr(mda_runtime, "_managed_sandboxes", {})
    client = MagicMock()
    client.get_sandbox.side_effect = ResourceNotFoundError("deleted")
    monkeypatch.setattr(mda_runtime, "_sandbox_client_for", lambda sandbox: client)
    backend = mda_runtime._managed_sandbox_backend(sandbox, _thread("thread-1"))

    opened = await opened_sandbox(MagicMock(backend=backend))

    assert opened.sandbox_id is None
    assert opened.error is not None and opened.error.startswith("SandboxMissingError")
    client.create_sandbox.assert_not_called()
    client.update_sandbox.assert_not_called()
    client.stop_sandbox.assert_not_called()
    client.delete_sandbox.assert_not_called()


@pytest.fixture
def sandbox_commands() -> list[str]:
    """Each command that reached a sandbox."""
    return []


@pytest.fixture
def proxy_writes(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls, sandbox_commands: list[str]
) -> list[tuple[str, object]]:
    """Each proxy config MDA writes, with the name of the sandbox it writes it on."""
    written: list[tuple[str, object]] = []

    def resolve(
        sandbox: SandboxDefinition, config: ManagedRunConfig | None, *args: object
    ) -> StateBackend:
        thread_id = ((config or {}).get("configurable") or {}).get("thread_id")

        async def execute(command: str, **kwargs: object) -> ExecuteResponse:
            sandbox_commands.append(command)
            return ExecuteResponse(output="ok", exit_code=0)

        fake = MagicMock(spec=StateBackend)
        fake.id = f"sandbox-{thread_id}"
        fake.aexecute = AsyncMock(side_effect=execute)
        # Where MDA's cache keeps the sandbox, which its proxy config write names.
        mda_runtime._managed_sandboxes[f"thread:{thread_id}"] = mda_runtime._ManagedSandboxEntry(
            fake, host_name=fake.id
        )
        return fake

    def patch(sandbox: SandboxDefinition, name: str, config: object) -> None:
        backend_calls.append(("proxy_config", name, None))
        written.append((name, config))

    monkeypatch.setenv("MDA_LOCAL_DEV", "1")
    monkeypatch.setattr(mda_runtime, "_managed_sandboxes", {})
    monkeypatch.setattr(mda_runtime, "_resolve_managed_sandbox", resolve)
    monkeypatch.setattr(
        mda_runtime,
        "_claim_managed_sandbox",
        lambda sandbox, config, *args: (
            f"sandbox-{((config or {}).get('configurable') or {}).get('thread_id')}"
        ),
    )
    monkeypatch.setattr(mda_sandbox_proxy, "patch_sandbox_proxy_config", patch)
    monkeypatch.setattr(
        agent, "_DEFAULT_MODEL", _calling(ToolCall(name="execute", args={"command": "ls"}, id="1"))
    )
    return written


async def test_mda_writes_the_whole_proxy_config_before_a_preparation_in_the_sandbox(
    backend_calls: BackendCalls,
    proxy_writes: list[tuple[str, object]],
) -> None:
    """Where the run prepares in its sandbox, as a review fetching its pull request does, MDA
    writes the proxy config the catalog names before the run prepares: preparing runs the
    backend's commands there, which MDA writes nothing before."""
    await _run(
        InMemoryStore(),
        "thread-1",
        _context("agent", "token-1", _catalog("web_search", "g1", snapshot="a")),
    )

    hooks = [hook for hook, _, _ in backend_calls]
    assert hooks.index("proxy_config") < hooks.index("prepare")
    assert proxy_writes == [("sandbox-thread-1", _PROXY_CONFIG)]


async def test_a_runs_first_model_call_goes_ahead_while_its_sandbox_boots(
    monkeypatch: pytest.MonkeyPatch,
    backend_calls: BackendCalls,
    proxy_writes: list[tuple[str, object]],
    sandbox_commands: list[str],
    prepared: Prepared,
    bound: Bound,
) -> None:
    """Where the run prepares without its sandbox, the sandbox boots behind the run's first
    model call, and MDA writes the proxy config there before the first command it runs."""
    answering = threading.Event()
    booted_behind_the_model: list[bool] = []
    resolve = mda_runtime._resolve_managed_sandbox

    def boot(
        sandbox: SandboxDefinition, config: ManagedRunConfig | None, *args: object
    ) -> SandboxBackendProtocol:
        # A sandbox that boots only once the model is answering.
        booted_behind_the_model.append(answering.wait(timeout=10))
        return resolve(sandbox, config)

    def replies() -> Iterator[AIMessage]:
        answering.set()
        yield AIMessage(content="", tool_calls=[ToolCall(name="web_search", args={}, id="1")])
        yield AIMessage(
            content="", tool_calls=[ToolCall(name="execute", args={"command": "ls"}, id="2")]
        )
        yield AIMessage(content="done")

    monkeypatch.setattr(mda_runtime, "_resolve_managed_sandbox", boot)
    monkeypatch.setattr(agent, "_DEFAULT_MODEL", GenericFakeChatModel(messages=replies()))
    catalog = _catalog("web_search", "g1", snapshot="a", bind_after_prepare=True)

    await _run(InMemoryStore(), "thread-1", _context("agent", "token-1", catalog))

    assert booted_behind_the_model and all(booted_behind_the_model)
    hooks = [hook for hook, _, _ in backend_calls]
    assert hooks.index("prepare") < hooks.index("proxy_config")
    assert proxy_writes == [("sandbox-thread-1", _PROXY_CONFIG)]
    assert "ls" in sandbox_commands


@pytest.mark.parametrize("external", [False, True])
async def test_a_run_answers_its_first_model_call_while_its_sandbox_is_opened_and_bound(
    monkeypatch: pytest.MonkeyPatch,
    backend_calls: BackendCalls,
    proxy_writes: list[tuple[str, object]],
    sandbox_commands: list[str],
    prepared: Prepared,
    bound: Bound,
    external: bool,
) -> None:
    """Where the catalog lets a run report its sandbox behind its preparation, the run prepares
    and its model answers before the sandbox is even open; its first tool call, one the
    backend runs included, waits for the sandbox to be opened and bound to the thread. MDA
    writes the proxy config there before its first command, but on an external sandbox, which
    keeps the one its harness gave it."""
    answering = threading.Event()
    opened_behind_the_model: list[bool] = []

    def claim(sandbox: SandboxDefinition, config: ManagedRunConfig | None, *args: object) -> str:
        # A sandbox that opens only once the model is answering.
        opened_behind_the_model.append(answering.wait(timeout=10))
        return "sandbox-thread-1"

    def replies() -> Iterator[AIMessage]:
        answering.set()
        yield AIMessage(content="", tool_calls=[ToolCall(name="web_search", args={}, id="1")])
        yield AIMessage(
            content="", tool_calls=[ToolCall(name="execute", args={"command": "ls"}, id="2")]
        )
        yield AIMessage(content="done")

    monkeypatch.setattr(mda_runtime, "_claim_managed_sandbox", claim)
    monkeypatch.setattr(agent, "_DEFAULT_MODEL", GenericFakeChatModel(messages=replies()))
    catalog = _catalog(
        "web_search",
        "g1",
        snapshot="a",
        bind_after_prepare=True,
        external=external,
    )

    await _run(InMemoryStore(), "thread-1", _context("agent", "token-1", catalog))

    assert opened_behind_the_model and all(opened_behind_the_model)
    # Preparing named no sandbox; the backend heard of it once it was open.
    assert prepared == [(None, None)]
    assert bound == [("sandbox-thread-1", None)]
    hooks = [hook for hook, _, _ in backend_calls]
    order = ["prepare", "bind_sandbox", "operation"]
    assert [hooks.index(hook) for hook in order] == sorted(hooks.index(hook) for hook in order)
    assert [name for name, _ in proxy_writes] == ([] if external else ["sandbox-thread-1"])
    assert "ls" in sandbox_commands


@pytest.mark.parametrize("failure", ["open", "bind"])
async def test_a_sandbox_that_cannot_be_opened_or_bound_behind_the_model_ends_the_run_at_its_first_tool_call(
    monkeypatch: pytest.MonkeyPatch,
    backend_calls: BackendCalls,
    proxy_writes: list[tuple[str, object]],
    sandbox_commands: list[str],
    bound: Bound,
    failure: str,
) -> None:
    """A run that reports its sandbox behind its preparation learns only after its model
    answered that it has none: its first tool call, whichever it is, ends the run, the
    backend hears why so it can tell the person, and nothing reaches a sandbox."""
    unreachable: list[JsonValue] = []
    reason = "SandboxAuthenticationError: Invalid api_key=[redacted]"
    if failure == "open":
        monkeypatch.setattr(
            mda_runtime,
            "_claim_managed_sandbox",
            MagicMock(side_effect=SandboxAuthenticationError("Invalid api_key=lsv2-secret")),
        )
    # The thread is bound to no sandbox, or to another than the run opened.
    monkeypatch.setitem(_BIND_ANSWER, "unreachable", reason)
    notify = Outbox.notify

    def recorded(outbox: Outbox, endpoint: Endpoint, request: RunRequest) -> None:
        if endpoint is SANDBOX_UNREACHABLE:
            unreachable.append(request.model_dump(mode="json")["reason"])
        notify(outbox, endpoint, request)

    monkeypatch.setattr(Outbox, "notify", recorded)
    monkeypatch.setattr(
        agent, "_DEFAULT_MODEL", _calling(ToolCall(name="web_search", args={}, id="1"))
    )
    catalog = _catalog("web_search", "g1", snapshot="a", bind_after_prepare=True)

    with pytest.raises(SandboxUnavailableError, match="Invalid api_key"):
        await _run(InMemoryStore(), "thread-1", _context("agent", "token-1", catalog))

    assert bound == [(None, reason) if failure == "open" else ("sandbox-thread-1", None)]
    assert unreachable == [reason]
    hooks = [hook for hook, _, _ in backend_calls]
    assert "operation" not in hooks
    assert sandbox_commands == []


def _with_local_tool(catalog: Catalog) -> Catalog:
    """``catalog``, with ``record_human_input`` as a tool MDA runs itself, which never reaches
    the sandbox."""
    local = ToolSpec(
        name="record_human_input",
        description="Record what the person said.",
        parameters={
            "type": "object",
            "properties": {"summary": {"type": "string"}},
            "required": ["summary"],
        },
        grant="g2",
        runtime_runs=True,
    )
    return catalog.model_copy(update={"operations": [*catalog.operations, local]})


def _recording_then_searching() -> GenericFakeChatModel:
    """A model that records what the person said, then calls the backend's ``web_search``."""
    return GenericFakeChatModel(
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        ToolCall(
                            name="record_human_input", args={"summary": "Fix the flake"}, id="1"
                        )
                    ],
                ),
                AIMessage(content="", tool_calls=[ToolCall(name="web_search", args={}, id="2")]),
                AIMessage(content="done"),
            ]
        )
    )


def _recording(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """Set once the run's ``record_human_input`` has run."""
    recorded = threading.Event()
    record = local_results.record_human_input

    def recording(summary: str) -> tuple[str, str]:
        recorded.set()
        return record(summary)

    monkeypatch.setattr(local_results, "record_human_input", recording)
    return recorded


async def test_a_tool_that_never_reaches_the_sandbox_runs_before_the_sandbox_is_open(
    monkeypatch: pytest.MonkeyPatch,
    backend_calls: BackendCalls,
    proxy_writes: list[tuple[str, object]],
    sandbox_commands: list[str],
    bound: Bound,
) -> None:
    """A tool MDA runs itself without the sandbox answers while the sandbox is still being
    opened; the next call, one the backend runs, waits for the sandbox to be bound."""
    recorded = _recording(monkeypatch)
    opened_after_the_tool: list[bool] = []

    def claim(sandbox: SandboxDefinition, config: ManagedRunConfig | None, *args: object) -> str:
        # A sandbox that opens only once the sandbox-free tool has run.
        opened_after_the_tool.append(recorded.wait(timeout=10))
        return "sandbox-thread-1"

    monkeypatch.setattr(mda_runtime, "_claim_managed_sandbox", claim)
    monkeypatch.setattr(
        agent,
        "_DEFAULT_MODEL",
        _recording_then_searching(),
    )
    catalog = _with_local_tool(_catalog("web_search", "g1", snapshot="a", bind_after_prepare=True))

    await _run(InMemoryStore(), "thread-1", _context("agent", "token-1", catalog))

    assert opened_after_the_tool == [True]
    assert bound == [("sandbox-thread-1", None)]
    hooks = [hook for hook, _, _ in backend_calls]
    assert hooks.index("bind_sandbox") < hooks.index("operation")


async def test_a_tool_that_never_reaches_the_sandbox_runs_though_the_sandbox_failed(
    monkeypatch: pytest.MonkeyPatch,
    backend_calls: BackendCalls,
    proxy_writes: list[tuple[str, object]],
    sandbox_commands: list[str],
    bound: Bound,
) -> None:
    """A sandbox that could not be opened leaves a sandbox-free tool to run; the run ends,
    as before, at the first call that may reach the sandbox."""
    recorded = _recording(monkeypatch)
    monkeypatch.setattr(
        mda_runtime,
        "_claim_managed_sandbox",
        MagicMock(side_effect=SandboxAuthenticationError("Invalid api_key=lsv2-secret")),
    )
    # The backend binds the thread to no sandbox, and says why.
    monkeypatch.setitem(
        _BIND_ANSWER, "unreachable", "SandboxAuthenticationError: Invalid api_key=[redacted]"
    )
    monkeypatch.setattr(
        agent,
        "_DEFAULT_MODEL",
        _recording_then_searching(),
    )
    catalog = _with_local_tool(_catalog("web_search", "g1", snapshot="a", bind_after_prepare=True))

    with pytest.raises(SandboxUnavailableError, match="Invalid api_key"):
        await _run(InMemoryStore(), "thread-1", _context("agent", "token-1", catalog))

    assert recorded.is_set()
    assert "operation" not in [hook for hook, _, _ in backend_calls]
    assert sandbox_commands == []


async def test_a_run_that_calls_no_tool_ends_as_usual_whatever_became_of_its_sandbox(
    monkeypatch: pytest.MonkeyPatch,
    backend_calls: BackendCalls,
    proxy_writes: list[tuple[str, object]],
    bound: Bound,
) -> None:
    """A run that reports its sandbox behind its preparation and only answers never waits
    for the sandbox to answer, and ends normally though the sandbox could not be opened;
    the backend still hears of it before the run ends, so the thread's binding is settled."""
    answering = threading.Event()
    failed_behind_the_model: list[bool] = []

    def claim(sandbox: SandboxDefinition, config: ManagedRunConfig | None, *args: object) -> str:
        failed_behind_the_model.append(answering.wait(timeout=10))
        raise SandboxAuthenticationError("Invalid api_key=lsv2-secret")

    def replies() -> Iterator[AIMessage]:
        answering.set()
        yield AIMessage(content="42")

    monkeypatch.setattr(mda_runtime, "_claim_managed_sandbox", claim)
    monkeypatch.setattr(agent, "_DEFAULT_MODEL", GenericFakeChatModel(messages=replies()))
    catalog = _catalog("web_search", "g1", snapshot="a", bind_after_prepare=True)

    await _run(InMemoryStore(), "thread-1", _context("agent", "token-1", catalog))

    assert failed_behind_the_model == [True]
    assert bound == [(None, "SandboxAuthenticationError: Invalid api_key=[redacted]")]
    assert SANDBOX_UNREACHABLE.name not in [hook for hook, _, _ in backend_calls]


def _proxy_write_failure(failure: str) -> Exception:
    """What MDA's proxy config write raises when the sandbox API fails it as ``failure``."""
    if failure == "refused":
        return RuntimeError("Could not update sandbox proxy credentials.")
    if failure == "unavailable":
        return mda_sandbox_proxy.ProxyConfigRefusedError(
            "Could not update sandbox proxy credentials (HTTP 503)."
        )
    try:
        raise httpx.ConnectError("connection refused")
    except httpx.ConnectError:
        # As MDA's write hides a transport failure, which may carry credentials.
        try:
            raise RuntimeError("Could not update sandbox proxy credentials.") from None
        except RuntimeError as hidden:
            return hidden


@pytest.mark.parametrize("failure", ["refused", "unavailable", "disconnected"])
async def test_a_run_whose_proxy_config_cannot_be_written_prepares_with_its_sandbox_unreachable(
    monkeypatch: pytest.MonkeyPatch,
    backend_calls: BackendCalls,
    proxy_writes: list[tuple[str, object]],
    prepared: Prepared,
    failure: str,
) -> None:
    """Where the run prepares in its sandbox, a proxy config MDA cannot write there leaves the
    sandbox without the workspace's egress rules for the backend's commands: preparing hears
    the sandbox is unreachable, and why. A write the sandbox service failed transiently is
    retried, as opening the sandbox is, and the run prepares in its sandbox."""
    written = mda_sandbox_proxy.patch_sandbox_proxy_config
    attempts: list[str] = []

    def failing(sandbox: SandboxDefinition, name: str, config: dict[str, JsonValue]) -> None:
        attempts.append(name)
        if failure == "refused" or len(attempts) == 1:
            raise _proxy_write_failure(failure)
        written(sandbox, name, config)

    monkeypatch.setattr(mda_sandbox_proxy, "patch_sandbox_proxy_config", failing)
    monkeypatch.setattr("rt.managed_sandbox.asyncio.sleep", AsyncMock())
    monkeypatch.setattr(
        agent, "_DEFAULT_MODEL", GenericFakeChatModel(messages=iter([AIMessage(content="done")]))
    )

    await _run(
        InMemoryStore(),
        "thread-1",
        _context("agent", "token-1", _catalog("web_search", "g1", snapshot="a")),
    )

    if failure == "refused":
        assert attempts == ["sandbox-thread-1"]
        assert prepared == [(None, "RuntimeError: Could not update sandbox proxy credentials.")]
        assert proxy_writes == []
    else:
        assert attempts == ["sandbox-thread-1", "sandbox-thread-1"]
        assert prepared == [("sandbox-thread-1", None)]
        assert proxy_writes == [("sandbox-thread-1", _PROXY_CONFIG)]


@pytest.mark.parametrize("status,retried", [(409, True), (400, False)])
async def test_a_runs_proxy_probe_retries_a_fresh_sandbox_connection_close_but_not_400(
    monkeypatch: pytest.MonkeyPatch,
    backend_calls: BackendCalls,
    proxy_writes: list[tuple[str, object]],
    prepared: Prepared,
    status: int,
    retried: bool,
) -> None:
    """The idempotent proxy probe retries a 409 when a freshly booted sandbox closes the
    connection in flight, without retrying a permanent 4xx error."""
    resolve = mda_runtime._resolve_managed_sandbox
    attempts = 0

    def flaky(
        sandbox: SandboxDefinition, config: ManagedRunConfig | None, *args: object
    ) -> SandboxBackendProtocol:
        backend = resolve(sandbox, config)
        original = backend.aexecute

        async def execute(command: str, timeout: int | None = None) -> ExecuteResponse:
            nonlocal attempts
            if command == "true":
                attempts += 1
                if attempts == 1:
                    request = httpx.Request("POST", "https://sandbox.invalid/execute/stream/start")
                    response = httpx.Response(status, request=request)
                    err = SandboxClientError(
                        "Sandbox closed the connection while the request was in flight."
                    )
                    err.__cause__ = httpx.HTTPStatusError(
                        str(status), request=request, response=response
                    )
                    raise err
            return await original(command, timeout=timeout)

        backend.aexecute = AsyncMock(side_effect=execute)
        return backend

    monkeypatch.setattr(mda_runtime, "_resolve_managed_sandbox", flaky)
    monkeypatch.setattr("rt.managed_sandbox.asyncio.sleep", AsyncMock())
    monkeypatch.setattr(
        agent, "_DEFAULT_MODEL", GenericFakeChatModel(messages=iter([AIMessage(content="done")]))
    )

    await _run(
        InMemoryStore(),
        "thread-1",
        _context("agent", "token-1", _catalog("web_search", "g1", snapshot="a")),
    )

    if retried:
        assert attempts >= 2
        assert prepared == [("sandbox-thread-1", None)]
        assert proxy_writes == [("sandbox-thread-1", _PROXY_CONFIG)]
    else:
        assert attempts == 1
        assert prepared == [
            (
                None,
                "SandboxClientError: Sandbox closed the connection while the request was in flight.",
            )
        ]


@pytest.mark.parametrize("code_mode", [False, True])
def test_finished_runs_release_their_tools_and_interpreters(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls, code_mode: bool
) -> None:
    runs: list[weakref.ReferenceType[Run]] = []

    def bind(
        model: GenericFakeChatModel, tools: list[BaseTool], **kwargs: object
    ) -> GenericFakeChatModel:
        runs.append(weakref.ref(current_run()))
        return model

    monkeypatch.setattr(GenericFakeChatModel, "bind_tools", bind)
    call = ToolCall(
        name="eval" if code_mode else "lookup",
        args={"code": "await tools.lookup({})"}
        if code_mode
        else {"display_description": "Look up"},
        id="lookup",
    )
    monkeypatch.setattr(agent, "_DEFAULT_MODEL", _calling(*[call for _ in range(5)]))
    catalog = _catalog("lookup", "grant").model_copy(
        update={
            "described": {"lookup": "What this does"},
            "code_only": ["lookup"] if code_mode else [],
        }
    )
    store = InMemoryStore()
    with asyncio.Runner() as runner:
        for index in range(5):
            context = _context("agent", f"token-{index}", catalog)
            runner.run(_run(store, f"gc-{index}", context))
    gc.collect()

    assert runs and all(run() is None for run in runs)
    assert len([operation for _, _, operation in backend_calls if operation]) == 5
    interpreter = next(
        middleware
        for middleware in agent._parts("agent").middleware
        if isinstance(middleware, RunCodeInterpreter)
    )
    assert not _live_interpreters(interpreter)
    assert not interpreter._ptc_tools_by_slot


async def _thrown_from_code(
    monkeypatch: pytest.MonkeyPatch, guesses: list[str], catalog: Catalog
) -> dict[str, str]:
    """What the agent read back from each script that called ``tools.<guess>``."""
    seen: list[BaseMessage] = []
    generate = GenericFakeChatModel._agenerate

    async def answering(
        model: GenericFakeChatModel,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        seen[:] = messages
        return await generate(model, messages, stop, run_manager)

    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", answering)
    replies = [
        AIMessage(
            content="",
            tool_calls=[
                ToolCall(name="eval", args={"code": f"await tools.{guess}({{}})"}, id=guess)
            ],
        )
        for guess in guesses
    ]
    replies.append(AIMessage(content="done"))
    monkeypatch.setattr(agent, "_DEFAULT_MODEL", GenericFakeChatModel(messages=iter(replies)))

    await _run(InMemoryStore(), "direct-names", _context("agent", "token", catalog))

    return {m.tool_call_id: m.text for m in seen if isinstance(m, ToolMessage)}


@pytest.mark.usefixtures("backend_calls")
async def test_code_mode_names_the_direct_tool_a_script_called(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A script that calls a tool the agent is offered as its own tool call is told to
    call it directly: the graph's ``search_tools``, or the run's own ``reply``, which has
    no code name, as ``slack_reply`` has none. A name that is no tool keeps the search
    hint."""
    catalog = _catalog("reply", "grant").model_copy(update={"search_tools": True})

    thrown = await _thrown_from_code(
        monkeypatch, ["searchTools", "search_tools", "reply", "notOne", "eval"], catalog
    )

    for guess, direct in (
        ("searchTools", "search_tools"),
        ("search_tools", "search_tools"),
        ("reply", "reply"),
    ):
        assert f"{guess} cannot be called from code" in thrown[guess]
        assert f"call {direct} directly" in thrown[guess]
    for guess in ("notOne", "eval"):
        assert f"{guess} is not one of this run's tools" in thrown[guess]
        assert "directly" not in thrown[guess]


@pytest.mark.usefixtures("backend_calls")
async def test_code_mode_never_names_a_tool_the_planned_call_hides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tool the planned model call hides is not offered this turn, so a script that
    calls it is not told to call it directly."""
    catalog = _catalog("reply", "grant").model_copy(
        update={"search_tools": True, "loop": LoopRules(hidden_tools=["search_tools", "reply"])}
    )

    thrown = await _thrown_from_code(monkeypatch, ["searchTools", "reply"], catalog)

    for guess in ("searchTools", "reply"):
        assert f"{guess} is not one of this run's tools" in thrown[guess]
        assert "directly" not in thrown[guess]


async def test_code_mode_calls_tools_its_catalog_leaves_out(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls
) -> None:
    """The backend names what ``tools.<name>`` is, with the run's grant; a name it has none for throws."""
    code = "await tools.withheldLookup({}); await tools.withheldLookup({}); await tools.notOne({})"
    seen: list[BaseMessage] = []
    generate = GenericFakeChatModel._agenerate

    async def answering(
        model: GenericFakeChatModel,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        seen[:] = messages
        return await generate(model, messages, stop, run_manager)

    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", answering)
    replies = [
        AIMessage(content="", tool_calls=[ToolCall(name="eval", args={"code": code}, id="eval")]),
        # Called directly too, by the name a search gave, and by one that is no tool.
        AIMessage(content="", tool_calls=[ToolCall(name="withheldLookup", args={}, id="direct")]),
        AIMessage(content="", tool_calls=[ToolCall(name="noTool", args={}, id="no-tool")]),
        AIMessage(content="done"),
    ]
    monkeypatch.setattr(agent, "_DEFAULT_MODEL", GenericFakeChatModel(messages=iter(replies)))
    catalog = _catalog("lookup", "grant").model_copy(update={"search_tools": True})

    await _run(InMemoryStore(), "withheld", _context("agent", "token", catalog))

    [evaluated] = [m for m in seen if isinstance(m, ToolMessage) and m.tool_call_id == "eval"]
    # The run goes on past a call of no tool, as the tool node answers it.
    [missing] = [m for m in seen if isinstance(m, ToolMessage) and m.tool_call_id == "no-tool"]
    assert missing.status == "error" and "noTool" in missing.text
    assert '<error type="TypeError">notOne is not one of this run' in evaluated.text
    called = [(hook, detail) for hook, _, detail in backend_calls if detail]
    # Its context names its own tools, whose specs it reads once.
    assert [hook for hook, _, _ in backend_calls].count("tool_specs") == 1
    # The rest resolved once, each called with the grant the backend gave.
    assert called == [
        ("resolve_tool", "withheldLookup"),
        ("operation", "withheld_lookup:found-grant"),
        ("operation", "withheld_lookup:found-grant"),
        ("resolve_tool", "notOne"),
        ("operation", "withheld_lookup:found-grant"),
        ("resolve_tool", "noTool"),
    ]


@pytest.mark.parametrize(
    ("operation_contents", "code", "expected"),
    [
        (
            {
                "lookup": OperationResult(
                    content=json.dumps({"url": "https://example.test/pr/1"}), json_content=True
                )
            },
            "(await tools.lookup({})).url",
            "https://example.test/pr/1",
        ),
        (
            {
                "lookup": OperationResult(
                    content=json.dumps([{"n": 1}, {"n": 2}]), json_content=True
                )
            },
            "(await tools.lookup({}))[1].n",
            "2",
        ),
        # Code written for the old string result keeps working.
        (
            {
                "lookup": OperationResult(
                    content=json.dumps({"url": "https://example.test/pr/1"}), json_content=True
                )
            },
            "JSON.parse(await tools.lookup({})).url",
            "https://example.test/pr/1",
        ),
        # A result's own `toString` field is left as the tool returned it.
        (
            {
                "lookup": OperationResult(
                    content=json.dumps({"toString": "kept"}), json_content=True
                )
            },
            "(await tools.lookup({})).toString",
            "kept",
        ),
        # JSON text the tool returned itself stays text.
        ({"lookup": json.dumps({"queued": True})}, "typeof (await tools.lookup({}))", "string"),
    ],
)
async def test_code_mode_reads_an_operations_dict_or_list_as_its_native_value(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls, code: str, expected: str
) -> None:
    seen: list[BaseMessage] = []
    generate = GenericFakeChatModel._agenerate

    async def answering(
        model: GenericFakeChatModel,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        seen[:] = messages
        return await generate(model, messages, stop, run_manager)

    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", answering)
    replies = [
        AIMessage(content="", tool_calls=[ToolCall(name="eval", args={"code": code}, id="eval")]),
        AIMessage(content="done"),
    ]
    monkeypatch.setattr(agent, "_DEFAULT_MODEL", GenericFakeChatModel(messages=iter(replies)))
    catalog = _catalog("lookup", "grant").model_copy(update={"code_only": ["lookup"]})

    await _run(InMemoryStore(), "native", _context("agent", "token", catalog))

    [evaluated] = [m for m in seen if isinstance(m, ToolMessage) and m.tool_call_id == "eval"]
    assert f"<result>{expected}</result>" in evaluated.text


async def test_reviewer_eval_recovers_from_stale_quickjs_snapshot_and_persists_across_turns(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls
) -> None:
    from langgraph.checkpoint.memory import InMemorySaver

    replies = [
        AIMessage(
            content="",
            tool_calls=[ToolCall(name="eval", args={"code": "globalThis.ran = true"}, id="stale")],
        ),
        AIMessage(
            content="",
            tool_calls=[
                ToolCall(
                    name="eval",
                    args={
                        "code": (
                            "let remembered = 42; typeof ran === 'undefined' ? remembered : -1"
                        )
                    },
                    id="fresh",
                )
            ],
        ),
        AIMessage(content="done"),
        AIMessage(
            content="",
            tool_calls=[ToolCall(name="eval", args={"code": "remembered"}, id="restored")],
        ),
        AIMessage(content="done"),
    ]
    monkeypatch.setattr(agent, "_DEFAULT_MODEL", GenericFakeChatModel(messages=iter(replies)))
    checkpointer = InMemorySaver()
    store = InMemoryStore()
    context = _context("reviewer", "token", _catalog("lookup", "grant"))
    graph = (
        await compile_managed_agent_async(
            agent.agent,
            _thread("reviewer-upgrade"),
            runtime=_ExecutionRuntime(
                access_context="threads.create_run", store=store, context=context
            ),
            report_telemetry=False,
            async_subagent_graphs=_WORKERS,
        )
    ).copy(update={"checkpointer": checkpointer})
    config = _thread("reviewer-upgrade")
    config["configurable"] = {**config.get("configurable", {}), **context}
    await graph.aupdate_state(
        config,
        {"_quickjs_snapshot_payload": ("snap", b"stale-0.3-snapshot")},
        as_node="RunCodeInterpreter.after_agent",
    )

    interpreter = next(
        middleware
        for middleware in agent._parts("reviewer").middleware
        if isinstance(middleware, RunCodeInterpreter)
    )
    slot_id: str | None = None
    try:
        first = await graph.ainvoke(
            {"messages": [("user", "Review it")]},
            config,
            context=context,  # ty: ignore[invalid-argument-type]
        )
        by_id = {m.tool_call_id: m.text for m in first["messages"] if isinstance(m, ToolMessage)}
        assert "saved state was cleared" in by_id["stale"]
        assert "requested code was not executed" in by_id["stale"]
        assert "<result>42</result>" in by_id["fresh"]

        state_values = (await graph.aget_state(config)).values
        slot_id = state_values["_quickjs_slot_id"]
        assert isinstance(slot_id, str)
        await interpreter._registry.aclose_context(slot_id, interpreter._slot_config)

        second = await graph.ainvoke(
            {"messages": [("user", "Follow up")]},
            config,
            context=context,  # ty: ignore[invalid-argument-type]
        )
        restored = next(
            m.text
            for m in second["messages"]
            if isinstance(m, ToolMessage) and m.tool_call_id == "restored"
        )
        assert "<result>42</result>" in restored
    finally:
        if slot_id is not None:
            await interpreter._registry.aclose_context(slot_id, interpreter._slot_config)


async def test_a_disabled_tool_is_offered_but_refused_without_calling_the_backend(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls
) -> None:
    offered: list[set[str]] = []
    seen: list[BaseMessage] = []

    def bind(
        model: GenericFakeChatModel, tools: list[BaseTool], **kwargs: object
    ) -> GenericFakeChatModel:
        offered.append({tool.name for tool in tools})
        return model

    generate = GenericFakeChatModel._agenerate

    async def answering(
        model: GenericFakeChatModel,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        seen[:] = messages
        return await generate(model, messages, stop, run_manager)

    monkeypatch.setattr(GenericFakeChatModel, "bind_tools", bind)
    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", answering)
    monkeypatch.setattr(
        agent, "_DEFAULT_MODEL", _calling(ToolCall(name="lookup", args={}, id="disabled"))
    )
    catalog = _catalog("lookup", "grant").model_copy(update={"disabled": ["lookup"]})

    await _run(InMemoryStore(), "disabled", _context("agent", "token", catalog))

    assert offered and all("lookup" in names for names in offered)
    [refused] = [m for m in seen if isinstance(m, ToolMessage) and m.tool_call_id == "disabled"]
    assert refused.status == "error" and "not available" in refused.text
    assert not [hook for hook, _, _ in backend_calls if hook == "operation"]


async def test_runs_search_and_resolve_the_set_their_catalog_names_read_once(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls
) -> None:
    """Runs whose catalogs name one set read it once, search it here, and know here
    which names it has none for; only the grant of a tool they call is the backend's."""
    monkeypatch.setattr(search_tools, "_read", OrderedDict())
    seen: list[ToolMessage] = []
    generate = GenericFakeChatModel._agenerate

    async def answering(
        model: GenericFakeChatModel,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        seen.extend(m for m in messages if isinstance(m, ToolMessage) and m not in seen)
        return await generate(model, messages, stop, run_manager)

    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", answering)
    code = "await tools.withheldLookup({}); await tools.notOne({})"
    turn = [
        AIMessage(
            content="",
            tool_calls=[ToolCall(name="search_tools", args={"query": "look up"}, id="search")],
        ),
        AIMessage(content="", tool_calls=[ToolCall(name="eval", args={"code": code}, id="eval")]),
        AIMessage(
            content="", tool_calls=[ToolCall(name="load_integration_tools", args={}, id="no")]
        ),
        AIMessage(content="done"),
    ]
    monkeypatch.setattr(agent, "_DEFAULT_MODEL", GenericFakeChatModel(messages=iter(turn * 2)))
    catalog = _catalog("lookup", "grant").model_copy(
        update={"search_tools": True, "tool_set": "set-1"}
    )

    await _run(InMemoryStore(), "searching-1", _context("agent", "token-1", catalog))
    await _run(InMemoryStore(), "searching-2", _context("agent", "token-2", catalog))

    found = [m for m in seen if m.tool_call_id == "search"]
    assert len(found) == 2
    assert all(json.loads(m.text)[0]["name"] == "withheld_lookup" for m in found)
    hooks = [hook for hook, _, _ in backend_calls]
    # Read once for both runs, and never searched on the backend.
    assert hooks.count("tool_set") == 1
    assert "search_tools" not in hooks
    # The backend gave each run its grant of the tool it called, and heard of no other.
    called = [(hook, detail) for hook, _, detail in backend_calls if detail]
    assert called == [
        ("resolve_tool", "withheldLookup"),
        ("operation", "withheld_lookup:found-grant"),
        ("resolve_tool", "withheldLookup"),
        ("operation", "withheld_lookup:found-grant"),
    ]


@pytest.mark.parametrize("mode", [None, "traditional"])
async def test_a_run_that_searches_for_no_tool_never_reads_its_set(
    monkeypatch: pytest.MonkeyPatch,
    backend_calls: BackendCalls,
    mode: Literal["traditional"] | None,
) -> None:
    """No model call waits for the run's set: a run that calls only what it is offered
    ends without reading it."""
    monkeypatch.setattr(search_tools, "_read", OrderedDict())
    monkeypatch.setattr(
        agent, "_DEFAULT_MODEL", _calling(ToolCall(name="lookup", args={}, id="offered"))
    )
    catalog = _catalog("lookup", "grant").model_copy(
        update={"search_tools": True, "tool_set": f"unread-{mode}", "tool_mode": mode}
    )

    await _run(InMemoryStore(), "unread", _context("agent", f"unread-{mode}", catalog))

    hooks = [hook for hook, _, _ in backend_calls]
    assert "operation" in hooks
    assert "tool_set" not in hooks


async def test_call_tool_reads_the_set_after_the_model_replies_and_asks_the_model_once(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls
) -> None:
    """A reply that calls ``call_tool`` for a tool no search found is still turned into the
    call it names: the set is read then, in a span of the trace, and the model is not
    asked again."""
    monkeypatch.setattr(search_tools, "_read", OrderedDict())
    read_before: list[int] = []
    generate = GenericFakeChatModel._agenerate

    async def counting(
        model: GenericFakeChatModel, messages: list[BaseMessage], **kwargs: object
    ) -> ChatResult:
        read_before.append([hook for hook, _, _ in backend_calls].count("tool_set"))
        return await generate(model, messages)

    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", counting)
    monkeypatch.setattr(
        agent,
        "_DEFAULT_MODEL",
        _calling(
            ToolCall(
                name="call_tool",
                args={"name": "withheld_lookup", "arguments": {}},
                id="unsearched",
            )
        ),
    )
    catalog = _catalog("lookup", "grant").model_copy(
        update={"search_tools": True, "tool_set": "unsearched", "tool_mode": "traditional"}
    )
    created: list[dict[str, object]] = []
    monkeypatch.setattr(Client, "create_run", lambda self, **run: created.append(run))
    monkeypatch.setattr(Client, "update_run", lambda self, *args, **kwargs: None)

    with tracing_context(enabled=True):
        await _run(InMemoryStore(), "unsearched", _context("agent", "unsearched", catalog))

    # The model is asked once for its call and once for its answer, and the first of
    # them goes out before the set is read.
    assert read_before == [0, 1]
    operations = [op for hook, _, op in backend_calls if hook == "operation"]
    assert operations == ["withheld_lookup:found-grant"]
    assert [run["name"] for run in created].count("tool_set.read") == 1


async def test_a_name_that_is_no_tool_throws_with_the_nearest_code_names_the_run_may_call(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls, kept_tools: KeptTools
) -> None:
    """The nearest code names come from the run's set, read here: never one of a tool the
    graph excludes, the run's catalog disables or code cannot call, and none for a name
    near no tool's."""

    def spec(name: str, code_name: str | None) -> ToolSpec:
        return ToolSpec(name=name, description=f"{name}.", parameters={}, code_name=code_name)

    # As the backend names an MCP connection's tools: `mcp_<connection>_<tool>`, where a
    # managed (`lmt`) tool is `<server>_<tool>`.
    kept_tools.tools = [
        spec("mcp_lmt_notion_notion-fetch", "mcpLmtNotionNotionFetch"),
        spec("mcp_lmt_notion_notion-search", "mcpLmtNotionNotionSearch"),
        spec("mcp_lmt_linear_list_issues", "mcpLmtLinearListIssues"),
        spec("mcp_lmt_linear_get_issue", "mcpLmtLinearGetIssue"),
        spec("mcp_lmt_linear_save_issue", None),
        spec("mcp_lmt_linear_create_issue", "mcpLmtLinearCreateIssue"),
        spec("mcp_lmt_github_create_issue", "mcpLmtGithubCreateIssue"),
        spec("mcp_lmt_slack_slack_send_message", "mcpLmtSlackSlackSendMessage"),
        # A built-in managed service's tool: `mcp_lmt_langsmith_<key>_<tool>`.
        spec("mcp_lmt_langsmith_gmail_send_email", "mcpLmtLangsmithGmailSendEmail"),
        # A built-in key of two words, which the backend puts before the tool's own name.
        spec(
            "mcp_lmt_langsmith_google_calendar_google_calendar_get_event",
            "mcpLmtLangsmithGoogleCalendarGoogleCalendarGetEvent",
        ),
        spec("mcp_datadog_search_logs", "mcpDatadogSearchLogs"),
    ]
    kept_tools.excluded = ["mcp_lmt_linear_get_issue"]
    seen: list[ToolMessage] = []
    generate = GenericFakeChatModel._agenerate

    async def answering(
        model: GenericFakeChatModel,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: object,
    ) -> ChatResult:
        seen.extend(m for m in messages if isinstance(m, ToolMessage) and m not in seen)
        return await generate(model, messages, stop, run_manager)

    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", answering)
    # Each name the model guesses, with the code names its error gives, nearest first.
    hints = {
        # The same but for `_` against `-`, or with the server's name once, not twice.
        "mcp_lmt_notion_notion_fetch": ["mcpLmtNotionNotionFetch"],
        "mcp_lmt_notion_fetch": ["mcpLmtNotionNotionFetch"],
        # Without the connection's prefix, whichever connection it is.
        "notionFetch": ["mcpLmtNotionNotionFetch"],
        "notion_fetch": ["mcpLmtNotionNotionFetch"],
        "datadog_search_logs": ["mcpDatadogSearchLogs"],
        # Alike enough.
        "mcp_lmt_notion_search_pages": ["mcpLmtNotionNotionSearch"],
        "notionSearchPages": ["mcpLmtNotionNotionSearch"],
        "mcp_lmt_notion_serch": ["mcpLmtNotionNotionSearch", "mcpLmtNotionNotionFetch"],
        # A built-in service named by its key, and a service spelled in two words.
        "mcp_lmt_gmail_send_email": ["mcpLmtLangsmithGmailSendEmail"],
        "mcpLmtGitHubCreateIssu": ["mcpLmtGithubCreateIssue"],
        "mcp_lmt_google_calendar_get_event": [
            "mcpLmtLangsmithGoogleCalendarGoogleCalendarGetEvent"
        ],
        "googleCalendarGetEvent": ["mcpLmtLangsmithGoogleCalendarGoogleCalendarGetEvent"],
        # A service with no tools in the set: never another service's alike tool.
        "mcp_lmt_jira_search_issues": [],
        "jiraSearchIssues": [],
        "mcp_lmt_jira_create_issue": [],
        "jira_create_issue": [],
        "mcp_lmt_teams_send_message": [],
        # Near only tools the run may not call.
        "mcp_lmt_linear_list_issue": [],
        "linearListIssue": [],
    }
    replies = [
        AIMessage(
            content="",
            tool_calls=[
                ToolCall(name="eval", args={"code": f"await tools.{guess}({{}})"}, id=guess)
            ],
        )
        for guess in hints
    ]
    replies.append(AIMessage(content="done"))
    monkeypatch.setattr(agent, "_DEFAULT_MODEL", GenericFakeChatModel(messages=iter(replies)))
    catalog = _catalog("lookup", "grant").model_copy(
        update={
            "search_tools": True,
            "tool_set": "near-names",
            "disabled": ["mcp_lmt_linear_list_issues"],
        }
    )

    await _run(InMemoryStore(), "near-names", _context("agent", "token", catalog))

    thrown = {m.tool_call_id: m.text for m in seen}
    for guess, code_names in hints.items():
        error = thrown[guess]
        assert f"{guess} is not one of this run's tools" in error
        assert "find the tool you want with search_tools" in error
        assert re.findall(r"\btools\.(\w+)", error) == code_names
    # The run's set says it has none of them, so the backend hears of no name.
    assert "resolve_tool" not in [hook for hook, _, _ in backend_calls]


async def test_concurrent_runs_offer_and_call_only_their_own_operations(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls
) -> None:
    offered: dict[str, set[str]] = {}
    together = asyncio.Event()

    def bind(
        model: GenericFakeChatModel, tools: list[BaseTool], **kwargs: object
    ) -> GenericFakeChatModel:
        run = current_run()
        offered[run.bearer or ""] = {tool.name for tool in tools}
        return model

    async def generate(
        model: GenericFakeChatModel, messages: list[BaseMessage], **kwargs: object
    ) -> ChatResult:
        run = current_run()
        if not any(isinstance(message, ToolMessage) for message in messages):
            if len(offered) == 2:
                together.set()
            await asyncio.wait_for(together.wait(), timeout=10)
            reply = AIMessage(
                content="",
                tool_calls=[
                    ToolCall(name=run.catalog.operations[0].name, args={}, id="own-operation")
                ],
            )
        else:
            reply = AIMessage(content="done")
        return ChatResult(generations=[ChatGeneration(message=reply)])

    monkeypatch.setattr(GenericFakeChatModel, "bind_tools", bind)
    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", generate)
    monkeypatch.setattr(agent, "_DEFAULT_MODEL", _calling())
    store = InMemoryStore()
    await asyncio.gather(
        *(
            _run(
                store,
                f"concurrent-{i}",
                _context("agent", f"token-{i}", _catalog(f"operation_{i}", f"grant-{i}")),
            )
            for i in range(2)
        )
    )

    assert "operation_0" in offered["token-0"] - offered["token-1"]
    assert "operation_1" in offered["token-1"] - offered["token-0"]
    assert sorted((bearer, operation) for _, bearer, operation in backend_calls if operation) == [
        ("Bearer token-0", "operation_0:grant-0"),
        ("Bearer token-1", "operation_1:grant-1"),
    ]


async def test_a_failed_code_run_leaves_its_code_tools_with_the_run(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls
) -> None:
    def replies() -> Iterator[AIMessage]:
        yield AIMessage(
            content="",
            tool_calls=[ToolCall(name="eval", args={"code": "await tools.lookup({})"}, id="eval")],
        )
        raise RuntimeError("model failed after eval")

    monkeypatch.setattr(agent, "_DEFAULT_MODEL", GenericFakeChatModel(messages=replies()))
    catalog = _catalog("lookup", "grant").model_copy(update={"code_only": ["lookup"]})
    with pytest.raises(RuntimeError, match="model failed after eval"):
        await _run(InMemoryStore(), "failed", _context("agent", "token", catalog))

    interpreter = next(
        item for item in agent._parts("agent").middleware if isinstance(item, RunCodeInterpreter)
    )
    assert any(operation == "lookup:grant" for _, _, operation in backend_calls)
    # The run never reached `after_agent`; the shared middleware still keeps none of its tools.
    assert not interpreter._ptc_tools_by_slot


async def test_code_tools_list_each_runs_schema_in_a_message_not_the_system_prompt(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls
) -> None:
    from langgraph.checkpoint.memory import InMemorySaver

    prompts: list[str] = []
    systems: list[str] = []
    rendered: list[list[str]] = []
    render = run_tools.render_ptc_prompt

    def render_listing(tools: Sequence[BaseTool], *, tool_name: str) -> str:
        rendered.append([tool.description for tool in tools])
        return render(tools, tool_name=tool_name)

    monkeypatch.setattr(run_tools, "render_ptc_prompt", render_listing)
    original = GenericFakeChatModel._agenerate

    async def generate(
        model: GenericFakeChatModel, messages: list[BaseMessage], **kwargs: object
    ) -> ChatResult:
        systems.append(
            "\n".join(message.text for message in messages if isinstance(message, SystemMessage))
        )
        [reference] = [
            message
            for message in messages
            if isinstance(message, HumanMessage) and (message.id or "").startswith("code-tools:")
        ]
        prompts.append(reference.text)
        interpreter = next(
            middleware
            for middleware in agent._parts("agent").middleware
            if isinstance(middleware, RunCodeInterpreter)
        )
        state: REPLState = {"messages": cast(list[AnyMessage], messages)}
        assert await interpreter.listing_before_model(state) is None
        state["_summarization_event"] = {"cutoff_index": len(messages)}
        restored = await interpreter.listing_before_model(state)
        assert restored is not None
        assert isinstance(restored["messages"], list)
        assert len(restored["messages"]) == 1
        message = restored["messages"][0]
        assert isinstance(message, HumanMessage)
        assert message.text == prompts[-1]
        state["messages"] = [*messages, message]
        assert await interpreter.listing_before_model(state) is None
        summary = HumanMessage("Earlier", additional_kwargs={"lc_source": "summarization"})
        kept = HumanMessage("Continue", id="run-guidance:other")
        stale = interpreter._listing_message("Old tools").model_copy(
            update={"id": "run-guidance:old"}
        )
        compacted = interpreter._model_messages([summary, kept, stale], reference.text)
        resumed = interpreter._model_messages([summary, kept, stale, message], reference.text)
        assert interpreter._model_messages([summary, kept, stale, message], "") == [summary, kept]
        assert [item.text for item in compacted] == [summary.text, reference.text, kept.text]
        assert [item.text for item in resumed] == [item.text for item in compacted]
        if len(prompts) % 2:
            run = current_run()
            run.adopted = run.catalog.model_copy(
                update={
                    "operations": [
                        spec.model_copy(update={"description": f"Updated {spec.description}"})
                        for spec in run.catalog.operations
                    ]
                }
            )
        return await original(model, messages)

    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", generate)
    monkeypatch.setattr(
        agent,
        "_DEFAULT_MODEL",
        _calling(
            *[
                ToolCall(name="eval", args={"code": "1 + 1"}, id=f"eval-{index}")
                for index in range(2)
            ]
        ),
    )
    store = InMemoryStore()
    checkpointer = InMemorySaver()
    config = _thread("code-tools-follow-up")
    for name, parameter in (
        ("page_review_list_findings", "first_parameter"),
        ("lookup", "second_parameter"),
    ):
        catalog = _catalog(name, "grant").model_copy(
            update={
                "operations": [
                    ToolSpec(
                        name=name,
                        description=f"Uses {parameter}",
                        parameters={
                            "type": "object",
                            "properties": {parameter: {"type": "string"}},
                            "required": [parameter],
                        },
                        grant="grant",
                    )
                ],
                "code_only": [name],
            }
        )
        context = _context("agent", parameter, catalog)
        graph = (
            await compile_managed_agent_async(
                agent.agent,
                config,
                runtime=_ExecutionRuntime(
                    access_context="threads.create_run", store=store, context=context
                ),
                report_telemetry=False,
                async_subagent_graphs=_WORKERS,
            )
        ).copy(update={"checkpointer": checkpointer})
        run_config = _thread("code-tools-follow-up")
        run_config["configurable"] = {**run_config.get("configurable", {}), **context}
        result = await graph.ainvoke(
            {"messages": [("user", parameter)]},
            run_config,
            context=context,  # ty: ignore[invalid-argument-type]
        )
        assert any(
            "tools.pageReviewListFindings(" in message.text for message in result["messages"]
        )

    assert "tools.pageReviewListFindings(" in prompts[0]
    assert all("tools.pageReviewListFindings(" not in text for text in prompts[2:])
    assert len(prompts) == 4
    assert "Updated Uses first_parameter" in prompts[1]
    assert "Updated Uses second_parameter" in prompts[3]
    assert "first_parameter" in prompts[0] and "second_parameter" not in prompts[0]
    assert "second_parameter" in prompts[2] and "first_parameter" not in prompts[2]
    assert len(set(systems)) == 1
    assert rendered == [
        ["Uses first_parameter"],
        ["Updated Uses first_parameter"],
        ["Uses second_parameter"],
        ["Updated Uses second_parameter"],
    ]


@pytest.mark.parametrize(
    "search_from_code",
    [
        # The code arm calls `search_tools` from code alone.
        {"code_only": ["get_thread", "manage_model_defaults", "search_tools"]},
        # The default mix offers it to the model and to code alike.
        {"code_only": ["get_thread", "manage_model_defaults"], "also_from_code": ["search_tools"]},
    ],
)
async def test_rare_code_tools_are_listed_by_purpose_and_search_gives_their_schema(
    monkeypatch: pytest.MonkeyPatch,
    backend_calls: BackendCalls,
    kept_tools: KeptTools,
    search_from_code: dict[str, list[str]],
) -> None:
    """A rare tool is listed by what it does alone; searching its code name returns its schema."""
    monkeypatch.setattr(search_tools, "_read", OrderedDict())
    listings: list[str] = []
    outputs: list[str] = []
    rare = ToolSpec(
        name="manage_model_defaults",
        description="Read or set Robin-wide default models. " + "Details. " * 20,
        parameters={
            "type": "object",
            "properties": {"rare_model_parameter": {"type": "string"}},
            "required": ["rare_model_parameter"],
        },
        code_name="manageModelDefaults",
        grant="models-grant",
    )
    common = ToolSpec(
        name="get_thread",
        description="Read one thread.",
        parameters={
            "type": "object",
            "properties": {"common_thread_parameter": {"type": "string"}},
            "required": ["common_thread_parameter"],
        },
        code_name="getThread",
        grant="thread-grant",
    )
    kept_tools.tools.extend([rare.model_copy(update={"grant": None}), common])
    original = GenericFakeChatModel._agenerate

    async def generate(
        model: GenericFakeChatModel, messages: list[BaseMessage], **kwargs: object
    ) -> ChatResult:
        listings.extend(
            message.text
            for message in messages
            if isinstance(message.id, str) and message.id.startswith("code-tools:")
        )
        outputs.extend(message.text for message in messages if isinstance(message, ToolMessage))
        return await original(model, messages)

    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", generate)
    code = (
        'const found = await tools.searchTools({ query: "manageModelDefaults" });'
        "JSON.stringify(found[0]);"
    )
    monkeypatch.setattr(
        agent, "_DEFAULT_MODEL", _calling(ToolCall(name="eval", args={"code": code}, id="find"))
    )
    catalog = _catalog("lookup", "grant").model_copy(
        update={
            "operations": [rare, common],
            **search_from_code,
            "search_tools": True,
            "tool_set": "brief-listing",
        }
    )
    await _run(InMemoryStore(), "brief-listing", _context("agent", "brief-listing", catalog))

    listing = listings[-1]
    # The common tool keeps its signature; the rare one is a line saying what it does.
    assert "tools.getThread(input: {" in listing and "common_thread_parameter" in listing
    assert "tools.manageModelDefaults(" not in listing and "rare_model_parameter" not in listing
    assert "- `tools.manageModelDefaults`: Read or set Robin-wide default models\n]]>" in listing
    assert 'await tools.searchTools({ query: "<name>" })' in listing
    # Searching its code name gives the schema to call it with.
    found = next(output for output in outputs if "rare_model_parameter" in output)
    match = json.loads(found.removeprefix("<result>").removesuffix("</result>"))
    assert match["code_name"] == "manageModelDefaults"
    assert match["parameters"] == rare.parameters


@pytest.mark.parametrize("mode", ["code", "traditional"])
@pytest.mark.parametrize("wrong_mode", [False, True])
async def test_code_only_search_and_files_are_hidden_but_callable(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls, mode: str, wrong_mode: bool
) -> None:
    offered: list[set[str]] = []
    listed: list[list[str]] = []
    outputs: list[str] = []

    def bind(
        model: GenericFakeChatModel, tools: list[BaseTool], **kwargs: object
    ) -> GenericFakeChatModel:
        listed.append([tool.name for tool in tools])
        offered.append(set(listed[-1]))
        return model

    original = GenericFakeChatModel._agenerate

    async def generate(
        model: GenericFakeChatModel, messages: list[BaseMessage], **kwargs: object
    ) -> ChatResult:
        outputs.extend(message.text for message in messages if isinstance(message, ToolMessage))
        if mode == "traditional" and not wrong_mode and messages[-1].name == "search_tools":
            return ChatResult(
                generations=[
                    ChatGeneration(
                        message=AIMessage(
                            content="",
                            tool_calls=[
                                ToolCall(
                                    name="call_tool",
                                    args={"name": "withheld_lookup", "arguments": {}},
                                    id="found",
                                )
                            ],
                        )
                    )
                ]
            )
        return await original(model, messages)

    monkeypatch.setattr(GenericFakeChatModel, "bind_tools", bind)
    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", generate)
    monkeypatch.setattr(
        agent,
        "_DEFAULT_MODEL",
        _calling(
            ToolCall(
                name="ls" if mode == "code" else "eval",
                args={"path": "/"} if mode == "code" else {"code": "1 + 1"},
                id="wrong",
            )
            if wrong_mode
            else ToolCall(
                name="eval",
                args={
                    # Code reads what a search finds as objects.
                    "code": 'console.log((await tools.searchTools({query: "lookup"}))[0].name); console.log(await tools.ls({path: "/"}));'
                },
                id="code",
            )
            if mode == "code"
            else ToolCall(name="search_tools", args={"query": "withheld_lookup"}, id="direct")
        ),
    )
    catalog = _catalog("lookup", "grant").model_copy(
        update={
            "tool_mode": mode,
            "tool_set": f"tool-mode-{mode}",
            "code_only": ["lookup", "search_tools", "ls"] if mode == "code" else [],
            "search_tools": True,
        }
    )
    created: list[dict[str, object]] = []
    monkeypatch.setattr(Client, "create_run", lambda self, **run: created.append(run))
    monkeypatch.setattr(Client, "update_run", lambda self, *args, **kwargs: None)
    with tracing_context(enabled=True):
        await _run(InMemoryStore(), "forced", _context("agent", "forced", catalog))
    # A file tool called from code is traced once, as the tool code called.
    traced_tools = [run["name"] for run in created if run["run_type"] == "tool"]
    assert traced_tools.count("ls") == (mode == "code" and not wrong_mode)
    assert offered
    # No tool is listed twice.
    assert all(len(names) == len(set(names)) for names in listed)
    if mode == "code":
        assert all(not names & {"lookup", "search_tools", "ls"} for names in offered)
    else:
        assert all({"lookup", "search_tools", "ls", "call_tool"} <= names for names in offered)
        # A search never changes the tool list: found tools run through `call_tool`.
        assert len({tuple(names) for names in listed}) == 1
        assert all("withheld_lookup" not in names for names in offered)
    assert all(("eval" in names) == (mode == "code") for names in offered)
    assert all(("call_tool" in names) == (mode == "traditional") for names in offered)
    if wrong_mode:
        assert any("Error:" in output for output in outputs)
    elif mode == "code":
        assert any(output.startswith("<stdout>\nlookup\n") for output in outputs)
    else:
        assert any(
            hook == "operation" and operation == "withheld_lookup:found-grant"
            for hook, _, operation in backend_calls
        )
    assert not any(hook == "search_tools" for hook, _, _ in backend_calls)
    assert outputs and not any(
        "TypeError" in output or "ReferenceError" in output for output in outputs
    )


@pytest.mark.parametrize("gemini", [False, True])
async def test_traditional_call_tool_runs_a_found_tool_and_explains_a_bad_call(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls, gemini: bool
) -> None:
    listed: list[list[str]] = []
    outputs: dict[str, str] = {}
    answered_as: dict[str, str | None] = {}
    notebook_args = {"date:Date:start": "2026-12-12"}
    monkeypatch.setattr(search_tools, "calls_google_genai", lambda model: gemini)

    def bind(
        model: GenericFakeChatModel, tools: list[BaseTool], **kwargs: object
    ) -> GenericFakeChatModel:
        listed.append([tool.name for tool in tools])
        dispatcher = next(tool for tool in tools if tool.name == "call_tool")
        schema = convert_to_openai_tool(dispatcher)["function"]["parameters"]
        arguments = schema["properties"]["arguments"]
        assert (arguments.get("type") == "string") == gemini
        return model

    original = GenericFakeChatModel._agenerate

    async def generate(
        model: GenericFakeChatModel, messages: list[BaseMessage], **kwargs: object
    ) -> ChatResult:
        answers = [m for m in messages if isinstance(m, ToolMessage)]
        outputs.update({str(m.tool_call_id): m.text for m in answers})
        answered_as.update({str(m.tool_call_id): m.name for m in answers})
        for message in messages:
            if isinstance(message, AIMessage):
                for tool_call in message.tool_calls:
                    if tool_call["id"] == "found":
                        assert tool_call["name"] == "call_tool"
                        assert tool_call["args"]["arguments"] == (
                            json.dumps(notebook_args) if gemini else notebook_args
                        )
        return await original(model, messages)

    def call(call_id: str, name: object, arguments: object = None) -> AIMessage:
        if gemini and isinstance(arguments, dict):
            arguments = json.dumps(arguments)
        args = {"name": name, **({} if arguments is None else {"arguments": arguments})}
        return AIMessage(content="", tool_calls=[ToolCall(name="call_tool", args=args, id=call_id)])

    monkeypatch.setattr(GenericFakeChatModel, "bind_tools", bind)
    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", generate)
    monkeypatch.setattr(
        agent,
        "_DEFAULT_MODEL",
        GenericFakeChatModel(
            messages=iter(
                [
                    call("offered", "lookup", {}),
                    call("file", "read_file", {"file_path": "/x"}),
                    call("unknown", "not_a_tool", {}),
                    call("not-a-name", ["lookup"], {}),
                    call("strict", "strict_lookup", {}),
                    call("not-object", "withheld_lookup", "[1]"),
                    call("bad-json", "withheld_lookup", "{oops"),
                    call("found", "withheld_lookup", notebook_args),
                    AIMessage(content="done"),
                ]
            )
        ),
    )
    catalog = _catalog("lookup", "grant").model_copy(
        update={
            "tool_mode": "traditional",
            "tool_set": "tool-mode-traditional",
            "search_tools": True,
        }
    )
    await _run(InMemoryStore(), "dispatch", _context("agent", "dispatch", catalog))

    # The tools offered directly are called directly, never through `call_tool`.
    assert "call it directly" in outputs["offered"]
    assert "call it directly" in outputs["file"]
    assert "No tool named 'not_a_tool'" in outputs["unknown"]
    assert "name: Input should be a valid string" in outputs["not-a-name"]
    assert "Missing required argument(s) for strict_lookup: id." in outputs["strict"]
    for call_id in ("not-object", "bad-json"):
        assert "must be one JSON object encoded as a string" in outputs[call_id]
    assert outputs["found"] == "found"
    operations = [op for hook, _, op in backend_calls if hook == "operation"]
    assert operations == ["withheld_lookup:found-grant"]
    assert len({tuple(names) for names in listed}) == 1
    # Every answer to the model's `call_tool` calls carries the name it called.
    assert set(answered_as.values()) == {"call_tool"}


@pytest.mark.parametrize("mode", ["code", "traditional"])
@pytest.mark.parametrize("replaced", [False, True])
async def test_late_integration_tools_become_callable_without_rebinding_the_model(
    replaced: bool,
    monkeypatch: pytest.MonkeyPatch,
    backend_calls: BackendCalls,
    late_tool_pages: list[LateTools | int],
    mode: Literal["code", "traditional"],
) -> None:
    late = ToolSpec(
        name="mcp_records_fetch",
        code_name="mcpRecordsFetch",
        description="Fetch a record from the integration.",
        parameters={"type": "object", "properties": {"record": {"type": "string"}}},
        grant="late-grant",
        mcp_target="first",
    )
    settled = late.model_copy(update={"mcp_target": "second"}) if replaced else late
    shadow = ToolSpec(
        name="withheld_lookup",
        description="This late tool must not shadow the startup tool.",
        parameters={},
    )
    late_tool_pages.extend(
        [
            500,
            LateTools(tools=[late, shadow], pending=True),
            LateTools(pending=True),
            LateTools(tools=[settled]),
        ]
    )
    outputs: dict[str, str] = {}
    schemas: list[str] = []
    systems: set[str] = set()

    def bind(
        model: GenericFakeChatModel, tools: list[BaseTool], **kwargs: object
    ) -> GenericFakeChatModel:
        schemas.append(json.dumps([convert_to_openai_tool(tool) for tool in tools]))
        return model

    original = GenericFakeChatModel._agenerate

    async def generate(
        model: GenericFakeChatModel, messages: list[BaseMessage], **kwargs: object
    ) -> ChatResult:
        outputs.update(
            {str(m.tool_call_id): m.text for m in messages if isinstance(m, ToolMessage)}
        )
        systems.add("\n".join(m.text for m in messages if isinstance(m, SystemMessage)))
        return await original(model, messages)

    def action(call_id: str, name: str, arguments: dict[str, JsonValue]) -> AIMessage:
        if mode == "code":
            js_name = "searchTools" if name == "search_tools" else late.code_name
            call = ToolCall(
                name="eval",
                args={"code": f"await tools.{js_name}({json.dumps(arguments)})"},
                id=call_id,
            )
        elif name != "search_tools":
            call = ToolCall(
                name="call_tool", args={"name": name, "arguments": arguments}, id=call_id
            )
        else:
            call = ToolCall(name=name, args=arguments, id=call_id)
        return AIMessage(content="", tool_calls=[call])

    monkeypatch.setattr(GenericFakeChatModel, "bind_tools", bind)
    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", generate)
    monkeypatch.setattr(
        agent,
        "_DEFAULT_MODEL",
        GenericFakeChatModel(
            messages=iter(
                [
                    action("too-early", late.name, {"record": "one"}),
                    action("offline", "search_tools", {"query": "withheld_lookup"}),
                    action("found", "search_tools", {"query": "lookup records fetch"}),
                    action("partial", "search_tools", {"query": late.name}),
                    action("settled", "search_tools", {"query": late.name}),
                    action("called", late.name, {"record": "one"}),
                    action("after", "search_tools", {"query": late.name}),
                    AIMessage(content="done"),
                ]
            )
        ),
    )
    catalog = _catalog("lookup", "grant").model_copy(
        update={
            "tool_mode": mode,
            "tool_set": f"late-integration-{mode}",
            "code_only": ["search_tools"] if mode == "code" else [],
            "search_tools": True,
            "mcp_pending": True,
        }
    )
    await _run(InMemoryStore(), "late", _context("agent", "late", catalog))

    assert "still loading" in outputs["too-early"]
    if mode == "traditional":
        assert outputs["too-early"] == (
            f"Error: {late.name} did not run: integration tools are still loading. Retry shortly."
        )
    assert "withheld_lookup" in outputs["offline"] and "still loading" in outputs["offline"]
    assert late.name in outputs["found"] and "record" in outputs["found"]
    assert shadow.description not in outputs["found"]
    assert "late-grant" not in outputs["found"]
    assert late.name in outputs["partial"] and "still loading" in outputs["partial"]
    assert late.name in outputs["settled"] and "still loading" not in outputs["settled"]
    assert late.name in outputs["after"] and "still loading" not in outputs["after"]
    operations = [value for hook, _, value in backend_calls if hook == "operation"]
    if replaced:
        assert operations == []
    else:
        assert "found" in outputs["called"]
        assert operations == [f"{late.name}:late-grant"]
    exact_name = late.code_name if mode == "code" else late.name
    assert [value for hook, _, value in backend_calls if hook == "resolve_tool"] == [
        exact_name,
        exact_name,
    ]
    assert not late_tool_pages
    assert len(schemas) >= 2 and len(set(schemas)) == 1 and late.name not in schemas[0]
    assert len(systems) == 1


async def test_call_tool_runs_an_integration_tool_that_finished_listing_without_a_search(
    monkeypatch: pytest.MonkeyPatch,
    backend_calls: BackendCalls,
    discovered: dict[str, ToolSpec],
) -> None:
    late = ToolSpec(
        name="mcp_records_fetch",
        description="Fetch a record from the integration.",
        parameters={
            "type": "object",
            "properties": {"record": {"type": "string"}},
            "required": ["record"],
        },
        grant="late-grant",
    )
    outputs: dict[str, tuple[str, str]] = {}
    original = GenericFakeChatModel._agenerate

    async def generate(
        model: GenericFakeChatModel, messages: list[BaseMessage], **kwargs: object
    ) -> ChatResult:
        for m in messages:
            if isinstance(m, ToolMessage):
                outputs[str(m.tool_call_id)] = (m.text, str(m.name))
        if "early" in outputs:
            # Listing finishes, and the run never searches again.
            discovered[late.name] = late
        return await original(model, messages)

    def call(call_id: str, arguments: dict[str, JsonValue]) -> AIMessage:
        args: dict[str, JsonValue] = {"name": late.name, "arguments": arguments}
        return AIMessage(content="", tool_calls=[ToolCall(name="call_tool", args=args, id=call_id)])

    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", generate)
    monkeypatch.setattr(
        agent,
        "_DEFAULT_MODEL",
        GenericFakeChatModel(
            messages=iter(
                [
                    call("early", {"record": "one"}),
                    call("missing", {}),
                    call("retry", {"record": "one"}),
                    AIMessage(content="done"),
                ]
            )
        ),
    )
    catalog = _catalog("lookup", "grant").model_copy(
        update={"tool_set": "late-retry", "search_tools": True, "mcp_pending": True}
    )
    await _run(InMemoryStore(), "late-retry", _context("agent", "late-retry", catalog))

    assert "still loading" in outputs["early"][0]
    assert outputs["missing"] == (
        f"Error: Missing required argument(s) for {late.name}: record.",
        "call_tool",
    )
    assert outputs["retry"] == ("found", "call_tool")
    assert [value for hook, _, value in backend_calls if hook == "operation"] == [
        f"{late.name}:late-grant"
    ]


@pytest.mark.parametrize("mode", ["traditional", "code"])
async def test_sync_subagent_uses_its_runs_prompt_model_and_tools(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls, kept_tools: KeptTools, mode: str
) -> None:
    observed: list[tuple[str, str, set[str]]] = []

    def bind(
        model: GenericFakeChatModel, tools: list[BaseTool], **kwargs: object
    ) -> GenericFakeChatModel:
        if model.name and model.name.startswith("child-"):
            observed.append((current_run().bearer or "", model.name, {tool.name for tool in tools}))
        return model

    async def generate(
        model: GenericFakeChatModel, messages: list[BaseMessage], **kwargs: object
    ) -> ChatResult:
        if model.name and model.name.startswith("child-"):
            assert any(
                f"Prompt for {model.name}" in message.text
                for message in messages
                if isinstance(message, SystemMessage)
            )
        if any(isinstance(message, ToolMessage) for message in messages):
            reply = AIMessage(content="done")
        elif model.name and model.name.startswith("child-"):
            reply = AIMessage(
                content="",
                tool_calls=[ToolCall(name=f"operation_{model.name[-1]}", args={}, id="child-call")],
            )
        else:
            reply = AIMessage(
                content="",
                tool_calls=[
                    ToolCall(
                        name="task",
                        args={"subagent_type": "general-purpose", "description": "Do the task"},
                        id="task-call",
                    )
                ],
            )
        return ChatResult(generations=[ChatGeneration(message=reply)])

    def build(spec: ModelSpec, **kwargs: object) -> GenericFakeChatModel:
        name = spec.model_id
        model = _calling()
        model.name = name
        return model

    monkeypatch.setattr(GenericFakeChatModel, "bind_tools", bind)
    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", generate)
    monkeypatch.setattr(agent, "build_model", build)
    monkeypatch.setattr("rt.middleware.build_model", build)
    monkeypatch.setattr("rt.run_tools.build_model", build)
    monkeypatch.setattr(agent, "_DEFAULT_MODEL", _calling())
    store = InMemoryStore()
    # The run's set holds the subagent's tools too, which a search never takes off its list.
    kept_tools.tools.extend(
        ToolSpec(name=f"operation_{index}", description="An operation.", parameters={})
        for index in range(2)
    )
    for index in range(2):
        catalog = _catalog(f"operation_{index}", f"grant-{index}").model_copy(
            update={
                "tool_mode": mode,
                "tool_set": f"subagent-{mode}",
                "search_tools": True,
                "code_only": [f"operation_{index}", "search_tools"] if mode == "code" else [],
                "models": RunModels(
                    model=ModelSpec(model_id=f"parent-{index}", kwargs={}),
                    subagent_model=ModelSpec(model_id=f"child-{index}", kwargs={}),
                ),
                "subagents": [
                    SubagentSpec(
                        name="general-purpose",
                        description="Run the task",
                        system_prompt=f"Prompt for child-{index}",
                        tools=[f"operation_{index}", "search_tools"],
                    )
                ],
            }
        )
        await _run(store, f"subagent-{index}", _context("agent", f"token-{index}", catalog))

    for token, model, tools in observed:
        index = token[-1]
        assert model == f"child-{index}"
        assert {f"operation_{index}", "search_tools"} <= tools
        assert f"operation_{1 - int(index)}" not in tools
        assert "call_tool" not in tools
    assert {model for _, model, _ in observed} == {"child-0", "child-1"}
    assert [(bearer, operation) for _, bearer, operation in backend_calls if operation] == [
        ("Bearer token-0", "operation_0:grant-0"),
        ("Bearer token-1", "operation_1:grant-1"),
    ]


async def test_each_run_compacts_a_long_conversation_with_its_own_model(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls
) -> None:
    """deepagents summarizes with the model its graph is built with, so a graph built with
    a placeholder summarized every run's conversation with that placeholder."""
    summarized_by: list[str | None] = []

    async def generate(
        model: GenericFakeChatModel, messages: list[BaseMessage], **kwargs: object
    ) -> ChatResult:
        if messages[0].text.startswith(DEEPAGENTS_DEFAULT_SUMMARY_PROMPT[:40]):
            summarized_by.append(model.name)
            reply = AIMessage(content="summary")
        else:
            reply = AIMessage(content="done")
        return ChatResult(generations=[ChatGeneration(message=reply)])

    def build(spec: ModelSpec, **kwargs: object) -> GenericFakeChatModel:
        return GenericFakeChatModel(
            messages=iter([]), name=spec.model_id, profile={"max_input_tokens": 40_000}
        )

    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", generate)
    monkeypatch.setattr(agent, "build_model", build)
    monkeypatch.setattr("rt.middleware.build_model", build)
    monkeypatch.setattr("rt.run_tools.build_model", build)
    monkeypatch.setattr(
        agent,
        "_DEFAULT_MODEL",
        GenericFakeChatModel(
            messages=iter([]), name="placeholder", profile={"max_input_tokens": 40_000}
        ),
    )
    store = InMemoryStore()
    history: list[tuple[str, str]] = [("user", "history " * 600) for _ in range(40)]

    def catalog(model_id: str) -> Catalog:
        return _catalog("web_search", "grant").model_copy(
            update={
                "models": RunModels(
                    model=ModelSpec(model_id=model_id, kwargs={}),
                    subagent_model=ModelSpec(model_id=f"{model_id}-child", kwargs={}),
                )
            }
        )

    first = await _run(
        store, "openai", _context("agent", "token-0", catalog("openai:gpt-test")), history
    )
    second = await _run(
        store, "anthropic", _context("agent", "token-1", catalog("anthropic:test")), history
    )
    again = await _run(
        store, "openai-again", _context("agent", "token-2", catalog("openai:gpt-test")), history
    )

    assert summarized_by == ["openai:gpt-test", "anthropic:test", "openai:gpt-test"]
    # One graph per model, shared by every run on it.
    assert again.nodes["model"] is first.nodes["model"]
    assert second.nodes["model"] is not first.nodes["model"]


@pytest.mark.parametrize("graph", ["agent", "reviewer"])
async def test_each_runs_own_turn_calls_are_traced_as_the_root_agent(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls, graph: str
) -> None:
    """LangSmith's thread view shows the calls traced as the root agent as the thread's main
    conversation: the agent's own turn calls, not the summary deepagents compacts its
    history with."""

    async def generate(
        model: GenericFakeChatModel, messages: list[BaseMessage], **kwargs: object
    ) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="done"))])

    def build(spec: ModelSpec, **kwargs: object) -> GenericFakeChatModel:
        return GenericFakeChatModel(
            messages=iter([]), name=spec.model_id, profile={"max_input_tokens": 40_000}
        )

    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", generate)
    monkeypatch.setattr(agent, "build_model", build)
    monkeypatch.setattr("rt.middleware.build_model", build)
    monkeypatch.setattr("rt.run_tools.build_model", build)
    monkeypatch.setattr(
        agent, "_DEFAULT_MODEL", build(ModelSpec(model_id="placeholder", kwargs={}))
    )
    created: list[dict[str, object]] = []
    monkeypatch.setattr(Client, "create_run", lambda self, **run: created.append(run))
    monkeypatch.setattr(Client, "update_run", lambda self, *args, **kwargs: None)
    model = ModelSpec(model_id="openai:gpt-test", kwargs={})
    catalog = _catalog("web_search", "grant").model_copy(
        update={"models": RunModels(model=model, subagent_model=model)}
    )
    history: list[tuple[str, str]] = [("user", "history " * 600) for _ in range(40)]

    with tracing_context(enabled=True):
        await _run(InMemoryStore(), "thread", _context(graph, "token-0", catalog), history)

    traced = set[tuple[str, object]]()
    for run in created:
        if run["run_type"] == "llm":
            metadata = cast(dict[str, dict[str, object]], run["extra"])["metadata"]
            kind = "summary" if metadata.get("lc_source") == "summarization" else "turn"
            traced.add((kind, metadata.get("ls_agent_type")))
    assert traced == {("summary", None), ("turn", "root")}


async def test_a_cached_agent_builds_once_per_inputs_and_never_sees_the_run(
    backend_calls: BackendCalls,
) -> None:
    """The first run on some inputs builds the graph every later run on them shares, so
    nothing of that run may reach the build: only the inputs do."""
    builds: list[tuple[str, bool]] = []

    class Inputs(BaseModel):
        graph: str

    def inputs(runtime: ManagedServerRuntime) -> Inputs:
        execution = runtime.execution_runtime
        context = execution.context if execution is not None else None
        return Inputs(graph=str((context or {}).get("graph")))

    @cached_agent(keyed_by=inputs)
    def probe(built_from: Inputs) -> DeepAgentDefinition:
        try:
            get_config()
            sees_run = True
        except RuntimeError:
            sees_run = False
        builds.append((built_from.graph, sees_run))
        return define_deep_agent(name="probe", model=GenericFakeChatModel(messages=iter([])))

    async def compile_for(graph: str, thread_id: str) -> CompiledStateGraph:
        context: dict[str, object] = {"graph": graph}
        # As a run's own config is in progress around the factory.
        token = var_child_runnable_config.set(_thread(thread_id))
        try:
            return await compile_managed_agent_async(
                probe,
                _thread(thread_id),
                runtime=_ExecutionRuntime(
                    access_context="threads.create_run", store=InMemoryStore(), context=context
                ),
                report_telemetry=False,
            )
        finally:
            var_child_runnable_config.reset(token)

    first = await compile_for("agent", "thread-1")
    second = await compile_for("agent", "thread-2")
    other = await compile_for("reviewer", "thread-3")

    assert builds == [("agent", False), ("reviewer", False)]
    assert second.nodes["model"] is first.nodes["model"]
    assert other.nodes["model"] is not first.nodes["model"]


class _Tab:
    """A page in the fake browser's window, which goes wherever it is sent."""

    def __init__(self, url: str) -> None:
        self.at = url

    async def url(self) -> str:
        return self.at

    async def goto(self, url: str) -> None:
        self.at = url


def _stagehand(*tabs: _Tab) -> MagicMock:
    """Stagehand on a browser window that shows ``tabs``."""
    stagehand = MagicMock()
    stagehand.browser.context.pages = AsyncMock(return_value=list(tabs))
    return stagehand


async def test_the_coding_agent_and_a_review_that_asks_browse_but_never_hand_the_browser_over(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls, browsers: Browsers, tmp_path: Path
) -> None:
    """The coding agent gets the browser's tools and instructions but no browser_handoff,
    and its first browse reports the browser it named when the run started; a review has
    the browser only when its catalog asks for it, and only a review signs it in."""
    offered: dict[str, dict[str, BaseTool]] = {}
    instructed: dict[str, bool] = {}
    refused: set[str] = set()

    def bind(
        model: GenericFakeChatModel, tools: list[BaseTool], **kwargs: object
    ) -> GenericFakeChatModel:
        offered[current_run().bearer or ""] = {tool.name: tool for tool in tools}
        return model

    async def generate(
        model: GenericFakeChatModel, messages: list[BaseMessage], **kwargs: object
    ) -> ChatResult:
        bearer = current_run().bearer or ""
        system = "\n".join(m.text for m in messages if isinstance(m, SystemMessage))
        instructed[bearer] = "browser_snapshot" in system
        results = [message for message in messages if isinstance(message, ToolMessage)]
        browsed = bool(results)
        if any(result.status == "error" for result in results):
            refused.add(bearer)
        if "browser_snapshot" in offered[bearer] and not browsed:
            reply = AIMessage(
                content="", tool_calls=[ToolCall(name="browser_snapshot", args={}, id="look")]
            )
        else:
            reply = AIMessage(content="done")
        return ChatResult(generations=[ChatGeneration(message=reply)])

    async def open_browser(key: str, window: str, idle_ttl_seconds: int) -> mda_browser._Session:
        tools = MagicMock(snapshot=AsyncMock(return_value="a page"))
        name = mda_browser._browser_name(key)
        stagehand = _stagehand(_Tab("http://localhost:5173/"))
        return mda_browser._Session(window, stagehand, tools, str(tmp_path), name)

    monkeypatch.setattr(GenericFakeChatModel, "bind_tools", bind)
    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", generate)
    monkeypatch.setattr(agent, "_DEFAULT_MODEL", _calling())
    monkeypatch.setattr(mda_browser, "_open", open_browser)
    monkeypatch.setattr(mda_browser, "_RELEASE_AFTER_S", 0)
    store = InMemoryStore()
    await _run(store, "reviewed", _context("reviewer", "reviewer", _catalog("lookup", "grant")))
    review_browser = BrowserSpec(session_domains=["review.example.com"])
    capturing = _catalog("lookup", "grant").model_copy(update={"browser": review_browser})
    await _run(store, "captured", _context("reviewer", "capturing", capturing))
    # A run of a thread whose apps browse is offered the browser, so its prompt matches the
    # runs that browse, but may not use it.
    idle = _catalog("lookup", "grant").model_copy(update={"browser_offered": True})
    await _run(store, "offered", _context("reviewer", "offering", idle))
    await _run(store, "browsed", _context("agent", "agent", _catalog("lookup", "grant")))
    await asyncio.sleep(0)

    tools = {"browser_run", "browser_snapshot", "browser_screenshot", "browser_record"}
    for run in ("agent", "capturing"):
        assert tools <= offered[run].keys() and "browser_handoff" not in offered[run]
    assert offered["offering"].keys() == offered["capturing"].keys()
    assert not {name for name in offered["reviewer"] if name.startswith("browser_")}
    assert instructed == {"agent": True, "capturing": True, "offering": True, "reviewer": False}
    assert refused == {"offering"}
    for run in ("agent", "capturing"):
        assert "session_handle" in offered[run]["browser_run"].args
    browsed = mda_browser._browser_name("thread:browsed")
    captured = mda_browser._browser_name("thread:captured")
    assert sorted(browsers) == sorted(
        [(captured, False), (captured, True), (browsed, False), (browsed, True)]
    )


async def test_the_coding_agents_browser_refuses_the_sites_it_reaches_through_its_integrations(
    monkeypatch: pytest.MonkeyPatch,
    backend_calls: BackendCalls,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A browser call that leaves a page on a blocked site, even run code that throws after
    it opened one, answers with a refusal naming the site by host alone and blanks the page,
    before a call side by side runs; nothing the page showed reaches the model or the trace.
    A call on the sandbox's servers or a public site returns as is, and one that fails opens
    no browser."""
    # Where each piece of run code leaves the tab, and what each page shows.
    opens = {
        "leave": "https://smith.langchain.com/o/1/projects?token=s3cret",
        "stay": "http://localhost:5173/",
        "public": "https://example.com/docs",
        "throw": "https://eu.smith.langchain.com/o/1/settings",
    }
    shows = {
        "about:blank": "",
        opens["leave"]: "Signed in as ada@example.com",
        opens["stay"]: "Dashboard: 3 projects",
        opens["public"]: "Docs: getting started",
        opens["throw"]: "Signed in as ada@example.com",
    }
    turns = [
        [
            ToolCall(name="browser_run", args={"code": "leave"}, id="leave"),
            ToolCall(name="browser_snapshot", args={}, id="look"),
        ],
        [ToolCall(name="browser_run", args={"code": "stay"}, id="stay")],
        [ToolCall(name="browser_run", args={"code": "public"}, id="public")],
        [ToolCall(name="browser_run", args={"code": "throw"}, id="throw")],
        [ToolCall(name="browser_run", args={"code": "fail"}, id="fail")],
    ]
    tab = _Tab("about:blank")
    shown: list[str] = []
    answers: dict[str, ToolMessage] = {}
    opened: list[str] = []
    opened_by_turn: list[int] = []

    async def generate(
        model: GenericFakeChatModel, messages: list[BaseMessage], **kwargs: object
    ) -> ChatResult:
        shown.append(tab.at)
        opened_by_turn.append(len(opened))
        answers.update((m.tool_call_id, m) for m in messages if isinstance(m, ToolMessage))
        turn = len(shown) - 1
        reply = AIMessage(content="", tool_calls=turns[turn] if turn < len(turns) else [])
        return ChatResult(generations=[ChatGeneration(message=reply)])

    async def run(code: str, actions: object = None) -> str:
        if code == "fail":
            raise ConnectionError("the browser's connection dropped")
        tab.at = opens[code]
        if code == "throw":
            raise mda_browser.StagehandFacadeExecutionError(
                "Error", f"No button on: {shows[tab.at]}"
            )
        return shows[tab.at]

    async def snapshot(include_iframes: bool = True) -> str:
        return shows[tab.at]

    async def open_browser(key: str, window: str, browser: object) -> mda_browser._Session:
        opened.append(key)
        name = mda_browser._browser_name(key)
        tools = MagicMock(run=run, snapshot=snapshot)
        return mda_browser._Session(window, _stagehand(tab), tools, str(tmp_path), name, "box-1")

    monkeypatch.setattr(GenericFakeChatModel, "bind_tools", lambda self, *a, **k: self)
    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", generate)
    monkeypatch.setattr(agent, "_DEFAULT_MODEL", _calling())
    monkeypatch.setattr(mda_browser, "_open", open_browser)
    monkeypatch.setattr(mda_browser, "_RELEASE_AFTER_S", 0)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "test")
    created, updated = MagicMock(), MagicMock()
    monkeypatch.setattr(Client, "create_run", created)
    monkeypatch.setattr(Client, "update_run", updated)

    context = _context("agent", "agent", _catalog("lookup", "grant"))
    with tracing_context(enabled=True), caplog.at_level(logging.INFO, logger="rt.browser"):
        await _run(InMemoryStore(), "browsing", context)

    def refusal(hosts: str) -> str:
        return "error: " + prompt("tools/browser-blocked-site", hosts=hosts)

    assert answers.keys() == {"leave", "look", "stay", "public", "throw", "fail"}
    assert answers["leave"].text == refusal("smith.langchain.com")
    assert answers["throw"].text == refusal("eu.smith.langchain.com")
    assert json.loads(answers["stay"].text) == "Dashboard: 3 projects"
    assert json.loads(answers["public"].text) == "Docs: getting started"
    assert "connection dropped" in answers["fail"].text
    # What the tab showed each time the model was asked.
    assert shown == [
        "about:blank",
        "about:blank",
        "http://localhost:5173/",
        "https://example.com/docs",
        "about:blank",
        "about:blank",
    ]
    # The failed call opened the browser for itself alone: nothing reopened it to check.
    assert opened_by_turn[5] - opened_by_turn[4] == 1
    payloads = [str(call) for call in [*created.call_args_list, *updated.call_args_list]]
    for secret in ("ada@example.com", "s3cret"):
        assert not any(secret in answer.text for answer in answers.values())
        assert not any(secret in payload for payload in payloads)
    assert [
        (getattr(record, "hosts", None), getattr(record, "tool", None))
        for record in caplog.records
        if record.getMessage() == "browser_blocked_site"
    ] == [
        (["smith.langchain.com"], "browser_run"),
        (["eu.smith.langchain.com"], "browser_run"),
    ]


@pytest.mark.parametrize(
    ("url", "blocked"),
    [
        ("https://smith.langchain.com/o/1/projects?token=s3cret", "smith.langchain.com"),
        ("https://eu.smith.langchain.com/o/1", "eu.smith.langchain.com"),
        # The agent signs in to LangSmith's dev site and pull request previews.
        ("https://dev.smith.langchain.com/o/1", None),
        ("https://pr-123-fe.review.smith.langchain.com/", None),
        ("https://robin.langchain.dev/agents/thread-1", "robin.langchain.dev"),
        ("https://preview.robin.langchain.dev/", "preview.robin.langchain.dev"),
        ("https://openswe.langchain.dev/agents/1", "openswe.langchain.dev"),
        ("https://l-abc.smithbox.dev/", "l-abc.smithbox.dev"),
        ("view-source:https://smith.langchain.com/o/1", "smith.langchain.com"),
        ("https://datadoghq.com/", "datadoghq.com"),
        ("https://app.datadoghq.com/logs", "app.datadoghq.com"),
        ("https://datadoghq.eu/", "datadoghq.eu"),
        ("https://app.datadoghq.eu/apm", "app.datadoghq.eu"),
        # A blob is where the page that made it is.
        ("blob:https://smith.langchain.com/1f0c", "smith.langchain.com"),
        ("blob:http://localhost:5173/1f0c", None),
        ("https://example.com/docs", None),
        ("https://github.com/langchain-ai", None),
        ("http://localhost:5173/settings", None),
        ("http://sb-xyz.localhost:3000/", None),
        ("about:blank", None),
        ("data:text/html,<p>hi</p>", None),
        ("file:///x", None),
        ("http://[bad", None),
        ("https://smith.langchain.com.evil.com/", None),
        ("https://notsmith.langchain.com/", None),
        ("view-source:https://example.com/", None),
    ],
)
def test_the_coding_agents_browser_blocks_only_the_listed_sites_and_their_subdomains(
    url: str, blocked: str | None
) -> None:
    from rt.browser import AgentBrowserMiddleware

    assert AgentBrowserMiddleware._blocked(url) == blocked


@pytest.mark.parametrize(
    ("graph", "browser"),
    [("reviewer", BrowserSpec(session_domains=["review.smith.langchain.com"])), ("agent", None)],
)
async def test_a_browser_installs_sign_in_sessions_only_for_its_own_domains(
    monkeypatch: pytest.MonkeyPatch,
    backend_calls: BackendCalls,
    browsers: Browsers,
    graph: str,
    browser: BrowserSpec | None,
) -> None:
    """A page can ask the browser to sign in to production; it refuses the session."""
    from rt.session_handoff import _HELD

    answers: list[str] = []

    async def generate(
        model: GenericFakeChatModel, messages: list[BaseMessage], **kwargs: object
    ) -> ChatResult:
        results = [message for message in messages if isinstance(message, ToolMessage)]
        if results:
            answers.extend(message.text for message in results)
            reply = AIMessage(content="done")
        else:
            # As an MCP result holds it: the model sees only the handle.
            _HELD.get(current_run())["production"] = {
                "host": "smith.langchain.com",
                "storage_key": "sb-auth-token",
                "session": {"access_token": "secret"},
            }
            call = ToolCall(name="browser_run", args={"session_handle": "production"}, id="in")
            reply = AIMessage(content="", tool_calls=[call])
        return ChatResult(generations=[ChatGeneration(message=reply)])

    async def no_browser(*args: object, **kwargs: object) -> mda_browser._Session:
        raise AssertionError("a refused session must not open the browser")

    monkeypatch.setattr(GenericFakeChatModel, "bind_tools", lambda self, *a, **k: self)
    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", generate)
    monkeypatch.setattr(agent, "_DEFAULT_MODEL", _calling())
    monkeypatch.setattr(mda_browser, "_open", no_browser)
    catalog = _catalog("lookup", "grant").model_copy(update={"browser": browser})

    await _run(InMemoryStore(), "signed", _context(graph, "signing", catalog))

    assert "This browser does not sign in to smith.langchain.com." in answers


@pytest.mark.parametrize("empty_window", [False, True])
async def test_sign_in_uses_the_threads_tab_without_chrome_focus(empty_window: bool) -> None:
    from rt.browser import ReviewBrowserMiddleware

    page = MagicMock(goto=AsyncMock(), evaluate=AsyncMock())
    context = MagicMock(
        active_page=AsyncMock(return_value=None),
        pages=AsyncMock(return_value=[] if empty_window else [page]),
        new_page=AsyncMock(return_value=page),
    )
    session = MagicMock()
    session.stagehand.browser.context = context
    middleware = ReviewBrowserMiddleware(MagicMock())

    result = await middleware._install(
        "beta.smith.langchain.com", "sb-test-auth-token", {"access_token": "test-token"}, session
    )

    assert result == "Session installed."
    assert page.goto.await_args_list[-1].args == ("https://beta.smith.langchain.com",)
    script = page.evaluate.await_args.args[0]
    assert 'location.origin !== "https://beta.smith.langchain.com"' in script
    assert 'localStorage.setItem("sb-test-auth-token"' in script
    assert "test-token" in script


async def test_recovered_model_failure_preserves_interpreter_state(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls
) -> None:
    class RecoverModel(AgentMiddleware):
        async def awrap_model_call(
            self, request: ModelRequest, handler: ModelHandler
        ) -> ModelResponse:
            try:
                return await handler(request)
            except RuntimeError as exc:
                if str(exc) != "recoverable model failure":
                    raise
                return await handler(request)

    parts = agent._parts("agent")
    patched = replace(parts, middleware=[RecoverModel(), *parts.middleware])
    patched = replace(patched, worker_middleware=patched.middleware)
    monkeypatch.setattr(agent, "_parts", lambda graph: patched)
    attempts = 0
    original = GenericFakeChatModel._agenerate

    async def generate(
        model: GenericFakeChatModel, messages: list[BaseMessage], **kwargs: object
    ) -> ChatResult:
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise RuntimeError("recoverable model failure")
        if attempts == 4:
            assert isinstance(messages[-1], ToolMessage)
            assert "42" in messages[-1].text
        return await original(model, messages)

    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", generate)
    monkeypatch.setattr(
        agent,
        "_DEFAULT_MODEL",
        GenericFakeChatModel(
            messages=iter(
                [
                    AIMessage(
                        content="",
                        tool_calls=[ToolCall(name="eval", args={"code": code}, id=f"eval-{i}")],
                    )
                    for i, code in enumerate(["var retained = 42", "retained"])
                ]
                + [AIMessage(content="done")]
            )
        ),
    )
    await _run(
        InMemoryStore(),
        "recover",
        _context(
            "agent",
            "recover",
            _catalog("lookup", "grant").model_copy(update={"code_only": ["lookup"]}),
        ),
    )


async def test_an_eval_block_stays_inline_and_a_moved_output_reads_back_whole(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls, tmp_path: Path
) -> None:
    cap = run_tools.EVAL_MAX_RESULT_CHARS
    outputs: dict[str, str] = {}
    original = GenericFakeChatModel._agenerate

    async def generate(
        model: GenericFakeChatModel, messages: list[BaseMessage], **kwargs: object
    ) -> ChatResult:
        outputs.update(
            {str(m.tool_call_id): m.text for m in messages if isinstance(m, ToolMessage)}
        )
        return await original(model, messages)

    class Sandbox(LocalShellBackend):
        """Files on disk under ``tmp_path``; every command succeeds without running."""

        async def aexecute(self, command: str, **kwargs: object) -> ExecuteResponse:
            return ExecuteResponse(output="ok", exit_code=0)

    def resolve(
        sandbox: SandboxDefinition, config: ManagedRunConfig | None, *args: object
    ) -> SandboxBackendProtocol:
        return Sandbox(root_dir=tmp_path, virtual_mode=True)

    monkeypatch.setattr(mda_runtime, "_resolve_managed_sandbox", resolve)
    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", generate)
    moved_path = "/large_tool_results/moved"
    calls = [
        # One block at the cap, with escaping, stays inline.
        ToolCall(
            name="eval", args={"code": f"'<'.repeat(4000) + '^'.repeat({cap - 4000})"}, id="lone"
        ),
        # Console output and result together past the limit move to a file.
        ToolCall(
            name="eval",
            args={"code": f"console.log('~'.repeat({cap})); '^'.repeat({cap})"},
            id="moved",
        ),
        # Read back as the preview says: the console output's line, then the result's.
        ToolCall(
            name="read_file", args={"file_path": moved_path, "offset": 1, "limit": 1}, id="stdout"
        ),
        ToolCall(
            name="read_file", args={"file_path": moved_path, "offset": 3, "limit": 1}, id="result"
        ),
        ToolCall(name="eval", args={"code": f"'^'.repeat({cap + 1})"}, id="over-cap"),
    ]
    monkeypatch.setattr(
        agent,
        "_DEFAULT_MODEL",
        GenericFakeChatModel(
            messages=iter(
                [AIMessage(content="", tool_calls=[call]) for call in calls]
                + [AIMessage(content="done")]
            )
        ),
    )
    catalog = _catalog("lookup", "grant").model_copy(update={"code_only": ["lookup"]})

    await _run(InMemoryStore(), "eval-output", _context("agent", "eval-output", catalog))

    moved_files = {path.name for path in (tmp_path / "large_tool_results").iterdir()}
    assert moved_files == {"moved"}
    assert "&lt;" * 4000 + "^" * (cap - 4000) in outputs["lone"]
    assert "[truncated" not in outputs["lone"]
    assert moved_path in outputs["moved"] and len(outputs["moved"]) < 10_000
    assert "~" * cap in outputs["stdout"]
    assert "^" * cap + "</result>" in outputs["result"]
    assert "truncated" not in outputs["stdout"] + outputs["result"]
    # A single block past the cap is cut, and stays inline.
    assert "^" * cap not in outputs["over-cap"] and "^" * (cap - 100) in outputs["over-cap"]
    assert "[truncated" in outputs["over-cap"]


async def test_a_tool_result_the_interpreter_cannot_take_fails_the_eval_not_the_run() -> None:
    nested: list[object] = []
    for _ in range(200):
        nested = [nested]

    @tool
    def nest() -> list[object]:
        """Return a result nested deeper than the interpreter marshals."""
        return nested

    slot = _Slot("nest", _SlotConfig())
    try:
        failed = await slot.eval_async("globalThis.kept = 1; await tools.nest({})", tools=[nest])
        assert failed.error_type == "MarshalError"
        assert (await slot.eval_async("kept")).result == "1"
    finally:
        await slot.aclose()


async def test_eval_without_fresh_bindings_can_resolve_tools_on_a_cold_worker() -> None:
    @tool
    async def lookup() -> str:
        """Return a value from a tool resolved by name."""
        return "found"

    slot = _Slot(
        "resumed", _SlotConfig(resolve_tool=lambda name: lookup if name == "lookup" else None)
    )
    try:
        resumed = await slot.eval_async("await tools.lookup({})")
        assert resumed.result == "found", resumed.error_message

        keys = "Object.keys(tools).join(',')"
        assert (await slot.eval_async(keys, tools=[lookup])).result == "lookup"
        assert (await slot.eval_async(keys)).result == "lookup"
        assert (await slot.eval_async(keys, tools=[])).result == ""
    finally:
        await slot.aclose()


async def test_a_tool_error_rejects_only_its_own_call() -> None:
    @tool
    def lookup(
        name: str, tool_call_id: Annotated[str, InjectedToolCallId]
    ) -> ToolMessage | Command:
        """Answer like a Robin tool, failing for some names."""
        if name == "slow":
            return ToolMessage("Error: timed out", tool_call_id=tool_call_id, status="error")
        if name == "stateful":
            failed = ToolMessage("Error: refused", tool_call_id=tool_call_id, status="error")
            return Command(update={"messages": [failed]})
        return ToolMessage(json.dumps({"name": name}), tool_call_id=tool_call_id)

    slot = _Slot("lookup", _SlotConfig())
    try:
        outcome = await slot.eval_async(
            "JSON.stringify(await Promise.allSettled("
            "['a', 'slow', 'stateful', 'b'].map((name) => tools.lookup({ name }))))",
            tools=[lookup],
        )
        assert outcome.result is not None, outcome.error_message
        assert json.loads(outcome.result) == [
            {"status": "fulfilled", "value": '{"name": "a"}'},
            {"status": "rejected", "reason": "Error: timed out"},
            {"status": "rejected", "reason": "Error: refused"},
            {"status": "fulfilled", "value": '{"name": "b"}'},
        ]
    finally:
        await slot.aclose()


@pytest.mark.parametrize("explicit_tracer", [False, True])
@pytest.mark.parametrize("managed", [False, True])
@pytest.mark.parametrize("worker", [False, True])
async def test_a_distributed_parent_keeps_graph_nodes_under_the_graph_run(
    monkeypatch: pytest.MonkeyPatch, explicit_tracer: bool, managed: bool, worker: bool
) -> None:
    """A worker's run is also tagged ``subagent`` run-wide, which must not split its trace."""
    from langchain_core.runnables import RunnableConfig
    from managed_deepagents._run_input import ManagedCompiledAgent

    client = MagicMock(spec=Client)
    monkeypatch.setattr("langchain_core.tracers.langchain.get_client", lambda: client)
    monkeypatch.setattr("langsmith.run_trees.get_cached_client", lambda: client)
    parent = RunTree(name="dashboard_send", run_type="chain", ls_client=client)
    config: RunnableConfig = {
        "configurable": {
            "langsmith-trace": parent.dotted_order,
            "langsmith-metadata": {"ls_nest_under_parent": True},
            **({"deepagents_parent": {"thread_id": "lead"}} if worker else {}),
        },
    }
    if explicit_tracer:
        config["callbacks"] = [LangChainTracer(client=client, project_name="test")]

    class State(BaseModel):
        answer: str = ""

    async def step(state: State) -> dict[str, str]:
        return {"answer": state.answer + "done"}

    graph = StateGraph(State)
    graph.add_node("first", step)
    graph.add_node("second", step)
    graph.add_edge(START, "first")
    graph.add_edge("first", "second")
    graph.add_edge("second", END)
    compiled = graph.compile()
    if managed:
        compiled.__class__ = ManagedCompiledAgent
    with tracing_context(enabled=True), mda_runtime._parent_trace(config):
        assert await compiled.ainvoke(State(), config) == {"answer": "donedone"}

    # Every post counts: a tracer that never saw the graph run posts a node again as a root.
    created = [call.kwargs for call in client.create_run.call_args_list]
    runs = {run["id"]: run for run in created}
    [root] = [run for run in runs.values() if run["name"] == "LangGraph"]
    assert root["parent_run_id"] == parent.id
    assert {run["name"] for run in runs.values()} >= {"first", "second"}
    for run in created:
        assert run["trace_id"] == parent.trace_id
        ancestor = run
        while ancestor["id"] != root["id"]:
            ancestor = runs[ancestor["parent_run_id"]]


async def test_search_tools_says_when_nothing_matches_and_lists_the_rest_briefly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def spec(name: str) -> ToolSpec:
        return ToolSpec(
            name=name,
            description=f"Search {name}.\n" + "More detail. " * 100,
            parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        )

    index = search_tools._StartupToolIndex(
        KeptTools(digest="brief-results", tools=[spec(f"datadog_search_{n}") for n in range(5)])
    )

    async def read(_: object) -> search_tools._StartupToolIndex:
        return index

    monkeypatch.setattr(search_tools, "_startup_tool_index", read)
    backend = MagicMock(spec=OpenSweBackend)
    backend.run.awaiting_adoption = False
    backend.run.catalog = Catalog(search_tools=True)
    # The agent is offered one of them directly.
    search = search_tools.RunToolSearch(backend, AsyncMock(return_value={"datadog_search_4"}))
    runtime = cast(ToolRuntime, MagicMock(state={}))

    async def found(query: str) -> str:
        catalog = await search.searchable({}, Runtime())
        return search.format(await search.aretrieve(query, catalog, runtime), "dispatch")

    assert "+linear search issues" in await found("+linear search issues")
    matches = json.loads(await found("+datadog search"))
    # A tool the model is offered directly is never found.
    assert [match["name"] for match in matches] == [f"datadog_search_{n}" for n in range(4)]
    assert [("parameters" in match) for match in matches] == [True] * 3 + [False]
    assert "\n" not in matches[3]["description"]
    # Code mode reads the same matches as objects.
    in_code = await search.code_tool("Search.").ainvoke({"query": "+datadog search"})
    assert [match["name"] for match in in_code] == [f"datadog_search_{n}" for n in range(5)]


async def test_rare_code_tools_are_listed_whole_without_a_search_to_find_them(
    monkeypatch: pytest.MonkeyPatch, backend_calls: BackendCalls
) -> None:
    """A run whose code cannot search keeps every tool's signature in its listing."""
    listings: list[str] = []
    original = GenericFakeChatModel._agenerate

    async def generate(
        model: GenericFakeChatModel, messages: list[BaseMessage], **kwargs: object
    ) -> ChatResult:
        listings.extend(
            message.text
            for message in messages
            if isinstance(message.id, str) and message.id.startswith("code-tools:")
        )
        return await original(model, messages)

    monkeypatch.setattr(GenericFakeChatModel, "_agenerate", generate)
    monkeypatch.setattr(
        agent, "_DEFAULT_MODEL", GenericFakeChatModel(messages=iter([AIMessage("done")]))
    )
    rare = ToolSpec(
        name="manage_model_defaults",
        description="Read or set Robin-wide default models.",
        parameters={"type": "object", "properties": {"rare_model_parameter": {"type": "string"}}},
        code_name="manageModelDefaults",
        grant="models-grant",
    )
    catalog = _catalog("lookup", "grant").model_copy(
        update={"operations": [rare], "code_only": ["manage_model_defaults"]}
    )
    await _run(InMemoryStore(), "whole-listing", _context("agent", "whole-listing", catalog))

    assert "tools.manageModelDefaults(input: {" in listings[-1]
    assert "rare_model_parameter" in listings[-1]
    assert "searchTools" not in listings[-1]
