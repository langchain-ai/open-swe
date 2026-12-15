"""The tools each person can use in LangSmith: their own tool kit, built for them on every call."""

import os

from managed_deepagents import define_mcp


def platform_api_base(endpoint: str) -> str:
    """Where LangSmith's ``/v1/...`` services live: the origin on SaaS, ``<host>/api`` self-hosted."""
    base = endpoint.rstrip("/")
    if base.endswith("/api/v1"):
        return base.removesuffix("/v1")
    return base


_LANGSMITH_API = platform_api_base(
    os.environ.get("LANGSMITH_ENDPOINT", "https://api.smith.langchain.com")
)

mcp = define_mcp(
    servers={
        "langsmith": {
            "transport": "http",
            "url": f"{_LANGSMITH_API}/v1/managed-tools/kits/me/mcp",
            "auth": "langsmith",
        },
    },
)
