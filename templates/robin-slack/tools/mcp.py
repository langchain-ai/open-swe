"""The tools each run can use in LangSmith: the agent's tool kit, used as the person who asked."""

import os

from managed_deepagents import HttpMcpServerConfig, SseMcpServerConfig, define_mcp


def platform_api_base(endpoint: str) -> str:
    """Where LangSmith's ``/v1/...`` services live: the origin on SaaS, ``<host>/api`` self-hosted."""
    base = endpoint.rstrip("/")
    if base.endswith("/api/v1"):
        return base.removesuffix("/v1")
    return base


def tool_kit_url(endpoint: str, kit_id: str) -> str:
    """The MCP URL of the tool kit ``kit_id``, in search mode."""
    return f"{platform_api_base(endpoint)}/v1/managed-tools/kits/{kit_id}/mcp?mode=search"


def tool_kit_servers(
    endpoint: str, kit_id: str
) -> dict[str, HttpMcpServerConfig | SseMcpServerConfig]:
    """The tool kit ``kit_id`` names, as an MCP server; none when it is empty."""
    if not kit_id:
        return {}
    return {
        "langsmith": {
            "transport": "http",
            "url": tool_kit_url(endpoint, kit_id),
            "auth": "langsmith",
        },
    }


mcp = define_mcp(
    servers=tool_kit_servers(
        os.environ.get("LANGSMITH_ENDPOINT", "https://api.smith.langchain.com"),
        os.environ.get("TOOL_KIT_ID", ""),
    ),
)
