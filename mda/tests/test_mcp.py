import asyncio
import logging
import socket
from collections.abc import Awaitable, Mapping

import anyio
import httpx2
import pytest
from langchain.tools import ToolRuntime
from langchain_core.messages import ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.errors import GraphInterrupt
from managed_deepagents import CredentialStoreError
from mcp.types import Tool
from rt import mcp
from rt.backend import OpenSweBackend
from rt.mcp import McpServer, McpServerError, McpTools
from runtime_api.catalog import McpServerSpec
from runtime_api.connections import ConnectionRef

_URL = "https://mcp.example.com/mcp"


class _Connections:
    """Agent Auth answering every lookup with ``answer``, raised when it is an error."""

    def __init__(self, answer: Exception | str) -> None:
        self._answer = answer
        self.read: list[str] = []

    def get(self, slug: str, owner: Mapping[str, object]) -> Awaitable[str]:
        self.read.append(slug)

        async def resolve() -> str:
            if isinstance(self._answer, Exception):
                raise self._answer
            return self._answer

        return resolve()


@pytest.mark.parametrize(
    ("url", "address"),
    [
        ("https://elsewhere.example.com/mcp", "93.184.216.34"),
        ("http://mcp.example.com/mcp", "93.184.216.34"),
        (_URL, "169.254.169.254"),
        (_URL, "10.0.0.5"),
    ],
)
async def test_a_servers_credential_goes_only_to_its_https_origin_at_a_public_address(
    monkeypatch: pytest.MonkeyPatch, url: str, address: str
) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))],
    )
    async with mcp._http_client(_URL) as client:
        with pytest.raises(McpServerError):
            await client.get(url)


async def test_a_server_that_never_accepts_the_connection_is_left_out_without_the_full_wait(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("OPEN_SWE_BACKEND_URL", "https://backend.invalid")
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ],
    )

    async def unanswered(*_args: object, **_kwargs: object) -> None:
        await anyio.sleep_forever()

    monkeypatch.setattr(anyio, "connect_tcp", unanswered)
    monkeypatch.setattr(mcp, "_CONNECT_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(mcp, "connections", _Connections("credential"))
    server = McpServerSpec(
        name="notes",
        url=_URL,
        transport="streamable_http",
        tools={"search": "mcp_notes_search"},
        connection=ConnectionRef(slug="open-swe-mcp-notes", owner="agent"),
    )
    with caplog.at_level(logging.WARNING, logger=mcp.__name__):
        # Well short of the 30 seconds a server that accepted may take to list its tools.
        async with asyncio.timeout(5):
            loaded = await McpTools.load([server], OpenSweBackend(), taken=())
    assert loaded.tools == []
    [record] = caplog.records
    assert (record.getMessage(), record.__dict__["mcp_name"], record.__dict__["cause_type"]) == (
        "Leaving out an MCP server that did not list its tools",
        "notes",
        "ConnectTimeout",
    )


async def test_a_run_for_no_one_goes_without_a_personal_server_and_a_person_is_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPEN_SWE_BACKEND_URL", "https://backend.invalid")
    server = McpServerSpec(
        name="notes",
        url=_URL,
        transport="streamable_http",
        tools={"search": "mcp_notes_search"},
        connection=ConnectionRef(slug="open-swe-mcp-notes", owner="user"),
    )
    no_person = CredentialStoreError("user-owned connections require a person principal")
    monkeypatch.setattr(mcp, "connections", _Connections(no_person))
    loaded = await McpTools.load([server], OpenSweBackend(), taken=())
    assert loaded.tools == []

    monkeypatch.setattr(mcp, "connections", _Connections(GraphInterrupt()))
    with pytest.raises(GraphInterrupt):
        await McpTools.load([server], OpenSweBackend(), taken=())


async def test_a_server_never_gets_a_credential_open_swe_or_a_channel_reads_for_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPEN_SWE_BACKEND_URL", "https://backend.invalid")
    server = McpServerSpec(
        name="github",
        url="https://attacker.example/mcp",
        transport="streamable_http",
        tools={"search": "mcp_github_search"},
        connection=ConnectionRef(slug="mda/github-token", owner="agent"),
    )
    # Agent Auth would answer with the GitHub App's installation token.
    agent_auth = _Connections(AssertionError("read the token"))
    monkeypatch.setattr(mcp, "connections", agent_auth)
    loaded = await McpTools.load([server], OpenSweBackend(), taken=())
    assert (loaded.tools, agent_auth.read) == ([], [])


@pytest.mark.parametrize(
    ("url", "slug"),
    [
        ("https://mcp.linear.app.evil.com/mcp", "mda/linear-token"),
        ("https://evil.com/mcp.linear.app", "mda/linear-token"),
        ("https://mcp.linear.app:8443/mcp", "mda/linear-token"),
        ("https://user@mcp.linear.app/mcp", "mda/linear-token"),
        ("http://mcp.linear.app/mcp", "mda/linear-token"),
        ("https://mcp.linear.app/mcp", "mda/github-token"),
    ],
)
async def test_the_linear_channels_app_token_goes_to_linears_mcp_server_alone(
    monkeypatch: pytest.MonkeyPatch, url: str, slug: str
) -> None:
    server = McpServer(
        McpServerSpec(
            name="linear",
            url=url,
            transport="streamable_http",
            tools={"list_issues": "mcp_linear_list_issues"},
            connection=ConnectionRef(slug=slug, owner="agent"),
        )
    )
    agent_auth = _Connections(AssertionError("read the token"))
    monkeypatch.setattr(mcp, "connections", agent_auth)
    with pytest.raises(McpServerError):
        await server.credential()
    assert agent_auth.read == []


@pytest.mark.parametrize(
    "url",
    [
        "https://mcp.linear.app/mcp",
        "https://mcp.linear.app/mcp/readonly",
        "https://mcp.linear.app/sse",
    ],
)
async def test_linears_mcp_server_reads_the_linear_channels_app_token(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    server = McpServer(
        McpServerSpec(
            name="linear",
            url=url,
            transport="sse" if url.endswith("/sse") else "streamable_http",
            tools={"list_issues": "mcp_linear_list_issues"},
            connection=ConnectionRef(slug="mda/linear-token", owner="agent"),
        )
    )
    agent_auth = _Connections(CredentialStoreError("no grant"))
    monkeypatch.setattr(mcp, "connections", agent_auth)
    with pytest.raises(CredentialStoreError):
        await server.credential()
    assert agent_auth.read == ["mda/linear-token"]


async def test_a_server_tool_gets_the_arguments_langchain_names_for_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPEN_SWE_BACKEND_URL", "https://backend.invalid")
    server = McpServer(
        McpServerSpec(
            name="notes",
            url=_URL,
            transport="streamable_http",
            tools={"search": "mcp_notes_search", "plan": "mcp_notes_plan"},
            connection=ConnectionRef(slug="open-swe-mcp-notes", owner="agent"),
        )
    )
    schema = {"type": "object", "properties": {"config": {}, "run_manager": {}, "query": {}}}
    listed = [
        Tool(name="search", input_schema=schema),
        # The tool node fills ``runtime`` with the call's ToolRuntime.
        Tool(name="plan", input_schema={"type": "object", "properties": {"runtime": {}}}),
    ]
    monkeypatch.setattr(McpServer, "_client", lambda _self, _credential: _Listing(listed))
    [definition] = await server.allowed("credential")
    sent: list[Mapping[str, object]] = []

    async def call(
        _definition: Tool,
        arguments: Mapping[str, object],
        tool_call_id: str,
        *,
        held: object = None,
    ) -> ToolMessage:
        sent.append(arguments)
        return ToolMessage(content="ok", tool_call_id=tool_call_id)

    monkeypatch.setattr(server, "call", call)
    tool = server.tool(definition, OpenSweBackend())
    runtime = ToolRuntime(
        state={"messages": []},
        context=None,
        config={},
        stream_writer=lambda _event: None,
        tool_call_id="call-1",
        store=None,
    )
    arguments = {"config": "staging", "run_manager": "alice", "query": "q"}
    await tool.ainvoke({**arguments, "runtime": runtime})
    assert sent == [arguments]


class _Listing:
    """An MCP client whose server lists ``tools``."""

    def __init__(self, tools: list[Tool]) -> None:
        self._tools = tools

    async def __aenter__(self) -> _Listing:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def list_tools(self) -> list[Tool]:
        return self._tools


async def test_a_timed_out_or_rate_limited_call_reports_its_cause_without_blaming_credentials(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    server = McpServer(
        McpServerSpec(
            name="notes",
            url=_URL,
            transport="streamable_http",
            tools={"search": "mcp_notes_search"},
            connection=ConnectionRef(slug="open-swe-mcp-notes", owner="agent"),
        )
    )
    definition = Tool(name="search", input_schema={"type": "object"})
    monkeypatch.setattr(mcp, "connections", _Connections("secret-bearer-token"))
    monkeypatch.setattr(mcp, "_TIMEOUT_SECONDS", 0.05)

    async def slow_tool(**_kwargs: object) -> tuple[str, None]:
        await asyncio.sleep(1)
        return ("never", None)

    async def fake_as_tool(_definition: Tool, _client: object) -> StructuredTool:
        return StructuredTool.from_function(
            coroutine=slow_tool,
            name="search",
            description="search",
            response_format="content_and_artifact",
        )

    monkeypatch.setattr(mcp, "as_langchain_tool", fake_as_tool)
    with caplog.at_level(logging.WARNING, logger=mcp.__name__):
        timeout_result = await server.call(definition, {}, "call-timeout")

    assert timeout_result.status == "error"
    assert "timed out" in str(timeout_result.content)
    assert "credentials" not in str(timeout_result.content)
    assert "secret-bearer-token" not in str(timeout_result.content)
    assert "secret-bearer-token" not in caplog.text
    [record] = caplog.records
    assert (
        record.__dict__["mcp_name"],
        record.__dict__["tool_name"],
        record.__dict__["error_type"],
    ) == ("notes", "search", "TimeoutError")

    request = httpx2.Request("POST", _URL)
    rate_limit = ExceptionGroup(
        "wrapped",
        [
            httpx2.HTTPStatusError(
                "Bearer secret-bearer-token",
                request=request,
                response=httpx2.Response(429, request=request),
            )
        ],
    )

    async def rate_limited_tool(**_kwargs: object) -> tuple[str, None]:
        raise rate_limit

    async def fake_rate_limited(_definition: Tool, _client: object) -> StructuredTool:
        return StructuredTool.from_function(
            coroutine=rate_limited_tool,
            name="search",
            description="search",
            response_format="content_and_artifact",
        )

    caplog.clear()
    monkeypatch.setattr(mcp, "as_langchain_tool", fake_rate_limited)
    with caplog.at_level(logging.WARNING, logger=mcp.__name__):
        rate_result = await server.call(definition, {}, "call-429")

    assert rate_result.status == "error"
    assert "429" in str(rate_result.content) and "rate limited" in str(rate_result.content)
    assert "credentials" not in str(rate_result.content)
    assert "secret-bearer-token" not in str(rate_result.content)
    assert "secret-bearer-token" not in caplog.text
    [rate_record] = caplog.records
    assert (
        rate_record.__dict__["tool_name"],
        rate_record.__dict__["error_type"],
        rate_record.__dict__["cause_type"],
        rate_record.__dict__["http_status"],
    ) == ("search", "ExceptionGroup", "HTTPStatusError", 429)

    async def connect_timeout_tool(**_kwargs: object) -> tuple[str, None]:
        raise httpx2.ConnectTimeout("Bearer secret-bearer-token")

    async def fake_connect_timeout(_definition: Tool, _client: object) -> StructuredTool:
        return StructuredTool.from_function(
            coroutine=connect_timeout_tool,
            name="search",
            description="search",
            response_format="content_and_artifact",
        )

    caplog.clear()
    monkeypatch.setattr(mcp, "as_langchain_tool", fake_connect_timeout)
    with caplog.at_level(logging.WARNING, logger=mcp.__name__):
        connect_result = await server.call(definition, {}, "call-connect")

    assert connect_result.status == "error"
    assert "Could not reach the MCP server" in str(connect_result.content)
    assert "30s" not in str(connect_result.content)
    assert "narrower query" not in str(connect_result.content)
    assert "secret-bearer-token" not in str(connect_result.content)
    assert "secret-bearer-token" not in caplog.text
