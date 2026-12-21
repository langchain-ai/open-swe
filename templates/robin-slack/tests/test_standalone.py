import shutil
from collections import OrderedDict
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import agent
import pytest
from deepagents.backends import StateBackend
from deepagents.backends.protocol import ExecuteResponse
from langchain_core.messages import AIMessage, SystemMessage, ToolCall, ToolMessage
from langgraph.store.memory import InMemoryStore
from langgraph_sdk.runtime import _ExecutionRuntime
from managed_deepagents import _sandbox_proxy as mda_sandbox_proxy
from managed_deepagents import runtime as mda_runtime
from managed_deepagents.runtime import (
    DEFAULT_DELETE_AFTER_STOP_SECONDS,
    ManagedRunConfig,
    compile_managed_agent_async,
)
from rt.backend import BackendCallError, OpenSweBackend
from runtime_api.endpoint import API_PREFIX
from runtime_api.loop import (
    RUN_ENDED,
    RUN_STARTED,
    SANDBOX_UNREACHABLE,
    RunEnded,
    RunStarted,
    SandboxGone,
)
from runtime_api.reports import REPORTS, Reports, ReportsTaken, item
from standalone.backend import StandaloneBackend

from tests.conftest import REPLIES, REQUESTS

_OFFERED = [
    "ls",
    "read_file",
    "write_file",
    "edit_file",
    "delete",
    "glob",
    "grep",
    "execute",
    "create_schedule",
    "list_schedules",
    "update_schedule",
    "delete_schedule",
]
# What only Robin's hosted deployment offers.
_HOSTED = ["/my-skills/", "/organization-skills/", "slack_reply", "open_pull_request", "browser"]


def test_the_prompt_starts_with_the_agent_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_NAME", "Jarvis")

    prompt = StandaloneBackend.from_files()._system_prompt

    assert prompt.startswith("You are Jarvis, your team's agent in Slack.\nYou work in a sandbox")
    assert "Robin" not in prompt


@pytest.mark.parametrize(
    ("model_id", "want_model_id", "want_reasoning_effort"),
    [
        pytest.param(None, "anthropic:claude-opus-5-5", None, id="not_set"),
        pytest.param("  ", "anthropic:claude-opus-5-5", None, id="blank"),
        pytest.param("openai:gpt-6.2-sol", "openai:gpt-6.2-sol", None, id="openai"),
        pytest.param(
            "fireworks:accounts/fireworks/models/kimi-k3p1-pro",
            "fireworks:accounts/fireworks/models/kimi-k3p1-pro",
            None,
            id="model_without_medium_effort",
        ),
        pytest.param(
            "langsmith:moonshotai/Kimi-K3",
            "langsmith:moonshotai/Kimi-K3",
            None,
            id="langsmith_hosted",
        ),
        pytest.param("xai:not-in-catalog", "xai:not-in-catalog", None, id="not_in_catalog"),
    ],
)
def test_every_run_calls_the_model_model_id_names(
    monkeypatch: pytest.MonkeyPatch,
    model_id: str | None,
    want_model_id: str,
    want_reasoning_effort: str | None,
) -> None:
    if model_id is None:
        monkeypatch.delenv("MODEL_ID", raising=False)
    else:
        monkeypatch.setenv("MODEL_ID", model_id)

    models = StandaloneBackend("prompt").models

    assert models.model.model_id == want_model_id
    assert models.subagent_model.model_id == want_model_id
    assert models.model.kwargs.get("reasoning_effort") == want_reasoning_effort


@pytest.fixture
def sandbox(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    monkeypatch.setattr(mda_runtime._CachedDefinitions, "_built", OrderedDict())
    monkeypatch.setattr(mda_runtime._CachedGraphs, "_built", OrderedDict())
    fake = MagicMock(spec=StateBackend)
    fake.id = "sandbox-thread-1"
    fake.aexecute = AsyncMock(return_value=ExecuteResponse(output="hello\n", exit_code=0))
    monkeypatch.setattr(mda_runtime, "_claim_managed_sandbox", lambda *args: fake.id)
    monkeypatch.setattr(mda_runtime, "_resolve_managed_sandbox", lambda *args: fake)
    peek = mda_runtime._peek_managed_host_name
    monkeypatch.setattr(mda_runtime, "_peek_managed_host_name", lambda key: peek(key) or fake.id)
    monkeypatch.setattr(mda_sandbox_proxy, "patch_sandbox_proxy_config", lambda *args: None)
    monkeypatch.setattr(
        mda_sandbox_proxy, "resolve_sandbox_proxy_config", AsyncMock(return_value={"rules": []})
    )
    return fake


@pytest.fixture
def context_root(tmp_path: Path) -> Path:
    """What `mda build` seeds for a local run: the deployment's skills, as ``/skills/``."""
    shutil.copytree(Path(agent.__file__).parent / "skills", tmp_path / "skills")
    return tmp_path


async def _turn(
    store: InMemoryStore,
    context_root: Path,
    text: str,
    *,
    context: dict[str, object] | None = None,
    run_id: str = "run-1",
) -> None:
    config: ManagedRunConfig = {
        "configurable": {
            "thread_id": "thread-1",
            "run_id": run_id,
            "langgraph_auth_user": {
                "mda_source_provider": "slack",
                "mda_source_thread_id": "C1:1",
            },
        }
    }
    graph = await compile_managed_agent_async(
        agent.agent,
        config,
        context_root=str(context_root),
        has_skills=True,
        runtime=_ExecutionRuntime(
            access_context="threads.create_run", store=store, context=context or {}
        ),
        report_telemetry=False,
    )
    await graph.ainvoke(
        {"messages": [("user", text)]},
        config,
        context=context,  # ty: ignore[invalid-argument-type]
    )


@pytest.mark.parametrize(
    "context",
    [
        pytest.param({}, id="empty context"),
        pytest.param(None, id="no context"),
    ],
)
async def test_a_slack_turn_runs_robins_graph_with_no_robin_backend(
    sandbox: MagicMock, context_root: Path, context: dict[str, object] | None
) -> None:
    REPLIES.extend(
        [
            AIMessage(
                "",
                tool_calls=[ToolCall(name="execute", args={"command": "echo hello"}, id="c1")],
            ),
            AIMessage("It printed hello."),
        ]
    )
    store = InMemoryStore()
    await _turn(store, context_root, "Run echo hello", context=context, run_id="run-1")
    commands = [str(call.args[0]) for call in sandbox.aexecute.await_args_list]
    assert any("echo hello" in command for command in commands)
    answered = REQUESTS[1][0][-1]
    assert isinstance(answered, ToolMessage)
    assert "hello" in answered.text
    # A later turn on the same thread runs again, in the same sandbox.
    await _turn(store, context_root, "Thanks", context=context, run_id="run-2")
    assert len(REQUESTS) == 3
    assert REQUESTS[-1][0][-1].text == "Thanks"


async def test_the_model_is_offered_only_what_its_prompt_describes(
    sandbox: MagicMock, context_root: Path
) -> None:
    REPLIES.extend(
        [
            AIMessage(
                "",
                tool_calls=[
                    ToolCall(
                        name="read_file",
                        args={"file_path": "/skills/share-a-patch/SKILL.md"},
                        id="c1",
                    )
                ],
            ),
            AIMessage("Read it."),
        ]
    )
    await _turn(InMemoryStore(), context_root, "hi")
    messages, tools = REQUESTS[0]
    assert sorted(tools) == sorted(_OFFERED)
    system = next(message.text for message in messages if isinstance(message, SystemMessage))
    assert "- **share-a-patch**:" in system
    for hosted in _HOSTED:
        assert hosted not in system
    read = REQUESTS[1][0][-1]
    assert isinstance(read, ToolMessage)
    assert "git apply" in read.text


async def test_a_call_only_robins_backend_answers_fails() -> None:
    backend = OpenSweBackend.in_process()
    assert isinstance(backend, StandaloneBackend)
    with pytest.raises(BackendCallError, match="needs Robin's backend"):
        await backend.post(f"{API_PREFIX}operation", {}, timeout=1.0, delivery="once")
    batch = Reports(
        items=[
            item(RUN_STARTED, RunStarted(run_id="r"), key="k1", trace={}),
            item(SANDBOX_UNREACHABLE, SandboxGone(run_id="r"), key="k2", trace={}),
            item(RUN_ENDED, RunEnded(run_id="r"), key="k3", trace={}),
        ]
    )
    answer = ReportsTaken.model_validate(
        await backend.post(
            f"{API_PREFIX}{REPORTS.name}",
            batch.model_dump(mode="json"),
            timeout=1.0,
            delivery="once",
        )
    )
    # Only the run's start is taken: telling the person their sandbox is gone needs Robin.
    assert len(answer.replies) == 1
    assert answer.refused == "sandbox_unreachable needs Robin's backend"


def test_each_thread_gets_a_sandbox_that_expires_and_comes_back() -> None:
    backend = OpenSweBackend.in_process()
    assert isinstance(backend, StandaloneBackend)
    spec = backend.catalog("agent").sandbox
    assert spec is not None
    assert spec.recreate_if_missing
    assert spec.create is not None
    assert 0 < spec.create.delete_after_stop_seconds <= DEFAULT_DELETE_AFTER_STOP_SECONDS
