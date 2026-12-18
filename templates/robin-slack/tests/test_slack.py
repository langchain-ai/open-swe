import pytest
from channels.slack import DEFAULT_SLACK_APP_NAME, slack_app_name


@pytest.mark.parametrize(
    ("agent_name", "want"),
    [
        pytest.param("Jarvis", "Jarvis", id="given name"),
        pytest.param("  Jarvis  ", "Jarvis", id="spaces around"),
        pytest.param("", DEFAULT_SLACK_APP_NAME, id="not set"),
        pytest.param("   ", DEFAULT_SLACK_APP_NAME, id="only spaces"),
        pytest.param("a" * 40, "a" * 35, id="longer than Slack allows"),
        pytest.param("a" * 34 + " bcd", "a" * 34, id="cut at a space"),
    ],
)
def test_the_slack_app_takes_the_agent_name(agent_name: str, want: str) -> None:
    assert slack_app_name(agent_name) == want
