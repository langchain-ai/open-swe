import pytest
from tools.mcp import platform_api_base


@pytest.mark.parametrize(
    ("endpoint", "want"),
    [
        pytest.param(
            "https://api.smith.langchain.com", "https://api.smith.langchain.com", id="saas"
        ),
        pytest.param(
            "https://api.smith.langchain.com/", "https://api.smith.langchain.com", id="saas slash"
        ),
        pytest.param("https://smith.example/api/v1", "https://smith.example/api", id="self-hosted"),
        pytest.param(
            "https://smith.example/api/v1/", "https://smith.example/api", id="self-hosted slash"
        ),
    ],
)
def test_the_tool_kit_url_hangs_off_the_platform_api_base(endpoint: str, want: str) -> None:
    assert platform_api_base(endpoint) == want
