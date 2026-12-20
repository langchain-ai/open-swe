import pytest
from standalone.agent_name import DEFAULT_AGENT_NAME, agent_name


@pytest.mark.parametrize(
    ("value", "want"),
    [
        pytest.param("Jarvis", "Jarvis", id="given name"),
        pytest.param("  Jarvis  ", "Jarvis", id="spaces around"),
        pytest.param(None, DEFAULT_AGENT_NAME, id="not set"),
        pytest.param("", DEFAULT_AGENT_NAME, id="empty"),
        pytest.param("   ", DEFAULT_AGENT_NAME, id="only spaces"),
    ],
)
def test_the_agent_name_comes_from_agent_name(
    monkeypatch: pytest.MonkeyPatch, value: str | None, want: str
) -> None:
    if value is None:
        monkeypatch.delenv("AGENT_NAME", raising=False)
    else:
        monkeypatch.setenv("AGENT_NAME", value)

    assert agent_name() == want
