from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openswe.tools import switch_to_performance_model as switch_tool
from openswe.utils.thread_settings import ThreadSettings
from tests.support.models import TestModels


async def test_switch_persists_and_updates_the_running_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    module = importlib.import_module("openswe.tools.switch_to_performance_model")
    settings: ThreadSettings = {
        "model_id": "openai:gpt-5.4",
        "routing_models": {"performance": {"model_id": TestModels.ALT, "effort": "low"}},
    }
    monkeypatch.setattr(
        module,
        "get_config",
        lambda: {"configurable": {"thread_id": "current", "run_id": "current-run"}},
    )
    client = SimpleNamespace(threads=SimpleNamespace(update=AsyncMock()))
    monkeypatch.setattr(module, "langgraph_client", lambda: client)
    monkeypatch.setattr(module, "load_thread_settings", AsyncMock(return_value=settings))
    feedback = AsyncMock(return_value=True)
    monkeypatch.setattr(module, "create_langsmith_feedback", feedback)
    saved = AsyncMock()
    monkeypatch.setattr(module, "store_thread_settings", saved)
    result = await switch_tool(tool_call_id="switch-call")
    assert feedback.call_args.args == ("current-run", "performance_model_switch_tool")
    stored = saved.call_args.args[2]
    assert stored["model_id"] == TestModels.ALT
    assert stored["model_routing_enabled"] is False
    assert result.update["requested_model"] == stored["model_id"]
    assert result.update["requested_effort"] == stored["effort"]
    assert result.update["messages"][0].tool_call_id == "switch-call"
    client.threads.update.assert_awaited_once_with(
        thread_id="current",
        metadata={"model": TestModels.ALT, "effort": "low", "model_selection": "explicit"},
    )
