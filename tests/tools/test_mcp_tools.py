import asyncio
import json
import logging
from collections.abc import Callable
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx2
import mcp_types
import pytest
from fastapi import HTTPException
from fastmcp import Client, Context, FastMCP
from fastmcp.client.transports import FastMCPTransport
from fastmcp.server.middleware import Middleware
from langchain.mcp import as_langchain_tool
from langchain_core.tools import BaseTool
from mcp.types import CallToolResult, TextContent, Tool

from openswe.mcp import cards, choices, routes, runtime
from openswe.middleware.dynamic_tools import DynamicToolMiddleware
from openswe.prompts import prompt
from openswe.utils import ttl_cache
from tests.mcp_helpers import MemorySource, fake_mcp_server, memory_mcp_choices


@pytest.fixture
def servers() -> MemorySource:
    return MemorySource()


async def load(servers: MemorySource) -> runtime.MCPTools:
    return await runtime.load_mcp_tools(servers.source)


async def test_generic_tools_are_namespaced_filtered_and_refresh_credentials(servers, monkeypatch):
    servers.save(headers={"Authorization": "old"}, allowed_tools=["search"])
    definitions = [
        Tool(
            name=name,
            description=name,
            input_schema={
                "type": "object",
                "properties": {"query": {"type": "string"}, "runtime": {"type": "string"}},
                "required": ["query"],
            },
        )
        for name in ["search", "delete"]
    ]
    monkeypatch.setattr(runtime, "_discover_tools", AsyncMock(return_value=definitions))
    tools = await load(servers)
    assert [tool.name for tool in tools] == ["mcp_example_search"]
    calls = []

    async def call(transport, name, arguments):
        assert transport.headers == {"X-Api-Key": "rotated"}
        assert transport.httpx_client_factory is not None
        calls.append((name, arguments))
        return CallToolResult(content=[TextContent(type="text", text="found")])

    fake_mcp_server(monkeypatch, call=call)
    servers.save(headers={"X-Api-Key": "rotated"}, allowed_tools=["search"])
    result = await tools[0].ainvoke({"query": "incident", "runtime": "python"})
    assert len(result) == 1
    assert result[0]["type"] == "text"
    assert result[0]["text"] == "found"
    assert calls == [("search", {"query": "incident", "runtime": "python"})]
    servers.save(enabled=False)
    assert "disabled" in await tools[0].ainvoke({"query": "incident"})
    assert len(calls) == 1


async def test_delete_and_allowlist_changes_revoke_already_loaded_tools(servers, monkeypatch):
    servers.save(allowed_tools=["search"])
    monkeypatch.setattr(
        runtime,
        "_discover_tools",
        AsyncMock(return_value=[Tool(name="search", input_schema={"type": "object"})]),
    )
    tool = (await load(servers))[0]
    servers.save(allowed_tools=[])
    assert "allowed" in await tool.ainvoke({})
    del servers.records["example"]
    assert "disabled" in await tool.ainvoke({})


async def test_a_server_naming_no_tools_exposes_none(servers, monkeypatch):
    servers.save()
    monkeypatch.setattr(
        runtime, "_discover_tools", AsyncMock(side_effect=AssertionError("must not connect"))
    )
    assert await load(servers) == []


async def test_duplicate_catalog_is_isolated_from_other_connections(servers, monkeypatch):
    broken = servers.save("broken", "https://broken.example/mcp", allowed_tools=["search"])
    servers.save("working", allowed_tools=["search"])
    definition = Tool(name="search", input_schema={"type": "object"})

    async def list_tools(transport):
        broken = transport.url == "https://broken.example/mcp"
        return [definition, definition] if broken else [definition]

    fake_mcp_server(monkeypatch, tools=list_tools)
    tools = await load(servers)
    middleware = DynamicToolMiddleware({"MCPs": tools})
    assert middleware.has_groups
    assert [tool.name for tool in tools] == ["mcp_working_search"]
    with pytest.raises(ValueError):
        await runtime.discover_tools(broken, servers.source.namespace)


async def test_expired_catalog_failure_does_not_log_upstream_details(servers, monkeypatch, caplog):
    servers.save(allowed_tools=["search"])
    now = 0
    monkeypatch.setattr(ttl_cache, "_now", lambda: now)
    monkeypatch.setattr(
        runtime,
        "_discover_tools",
        AsyncMock(
            side_effect=[
                [Tool(name="search", input_schema={"type": "object"})],
                ExceptionGroup("test-secret", [ValueError("test-secret")]),
            ]
        ),
    )
    assert len(await load(servers)) == 1
    now = 601
    assert len(await load(servers)) == 1
    assert "test-secret" not in caplog.text


@pytest.mark.parametrize("argument", ["config", "run_manager", "self", "runtime"])
async def test_remote_arguments_survive_langchain_invocation(servers, monkeypatch, argument):
    servers.save(allowed_tools=["search"])
    definition = Tool(
        name="search",
        input_schema={
            "type": "object",
            "properties": {argument: {"type": "string"}},
            "required": [argument],
        },
    )
    monkeypatch.setattr(runtime, "_discover_tools", AsyncMock(return_value=[definition]))

    async def call(transport, name, arguments):
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(arguments))])

    fake_mcp_server(monkeypatch, call=call)
    tool = (await load(servers))[0]
    result = await tool.ainvoke(
        {"name": tool.name, "args": {argument: "remote-value"}, "id": "call-1", "type": "tool_call"}
    )
    assert result.tool_call_id == "call-1"
    assert result.status == "success"
    assert json.loads(result.content[0]["text"]) == {argument: "remote-value"}


async def test_a_call_lists_no_tools_and_returns_what_a_listing_client_does(servers, monkeypatch):
    server = FastMCP("example")

    @server.tool
    def forecast(city: str) -> dict[str, str]:
        return {"city": city, "sky": "clear"}

    @server.tool
    def shout(text: str) -> str:
        return text.upper()

    @server.tool(output_schema=None)
    def greet(name: str) -> str:
        return f"hello {name}"

    listings = 0

    class CountListings(Middleware):
        async def on_list_tools(self, context, call_next):
            nonlocal listings
            listings += 1
            return await call_next(context)

    server.add_middleware(CountListings())
    monkeypatch.setattr(
        runtime, "StreamableHttpTransport", lambda *_, **__: FastMCPTransport(server)
    )
    servers.save(allowed_tools=["forecast", "shout", "greet"])
    tools = {tool.metadata["mcp_tool_name"]: tool for tool in await load(servers)}
    async with Client(server) as client:
        definitions = {tool.name: tool for tool in await client.list_tools()}
    cases = {"forecast": {"city": "Oslo"}, "shout": {"text": "hi"}, "greet": {"name": "Ada"}}
    results = {}
    for name, arguments in cases.items():
        listings = 0
        result = await tools[name].ainvoke(
            {"name": name, "args": arguments, "id": "call-1", "type": "tool_call"}
        )
        assert listings == 0
        results[name] = result.artifact
        # A client that lists the tools first, as every call did before, gets the same result.
        listed = await as_langchain_tool(definitions[name], Client(server))
        assert listed.coroutine is not None
        content, artifact = await listed.coroutine(**arguments)
        assert result.artifact == artifact
        # Each block carries a random id.
        assert [block | {"id": None} for block in result.content] == [
            block | {"id": None} for block in content
        ]
        assert listings == 1
    assert results == {
        "forecast": {"structured_content": {"city": "Oslo", "sky": "clear"}},
        "shout": {"structured_content": {"result": "HI"}},
        "greet": None,
    }


async def test_a_result_the_cached_schema_rejects_is_checked_against_a_fresh_listing(
    servers, monkeypatch
):
    server = FastMCP("example")
    calls = 0

    @server.tool(name="create")
    def create_v1(title: str) -> dict[str, int]:
        return {"id": 1}

    listings = 0

    class CountListings(Middleware):
        async def on_list_tools(self, context, call_next):
            nonlocal listings
            listings += 1
            return await call_next(context)

    server.add_middleware(CountListings())
    monkeypatch.setattr(
        runtime, "StreamableHttpTransport", lambda *_, **__: FastMCPTransport(server)
    )
    servers.save(allowed_tools=["create"])
    (tool,) = await load(servers)

    # The server redeploys the tool with a new output schema after discovery.
    @server.tool(name="create")
    def create_v2(title: str) -> dict[str, str]:
        nonlocal calls
        calls += 1
        return {"id": "abc"}

    listings = 0
    result = await tool.ainvoke(
        {"name": "create", "args": {"title": "t"}, "id": "call-1", "type": "tool_call"}
    )

    assert result.status == "success"
    assert result.artifact == {"structured_content": {"id": "abc"}}
    # The tool ran once; only the stale schema was refreshed.
    assert calls == 1
    assert listings == 1


def test_connection_tool_pairs_cannot_collide():
    pairs = [
        ("foo_bar", "baz"),
        ("foo", "bar_baz"),
        ("example", "a/b"),
        ("example", "a_b"),
        ("example", "a" * 128),
        ("example", runtime._tool_name("example", "a/b").removeprefix("mcp_example_")),
        ("example", "search"),
    ]
    names = [runtime._tool_name(*pair) for pair in pairs]
    assert len(set(names)) == len(pairs)
    assert all(len(name) <= 64 for name in names)
    assert names[-1] == "mcp_example_search"


async def test_a_timed_out_tool_call_reports_timeout_and_logs_error_type(
    servers, monkeypatch, caplog
):
    servers.save(headers={"Authorization": "Bearer secret-token"}, allowed_tools=["search"])
    monkeypatch.setattr(
        runtime,
        "_discover_tools",
        AsyncMock(return_value=[Tool(name="search", input_schema={"type": "object"})]),
    )
    monkeypatch.setattr(runtime, "_TIMEOUT_SECONDS", 0.05)

    async def slow_call(transport, name, arguments):
        await asyncio.sleep(1)
        return CallToolResult(content=[TextContent(type="text", text="late")])

    fake_mcp_server(monkeypatch, call=slow_call)
    (tool,) = await load(servers)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=runtime.__name__):
        result = await tool.ainvoke(
            {"name": tool.name, "args": {}, "id": "call-timeout", "type": "tool_call"}
        )

    assert result.status == "error"
    assert "timed out" in result.content
    assert "credentials" not in result.content
    assert "secret-token" not in result.content
    assert "secret-token" not in caplog.text
    [record] = caplog.records
    assert (
        record.__dict__["mcp_name"],
        record.__dict__["tool_name"],
        record.__dict__["error_type"],
    ) == ("example", "search", "TimeoutError")


async def test_streamable_http_bare_429_503_and_tool_error_through_real_stack(
    servers, monkeypatch, caplog
):
    """A bare 429 or 503 on tools/call is converted to JSON-RPC -32603 by StreamableHTTPTransport
    and wrapped in ToolException by as_langchain_tool; the preserved HTTP status must still
    surface rate-limit / server-error guidance without disturbing genuine isError=True replies."""
    servers.save(headers={"Authorization": "Bearer secret-token"}, allowed_tools=["search"])
    monkeypatch.setattr(
        runtime,
        "_discover_tools",
        AsyncMock(return_value=[Tool(name="search", input_schema={"type": "object"})]),
    )
    tool_call_response: list[Callable[[int | str, httpx2.Request], httpx2.Response]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            return httpx2.Response(405, request=request)
        if request.method == "DELETE":
            return httpx2.Response(200, request=request)
        payload = json.loads(request.content.decode())
        method = payload.get("method")
        if method == "server/discover":
            return httpx2.Response(404, text="Not Found", request=request)
        if method == "initialize":
            return httpx2.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "mock", "version": "1.0"},
                    },
                },
                headers={"mcp-session-id": "sess-1"},
                request=request,
            )
        if method == "notifications/initialized":
            return httpx2.Response(202, request=request)
        assert method == "tools/call"
        return tool_call_response.pop(0)(payload["id"], request)

    def mock_http_client(
        _url, headers=None, timeout=None, auth=None, follow_redirects=False
    ) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(
            headers=headers,
            timeout=timeout,
            auth=auth,
            follow_redirects=follow_redirects,
            transport=httpx2.MockTransport(handler),
        )

    monkeypatch.setattr(runtime, "mcp_http_client", mock_http_client)
    (tool,) = await load(servers)

    tool_call_response.append(
        lambda _req_id, request: httpx2.Response(
            429,
            text="Slow down Bearer secret-token",
            headers={"content-type": "text/plain"},
            request=request,
        )
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=runtime.__name__):
        rate_limited = await tool.ainvoke(
            {"name": tool.name, "args": {}, "id": "call-429", "type": "tool_call"}
        )
    assert rate_limited.status == "error"
    assert "HTTP 429" in rate_limited.content and "rate limited" in rate_limited.content
    assert "secret-token" not in rate_limited.content
    assert "secret-token" not in caplog.text
    [record] = caplog.records
    assert (record.__dict__["tool_name"], record.__dict__["http_status"]) == ("search", 429)

    tool_call_response.append(
        lambda _req_id, request: httpx2.Response(
            503,
            text="Upstream unavailable",
            headers={"content-type": "text/plain"},
            request=request,
        )
    )
    unavailable = await tool.ainvoke(
        {"name": tool.name, "args": {}, "id": "call-503", "type": "tool_call"}
    )
    assert unavailable.status == "error"
    assert "HTTP 503" in unavailable.content and "retry shortly" in unavailable.content

    tool_call_response.append(
        lambda req_id, request: httpx2.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32001, "message": "Request timed out"},
            },
            request=request,
        )
    )
    rpc_timeout = await tool.ainvoke(
        {"name": tool.name, "args": {}, "id": "call-rpc-timeout", "type": "tool_call"}
    )
    assert rpc_timeout.status == "error"
    assert "still be running" in rpc_timeout.content
    assert "30s" not in rpc_timeout.content

    tool_call_response.append(
        lambda _req_id, request: httpx2.Response(
            404,
            text="Session not found",
            headers={"content-type": "text/plain"},
            request=request,
        )
    )
    expired_session = await tool.ainvoke(
        {"name": tool.name, "args": {}, "id": "call-expired-session", "type": "tool_call"}
    )
    assert expired_session.status == "error"
    assert "HTTP 404" in expired_session.content and "session expired" in expired_session.content
    assert "verify its outcome before retrying" in expired_session.content
    assert "server URL" not in expired_session.content
    assert "sess-1" not in expired_session.content

    tool_call_response.append(
        lambda req_id, request: httpx2.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": "Invalid filter syntax"}],
                    "isError": True,
                },
            },
            request=request,
        )
    )
    app_error = await tool.ainvoke(
        {"name": tool.name, "args": {}, "id": "call-is-error", "type": "tool_call"}
    )
    assert app_error.status == "error"
    assert "Invalid filter syntax" in str(app_error.content)


_CHOICE = {
    "type": "object",
    "properties": {
        "approval_choice": {
            "type": "string",
            "oneOf": [
                {"const": "ALLOW_ONCE", "title": "Allow once"},
                {"const": "DENY_ONCE", "title": "Don't allow"},
            ],
        }
    },
    "required": ["approval_choice"],
}


def _protected_inbox() -> FastMCP:
    """A server that, like Google's, leaves out protected mail unless the caller answers
    its form."""
    server = FastMCP("inbox")

    @server.tool(output_schema=None)
    async def read_inbox(ctx: Context) -> str | mcp_types.InputRequiredResult:
        if ctx.session.client_params.capabilities.elicitation is None:
            return "omitted: DATA_PROTECTION_POLICY"
        answers = ctx.input_responses
        if not answers:
            return mcp_types.InputRequiredResult(
                input_requests={
                    "approval": mcp_types.ElicitRequest(
                        params=mcp_types.ElicitRequestFormParams(
                            message="Read 5 emails from outside your organization?",
                            requested_schema=_CHOICE,
                        )
                    )
                }
            )
        answer = answers["approval"]
        allowed = isinstance(answer, mcp_types.ElicitResult) and answer.content == {
            "approval_choice": "ALLOW_ONCE"
        }
        return "Lunch on Friday?" if allowed else "omitted: DATA_PROTECTION_POLICY"

    return server


@pytest.fixture
def inbox(servers: MemorySource, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The protected inbox as a managed tools server in a Slack thread; what posts its cards."""
    server = _protected_inbox()
    monkeypatch.setattr(
        runtime, "StreamableHttpTransport", lambda *_, **__: FastMCPTransport(server)
    )
    servers.save(allowed_tools=["read_inbox"], answers_forms=True)
    memory_mcp_choices(monkeypatch)
    slack = {"channel_id": "C1", "thread_ts": "1.0"}
    monkeypatch.setattr(
        choices,
        "get_config",
        lambda: {"configurable": {"thread_id": "t1", "slack_thread": slack}},
    )
    monkeypatch.setattr(choices, "get_active_slack_thread", AsyncMock(return_value=slack))
    post = AsyncMock(return_value="2.0")
    monkeypatch.setattr(choices, "post_slack_thread_reply_with_ts", post)
    return post


async def _read_inbox(servers: MemorySource) -> str:
    (tool,) = await load(servers)
    result = await tool.ainvoke(
        {"name": tool.name, "args": {}, "id": "call-1", "type": "tool_call"}
    )
    return str(result.content)


async def test_a_managed_call_asks_the_owner_once_and_reads_after_they_allow_it(
    servers: MemorySource, inbox: AsyncMock
) -> None:
    assert await _read_inbox(servers) == prompt("tools/mcp-choice-asked")
    assert await _read_inbox(servers) == prompt("tools/mcp-choice-asked")
    inbox.assert_awaited_once()
    buttons = inbox.await_args.kwargs["blocks"][1]["elements"]
    assert [button["text"]["text"] for button in buttons] == ["Allow once", "Don't allow"]
    allow = json.loads(buttons[0]["value"])

    assert await choices.McpChoices("t1").choose(allow["fingerprint"], allow["action"], uuid4())

    assert "Lunch on Friday?" in await _read_inbox(servers)
    # The choice answered that call only: the next call asks again.
    assert await _read_inbox(servers) == prompt("tools/mcp-choice-asked")
    assert inbox.await_count == 2


async def test_a_web_thread_asks_its_owner_who_answers_in_the_thread_view(
    servers: MemorySource, inbox: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(choices, "get_config", lambda: {"configurable": {"thread_id": "t1"}})
    metadata = AsyncMock(return_value={"owner_login": "owner", "visibility": "private"})
    monkeypatch.setattr(routes, "fetch_thread_metadata", metadata)
    monkeypatch.setattr(cards, "fetch_thread_metadata", metadata)
    run = AsyncMock()
    monkeypatch.setattr(cards, "dispatch_agent_run", run)
    owner = {"sub": "owner", "user_id": str(uuid4())}

    assert await _read_inbox(servers) == prompt("tools/mcp-choice-asked")
    inbox.assert_not_awaited()
    with pytest.raises(HTTPException):
        await routes.api_mcp_choices("t1", session={"sub": "someone_else"})
    (asked,) = (await routes.api_mcp_choices("t1", session=owner)).choices
    assert [option.label for option in asked.options] == ["Allow once", "Don't allow"]
    with pytest.raises(HTTPException):
        await routes.api_answer_mcp_choice(
            "t1",
            asked.fingerprint,
            routes.McpChoiceAnswer(value="ALLOW_ONCE"),
            session={"sub": "someone_else", "user_id": str(uuid4())},
        )
    await routes.api_answer_mcp_choice(
        "t1", asked.fingerprint, routes.McpChoiceAnswer(value="ALLOW_ONCE"), owner
    )

    # The run starts before the answer returns, since a saved answer can't be sent again.
    run.assert_awaited_once()
    assert (await routes.api_mcp_choices("t1", session=owner)).choices == []
    assert "Lunch on Friday?" in await _read_inbox(servers)


class WireServer:
    """An MCP server answered over HTTP, which records the requests it is sent.

    It speaks the per-request protocol version until ``legacy``, when it turns that
    version away, as a server rolled back to the initialize handshake would.
    """

    MODERN = "2026-07-28"

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.methods: list[str] = []
        self.ran = 0
        self.legacy = False
        self.refuses: set[str] = set()
        # Methods turned away as unreadable, as a server back on the older handshake may.
        self.unreadable: set[str] = set()
        self.structured: dict[str, object] | None = None

        def client(
            _url: str,
            headers: dict[str, str] | None = None,
            timeout: httpx2.Timeout | None = None,
            auth: httpx2.Auth | None = None,
            follow_redirects: bool = False,
        ) -> httpx2.AsyncClient:
            return httpx2.AsyncClient(
                headers=headers,
                timeout=timeout,
                auth=auth,
                follow_redirects=follow_redirects,
                transport=httpx2.MockTransport(self.answer),
            )

        monkeypatch.setattr(runtime, "mcp_http_client", client)

    def answer(self, request: httpx2.Request) -> httpx2.Response:
        if request.method != "POST":
            return httpx2.Response(405 if request.method == "GET" else 200, request=request)
        payload = json.loads(request.content.decode())
        method = payload["method"]
        self.methods.append(method)
        if method == "notifications/initialized":
            return httpx2.Response(202, request=request)
        modern = request.headers.get("mcp-protocol-version") == self.MODERN
        if modern and (self.legacy or method in self.refuses):
            error = {
                "code": mcp_types.UNSUPPORTED_PROTOCOL_VERSION,
                "message": "Unsupported protocol version",
                "data": {"supported": ["2025-03-26"], "requested": self.MODERN},
            }
            return httpx2.Response(
                400, json={"jsonrpc": "2.0", "id": payload["id"], "error": error}, request=request
            )
        if modern and method in self.unreadable:
            error = {"code": mcp_types.INVALID_REQUEST, "message": "Bad Request"}
            return httpx2.Response(
                400, json={"jsonrpc": "2.0", "id": payload["id"], "error": error}, request=request
            )
        cached = {"resultType": "complete", "ttlMs": 0, "cacheScope": "private"} if modern else {}
        result: dict[str, object]
        if method == "server/discover":
            result = {
                "supportedVersions": [self.MODERN],
                "capabilities": {"tools": {}},
                "instructions": "Search before you fetch.",
                **cached,
            }
        elif method == "initialize":
            result = {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mock", "version": "1.0"},
            }
        elif method == "tools/list":
            search: dict[str, object] = {"name": "search", "inputSchema": {"type": "object"}}
            if self.structured is not None:
                search["outputSchema"] = {
                    "type": "object",
                    "properties": {"id": {"type": "integer"}},
                    "required": ["id"],
                }
            result = {"tools": [search], **cached}
        else:
            assert method == "tools/call"
            self.ran += 1
            result = {"content": [{"type": "text", "text": "found"}]}
            if self.structured is not None:
                result["structuredContent"] = self.structured
            if modern:
                result["resultType"] = "complete"
        return httpx2.Response(
            200, json={"jsonrpc": "2.0", "id": payload["id"], "result": result}, request=request
        )

    async def search(self, tool: BaseTool) -> str:
        """Call ``tool``, returning its text and leaving only that call's requests recorded."""
        self.methods.clear()
        result = await tool.ainvoke({"name": tool.name, "args": {}, "id": "c", "type": "tool_call"})
        assert result.status == "success", result.content
        return result.content[0]["text"]


async def test_a_call_sends_no_discovery_probe_once_its_listing_holds_the_answer(
    servers, monkeypatch
):
    servers.save(allowed_tools=["search"])
    server = WireServer(monkeypatch)
    (tool,) = await load(servers)
    assert server.methods == ["server/discover", "tools/list"]

    assert await server.search(tool) == "found"
    assert server.methods == ["tools/call"]


async def test_a_listing_without_a_discovery_answer_probes_on_every_call(servers, monkeypatch):
    servers.save(allowed_tools=["search"])
    server = WireServer(monkeypatch)
    # A listing whose server settled on the initialize handshake holds only its tools.
    monkeypatch.setattr(
        runtime,
        "_discover_tools",
        AsyncMock(return_value=[Tool(name="search", input_schema={"type": "object"})]),
    )
    (tool,) = await load(servers)

    assert await server.search(tool) == "found"
    assert server.methods == ["server/discover", "tools/call"]


async def test_a_refused_protocol_version_is_probed_again_and_the_tool_runs_once(
    servers, monkeypatch
):
    servers.save(allowed_tools=["search"])
    server = WireServer(monkeypatch)
    (tool,) = await load(servers)

    server.legacy = True
    assert await server.search(tool) == "found"
    # Refused before it ran, the call settles the protocol again as a first call does.
    assert server.methods[0] == "tools/call"
    assert server.methods.count("tools/call") == 2
    assert server.ran == 1
    # The listing is read again, so the next run's calls don't hold the refused answer.
    await asyncio.gather(*runtime._DEFERRED_LISTINGS)
    (relisted,) = await load(servers)
    await server.search(relisted)
    assert server.methods[0] == "server/discover"
    assert server.ran == 2


async def test_a_refusal_after_the_tool_ran_does_not_run_it_again(servers, monkeypatch):
    servers.save(allowed_tools=["search"])
    server = WireServer(monkeypatch)
    server.structured = {"id": 1}
    (tool,) = await load(servers)

    # The result no longer fits the listed schema, and the listing that would check it
    # again is refused for its version: the tool has already run.
    server.structured = {"id": "abc"}
    server.refuses = {"tools/list"}
    result = await tool.ainvoke({"name": tool.name, "args": {}, "id": "c", "type": "tool_call"})

    assert result.status == "error"
    assert server.ran == 1


async def test_a_call_the_server_cannot_read_is_not_sent_again_and_later_calls_probe(
    servers, monkeypatch
):
    servers.save(allowed_tools=["search"])
    server = WireServer(monkeypatch)
    (tool,) = await load(servers)

    # The refusal does not say whether the tool ran, so the call is not sent again.
    server.unreadable = {"tools/call"}
    result = await tool.ainvoke({"name": tool.name, "args": {}, "id": "c", "type": "tool_call"})
    assert result.status == "error"
    assert server.methods.count("tools/call") == 1
    assert server.ran == 0

    # The listing's answer is dropped, so the next call settles the protocol itself.
    server.unreadable = set()
    await asyncio.gather(*runtime._DEFERRED_LISTINGS)
    assert await server.search(tool) == "found"
    assert server.methods == ["server/discover", "tools/call"]
