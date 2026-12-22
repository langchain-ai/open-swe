import pytest
from tools.mcp import tool_kit_servers, tool_kit_url

KIT_ID = "0193f6a2-7c1e-7000-8000-000000000001"


@pytest.mark.parametrize(
    ("endpoint", "kit_id", "want"),
    [
        pytest.param(
            "https://api.smith.langchain.com",
            KIT_ID,
            f"https://api.smith.langchain.com/v1/managed-tools/kits/{KIT_ID}/mcp?mode=search",
            id="saas",
        ),
        pytest.param(
            "https://api.smith.langchain.com/",
            KIT_ID,
            f"https://api.smith.langchain.com/v1/managed-tools/kits/{KIT_ID}/mcp?mode=search",
            id="saas slash",
        ),
        pytest.param(
            "https://smith.example/api/v1",
            KIT_ID,
            f"https://smith.example/api/v1/managed-tools/kits/{KIT_ID}/mcp?mode=search",
            id="self-hosted",
        ),
        pytest.param(
            "https://smith.example/api/v1/",
            KIT_ID,
            f"https://smith.example/api/v1/managed-tools/kits/{KIT_ID}/mcp?mode=search",
            id="self-hosted slash",
        ),
    ],
)
def test_the_tool_kit_url_hangs_off_the_platform_api_base(
    endpoint: str, kit_id: str, want: str
) -> None:
    assert tool_kit_url(endpoint, kit_id) == want


@pytest.mark.parametrize(
    ("kit_id", "want"),
    [
        pytest.param(
            KIT_ID,
            [f"https://api.smith.langchain.com/v1/managed-tools/kits/{KIT_ID}/mcp?mode=search"],
            id="kit made",
        ),
        pytest.param("", [], id="no kit yet"),
    ],
)
def test_the_agent_gets_langsmith_tools_only_from_its_own_kit(kit_id: str, want: list[str]) -> None:
    servers = tool_kit_servers("https://api.smith.langchain.com", kit_id)
    assert [server["url"] for server in servers.values()] == want
