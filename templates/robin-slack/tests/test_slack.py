import pytest
from channels.slack import slack_app_name


@pytest.mark.parametrize(
    ("agent_name", "want"),
    [
        pytest.param("Jarvis", "Jarvis", id="given name"),
        pytest.param("a" * 40, "a" * 35, id="longer than Slack allows"),
        pytest.param("a" * 34 + " bcd", "a" * 34, id="cut at a space"),
    ],
)
def test_the_slack_app_takes_the_agent_name(agent_name: str, want: str) -> None:
    assert slack_app_name(agent_name) == want
