import asyncio
import json
import logging
import time
import uuid
from collections.abc import Generator, Mapping, Sequence
from typing import Literal

import jwt
import pytest
from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from pydantic import JsonValue
from runtime_api.catalog import ModelSpec, RunModels
from runtime_api.operations import OPERATION, OperationResult, RunOperation
from runtime_api.sandbox_setup import GitIdentity
from starlette.types import Message, Receive, Scope, Send

from openswe.agent_api import server
from openswe.agent_api.agent import AgentKind
from openswe.agent_api.run_calls import TokenRun
from openswe.agent_api.run_kinds import RunKind
from openswe.agent_api.run_sandbox import RunSandbox
from openswe.agent_api.run_state import as_messages
from openswe.agent_api.server import RunTokenMiddleware
from openswe.agent_api.tokens import (
    RemoteRun,
    RunSettings,
    RuntimeTokenError,
    WorkerGrant,
    sign_runtime_token,
    sign_worker_grant,
    verify_runtime_token,
    verify_worker_grant,
)
from openswe.input_messages import human_input
from openswe.run_auth import RunAuth, RunPerson
from openswe.run_config import RunConfig
from openswe.sandboxes.managed import ManagedSandbox
from openswe.sandboxes.providers.langsmith import LangSmithCreateOptions
from openswe.sandboxes.tool_runtime import ToolSurface
from tests.support.models import TestModels

# The thread's sandbox, as the backend plans it for every run.
_MANAGED = ManagedSandbox(create=LangSmithCreateOptions.resolve())

RUN = RemoteRun(
    thread_id="thread-1",
    assistant_id="reviewer",
    configurable={"repo": {"owner": "acme", "name": "widgets"}, "pr_number": 7},
    expires_at=int(time.time()) + 3600,
)


def _said(text: str, message_id: str | None = None) -> HumanMessage:
    """What a person wrote, as the backend builds it."""
    [message] = as_messages(
        [human_input(text, {"sender_id": "github:alice", "surface": "web", "kind": "human"})]
    )
    assert isinstance(message, HumanMessage)
    message.id = message_id or message.id
    return message


class _NeverPlanned(AgentKind):
    """The coding agent, whose calls after its start never work its plan out again."""

    async def catalog(self, config: RunnableConfig, surface: ToolSurface) -> None:
        raise AssertionError("Only starting a run plans it")


class _Offering(RunKind):
    """A graph whose runs' operations reach ``tools``, put to ``shell_guards`` first."""

    assistant_id = "agent"

    def __init__(self, *tools: BaseTool, shell_guards: Sequence[AgentMiddleware] = ()) -> None:
        self._tools = {tool.name: tool for tool in tools}
        self.shell_guards = tuple(shell_guards)

    async def tool(self, config: RunnableConfig, name: str) -> BaseTool | None:  # noqa: ARG002
        return self._tools.get(name)

    async def operate(self, request: RunOperation, run: RemoteRun = RUN) -> OperationResult:
        """``request`` as ``run`` calls it, with its catalog's grant."""
        granted = request.model_copy(update={"grant": run.grant(request.name)})
        return OperationResult.model_validate(
            await TokenRun.answer(self, run, OPERATION.name, granted.model_dump(mode="json"))
        )


def _asgi_receive(body: bytes) -> Receive:
    """Like an ASGI server: the body once, then nothing until the client disconnects."""
    messages: asyncio.Queue[Message] = asyncio.Queue()
    messages.put_nowait({"type": "http.request", "body": body, "more_body": False})
    return messages.get


@pytest.fixture(autouse=True)
def token_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "REMOTE_RUNTIME_TOKEN_SECRET",
        "current-signing-key-0123456789abcdef,previous-signing-key-0123456789abcdef",
    )


@pytest.mark.parametrize("fails", [False, True])
async def test_backend_operation_traces_keep_runtime_events_and_errors(fails: bool) -> None:
    from langchain_core.tracers.run_collector import RunCollectorCallbackHandler
    from langgraph.config import get_config, get_stream_writer
    from langgraph.runtime import Runtime

    from openswe.agent_api.runs import in_graph_context

    collector = RunCollectorCallbackHandler()
    events: list[object] = []

    async def operation(runtime: Runtime) -> str:
        assert runtime is not None
        assert get_config()["configurable"]["thread_id"] == "thread-1"
        assert get_config()["metadata"]["run_id"] == "run-1"
        get_stream_writer()({"status": "observed"})
        if fails:
            raise ValueError("hook failed")
        return "result"

    pending = in_graph_context(
        {
            "callbacks": [collector],
            "configurable": {"thread_id": "thread-1"},
            "metadata": {"run_id": "run-1"},
            "run_name": "after_model",
        },
        operation,
        events=events,
    )
    if fails:
        with pytest.raises(ValueError, match="hook failed"):
            await pending
    else:
        assert await pending == "result"
        assert events == [{"status": "observed"}]

    [root] = collector.traced_runs
    assert root.name == "after_model"
    assert root.extra["metadata"]["backend_operation"] == "after_model"
    assert root.extra["metadata"]["run_id"] == "run-1"
    [node] = root.child_runs
    assert node.name == "after_model"
    assert bool(root.error) is fails
    assert bool(node.error) is fails


async def test_each_backend_operation_compiles_its_graph_once_and_runs_its_own_work() -> None:
    """Calls of one name share its compiled graph, each running its own work and
    answering with its own result and events, however they interleave or nest."""
    from langgraph.config import get_stream_writer
    from langgraph.runtime import Runtime

    from openswe.agent_api import runs
    from openswe.agent_api.runs import in_graph_context

    runs._graph.cache_clear()

    async def call(n: int) -> tuple[int, list[object]]:
        events: list[object] = []

        async def work(_runtime: Runtime) -> int:
            await asyncio.sleep(0)
            get_stream_writer()({"call": n})
            if n == 0:
                # The same name, nested inside one of its own calls.
                await in_graph_context({"run_name": "files.read"}, lambda _r: asyncio.sleep(0))
            return n

        answered = await in_graph_context({"run_name": "files.read"}, work, events=events)
        return answered, events

    answers = await asyncio.gather(*(call(n) for n in range(5)))

    assert answers == [(n, [{"call": n}]) for n in range(5)]
    assert runs._graph.cache_info().currsize == 1


def test_a_tools_parameters_are_worked_out_once_while_it_lives() -> None:
    import gc

    from langchain_core.tools import tool

    from openswe.sandboxes import tool_runtime
    from openswe.sandboxes.tool_runtime import tool_parameters

    @tool
    def lookup(query: str, limit: int = 5) -> str:
        """Look it up."""
        return query

    parameters = tool_parameters(lookup)

    assert parameters["required"] == ["query"]
    assert tool_parameters(lookup) is parameters
    assert id(lookup) in tool_runtime._parameters_of
    key = id(lookup)
    del lookup
    gc.collect()
    assert key not in tool_runtime._parameters_of


@pytest.mark.usefixtures("registry_db")
async def test_an_agent_turn_is_prepared_from_its_token_and_its_start_recorded_off_its_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preparing a turn plans nothing, reaches no sandbox MDA keeps and records nothing:
    what the turn's start records waits for its ``run_started`` report."""
    from unittest.mock import AsyncMock, MagicMock

    from langchain_core.messages import messages_to_dict

    from openswe import server
    from openswe.agent_api import agent, run_calls, run_sandbox
    from openswe.agent_api.tokens import AgentTurnSettings, RunSettings
    from openswe.prompt import SystemPrompt

    def never_reached(thread_id: str) -> object:
        raise AssertionError("Preparing a turn never reaches the sandbox MDA keeps")

    bound = AsyncMock()
    updated = AsyncMock()
    usage = AsyncMock()
    prompts: list[dict[str, object]] = []
    monkeypatch.setattr(run_sandbox, "bind_mda_sandbox", bound)
    # Binding the sandbox found its execution image stale.
    monkeypatch.setattr(run_calls, "take_stale_boot", lambda thread_id: object())
    monkeypatch.setattr(run_calls, "StaleExecutionReporter", MagicMock(report=AsyncMock()))
    monkeypatch.setattr(agent, "load_thread_settings", AsyncMock(return_value={}))
    monkeypatch.setattr(server, "get_or_create_sandbox_backend_proxy", never_reached)
    monkeypatch.setattr(server, "get_sandbox_metadata", AsyncMock(return_value={}))
    monkeypatch.setattr(server.THREADS, "update", updated)
    monkeypatch.setattr(server, "record_agent_invocation_usage", usage)
    monkeypatch.setattr(server, "resolve_github_token", AsyncMock(return_value=("token", None)))
    monkeypatch.setattr(server, "schedule_thread_title_generation", lambda **kwargs: None)

    def render(**kwargs: object) -> SystemPrompt:
        prompts.append(kwargs)
        return SystemPrompt(shared="You code.", thread="")

    monkeypatch.setattr(server, "construct_system_prompt", render)
    for name in (
        "resolve_triggering_user_identity",
        "_resolve_prompt_default_repo",
    ):
        monkeypatch.setattr(server, name, AsyncMock(return_value=None))
    parts = _NeverPlanned()
    turn = AgentTurnSettings(title_model_id="openai:gpt-6-luna")
    run = RUN.model_copy(
        update={
            "assistant_id": "agent",
            "configurable": {"source": "dashboard", "invocation_id": "invocation-1"},
            "settings": RunSettings(model_id="openai:gpt-6.1-sol", effort="high", agent=turn),
            "grant_id": "grant-1",
        }
    )
    asked = messages_to_dict([_said("Fix the login", "human-1")])

    prepared = await TokenRun.answer(
        parts,
        run,
        "prepare",
        {
            "run_id": "run-1",
            "messages": asked,
            "in_sandbox": True,
            "sandbox_id": "sandbox-1",
        },
    )

    assert isinstance(prepared, dict) and isinstance(update := prepared["update"], dict)
    assert update["work_dir"] == "/workspace"
    assert update["selected_model_id"] == "openai:gpt-6.1-sol"
    assert len(prompts) == 1
    bound.assert_awaited_once_with("thread-1", "sandbox-1", open_error=None)
    updated.assert_not_awaited()
    usage.assert_not_awaited()

    await TokenRun.answer(
        parts,
        run,
        "run_started",
        {
            "run_id": "run-1",
            "humans": asked,
            "model_id": "openai:gpt-6.1-sol",
            "effort": "high",
            "model_route": "default",
            "sender": prepared["sender"],
        },
    )

    [metadata] = [
        call.kwargs["metadata"] if "metadata" in call.kwargs else call.args[1]
        for call in updated.await_args_list
    ]
    assert metadata["model"] == "openai:gpt-6.1-sol"
    assert metadata["model_route"] == "default"
    assert usage.await_args.kwargs["model_id"] == "openai:gpt-6.1-sol"
    assert usage.await_args.kwargs["invocation_id"] == "invocation-1"

    # An earlier run's start, sent by this one from the thread's checkpoint, is recorded
    # as its own sender's, and leaves this run's model on the thread.
    await TokenRun.answer(
        parts,
        run,
        "run_started",
        {
            "run_id": "run-0",
            "humans": asked,
            "invocation_id": "invocation-0",
            "model_id": "openai:gpt-6-luna",
            "sender": {"github_login": "earlier-sender", "source": "slack"},
        },
    )

    assert usage.await_args.kwargs["invocation_id"] == "invocation-0"
    assert usage.await_args.kwargs["github_login"] == "earlier-sender"
    assert usage.await_args.kwargs["source"] == "slack"
    assert updated.await_count == 1


async def test_a_run_still_opening_its_sandbox_prepares_without_it_and_binds_it_afterwards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that reports its sandbox behind its preparation is prepared with the thread bound
    to none and no sandbox reached; reporting the sandbox binds the thread and writes the files
    a Slack message brought there. A thread left with no sandbox is answered why, and the
    person told only once a call needs it."""
    from unittest.mock import AsyncMock, MagicMock

    from langchain_core.messages import messages_to_dict

    from openswe import server
    from openswe.agent_api import agent, run_calls, run_sandbox
    from openswe.agent_api.tokens import AgentTurnSettings, RunSettings
    from openswe.prompt import SystemPrompt
    from openswe.sandboxes.errors import SandboxUnreachableError

    def never_reached(thread_id: str) -> object:
        raise AssertionError("Preparing a turn never reaches a sandbox MDA is still opening")

    bound = AsyncMock()
    stale = MagicMock(report=AsyncMock())
    told = AsyncMock()
    pending = {"slack_files_pending": [{"url": "https://files.invalid/a", "path": "/tmp/a"}]}
    sandbox = MagicMock(ready=AsyncMock(return_value="sandbox-backend"))
    written = AsyncMock()
    monkeypatch.setattr(run_sandbox, "bind_mda_sandbox", bound)
    monkeypatch.setattr(run_sandbox, "post_sandbox_unreachable_notification", told)
    monkeypatch.setattr(run_sandbox, "get_sandbox_metadata", AsyncMock(return_value=pending))
    monkeypatch.setattr(
        run_sandbox, "get_or_create_sandbox_backend_proxy", lambda thread_id: sandbox
    )
    monkeypatch.setattr(run_sandbox, "upload_files", written)
    monkeypatch.setattr(run_calls, "StaleExecutionReporter", stale)
    monkeypatch.setattr(agent, "load_thread_settings", AsyncMock(return_value={}))
    monkeypatch.setattr(server, "get_or_create_sandbox_backend_proxy", never_reached)
    monkeypatch.setattr(server, "get_sandbox_metadata", AsyncMock(return_value=pending))
    monkeypatch.setattr(server, "client", MagicMock(threads=MagicMock(update=AsyncMock())))
    monkeypatch.setattr(server, "resolve_github_token", AsyncMock(return_value=("token", None)))
    monkeypatch.setattr(server, "schedule_thread_title_generation", lambda **kwargs: None)
    monkeypatch.setattr(
        server, "construct_system_prompt", lambda **kwargs: SystemPrompt(shared="", thread="")
    )
    for name in (
        "resolve_triggering_user_identity",
        "_resolve_prompt_default_repo",
    ):
        monkeypatch.setattr(server, name, AsyncMock(return_value=None))
    parts = _NeverPlanned()
    run = RUN.model_copy(
        update={
            "assistant_id": "agent",
            "configurable": {"source": "dashboard", "invocation_id": "invocation-1"},
            "settings": RunSettings(
                model_id="openai:gpt-6.1-sol",
                agent=AgentTurnSettings(title_model_id="openai:gpt-6-luna"),
            ),
            "grant_id": "grant-1",
        }
    )

    prepared = await TokenRun.answer(
        parts,
        run,
        "prepare",
        {
            "run_id": "run-1",
            "messages": messages_to_dict([_said("What is a monad?", "human-1")]),
            "in_sandbox": True,
            "bind_later": True,
        },
    )

    assert isinstance(prepared, dict) and isinstance(update := prepared["update"], dict)
    assert update["work_dir"] == "/workspace"
    bound.assert_not_awaited()

    # Binding the sandbox found its execution image stale.
    monkeypatch.setattr(run_calls, "take_stale_boot", lambda thread_id: object())
    answered = await TokenRun.answer(
        parts,
        run,
        "bind_sandbox",
        {"run_id": "run-1", "sandbox_id": "sandbox-1"},
    )

    assert answered == {"unreachable": None}
    bound.assert_awaited_once_with("thread-1", "sandbox-1", open_error=None)
    written.assert_awaited_once()
    assert written.await_args.args == ("thread-1", pending, "sandbox-backend")
    assert 0 < written.await_args.kwargs["timeout"] <= run_sandbox._SLACK_FILES_SECONDS
    stale.report.assert_awaited_once()

    # Files that can't be written leave the thread bound all the same.
    written.side_effect = RuntimeError("Slack is down")
    answered = await TokenRun.answer(
        parts,
        run,
        "bind_sandbox",
        {"run_id": "run-1", "sandbox_id": "sandbox-1"},
    )
    assert answered == {"unreachable": None}
    written.side_effect = None
    written.reset_mock()

    # MDA could not open a sandbox for a thread bound to none.
    bound.side_effect = SandboxUnreachableError(
        "thread-1", None, "could not open", reason="SandboxClientError: HTTP 503"
    )
    answered = await TokenRun.answer(
        parts,
        run,
        "bind_sandbox",
        {"run_id": "run-1", "sandbox_error": "SandboxClientError: HTTP 503"},
    )

    assert answered == {"unreachable": "SandboxClientError: HTTP 503"}
    told.assert_not_awaited()
    written.assert_not_awaited()


async def test_a_runs_task_context_is_worked_out_as_it_starts_and_a_cancelled_worker_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from runtime_api.catalog import TaskContext

    from openswe.middleware.task_coordination import TaskCoordinationMiddleware
    from openswe.tasks import store

    task = store.Task(title="Repair login", coordinator_thread_id="owner")
    context = store.TaskContext(
        task, store.TaskMembership(thread_id=RUN.thread_id, task_id=task.id, role="worker")
    )
    membership = AsyncMock(return_value=None)
    delegation = store.TaskDelegation(
        worker_thread_id=RUN.thread_id,
        task_id=task.id,
        coordinator_thread_id="owner",
        instructions="Fix login",
        model="openai:gpt-5.5",
        effort="high",
    )
    monkeypatch.setattr(store.TaskMembership, "context_for_thread", membership)
    monkeypatch.setattr(store.TaskDelegation, "get", AsyncMock(return_value=delegation))

    async def task_context() -> TaskContext:
        coordination = await TaskCoordinationMiddleware.for_thread(RUN.thread_id)
        assert coordination is not None
        return coordination.task_context()

    # Outside a task, a thread is told how to delegate; the rules for what other task
    # threads write wait for the run to join a task or receive a task's message.
    fence = "<untrusted-worker-output>"
    absent = await task_context()
    assert absent.message is None
    assert absent.instructions is not None and "start_async_task" in absent.instructions
    assert fence not in absent.instructions
    assert fence in str(absent.joined_instructions)

    # A thread in a task, such as a worker, is told them from its run's start.
    membership.return_value = context
    joined = await task_context()
    assert str(task.id) in str(joined.message)
    assert task.title in str(joined.message)
    assert fence in str(joined.instructions)
    assert joined.joined_instructions is None

    # Planning a cancelled worker's run refuses to start it; its live runs are cancelled
    # with it (``tasks.service.cancel_worker``).
    delegation.cancelled = True
    with pytest.raises(PermissionError, match="This worker was cancelled"):
        await task_context()


@pytest.mark.usefixtures("registry_db")
async def test_a_batch_of_reports_claims_keeps_and_writes_its_reports_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each report is recorded in order, but the batch's keys are claimed and kept once
    for the batch rather than once per report."""
    from runtime_api.loop import TOOL_STARTED, ToolCallReport
    from runtime_api.reports import Reports, ReportsTaken, item

    from openswe.database import postgres

    class Kind(RunKind):
        reporters = ()

    transactions = 0
    transaction = postgres.transaction

    def counted() -> object:
        nonlocal transactions
        transactions += 1
        return transaction()

    monkeypatch.setattr(postgres, "transaction", counted)
    kind = Kind()
    batch = Reports(
        items=[
            item(
                TOOL_STARTED,
                ToolCallReport(run_id="run-1", name="ls", tool_call_id=f"call-{n}"),
                key=f"run-1:call-{n}",
                trace={},
            )
            for n in range(3)
        ]
    ).model_dump(mode="json")

    first = ReportsTaken.model_validate(await TokenRun.answer(kind, RUN, "reports", batch))
    # Its keys claimed in one transaction and its replies kept in another.
    assert transactions == 2
    again = ReportsTaken.model_validate(await TokenRun.answer(kind, RUN, "reports", batch))
    # Delivered again, it answers from what was kept, read as its keys are claimed.
    assert transactions == 3
    assert first == again == ReportsTaken(replies=[{}, {}, {}])


@pytest.mark.usefixtures("registry_db")
async def test_a_threads_own_subagents_are_kept_for_its_sidebar_row() -> None:
    from langchain_core.messages import ToolMessage, message_to_dict
    from runtime_api.loop import ToolCallReport, ToolResultReport

    from openswe.threads import index
    from openswe.threads.subagents import ThreadSubagents

    await index.create(RUN.thread_id, runtime="mda", metadata={"source": "dashboard"})
    kind = AgentKind()
    task = {"description": "Audit the login flow\nin detail", "subagent_type": "general"}
    for name, call_id, namespace in [
        ("task", "call-1", []),
        ("task", "call-2", []),
        # A subagent's own subagent, and any other tool, stay off the sidebar.
        ("task", "call-3", ["call-1"]),
        ("ls", "call-4", []),
    ]:
        report = ToolCallReport(
            run_id="run-1", name=name, arguments=task, tool_call_id=call_id, namespace=namespace
        )
        await TokenRun.answer(kind, RUN, "tool_started", report.model_dump(mode="json"))
    failed = ToolMessage(content="boom", tool_call_id="call-2", status="error")
    finished = ToolResultReport(
        run_id="run-1",
        name="task",
        arguments=task,
        tool_call_id="call-2",
        result=message_to_dict(failed),
    )
    await TokenRun.answer(kind, RUN, "tool_result", finished.model_dump(mode="json"))

    thread = await index.get(RUN.thread_id)
    assert thread is not None
    rows = ThreadSubagents.listed(thread.metadata)
    assert [(r["toolCallId"], r["title"], r["subagentType"], r["status"]) for r in rows] == [
        ("call-1", "Audit the login flow", "general", "in_progress"),
        ("call-2", "Audit the login flow", "general", "error"),
    ]
    assert rows[0]["endedAt"] is None and rows[1]["endedAt"] is not None


async def test_an_operation_that_joins_a_task_hands_the_run_its_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from langchain_core.tools import tool
    from runtime_api.catalog import JOINED_TASK_CONTEXT

    from openswe.agent_api import agent
    from openswe.middleware.task_coordination import TaskCoordinationMiddleware

    @tool
    def manage_baby_sit(pr_url: str) -> str:
        """Watch a pull request."""
        return f"watching {pr_url}"

    @tool
    def draft_preference(note: str) -> str:
        """Say something."""
        return note

    tools = {tool.name: tool for tool in (manage_baby_sit, draft_preference)}
    monkeypatch.setattr(agent, "agent_tools_by_name", lambda: tools)
    monkeypatch.setattr(agent, "resolve_github_token", AsyncMock())
    coordination = MagicMock(context_message=MagicMock(return_value="<task>Watch it</task>"))
    for_thread = AsyncMock(return_value=coordination)
    monkeypatch.setattr(TaskCoordinationMiddleware, "for_thread", for_thread)
    kind = AgentKind()
    run = RUN.model_copy(update={"assistant_id": "agent"})

    async def operate(name: str, arguments: dict[str, JsonValue]) -> JsonValue:
        call = {"run_id": "run-1", "name": name, "arguments": arguments, "request_id": name}
        return await TokenRun.answer(kind, run, "operation", {**call, "grant": run.grant(name)})

    watched = await operate("manage_baby_sit", {"pr_url": "https://github.com/a/b/pull/1"})
    other = await operate("draft_preference", {"note": "hi"})

    # A baby-sit watch can make the thread a task's coordinator after its catalog was planned.
    assert isinstance(watched, dict)
    assert watched["state"] == {JOINED_TASK_CONTEXT: "<task>Watch it</task>"}
    assert isinstance(other, dict) and other["state"] == {}
    for_thread.assert_awaited_once_with(run.thread_id)

    # A thread in no task, or a read that fails, hands nothing back.
    for_thread.side_effect = RuntimeError("database down")
    failed = await operate("manage_baby_sit", {"pr_url": "https://github.com/a/b/pull/1"})
    assert isinstance(failed, dict) and failed["state"] == {}


async def test_a_model_failure_leaves_its_code_for_the_failure_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    import httpx2
    from langgraph_api.serde import json_dumpb, json_loads
    from openai import APIError

    from openswe.agent_api.reviewer import ReviewerKind
    from openswe.completion import _failure_reason_code
    from openswe.threads.store import THREADS

    metadata: dict[str, object] = {}
    update = AsyncMock(side_effect=lambda _thread_id, patch: metadata.update(patch))
    monkeypatch.setattr(THREADS, "update", update)

    await TokenRun.answer(
        ReviewerKind(),
        RUN,
        "model_failed",
        {"run_id": "run-1", "code": "model_refused", "error_type": "APIError"},
    )

    message = "This content was flagged for possible cybersecurity risk."
    blocked = APIError(
        message, request=httpx2.Request("POST", "https://provider.invalid"), body=None
    )
    error = json_loads(json_dumpb(blocked))

    assert error == {"error": "APIError", "message": "An internal error occurred"}
    assert update.await_args.args[0] == RUN.thread_id
    assert _failure_reason_code(error, metadata, "run-1") == "model_refused"
    assert _failure_reason_code(error, metadata, "run-2") == "provider_unavailable"
    assert _failure_reason_code({"error": "ValueError"}, metadata, "run-1") is None


@pytest.mark.parametrize(
    "error_type",
    ["ContextOverflowError", "AnthropicContextOverflowError", "FireworksContextOverflowError"],
)
def test_a_summary_still_too_long_ends_the_run_as_a_context_overflow(error_type: str) -> None:
    from openswe.completion import _failure_reason_code

    # A summary the provider rejects even shortened: no model call of the run recorded it.
    assert _failure_reason_code({"error": error_type}, {}, "run-1") == "context_too_long"


async def test_the_runtime_runs_only_the_backends_own_tools_that_read_nothing_of_it() -> None:
    from openswe.agent_api.run_catalog import RunCatalog
    from openswe.tools import fetch_url, http_request, publish_artifact

    surface = ToolSurface(base_tools=[fetch_url, http_request, publish_artifact])
    await surface.prepare()
    # A client's tool of the same name is the client's to run.
    client = {"kind": "function", "name": "http_request", "parameters": {"type": "object"}}
    config: RunnableConfig = {"configurable": {"client_tools": [client]}}

    specs = RunCatalog(RunKind(), RUN, surface, config).tool_set().tools

    assert {spec.name for spec in specs if spec.runtime_runs} == {"fetch_url"}


@pytest.mark.parametrize("plugin", [False, True], ids=["responses-client", "plugin-chat"])
async def test_code_mode_offers_a_clients_tool_directly_never_from_eval(plugin: bool) -> None:
    """The client answers its tool in a later run, which a call from `eval` cannot wait for."""
    from openswe.agent_api.run_catalog import RunCatalog
    from openswe.middleware.plugin_chat import PluginChatTools
    from openswe.sandboxes.tool_runtime import ModelChoice, SurfaceModels
    from openswe.tools import fetch_url

    name = "example__lookup" if plugin else "http_request"
    spec = {"kind": "function", "name": name, "parameters": {"type": "object"}}
    config: RunnableConfig = {
        "configurable": (
            {
                "plugin_chat": {
                    "chat_id": str(uuid.uuid4()),
                    "plugin": "Example",
                    "prefix": "example__",
                    "tools": [spec],
                }
            }
            if plugin
            else {"client_tools": [spec]}
        )
    }
    client = PluginChatTools.of_run(RunConfig.from_config(config), RUN.thread_id)
    assert client is not None
    model = ModelChoice("openai:gpt-6.1-sol", {})
    surface = ToolSurface(
        base_tools=[fetch_url, *client.tools],
        models=SurfaceModels(main=model, subagent=model),
        tool_mode="code",
    )
    surface.code_mode = True
    await surface.prepare()

    catalog = RunCatalog(RunKind(), RUN, surface, config).build()
    code_names = {op.name: op.code_name for op in catalog.operations}

    assert code_names[name] is None
    assert code_names["fetch_url"] == "fetchUrl"
    assert name not in {*catalog.code_only, *catalog.also_from_code}


async def test_a_starting_run_describes_its_tools_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tool set and the catalog list the same specs, which a run with hundreds of
    integrations would otherwise work out twice as it starts."""
    from openswe.agent_api.run_catalog import RunCatalog
    from openswe.tools import fetch_url, http_request

    surface = ToolSurface(base_tools=[http_request, fetch_url])
    await surface.prepare()
    described = 0
    catalog_of = ToolSurface.catalog

    def counted(self: ToolSurface):
        nonlocal described
        described += 1
        return catalog_of(self)

    monkeypatch.setattr(ToolSurface, "catalog", counted)
    catalog = RunCatalog(RunKind(), RUN, surface, {})

    assert catalog.tool_set().tools == RunCatalog(RunKind(), RUN, surface, {}).tool_set().tools
    catalog.tool_set()
    assert described == 2


@pytest.mark.usefixtures("registry_db")
async def test_a_report_is_recorded_once_however_often_it_arrives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A batch stops at the first report that fails, which its next delivery records,
    and one delivered again after its answer was lost is not recorded twice."""
    from unittest.mock import AsyncMock

    from runtime_api.loop import SETTLE_REVIEW_CHECK, STEP_LIMIT_REACHED
    from runtime_api.operations import RunRequest
    from runtime_api.reports import Reports, ReportsTaken, item

    from openswe.agent_api import run_calls

    told = AsyncMock(side_effect=[RuntimeError("Slack is down"), None])
    settled = AsyncMock()
    monkeypatch.setattr(run_calls, "notify_step_limit", told)
    monkeypatch.setattr(run_calls, "settle_review_check", settled)
    parts = _NeverPlanned()
    run = RUN.model_copy(update={"assistant_id": "agent"})
    batch = Reports(
        items=[
            item(endpoint, RunRequest(run_id="run-1"), key=f"run-1:{endpoint.name}", trace={})
            for endpoint in (STEP_LIMIT_REACHED, SETTLE_REVIEW_CHECK)
        ]
    ).model_dump(mode="json")

    async def deliver() -> ReportsTaken:
        return ReportsTaken.model_validate(await TokenRun.answer(parts, run, "reports", batch))

    first = await deliver()
    assert first.replies == []
    assert first.refused == "RuntimeError: Slack is down"
    # Nothing after a report that failed is tried, so none lands before it.
    settled.assert_not_awaited()

    second = await deliver()
    lost_answer = await deliver()

    assert second == lost_answer == ReportsTaken(replies=[{}, {}])
    assert told.await_count == 2
    settled.assert_awaited_once()


@pytest.mark.usefixtures("registry_db")
async def test_a_report_whose_reply_was_not_kept_holds_up_nothing_behind_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The report is answered and its key given up, so a later delivery records it
    rather than waiting out another delivery's claim."""
    from unittest.mock import AsyncMock

    from runtime_api.loop import SETTLE_REVIEW_CHECK
    from runtime_api.operations import RunRequest
    from runtime_api.reports import Reports, ReportsTaken, item

    from openswe.agent_api import run_calls
    from openswe.agent_api.report_receipts import ReportReceipts

    settled = AsyncMock()
    monkeypatch.setattr(run_calls, "settle_review_check", settled)
    kept = ReportReceipts.record
    monkeypatch.setattr(
        ReportReceipts, "record", AsyncMock(side_effect=[RuntimeError("database went away")])
    )
    parts = _NeverPlanned()
    run = RUN.model_copy(update={"assistant_id": "agent"})
    batch = Reports(
        items=[item(SETTLE_REVIEW_CHECK, RunRequest(run_id="run-1"), key="run-1:settle", trace={})]
    ).model_dump(mode="json")

    async def deliver() -> ReportsTaken:
        return ReportsTaken.model_validate(await TokenRun.answer(parts, run, "reports", batch))

    assert await deliver() == ReportsTaken(replies=[{}])
    monkeypatch.setattr(ReportReceipts, "record", kept)
    assert await deliver() == ReportsTaken(replies=[{}])
    assert await deliver() == ReportsTaken(replies=[{}])

    # Done again only by the delivery after the reply was lost, then never again.
    assert settled.await_count == 2


async def test_a_runs_tool_and_shell_calls_never_plan_it_and_read_its_settings(
    monkeypatch: pytest.MonkeyPatch,
    registry_db: None,
) -> None:
    from unittest.mock import AsyncMock

    from langchain_core.tools import tool
    from langgraph.config import get_config

    from openswe.agent_api import agent
    from openswe.agent_api.runs import run_config
    from openswe.dashboard.execution_defaults import EXECUTION_DEFAULTS, ExecutionDefaults
    from openswe.dashboard.settings_records import SettingsRecords
    from openswe.execution import ExecutionProfile
    from openswe.sandboxes.providers.langsmith import LangSmithCreateOptions

    defaults = ExecutionDefaults()
    monkeypatch.setattr(EXECUTION_DEFAULTS, "load", AsyncMock(return_value=defaults))
    profile = ExecutionProfile(
        uses_defaults=True,
        create=LangSmithCreateOptions.resolve(
            snapshot_id="pinned-image",
            create_params={"run_config": {"env_vars": {"TEST_AUTHORITY": "private-value"}}},
        ),
    )
    digest = await profile.keep()
    observed: list[tuple[str | None, bool]] = []

    @tool
    async def draft_preference(note: str) -> str:
        """Say whether this run opens pull requests as drafts."""
        current = ExecutionProfile.current()
        observed.append((current.create.snapshot_id if current else None, current is not None))
        return f"{note}: {get_config()['configurable'].get('draft_prs')}"

    monkeypatch.setattr(
        agent, "agent_tools_by_name", lambda: {draft_preference.name: draft_preference}
    )
    monkeypatch.setattr(agent, "resolve_github_token", AsyncMock())
    parts = _NeverPlanned()
    # The settings decided as the run started, signed into its token.
    run = RUN.model_copy(
        update={
            "assistant_id": "agent",
            "configurable": {**RUN.configurable, "execution": "f" * 64},
            "settings": RunSettings(draft_prs=False, execution=digest),
        }
    )
    run = verify_runtime_token(sign_runtime_token(run))
    assert run_config(run)["configurable"]["execution"] == digest
    assert run.settings.execution == digest
    assert "private-value" not in str(
        jwt.decode(sign_runtime_token(run), options={"verify_signature": False})
    )
    call = {
        "run_id": "run-1",
        "name": "draft_preference",
        "arguments": {"note": "drafts"},
        "request_id": "call-1",
    }

    result = await TokenRun.answer(
        parts, run, "operation", {**call, "grant": run.grant("draft_preference")}
    )
    # Only an operation the run's catalog granted it runs, however the call names it.
    ungranted = await TokenRun.answer(parts, run, "operation", call)
    another_run = run.model_copy(update={"grant_id": "another-run"})
    regranted = await TokenRun.answer(
        parts, run, "operation", {**call, "grant": another_run.grant("draft_preference")}
    )
    # A tool the run's catalog offers disabled is granted to no call of it.
    disabled_run = run.model_copy(
        update={"settings": RunSettings(draft_prs=False, disabled_tools=["draft_preference"])}
    )
    disabled = await TokenRun.answer(
        parts, disabled_run, "operation", {**call, "grant": run.grant("draft_preference")}
    )
    verdict = await TokenRun.answer(
        parts, run, "check_shell", {"run_id": "run-1", "tool": "execute", "command": "ls"}
    )

    assert isinstance(result, dict) and result["content"] == "drafts: False"
    assert observed == [("pinned-image", True)]
    assert verdict == {"allowed": True, "command": None, "refusal": None}
    assert disabled_run.grant("draft_preference") is None
    for refused in (ungranted, regranted, disabled):
        assert isinstance(refused, dict) and refused["status"] == "error"
        assert "not one of this run's operations" in str(refused["content"])

    legacy = run.model_copy(update={"settings": RunSettings(draft_prs=False)})
    assert run_config(legacy)["configurable"]["execution"] is None
    await TokenRun.answer(
        parts,
        legacy,
        "operation",
        {**call, "request_id": "legacy", "grant": legacy.grant("draft_preference")},
    )
    assert observed[-1] == (None, False)
    missing = run.model_copy(update={"settings": RunSettings(execution="f" * 64)})
    with pytest.raises(LookupError, match="no longer available"):
        await TokenRun.answer(parts, missing, "check_shell", {"tool": "execute", "command": "ls"})
    unread_digest = profile.model_copy(update={"instructions": "original"}).digest()
    changed = run.model_copy(update={"settings": RunSettings(execution=unread_digest)})
    await SettingsRecords("execution").put(
        f"run:{unread_digest}",
        profile.model_copy(update={"instructions": "changed"}).model_dump(mode="json"),
    )
    with pytest.raises(ValueError, match="profile has changed"):
        await TokenRun.answer(parts, changed, "check_shell", {"tool": "execute", "command": "ls"})


@pytest.mark.parametrize("environment", ["preview", "staging", "production"])
async def test_remote_prompts_include_deployment_context(
    monkeypatch: pytest.MonkeyPatch, environment: str
) -> None:
    from openswe.agent_api.run_catalog import RunCatalog
    from openswe.sandboxes.tool_runtime import ModelChoice, SurfaceModels, SurfaceSubagent

    monkeypatch.setenv("OPENSWE_ENV", environment)
    model = ModelChoice("openai:gpt-6.1-sol", {})
    surface = ToolSurface(
        models=SurfaceModels(main=model, subagent=model),
        subagents=[SurfaceSubagent("worker", "worker", "subagent instructions")],
    )
    catalog = RunCatalog(RunKind(), RUN, surface, {}).build()
    # MDA puts the deployment's context ahead of the main prompt it renders.
    main_context = catalog.loop.deployment_prompt
    subagent_prompt = catalog.subagents[0].system_prompt

    if environment == "production":
        assert main_context == ""
        assert subagent_prompt == "subagent instructions"
    else:
        for rendered in (main_context, subagent_prompt):
            assert rendered.count(f"**{environment}**") == 1
        assert subagent_prompt.endswith("subagent instructions")


def test_every_model_a_run_starts_with_falls_back_to_its_providers_backup() -> None:
    from runtime_api.models import PROVIDER_FALLBACK_MODELS, FallbackModels, model_for

    from openswe.agent_api.run_catalog import RunCatalog
    from openswe.sandboxes.tool_runtime import ModelChoice, SurfaceModels

    surface = ToolSurface(
        models=SurfaceModels(
            main=ModelChoice.for_effort(TestModels.ANTHROPIC, "high"),
            subagent=ModelChoice.for_effort(TestModels.OPENAI, None),
            routes={"fast": ModelChoice.for_effort(TestModels.FIREWORKS, "low")},
            vision=ModelChoice.for_effort(TestModels.ANTHROPIC_ALT, "medium"),
        )
    )
    chosen = {"anthropic": None, "fireworks": TestModels.OPENAI}
    models = RunCatalog(
        RunKind(),
        RUN,
        surface,
        {},
        fallbacks=FallbackModels(chosen, reasoning_efforts={"fireworks": "high"}),
    ).models()

    def fallback(spec: ModelSpec | None) -> str | None:
        return spec.fallback.model_id if spec and spec.fallback else None

    assert {
        "main": fallback(models.model),
        "subagent": fallback(models.subagent_model),
        "fast": fallback(models.routes["fast"]),
        "vision": fallback(models.vision),
    } == {
        "main": None,
        "subagent": PROVIDER_FALLBACK_MODELS["openai"],
        "fast": TestModels.OPENAI,
        "vision": None,
    }
    assert models.vision is not None
    assert (
        models.model.reasoning_effort,
        models.subagent_model.reasoning_effort,
        models.routes["fast"].reasoning_effort,
        models.vision.reasoning_effort,
    ) == ("high", "medium", "low", "medium")
    # So a model the run picks later, such as one a person asks for, falls back alike.
    runtime_models = RunModels.model_validate_json(models.model_dump_json())
    for spec in (
        runtime_models.routes["fast"],
        model_for(runtime_models, {"requested_model": TestModels.FIREWORKS}),
    ):
        assert spec.fallback is not None
        assert spec.fallback.kwargs["reasoning"] == {"effort": "high", "summary": "auto"}


def test_a_run_without_fallback_has_none_for_any_model_it_calls() -> None:
    from runtime_api.models import FallbackModels, model_for

    from openswe.agent_api.run_catalog import RunCatalog
    from openswe.sandboxes.tool_runtime import ModelChoice, SurfaceModels

    surface = ToolSurface(
        models=SurfaceModels(
            main=ModelChoice(TestModels.ANTHROPIC, {}),
            subagent=ModelChoice(TestModels.OPENAI, {}),
            routes={"fast": ModelChoice(TestModels.OPENAI, {})},
            falls_back=False,
        )
    )
    deployment = FallbackModels(deployment=TestModels.ANTHROPIC_ALT)
    models = RunCatalog(RunKind(), RUN, surface, {}, fallbacks=deployment).models()
    asked_for = model_for(models, {"requested_model": TestModels.OPENAI})

    assert [m.fallback for m in (models.model, models.subagent_model, asked_for)] == [None] * 3
    assert models.routes["fast"].fallback is None

    # A model a person asks for mid-run is their pin, though the run's own models fall back.
    surface.models = SurfaceModels(
        main=ModelChoice(TestModels.ANTHROPIC, {}),
        subagent=ModelChoice(TestModels.ANTHROPIC, {}),
        requested_falls_back=False,
    )
    models = RunCatalog(RunKind(), RUN, surface, {}, fallbacks=deployment).models()
    asked_for = model_for(models, {"requested_model": TestModels.OPENAI})

    assert models.model.fallback is not None
    assert asked_for.fallback is None


async def test_app_lifespan_exits_without_managed_deep_agents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openswe.agent_api.client import RemoteRuntimeConfigurationError
    from openswe.api.app import app, lifespan

    monkeypatch.delenv("MDA_RUNTIME_URL", raising=False)

    with pytest.raises(RemoteRuntimeConfigurationError, match="MDA_RUNTIME_URL is required"):
        async with lifespan(app):
            pass


async def test_reviewer_tools_get_a_github_token_on_a_replica_that_did_not_prepare_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import openswe.reviewer as reviewer
    from openswe.agent_api.reviewer import ReviewerKind
    from openswe.github.thread_token import (
        invalidate_cached_github_token,
        resolve_thread_github_token,
    )

    async def mint(*, repositories: list[str] | None = None) -> tuple[str, str | None]:
        assert repositories == ["widgets"]
        return "ghs_reviewer", None

    monkeypatch.setattr(reviewer, "get_github_app_installation_token_with_expiry", mint)
    await invalidate_cached_github_token(RUN.thread_id)
    run = RUN.model_copy(update={"configurable": {**RUN.configurable, "source": "github"}})
    call = TokenRun(ReviewerKind(), run, "run-1")

    # Whatever call of the run lands here first readies its token before its work.
    token = await call.in_run("operation", lambda: resolve_thread_github_token(call.config))

    assert token == "ghs_reviewer"


@pytest.mark.usefixtures("registry_db")
async def test_reviewer_runs_record_model_and_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid7

    from langchain_core.messages import AIMessage, HumanMessage, messages_to_dict

    import openswe.reviewer as reviewer
    from openswe.agent_api.reviewer import ReviewerKind
    from openswe.database import analytics
    from openswe.sandboxes.managed import ManagedSandbox

    monkeypatch.setattr(analytics, "_WORKSPACE_ID", None)
    await analytics.load_workspace()
    thread_id, run_id = str(uuid7()), str(uuid7())
    configurable = {"thread_id": thread_id, "invocation_id": run_id, "source": "github"}
    run = RUN.model_copy(update={"thread_id": thread_id, "configurable": configurable})
    metadata: dict[str, object] = {}
    client = MagicMock()
    client.threads.get = AsyncMock(return_value={"metadata": metadata})
    client.threads.update = AsyncMock(side_effect=lambda *_, **kw: metadata.update(kw["metadata"]))
    monkeypatch.setattr(
        reviewer.THREADS,
        "update",
        AsyncMock(side_effect=lambda _id, update: metadata.update(update)),
    )
    monkeypatch.setattr(reviewer, "prepare_reviewer_run", AsyncMock(return_value={}))
    monkeypatch.setattr(ManagedSandbox, "for_thread", AsyncMock(return_value=_MANAGED))
    monkeypatch.setattr(RunSandbox, "git_identity", AsyncMock(return_value=GitIdentity()))
    schedule = AsyncMock(return_value=True)
    monkeypatch.setattr("openswe.agent_cost.schedule_agent_cost_refresh", schedule)
    asked = HumanMessage(content="Review this PR", id="human")
    reply = AIMessage(
        content="Reviewed",
        id="reply",
        usage_metadata={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
    )

    parts = ReviewerKind()
    await TokenRun.answer(
        parts, run, "prepare", {"run_id": run_id, "messages": messages_to_dict([asked])}
    )
    await TokenRun.answer(
        parts, run, "model_result", {"run_id": run_id, "response": messages_to_dict([reply])}
    )
    await TokenRun.answer(parts, run, "run_ended", {"run_id": run_id})

    assert metadata["agent_kind"] == "reviewer" and metadata["model"]
    assert schedule.await_args.args[0]["invocation_id"] == run_id


@pytest.mark.parametrize("additional", [True, {"type": "string"}, False, None])
async def test_operation_respects_open_tool_argument_schemas(additional: JsonValue) -> None:
    from langchain_core.tools import StructuredTool

    schema: dict[str, JsonValue] = {
        "type": "object",
        "properties": {"repo": {"type": "string"}, "limit": {"type": "integer"}},
        "required": ["repo"],
    }
    if additional is not None:
        schema["additionalProperties"] = additional

    async def homebase(**arguments: JsonValue) -> str:
        return json.dumps(arguments)

    tool = StructuredTool.from_function(
        coroutine=homebase, name="homebase", description="Homebase tool", args_schema=schema
    )
    arguments: dict[str, JsonValue] = {"repo": "open-swe", "commit": "abc123"}

    result = await _Offering(tool).operate(
        RunOperation(name=tool.name, arguments=arguments, request_id="call-1")
    )

    if additional is True or isinstance(additional, dict):
        assert result.status == "success"
        assert isinstance(result.content, str)
        assert json.loads(result.content) == arguments
    else:
        assert result.status == "error"
        assert result.content == (
            "Unexpected arguments for homebase: commit. "
            "Accepted parameters: limit, repo* (* = required)"
        )


@pytest.mark.parametrize(
    ("returned", "json_content"),
    [
        ({"url": "https://example.test/pr/1"}, True),
        ([{"n": 1}], True),
        # Text the tool returned stays text, JSON or not.
        (json.dumps({"queued": True}), False),
        ("found", False),
    ],
)
async def test_an_operation_marks_the_json_langchain_made_of_a_dict_or_list(
    returned: JsonValue, json_content: bool
) -> None:
    from langchain_core.tools import StructuredTool

    async def lookup() -> JsonValue:
        return returned

    tool = StructuredTool.from_function(coroutine=lookup, name="lookup", description="Look up")

    result = await _Offering(tool).operate(RunOperation(name="lookup", request_id="call-1"))

    assert isinstance(result.content, str)
    assert result.json_content is json_content
    assert (json.loads(result.content) if json_content else result.content) == returned


def test_run_token_round_trips_the_signed_run() -> None:
    from openswe.agent_api.tokens import AgentTurnSettings, RunSettings

    assert verify_runtime_token(sign_runtime_token(RUN)) == RUN
    turn = AgentTurnSettings(title_model_id="openai:gpt-6-luna", profile_user_id=uuid.uuid7())
    agent_run = RUN.model_copy(update={"settings": RunSettings(agent=turn)})
    assert verify_runtime_token(sign_runtime_token(agent_run)) == agent_run


def test_run_token_signed_with_a_rotated_out_key_still_verifies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("REMOTE_RUNTIME_TOKEN_SECRET", "previous-signing-key-0123456789abcdef")
    token = sign_runtime_token(RUN)
    monkeypatch.setenv(
        "REMOTE_RUNTIME_TOKEN_SECRET",
        "current-signing-key-0123456789abcdef,previous-signing-key-0123456789abcdef",
    )

    assert verify_runtime_token(token).thread_id == "thread-1"


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(
            jwt.encode(
                {"sub": "thread-1", "cfg": {}},
                "current-signing-key-0123456789abcdef",
                algorithm="HS256",
            ),
            id="missing-claims",
        ),
        pytest.param(
            jwt.encode(
                {
                    "iss": "open-swe",
                    "aud": "open-swe-remote-runtime",
                    "iat": 0,
                    "exp": 1,
                    "sub": "thread-1",
                    "assistant_id": "reviewer",
                    "cfg": {},
                },
                "current-signing-key-0123456789abcdef",
                algorithm="HS256",
            ),
            id="expired",
        ),
        pytest.param(
            jwt.encode(
                {
                    "iss": "open-swe",
                    "aud": "open-swe-remote-runtime",
                    "iat": int(time.time()),
                    "exp": int(time.time()) + 60,
                    "sub": "thread-1",
                    "assistant_id": "reviewer",
                    "cfg": {},
                },
                "someone-elses-signing-key-0123456789abcdef",
                algorithm="HS256",
            ),
            id="foreign-key",
        ),
    ],
)
def test_run_token_refuses_tokens_this_backend_did_not_issue(token: str) -> None:
    with pytest.raises(RuntimeTokenError):
        verify_runtime_token(token)


async def _status(authorization: str | None) -> tuple[int, RemoteRun | None]:
    seen: list[RemoteRun] = []

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(scope["state"]["remote_run"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    headers = [(b"authorization", authorization.encode())] if authorization else []
    scope: Scope = {"type": "http", "method": "POST", "path": "/", "headers": headers}
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b""}

    async def send(message: Message) -> None:
        sent.append(message)

    await RunTokenMiddleware(inner)(scope, receive, send)
    return sent[0]["status"], (seen[0] if seen else None)


async def test_tool_server_refuses_calls_without_a_valid_run_token() -> None:
    assert await _status(None) == (401, None)
    assert await _status("Bearer not-a-token") == (401, None)


async def test_tool_server_hands_the_verified_run_to_its_handlers() -> None:
    assert await _status(f"Bearer {sign_runtime_token(RUN)}") == (200, RUN)


@pytest.mark.parametrize("worker", [False, True])
async def test_langsmith_runtime_tokens_and_worker_grants_recheck_live_access(
    monkeypatch: pytest.MonkeyPatch, worker: bool, langsmith_users
) -> None:
    from uuid import UUID

    langsmith_users.add(
        "user:019abcde-0000-7000-8000-000000000001",
        user_id=UUID("019abcde-0000-7000-8000-000000000001"),
    )
    run = RUN.model_copy(
        update={
            "configurable": {
                "github_linked": False,
                "user_id": "019abcde-0000-7000-8000-000000000001",
            }
        }
    )
    token = (
        sign_worker_grant(WorkerGrant(coordinator=run, request_id="worker"))
        if worker
        else sign_runtime_token(run)
    )
    assert (await _status(f"Bearer {token}"))[0] == 200
    langsmith_users.revoked.update(langsmith_users.people)
    assert await _status(f"Bearer {token}") == (401, None)


async def test_hook_failure_log_names_the_mda_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from langgraph_api.logging import Formatter

    async def failing_hook(run: RemoteRun, hook: str, body: Mapping[str, JsonValue]) -> JsonValue:
        raise RuntimeError("connection pool exhausted")

    monkeypatch.setattr(server, "_graphs", lambda: {RUN.assistant_id: failing_hook})
    formatter = Formatter(None, None, "%")
    lines: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(formatter.format(record))

    scope: Scope = {
        "type": "http",
        "method": "POST",
        "path": "/agent-api/gateway_credential",
        "headers": [],
        "path_params": {"endpoint": "gateway_credential"},
        "state": {"remote_run": RUN},
    }

    receive = _asgi_receive(json.dumps({"run_id": "mda-run-1"}).encode())

    async def send(message: Message) -> None:
        pass

    handler = Capture()
    server.logger.addHandler(handler)
    try:
        await server.api_endpoint(scope, receive, send)
    finally:
        server.logger.removeHandler(handler)

    assert len(lines) == 1
    assert all(value in lines[0] for value in ("mda-run-1", "thread-1", "gateway_credential"))


# A LangSmith Managed Tools server disambiguated by its UUID: no JavaScript identifier.
_UUID_NAMED = "mcp_lmt_notion_2ba201a8-8751-427f-92b5-dd3ede30551c_n_ff20808db9"


async def test_an_integration_code_cannot_call_is_still_left_to_search() -> None:
    """Without code mode too: offered directly, hundreds of them overflow the model's request."""
    from langchain_core.tools import StructuredTool

    from openswe.agent_api.run_catalog import RunCatalog
    from openswe.middleware.dynamic_tools import DynamicToolMiddleware
    from openswe.sandboxes.tool_runtime import ModelChoice, SurfaceModels

    async def run(query: str) -> str:
        return query

    tool = StructuredTool.from_function(coroutine=run, name=_UUID_NAMED, description="Notion")
    model = ModelChoice("openai:gpt-6.1-sol", {})
    surface = ToolSurface(
        dynamic=DynamicToolMiddleware({"MCP": [tool]}),
        models=SurfaceModels(main=model, subagent=model),
    )
    await surface.prepare()

    catalog = RunCatalog(RunKind(), RUN, surface, {}).build()

    assert _UUID_NAMED not in {op.name for op in catalog.operations}
    assert _UUID_NAMED not in catalog.code_only
    assert catalog.search_tools


async def test_mcp_runs_offer_search_without_any_integration_listed() -> None:
    """Whether discovery finished or found nothing, the tool list keeps its search."""
    from openswe.agent_api.run_catalog import RunCatalog
    from openswe.sandboxes.tool_runtime import ModelChoice, SurfaceModels

    model = ModelChoice("openai:gpt-6.1-sol", {})
    surface = ToolSurface(
        models=SurfaceModels(main=model, subagent=model),
        tool_mode="traditional",
        mcp_search=True,
    )
    await surface.prepare()

    catalog = RunCatalog(RunKind(), RUN, surface, {}).build()

    assert catalog.search_tools
    assert not catalog.mcp_pending


@pytest.mark.parametrize("tool_mode", [None, "code", "default", "traditional"])
async def test_mda_catalog_leaves_integrations_and_code_mode_to_mda(
    monkeypatch: pytest.MonkeyPatch,
    registry_db: None,
    tool_mode: Literal["code", "default", "traditional"] | None,
) -> None:
    """Seldom-needed tools go to MDA's code mode, not the model's schemas; the graph's own stays here.

    Integrations stay out of the catalog: the backend keeps them and finds them for
    the run's ``search_tools`` and code mode.
    """
    from unittest.mock import AsyncMock

    from openswe.sandboxes.managed import ManagedSandbox

    monkeypatch.setattr(ManagedSandbox, "for_thread", AsyncMock(return_value=_MANAGED))
    monkeypatch.setattr(RunSandbox, "git_identity", AsyncMock(return_value=GitIdentity()))
    monkeypatch.setenv("LANGCHAIN_REVISION_ID", "current-backend-sha")
    from langchain_core.tools import StructuredTool
    from runtime_api.catalog import LoopRules, RoutingRules

    from openswe.agent_api.run_catalog import RunCatalog
    from openswe.mcp.models import MCPToolProvenance
    from openswe.middleware.dynamic_tools import DynamicToolMiddleware
    from openswe.sandboxes.tool_runtime import ModelChoice, SurfaceModels, SurfaceSubagent

    def integration(name: str) -> StructuredTool:
        async def run(query: str) -> str:
            return query

        return StructuredTool.from_function(coroutine=run, name=name, description=name)

    class Coordinator(RunKind):
        async def catalog(self, config: RunnableConfig, surface: ToolSurface) -> None:
            # What the planner decides for the run, such as the sender's draft preference.
            config["configurable"]["draft_prs"] = False
            config["metadata"] = {
                **config.get("metadata", {}),
                "user_model_choice": "anthropic:claude-opus-5-5",
                "user_effort_choice": "high",
                "proactive_review": "checking_in",
            }
            search = integration("mcp_search")
            search.metadata = {
                "mcp_provenance": MCPToolProvenance(
                    connection_name="lmt", scope="managed", overridden_scopes=[]
                ),
                "headers": {"Authorization": "private-token"},
                "namespace": ["managed_tools", "private-owner", "private-gateway"],
            }
            surface.dynamic = DynamicToolMiddleware({"MCP": [search, integration(_UUID_NAMED)]})
            surface.base_tools = [
                integration(name)
                for name in (
                    "fetch_url",
                    "manage_thread",
                    "slack_reply",
                    "message_task_thread",
                    "excluded_tool",
                )
            ]
            surface.tool_mode = tool_mode
            surface.code_mode = tool_mode != "traditional"
            surface.excluded = frozenset({"grep", "glob", "excluded_tool"})
            surface.delegates = True
            surface.model_call_limit = 20
            surface.subagents = [SurfaceSubagent("general-purpose", "helper", "instructions")]
            choice = ModelChoice("openai:gpt-6.1-sol", {})
            surface.models = SurfaceModels(main=choice, subagent=choice)
            surface.loop = LoopRules(
                routing=RoutingRules(shadow=True), model_experiment="performance"
            )

    async def private_thread(thread_id: str) -> dict[str, object]:
        return {"thread_id": thread_id, "metadata": {"visibility": "private"}}

    monkeypatch.setattr("openswe.agent_api.run_catalog.read_thread", private_thread)
    parts = Coordinator()
    started = await (await RunCatalog.of(parts, RUN)).start()
    catalog = started.catalog.model_dump(mode="json")

    assert isinstance(catalog, dict)
    metadata = catalog["trace_metadata"]
    assert isinstance(metadata, dict)
    assert metadata["LANGSMITH_AGENT_VERSION"] == "current-backend-sha"
    assert metadata["feature_flags"]["instance"]["model_routing_enabled"] is True
    assert metadata["feature_flags"]["instance"]["model_routing_split"] is False
    assert "personal" not in metadata["feature_flags"]
    assert "ls_git_repo" not in metadata
    # Traces split by the thread's visibility.
    assert metadata["visibility"] == "private"
    # The trace records the model its person picked, and the experiment's tier.
    assert (metadata["user_model_choice"], metadata["user_effort_choice"]) == (
        "anthropic:claude-opus-5-5",
        "high",
    )
    # Proactive check-ins can be found in traces.
    assert metadata["proactive_review"] == "checking_in"
    assert catalog["trace_tags"] == [
        "model_routing:inactive",
        "model_experiment:performance",
        *([f"tool_mode:{tool_mode}"] if tool_mode else []),
    ]
    if tool_mode:
        assert (metadata["tool_mode_experiment"], metadata["tool_mode"]) == ("v3", tool_mode)
    else:
        assert "tool_mode_experiment" not in metadata
    # MDA runs the default arm exactly as it runs a thread that was never split.
    assert catalog["tool_mode"] == (None if tool_mode == "default" else tool_mode)
    assert (metadata["model_routing"], metadata["model_experiment"]) == ("inactive", "performance")
    operations = catalog["operations"]
    assert isinstance(operations, list)
    names = {op["name"] for op in operations if isinstance(op, dict)}
    assert {"fetch_url", "manage_thread", "slack_reply"} <= names
    assert "message_task_thread" in names
    # Integrations stay on the backend, whether code can call them or not.
    assert "mcp_search" not in names
    assert _UUID_NAMED not in names
    assert _UUID_NAMED not in catalog["code_only"]
    assert "eval" not in names
    excluded = catalog["excluded"]
    assert isinstance(excluded, list) and "excluded_tool" in excluded
    # A coordinator launches async workers; their task tools track them, not deepagents'.
    assert "start_async_task" not in excluded
    assert {"check_async_task", "update_async_task", "cancel_async_task"} <= set(excluded)
    # And delegates only through them: no synchronous subagents, nor deepagents' default.
    assert catalog["subagents"] == []
    assert "task" in excluded
    assert "private-token" not in str(catalog)
    assert "private-owner" not in str(catalog)
    assert "private-gateway" not in str(catalog)
    direct_tools = [
        "delete",
        "edit_file",
        "execute",
        "fetch_url",
        "ls",
        "read_file",
        "search_tools",
        "write_file",
    ]
    assert catalog["code_only"] == (
        sorted(["manage_thread", *(name for name in direct_tools if name != "read_file")])
        if tool_mode == "code"
        else []
        if tool_mode == "traditional"
        else ["manage_thread"]
    )
    # MDA runs the graph's cap on model calls, such as an incident policy's.
    assert catalog["model_call_limit"] == 20
    # Code mode calls the file and shell tools too, through MDA's own with their checks,
    # but never one the graph excludes.
    # The code arm reads files directly too, so an image read reaches the model.
    assert catalog["also_from_code"] == (
        direct_tools
        if tool_mode in (None, "default")
        else ["read_file"]
        if tool_mode == "code"
        else []
    )
    assert catalog["search_tools"] is True
    # MDA's search_tools reads as the backend describes it, with how to call what it finds.
    from openswe.prompts import prompt

    assert catalog["search_tools_description"] == (
        prompt("tools/search_tools_traditional")
        if tool_mode == "traditional"
        else prompt("tools/search_tools")
    )
    # What planning decided for the run rides in its settings, and each operation is
    # granted to the run under its grant id.
    assert started.settings.draft_prs is False
    assert all(
        isinstance(op, dict) and RUN.granted(str(op["name"]), str(op["grant"])) for op in operations
    )

    # The run's context names its operations; it reads their specs and grants by its token.
    from runtime_api.tool_search import KeptTools, ResolvedTool, ToolIndex, ToolSpecs

    started_run = RUN.model_copy(update={"settings": started.settings})
    names = [str(op["name"]) for op in operations if isinstance(op, dict)]
    listed = ToolSpecs.model_validate(
        await TokenRun.answer(parts, started_run, "tool_specs", {"names": names})
    )
    assert sorted(spec.name for spec in listed.tools) == sorted(names)
    assert all(RUN.granted(spec.name, spec.grant) for spec in listed.tools)
    # Its context names those specs by what they hold, the kept set's copies included, so
    # a runtime that read them for another run's need not read them again.
    from runtime_api.catalog import Catalog

    carried = started.catalog.names_only()
    assert carried.tool_specs_digest is not None
    assert carried.tool_specs_digest == Catalog(operations=listed.tools)._specs_digest()
    # The catalog names the set its token does, which the run reads to search it itself,
    # without grants, which stay the backend's to give.
    assert catalog["tool_set"] == started.settings.tools
    kept = KeptTools.model_validate(await TokenRun.answer(parts, started_run, "tool_set", {}))
    assert kept.digest == started.settings.tools
    assert all(tool.grant is None for tool in kept.tools)
    index = ToolIndex(kept.tools, kept.excluded)
    # The run's search and code mode reach what its catalog leaves out.
    [match, *_] = [ToolIndex.match(tool) for tool in index.search("mcp search")]
    assert (match.name, match.code_name) == (
        "mcp_search",
        None if tool_mode == "traditional" else "mcpSearch",
    )
    expected = {
        "connection_name": "lmt",
        "scope": "managed",
        "overridden_scopes": [],
    }
    assert json.dumps(expected, separators=(",", ":")) in match.description
    # Each lookup says how it was answered, on its span and on the request's log lines.
    from contextlib import contextmanager

    from langgraph_api.logging import worker_config

    from openswe.agent_api import run_calls

    lookups: list[dict[str, object]] = []

    @contextmanager
    def lookup_span(name: str, tags: dict[str, object]) -> Generator[None]:
        assert name == "agent_api.resolve_tool"
        lookups.append(tags)
        yield

    monkeypatch.setattr(run_calls, "apm_span", lookup_span)
    looked_up = ResolvedTool.model_validate(
        await TokenRun.answer(
            parts,
            started_run,
            "resolve_tool",
            {"name": "mcp_search" if tool_mode == "traditional" else "mcpSearch"},
        )
    )
    assert looked_up.tool is not None and looked_up.tool.name == "mcp_search"
    # This process read the run's set for ``tool_set`` above.
    assert lookups == [{"resolve_tool.path": "memory", "resolve_tool.found": 1}]
    assert (worker_config.get() or {})["resolve_tool_path"] == "memory"
    assert RUN.granted("mcp_search", looked_up.tool.grant)
    # Called directly, by its own name, it is the same operation.
    by_name = ResolvedTool.model_validate(
        await TokenRun.answer(parts, started_run, "resolve_tool", {"name": "mcp_search"})
    )
    assert by_name.tool == looked_up.tool
    # A process that has not read the run's set answers the same without reading it:
    # a lookup of one tool is not worth a megabyte of specs.
    from openswe.agent_api import tool_sets

    tool_sets._read.clear()
    with pytest.MonkeyPatch.context() as unread:

        async def read(_digest: str) -> None:
            raise AssertionError("resolving one tool read the whole set")

        unread.setattr(tool_sets.ToolSet, "kept", read)
        for name in ("mcp_search", _UUID_NAMED, "excluded_tool"):
            cold = await TokenRun.answer(parts, started_run, "resolve_tool", {"name": name})
            found = ResolvedTool.model_validate(cold).tool
            assert found == (by_name.tool if name == "mcp_search" else found)
            assert (found and found.name) == (None if name == "excluded_tool" else name)
            assert found is None or RUN.granted(name, found.grant)
            assert lookups[-1] == {
                "resolve_tool.path": "picked",
                "resolve_tool.found": int(found is not None),
            }
            assert (worker_config.get() or {})["resolve_tool_path"] == "picked"
    # One code cannot call is found too, to be called directly by its own name.
    [uuid_match, *_] = [ToolIndex.match(tool) for tool in index.search(_UUID_NAMED)]
    assert (uuid_match.name, uuid_match.code_name) == (_UUID_NAMED, None)
    uuid_resolved = ResolvedTool.model_validate(
        await TokenRun.answer(parts, started_run, "resolve_tool", {"name": _UUID_NAMED})
    )
    assert uuid_resolved.tool is not None and RUN.granted(_UUID_NAMED, uuid_resolved.tool.grant)
    unknown = await TokenRun.answer(parts, started_run, "resolve_tool", {"name": "excluded_tool"})
    # What the graph excludes is never found, so the run cannot call it either.
    assert ResolvedTool.model_validate(unknown).tool is None

    # A run with no code mode has no code names to resolve.
    resolved = index.resolve("mcpSearch")
    if tool_mode == "traditional":
        assert resolved is None
    else:
        assert resolved is not None and resolved.name == "mcp_search"
    assert index.resolve("excluded_tool") is None


@pytest.mark.usefixtures("registry_db")
async def test_a_starting_run_tags_what_keeping_its_tool_set_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The span that times the tool set says where the time went, in numbers alone, and
    the set kept is the one an unmeasured build describes."""
    import sys
    from types import ModuleType, SimpleNamespace

    from openswe.agent_api.run_catalog import RunCatalog
    from openswe.agent_api.tool_sets import ToolSet
    from openswe.tools import fetch_url, http_request
    from openswe.utils import ttl_cache

    class Span:
        def __init__(self) -> None:
            self.tags: dict[str, object] = {}
            self.open = True

        def set_tag(self, key: str, value: object) -> None:
            assert self.open
            self.tags[key] = value

        def __enter__(self) -> Span:
            return self

        def __exit__(self, *_: object) -> None:
            self.open = False

    spans: list[Span] = []

    def trace(name: str, service: str, resource: str) -> Span:
        spans.append(Span())
        return spans[-1]

    module = ModuleType("ddtrace.trace")
    module.tracer = SimpleNamespace(trace=trace)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ddtrace", ModuleType("ddtrace"))
    monkeypatch.setitem(sys.modules, "ddtrace.trace", module)
    surface = ToolSurface(base_tools=[http_request, fetch_url])
    await surface.prepare()
    unmeasured = ToolSet(
        RunCatalog.specs_for(surface.tools, surface.catalog(), {}, from_code=True),
        RunCatalog(RunKind(), RUN, surface, {})._excluded(),
    )

    kept: list[object] = []
    for forget in (False, False, True):
        if forget:
            ttl_cache.clear()
        catalog = RunCatalog(RunKind(), RUN, surface, {})
        assert await catalog._keep_tool_set() == unmeasured.digest
        assert catalog.tool_set().tools == unmeasured.tools
        kept.append(spans[-1].tags["tool_set.kept"])

    assert (await ToolSet.kept(unmeasured.digest)).tools == unmeasured.tools
    # Sent to the database once, then known to this process, then found kept by another.
    assert kept == ["inserted", "known", "found"]
    first = spans[0].tags
    assert first["tool_set.tools"] == len(unmeasured.tools)
    hits, misses = first["tool_set.spec_cache_hits"], first["tool_set.spec_cache_misses"]
    assert isinstance(hits, int) and isinstance(misses, int)
    assert hits + misses == len(unmeasured.tools)
    assert first["tool_set.serialized_bytes"] == len(unmeasured._canonical())
    assert {
        "tool_set.blocking_ms",
        "tool_set.blocking_cpu_ms",
        "tool_set.gc_gen2",
        "tool_set.describe_ms",
        "tool_set.specs_ms",
        "tool_set.hash_thread_ms",
        "tool_set.mark_ms",
        "tool_set.dump_thread_ms",
        "tool_set.insert_ms",
        "tool_set.keep_ms",
    } <= first.keys()
    # Counts, sizes and durations only: nothing of a tool or a person.
    assert all(
        type(value) in (int, float)
        for tags in spans
        for key, value in tags.tags.items()
        if key != "tool_set.kept"
    )


@pytest.mark.usefixtures("registry_db")
async def test_a_kept_tool_set_is_read_from_postgres_once_per_digest() -> None:
    from runtime_api.catalog import ToolSpec

    from openswe.agent_api import tool_sets
    from openswe.agent_api.tool_sets import ToolSet, ToolSetNotKeptError, purge_tool_sets
    from openswe.database import postgres

    tool_sets._read.clear()
    # Declared in the tool's own argument order, which JSONB does not keep.
    built = ToolSpec(
        name="lookup",
        description="Look it up.",
        parameters={
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "method": {"type": "string", "enum": ["GET", "POST"]},
                "headers": {"type": "object", "additionalProperties": {"type": "string"}},
                "data": {"type": "string"},
                "params": {"type": "object"},
                "timeout": {"type": "integer"},
            },
            "required": ["url"],
        },
    )
    digest = await ToolSet([built]).keep()

    reads = 0
    session = postgres.session

    def counted() -> object:
        nonlocal reads
        reads += 1
        return session()

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(postgres, "session", counted)
        first = await ToolSet.kept(digest)
        again = await ToolSet.kept(digest)
        assert first is again
        # Read back, the spec is the one built: a run sees the tool the same way whether
        # it reads the kept set or receives the specs as built.
        assert first.tools[0].model_dump_json() == built.model_dump_json()
        assert reads == 1
        # One no run reads any more is gone, and so never found again.
        with pytest.raises(ToolSetNotKeptError):
            await ToolSet.kept("0" * 64)
        with pytest.raises(ToolSetNotKeptError):
            await ToolSet.kept("0" * 64)
        assert reads == 3
    assert [tool.name for tool in first.search("look it up")] == ["lookup"]
    assert await purge_tool_sets() == 0
    tool_sets._read.clear()


@pytest.mark.usefixtures("registry_db")
async def test_one_tool_of_an_unread_set_resolves_as_the_index_does() -> None:
    from runtime_api.catalog import ToolSpec

    from openswe.agent_api import tool_sets
    from openswe.agent_api.tool_sets import ToolSet, ToolSetNotKeptError

    def spec(name: str, code_name: str | None = None) -> ToolSpec:
        parameters = {"type": "object", "properties": {"url": {"type": "string"}, "at": {}}}
        return ToolSpec(name=name, description=name, parameters=parameters, code_name=code_name)

    # Out of order, with a code name that is another tool's own name, and one excluded
    # whose names a tool the run may call also goes by.
    kept = ToolSet(
        [
            spec("zeta"),
            spec("hidden", "alpha"),
            spec("beta", "zeta"),
            spec("alpha", "hiddenToo"),
            spec("Zulu", "beta"),
        ],
        excluded=["hidden"],
    )
    digest = await kept.keep()
    names = ["alpha", "beta", "zeta", "Zulu", "hidden", "hiddenToo", "zulu", "", "missing"]

    tool_sets._read.clear()
    with pytest.MonkeyPatch.context() as unread:
        unread.setattr(ToolSet, "_from_stored", None)
        resolved = await asyncio.gather(*(ToolSet.resolved(digest, name) for name in names))
        assert digest not in tool_sets._read
        with pytest.raises(ToolSetNotKeptError):
            await ToolSet.resolved("0" * 64, "alpha")
    assert resolved == [kept.resolve(name) for name in names]
    assert [tool and tool.name for tool in resolved] == [
        "alpha", "Zulu", "beta", "Zulu", None, "alpha", None, None, None
    ]  # fmt: skip
    # Once the process has read the set, for a search, it answers from what it read.
    read = await ToolSet.kept(digest)
    assert await ToolSet.resolved(digest, "zeta") is read.resolve("zeta")
    tool_sets._read.clear()


@pytest.mark.usefixtures("registry_db")
async def test_the_tools_a_catalog_names_are_read_from_an_unread_set_as_the_set_lists_them() -> (
    None
):
    from runtime_api.catalog import ToolSpec

    from openswe.agent_api import tool_sets
    from openswe.agent_api.tool_sets import ToolSet, ToolSetNotKeptError

    def spec(name: str) -> ToolSpec:
        # Declared in the tool's own argument order, which JSONB does not keep.
        parameters = {"type": "object", "properties": {"url": {"type": "string"}, "at": {}}}
        return ToolSpec(name=name, description=name, parameters=parameters, grant="g")

    # Out of order, two by one name, and one the graph excludes, which a catalog may name.
    kept = ToolSet(
        [spec("zeta"), spec("hidden"), spec("beta"), spec("alpha"), spec("beta")],
        excluded=["hidden"],
    )
    digest = await kept.keep()
    names = ["zeta", "beta", "hidden", "missing"]

    tool_sets._read.clear()
    with pytest.MonkeyPatch.context() as unread:
        unread.setattr(ToolSet, "_from_stored", None)
        listed = await ToolSet.listed(digest, names)
        assert digest not in tool_sets._read
        assert await ToolSet.listed(digest, []) == []
        with pytest.raises(ToolSetNotKeptError):
            await ToolSet.listed("0" * 64, names)
    assert [tool.name for tool in listed] == ["beta", "beta", "hidden", "zeta"]
    assert [tool.model_dump_json() for tool in listed] == [
        tool.model_dump_json() for tool in kept.specs(names)
    ]
    # Once the process has read the set, for a search, it answers from what it read.
    read = await ToolSet.kept(digest)
    again = await ToolSet.listed(digest, names)
    assert all(a is b for a, b in zip(again, read.specs(names), strict=True))
    tool_sets._read.clear()


def test_a_tool_set_reads_the_same_whatever_order_its_schema_keys_arrive_in() -> None:
    from runtime_api.catalog import ToolSpec

    from openswe.agent_api.tool_sets import ToolSet

    def reversed_keys(value: object) -> object:
        if isinstance(value, dict):
            return {key: reversed_keys(value[key]) for key in reversed(list(value))}
        if isinstance(value, list):
            return [reversed_keys(item) for item in value]
        return value

    built = ToolSpec(
        name="http_request",
        description="Make an HTTP request.",
        parameters={
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "method": {"type": "string", "enum": ["GET", "POST"]},
                "headers": {"type": "object"},
                "data": {"type": "string"},
                "params": {"type": "object"},
                "timeout": {"type": "integer"},
            },
            "required": ["url", "method"],
        },
    )
    # As a store that keeps objects but not their key order hands the spec back.
    stored = ToolSpec.model_validate(reversed_keys(built.model_dump(mode="json")))

    assert stored.model_dump_json() == built.model_dump_json()
    assert ToolSet([stored]).digest == ToolSet([built]).digest
    # Lists keep their order: it can mean something, as in ``enum``.
    assert stored.parameters["required"] == ["url", "method"]


def test_a_catalog_names_its_specs_by_every_field_but_the_grant() -> None:
    """Runs share the specs a runtime read only where no field the runtime or the model
    reads differs; the grant alone is each run's own."""
    from runtime_api.catalog import Catalog, ToolSpec
    from runtime_api.connections import ConnectionRef
    from runtime_api.tool_messages import MessageView

    built = ToolSpec(name="lookup", description="Look it up.", parameters={"type": "object"})
    differing: dict[str, object] = {
        "name": "look_up",
        "description": "Look it up for Ada.",
        "parameters": {"type": "object", "required": ["query"]},
        "reads": ["messages"],
        "reads_all": True,
        "message_view": MessageView.SENDER,
        "code_name": "lookup",
        "mcp_target": "a" * 64,
        "seconds": 5.0,
        "connections": [ConnectionRef(slug="open-swe-github", owner="user")],
        "runtime_runs": True,
        "runs_last": True,
    }

    def digest(spec: ToolSpec) -> str | None:
        return Catalog(operations=[spec]).names_only().tool_specs_digest

    assert set(differing) == set(ToolSpec.model_fields) - {"grant"}
    for field, value in differing.items():
        assert digest(built.model_copy(update={field: value})) != digest(built), field
    assert digest(built.model_copy(update={"grant": "ada's"})) == digest(built)
    # A catalog that names no tools has no specs to name.
    assert Catalog().names_only().tool_specs_digest is None


def test_search_tools_ranks_name_matches_above_long_descriptions() -> None:
    from runtime_api.catalog import ToolSpec
    from runtime_api.tool_search import ToolIndex

    from openswe.agent_api.tool_sets import ToolSet

    def tool(name: str, description: str, code_name: str | None) -> ToolSpec:
        return ToolSpec(
            name=name,
            description=description,
            parameters={"type": "object", "properties": {"query": {"type": "string"}}},
            code_name=code_name,
        )

    # An integration's main tool is the one with the longest description.
    notion_search = (
        "Search Notion pages and databases, or look up a user by name or email. "
        + "Keep filters nested, use page size, and prefer the default relevance order. " * 20
    )
    tools = ToolSet(
        [
            tool("searchDatadogLogs", "Search raw Datadog log entries.", "searchDatadogLogs"),
            tool("get_datadog_metric", "Query metrics from Datadog.", "getDatadogMetric"),
            tool("save_issue", "Create or update a Linear issue.", "saveIssue"),
            tool("slack_reply", "Reply in Slack.", None),
            tool("mcp_notion_notion-search", notion_search, "mcpNotionNotionSearch"),
            tool(
                "mcp_notion_notion-search-sessions",
                "Search past agent sessions by topic.",
                "mcpNotionNotionSearchSessions",
            ),
            tool(
                "mcp_notion_notion-search-agents",
                "Search agents by name or description.",
                "mcpNotionNotionSearchAgents",
            ),
        ]
    )

    assert [spec.name for spec in tools.search("datadog logs")][:2] == [
        "searchDatadogLogs",
        "get_datadog_metric",
    ]
    assert tools.search("notion search")[0].name == "mcp_notion_notion-search"
    assert tools.search("mcpNotionNotionSearch")[0].name == "mcp_notion_notion-search"
    assert tools.search("kubernetes") == []
    # A `+word` keeps only the tools named for it: another service's tools never stand in.
    assert [spec.name for spec in tools.search("+notion search")] == [
        "mcp_notion_notion-search",
        "mcp_notion_notion-search-agents",
        "mcp_notion_notion-search-sessions",
    ]
    assert tools.search("+linear search issues") == []
    assert tools.search("+mcp_notion_notion-search")[0].name == "mcp_notion_notion-search"
    brief = ToolIndex.brief(tools.search("+notion search")[0])
    assert "\n" not in brief.description and len(brief.description) <= 200
    assert tools.resolve("saveIssue") == tools.resolve("save_issue") is not None
    for name, code_name, service in [
        ("mcp_github_create_issue", None, "GitHub"),
        ("mcp_GitHub_create_issue", None, "github"),
        ("mcp_hubspot_search", None, "HubSpot"),
        ("mcp_pagerduty_list_incidents", None, "PagerDuty"),
        ("create_issue", "mcpGithubCreateIssue", "github"),
        ("mcp_custom.tools-find_issue", None, "custom.tools-find"),
    ]:
        connected = tool(name, "Manage connected resources.", code_name)
        index = ToolIndex([connected, tool("datadog_search", "Search issues.", None)])
        assert index.search(f"+{service}") == [connected]
        assert index.search(f"+{service} search issues") == [connected]
        assert index.search(f"+{service}: search issues") == [connected]
        assert index.search(f"+{service}, search issues") == [connected]
        assert index.search(f"+{service} +missing search") == []
        assert index.search(f"+{service},+missing search") == []
        assert index.search(f"+{service},+{name} search") == [connected]


async def test_an_operation_gets_the_state_it_reads_and_answers_the_state_it_changed() -> None:
    """An operation is its tool's work alone: what it reads comes with the call, what it writes goes back."""
    from typing import Annotated

    from langchain_core.messages import ToolMessage
    from langchain_core.tools import InjectedToolCallId, tool
    from langgraph.prebuilt import InjectedState
    from langgraph.types import Command

    from openswe.agent_api.operations import Injections

    @tool
    def switch(
        route: Annotated[str | None, InjectedState("model_route")],
        call_id: Annotated[str, InjectedToolCallId],
    ) -> Command:
        """Switch to the performance model."""
        return Command(
            update={
                "requested_model": f"after-{route}",
                "messages": [ToolMessage(content="switched", tool_call_id=call_id)],
            }
        )

    reads = Injections.of(switch)
    result = await _Offering(switch).operate(
        RunOperation(name="switch", state={"model_route": "fast"}, request_id="call-1")
    )

    assert reads.reads == ["model_route"]
    assert not reads.reads_all
    assert result.content == "switched"
    assert result.state == {"requested_model": "after-fast"}


async def test_a_cancelled_operation_ends_the_call_rather_than_answering() -> None:
    from langchain_core.tools import tool
    from langgraph.errors import NodeCancelledError

    @tool
    async def wait() -> str:
        """Wait for something."""
        raise NodeCancelledError("tools")

    with pytest.raises(NodeCancelledError):
        await _Offering(wait).operate(RunOperation(name="wait", request_id="call-1"))


async def test_an_operation_that_runs_a_command_is_put_to_the_shell_guards_first() -> None:
    from langchain_core.tools import tool

    from openswe.middleware.pr_creation_guard import PullRequestCreationGuardMiddleware

    ran: list[str] = []

    @tool
    def background_execute(command: str) -> str:
        """Run a command in the background."""
        ran.append(command)
        return "started"

    parts = _Offering(background_execute, shell_guards=[PullRequestCreationGuardMiddleware()])

    refused = await parts.operate(
        RunOperation(
            name="background_execute",
            arguments={"command": "gh pr create --fill"},
            request_id="call-1",
        )
    )
    started = await parts.operate(
        RunOperation(
            name="background_execute", arguments={"command": "make test"}, request_id="call-2"
        )
    )

    assert refused.status == "error"
    assert "pr_creation_fallback_blocked" in str(refused.content)
    assert started.content == "started"
    assert ran == ["make test"]


async def _call_status(
    monkeypatch: pytest.MonkeyPatch, token: str, endpoint: str
) -> tuple[int, list[tuple[str, str]]]:
    """Call ``endpoint`` with ``token`` and report the status and what served it, as whom."""
    from runtime_api.catalog import Catalog
    from runtime_api.endpoint import Handlers, UnknownEndpointError
    from runtime_api.workers import ADOPT, Adopt, Adopted

    from openswe.agent_api import async_workers, server

    served: list[tuple[str, str]] = []

    async def graph(run: RemoteRun, called: str, body: object) -> dict[str, object]:
        if called not in {"prepare", "gateway_credential", "run_ended"}:
            raise UnknownEndpointError(called)
        served.append((called, run.thread_id))
        return {}

    async def adopt(grant: WorkerGrant, body: Adopt) -> Adopted:
        served.append(("adopt", grant.coordinator.thread_id))
        return Adopted(run_token="worker-token", catalog=Catalog())

    grants = Handlers[WorkerGrant]()
    grants.serve(ADOPT, adopt)
    monkeypatch.setattr(server, "_graphs", lambda: {"agent": graph})
    monkeypatch.setattr(async_workers, "GRANT_API", grants)
    scope: Scope = {
        "type": "http",
        "method": "POST",
        "path": f"/agent-api/{endpoint}",
        "path_params": {"endpoint": endpoint},
        "headers": [(b"authorization", f"Bearer {token}".encode())],
    }
    sent: list[Message] = []

    receive = _asgi_receive(
        b'{"thread_id": "worker", "instructions": "Fix it"}' if endpoint == "adopt" else b"{}"
    )

    async def send(message: Message) -> None:
        sent.append(message)

    await server.API(scope, receive, send)
    return sent[0]["status"], served


async def test_a_call_nests_under_the_runtime_span_that_made_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import MagicMock

    from langchain_core.tracers.langchain import LangChainTracer, wait_for_all_tracers
    from langgraph.runtime import Runtime
    from langsmith import Client
    from langsmith.run_trees import RunTree

    from openswe.agent_api import server
    from openswe.agent_api.runs import in_graph_context

    client = MagicMock(spec=Client)
    tracer = LangChainTracer(client=client, project_name="backend")

    async def graph(run: RemoteRun, called: str, body: object) -> dict[str, object]:
        async def operation(runtime: Runtime) -> dict[str, object]:  # noqa: ARG001
            return {}

        return await in_graph_context({"callbacks": [tracer], "run_name": called}, operation)

    monkeypatch.setattr(server, "_graphs", lambda: {"agent": graph})
    caller = RunTree(name="model", run_type="chain", project_name="turns")
    headers = caller.to_headers()
    token = sign_runtime_token(RemoteRun(thread_id="t", assistant_id="agent", configurable={}))
    scope: Scope = {
        "type": "http",
        "method": "POST",
        "path": "/agent-api/gateway_credential",
        "path_params": {"endpoint": "gateway_credential"},
        "headers": [
            (b"authorization", f"Bearer {token}".encode()),
            (b"langsmith-trace", headers["langsmith-trace"].encode()),
            (b"baggage", headers["baggage"].encode()),
        ],
    }
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    await server.API(scope, _asgi_receive(b"{}"), send)

    wait_for_all_tracers()
    assert sent[0]["status"] == 200
    [hook] = [
        run.kwargs
        for run in client.create_run.call_args_list
        if run.kwargs["parent_run_id"] is None or run.kwargs["parent_run_id"] == caller.id
    ]
    assert hook["name"] == "gateway_credential"
    assert hook["parent_run_id"] == caller.id
    assert hook["trace_id"] == caller.trace_id
    assert hook["session_name"] == "turns"


async def test_a_worker_grant_only_adopts_a_run_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coordinator = RemoteRun(thread_id="coordinator", assistant_id="agent", configurable={})
    grant = sign_worker_grant(WorkerGrant(coordinator=coordinator, request_id="call-1"))
    assert verify_worker_grant(grant).model_id is None
    # The model the coordinator picked for its worker rides in the grant, signed.
    picked = WorkerGrant(
        coordinator=coordinator, request_id="call-1", model_id="openai:gpt-6.2-sol", effort="high"
    )
    verified = verify_worker_grant(sign_worker_grant(picked))
    assert (verified.model_id, verified.effort) == ("openai:gpt-6.2-sol", "high")
    with pytest.raises(RuntimeTokenError):
        verify_runtime_token(grant)
    with pytest.raises(RuntimeTokenError):
        verify_worker_grant(sign_runtime_token(coordinator))

    assert await _call_status(monkeypatch, grant, "adopt") == (200, [("adopt", "coordinator")])
    for endpoint in (
        "catalog",
        "prepare",
        "gateway_credential",
        "operation",
        "run_ended",
        "launch_worker",
    ):
        assert await _call_status(monkeypatch, grant, endpoint) == (403, [])
    # A run token never adopts: only a launched worker's grant does.
    status, _ = await _call_status(monkeypatch, sign_runtime_token(coordinator), "adopt")
    assert status == 404


@pytest.mark.parametrize("endpoint", ["prepare", "gateway_credential"])
async def test_a_call_answers_under_the_auth_its_run_token_signed(
    monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    """The owner check compares with the auth the token signed, also in ``prepare``, which
    answers in a task of its own so a caller hanging up can cancel it."""
    from openswe.agent_api import server

    auth = RunAuth(thread_id="t", person=RunPerson(user_id="user-1", github_login="alice"))
    run = RemoteRun(
        thread_id="t",
        assistant_id="agent",
        configurable={"thread_id": "t", "github_login": "alice"},
        settings=RunSettings(auth=auth),
    )
    seen: list[RunAuth | None] = []

    async def graph(run: RemoteRun, called: str, body: object) -> dict[str, object]:
        seen.append(RunAuth.current(RunConfig.parse(run.configurable)))
        return {}

    monkeypatch.setattr(server, "_graphs", lambda: {"agent": graph})
    scope: Scope = {
        "type": "http",
        "method": "POST",
        "path": f"/agent-api/{endpoint}",
        "path_params": {"endpoint": endpoint},
        "headers": [(b"authorization", f"Bearer {sign_runtime_token(run)}".encode())],
    }
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    await server.API(scope, _asgi_receive(b"{}"), send)

    assert sent[0]["status"] == 200
    assert seen == [auth]
    assert RunAuth.current(RunConfig.parse(run.configurable)) is None


async def test_only_a_body_unlike_its_request_is_refused_and_a_failure_inside_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from pydantic import BaseModel
    from runtime_api.endpoint import Handlers
    from runtime_api.loop import PREPARE, Prepare, Prepared

    from openswe.agent_api import server

    class Strict(BaseModel):
        count: int

    async def prepare(run: RemoteRun, request: Prepare) -> Prepared:
        # A bug in the phase's own code, not in what MDA sent.
        Strict.model_validate({"count": "many"})
        return Prepared()

    handlers = Handlers[RemoteRun]()
    handlers.serve(PREPARE, prepare)

    async def graph(run: RemoteRun, endpoint: str, body: JsonValue) -> JsonValue:
        return await handlers.dispatch(endpoint, run, body)

    monkeypatch.setattr(server, "_graphs", lambda: {"agent": graph})
    token = sign_runtime_token(RemoteRun(thread_id="t", assistant_id="agent", configurable={}))

    async def status(body: bytes) -> int:
        scope: Scope = {
            "type": "http",
            "method": "POST",
            "path": "/agent-api/prepare",
            "path_params": {"endpoint": "prepare"},
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }
        sent: list[Message] = []

        receive = _asgi_receive(body)

        async def send(message: Message) -> None:
            sent.append(message)

        await server.API(scope, receive, send)
        return sent[0]["status"]

    assert await status(b'{"sandbox_id": 3}') == 422
    assert "Agent API call failed" not in caplog.text
    assert await status(b'{"sandbox_id": "sb-1"}') == 500
    assert "Agent API call failed" in caplog.text


@pytest.mark.parametrize("model_id", [None, "openai:gpt-6.2-sol"])
async def test_a_launch_grants_the_worker_the_model_its_coordinator_picked(
    monkeypatch: pytest.MonkeyPatch,
    model_id: str | None,
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from runtime_api.workers import Launch

    from openswe.agent_api import async_workers
    from openswe.tasks.service import Delegation

    coordinator = RemoteRun(thread_id="coordinator", assistant_id="agent", configurable={})
    authorize = AsyncMock(
        return_value=Delegation(MagicMock(), MagicMock(), "openai:gpt-6.2-sol", "high")
    )
    monkeypatch.setattr(async_workers.service, "authorize_async_worker", authorize)
    monkeypatch.setattr(async_workers.service.Actor, "resolve", AsyncMock(return_value="actor"))

    reply = await async_workers.launch(
        coordinator,
        Launch(
            tool_call_id="call-1",
            instructions="Review",
            model_id=model_id,
            user_requested=True,
            inherits_auto=model_id is None,
        ),
    )

    authorize.assert_awaited_once_with("actor", "call-1", "Review", model=model_id, effort=None)
    # The model as resolved, effort included, in the reply and the signed grant alike.
    assert (reply.model_id, reply.effort) == ("openai:gpt-6.2-sol", "high")
    assert reply.grant is not None
    grant = verify_worker_grant(reply.grant)
    assert (grant.model_id, grant.effort) == ("openai:gpt-6.2-sol", "high")
    assert grant.user_requested is True
    assert grant.inherits_auto is (model_id is None)


async def test_an_adopted_worker_acts_as_its_own_thread_never_its_coordinator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from runtime_api.catalog import Catalog
    from runtime_api.workers import Adopt

    from openswe.agent_api import async_workers
    from openswe.agent_api.run_catalog import RunCatalog, RunStart
    from openswe.prompts import prompt

    coordinator = RemoteRun(
        thread_id="coordinator",
        assistant_id="agent",
        configurable={"github_login": "owner", "source": "slack", "origin": "github"},
        metadata={"origin": "github"},
    )
    grant = WorkerGrant(
        coordinator=coordinator,
        request_id="call-1",
        model_id="google_genai:gemini-4-carbon",
        effort="high",
        user_requested=True,
        inherits_auto=True,
    )
    register = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(async_workers.service, "register_async_worker", register)
    monkeypatch.setattr(
        async_workers.service,
        "recipient_config",
        AsyncMock(return_value={"thread_id": "worker", "github_login": "owner"}),
    )
    monkeypatch.setattr(async_workers.service.Actor, "resolve", AsyncMock(return_value="actor"))
    planned = Catalog(skill_sources=["/skills/worker/"])
    started = RunStart(catalog=planned, settings=RunSettings(draft_prs=True))
    starting = AsyncMock(return_value=MagicMock(start=AsyncMock(return_value=started)))
    monkeypatch.setattr(RunCatalog, "of", starting)

    # The worker's first message: the assignment its launch rendered.
    assignment = prompt(
        "tasks/assignment", coordinator_thread_id="coordinator", instructions="Fix it"
    )
    reply = await async_workers.adopt(
        grant, Adopt(thread_id="worker", run_id="run-1", instructions=assignment)
    )

    adopted = verify_runtime_token(reply.run_token)
    assert adopted.thread_id == "worker"
    assert adopted.configurable["thread_id"] == "worker"
    assert adopted.metadata["origin"] == "github"
    assert adopted.configurable["origin"] == "github"
    # Planned as the worker's own run.
    assert reply.catalog == planned
    assert starting.await_args.args[1].thread_id == "worker"
    # The settings the worker's run starts with ride in its token.
    assert adopted.settings == RunSettings(draft_prs=True)
    # Registered on the model its coordinator picked, whichever side registers it first.
    register.assert_awaited_once_with(
        "actor",
        "call-1",
        "worker",
        "Fix it",
        model="google_genai:gemini-4-carbon",
        effort="high",
        user_requested=True,
        inherits_auto=True,
    )

    # Re-adopting after a drain preserves invocation_id and allows empty instructions.
    resumed = await async_workers.adopt(
        grant, Adopt(thread_id="worker", run_id="run-1", invocation_id="inv-1")
    )
    assert resumed.invocation_id == "inv-1"
    assert verify_runtime_token(resumed.run_token).configurable["invocation_id"] == "inv-1"
    assert register.await_args_list[-1].args == ("actor", "call-1", "worker", "")

    # Even a config-only resume (no invocation_id in request) derives the same invocation_id.
    config_only = await async_workers.adopt(grant, Adopt(thread_id="worker", run_id="run-1"))
    assert config_only.invocation_id == reply.invocation_id


async def test_a_replayed_launch_reports_the_worker_it_registered_and_stops_the_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from runtime_api.workers import Launched

    from openswe.agent_api import async_workers
    from openswe.tasks import store
    from openswe.threads import runtimes

    coordinator = RemoteRun(thread_id="coordinator", assistant_id="agent", configurable={})
    task = store.Task(title="Fix login", coordinator_thread_id="coordinator")
    first = store.TaskDelegation(
        worker_thread_id="first-worker",
        task_id=task.id,
        coordinator_thread_id="coordinator",
        instructions="Fix login",
        model="openai:gpt-6.1-sol",
        effort="low",
    )
    monkeypatch.setattr(
        async_workers.service,
        "register_async_worker",
        AsyncMock(side_effect=store.WorkerAlreadyLaunchedError(task, first)),
    )
    monkeypatch.setattr(async_workers.service.Actor, "resolve", AsyncMock(return_value="actor"))
    monkeypatch.setattr(
        async_workers.TaskCoordinationMiddleware,
        "for_thread",
        AsyncMock(return_value=async_workers.TaskCoordinationMiddleware("coordinator", None)),
    )
    client = MagicMock()
    client.runs.cancel = AsyncMock()
    mda = MagicMock(client=client)
    monkeypatch.setattr(runtimes.Runtimes, "mda", property(lambda self: mda))

    reply = await async_workers.launched(
        coordinator,
        Launched(
            tool_call_id="call-1",
            instructions="Fix login",
            worker_thread_id="second-worker",
            worker_run_id="run-2",
        ),
    )

    assert reply.worker["worker_thread_id"] == "first-worker"
    client.runs.cancel.assert_awaited_once_with("second-worker", "run-2")


async def test_a_registered_worker_tells_its_coordinators_run_the_task_it_now_coordinates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from runtime_api.workers import Launched

    from openswe.agent_api import async_workers
    from openswe.middleware.task_coordination import TaskCoordinationMiddleware
    from openswe.tasks import store
    from openswe.threads import runtimes

    coordinator = RemoteRun(thread_id="coordinator", assistant_id="agent", configurable={})
    task = store.Task(title="Fix login", coordinator_thread_id="coordinator")
    membership = store.TaskMembership(thread_id="coordinator", task_id=task.id, role="coordinator")
    coordination = TaskCoordinationMiddleware("coordinator", store.TaskContext(task, membership))
    for_thread = AsyncMock(return_value=coordination)
    monkeypatch.setattr(async_workers.TaskCoordinationMiddleware, "for_thread", for_thread)
    monkeypatch.setattr(
        async_workers.service,
        "register_async_worker",
        AsyncMock(return_value={"worker_thread_id": "worker"}),
    )
    monkeypatch.setattr(async_workers.service.Actor, "resolve", AsyncMock(return_value="actor"))
    client = MagicMock()
    client.runs.get = AsyncMock(return_value={"run_id": "run-1", "status": "running"})
    monkeypatch.setattr(runtimes.Runtimes, "mda", property(lambda self: MagicMock(client=client)))

    reply = await async_workers.launched(
        coordinator,
        Launched(
            tool_call_id="call-1",
            instructions="Fix login",
            worker_thread_id="worker",
            worker_run_id="run-1",
        ),
    )

    for_thread.assert_awaited_once_with("coordinator")
    assert reply.task_context == coordination.context_message()
    assert reply.task_context is not None and str(task.id) in reply.task_context

    # The worker is registered either way: a failed read only leaves the context out.
    for_thread.side_effect = RuntimeError("database down")
    again = await async_workers.launched(
        coordinator,
        Launched(
            tool_call_id="call-1",
            instructions="Fix login",
            worker_thread_id="worker",
            worker_run_id="run-1",
        ),
    )
    assert again.worker == {"worker_thread_id": "worker"}
    assert again.task_context is None


async def test_a_launched_run_that_ended_before_its_worker_was_registered_is_settled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from runtime_api.workers import Launched

    from openswe import completion
    from openswe.agent_api import async_workers
    from openswe.threads import runtimes

    coordinator = RemoteRun(thread_id="coordinator", assistant_id="agent", configurable={})
    monkeypatch.setattr(
        async_workers.service,
        "register_async_worker",
        AsyncMock(return_value={"worker_thread_id": "worker"}),
    )
    monkeypatch.setattr(async_workers.service.Actor, "resolve", AsyncMock(return_value="actor"))
    client = MagicMock()
    mda = MagicMock(client=client)
    monkeypatch.setattr(runtimes.Runtimes, "mda", property(lambda self: mda))
    settle = AsyncMock()
    monkeypatch.setattr(completion, "handle_run_completion", settle)
    body = Launched(
        tool_call_id="call-1",
        instructions="Fix login",
        worker_thread_id="worker",
        worker_run_id="run-1",
    )

    # Still running: its webhook reports it, to a registered worker.
    client.runs.get = AsyncMock(return_value={"run_id": "run-1", "status": "running"})
    await async_workers.launched(coordinator, body)
    settle.assert_not_awaited()

    # Its webhook came before the worker existed, so registering settles it.
    client.runs.get = AsyncMock(
        return_value={
            "run_id": "run-1",
            "status": "error",
            "error": "boom",
            "kwargs": {"context": {"origin": "github"}},
        }
    )
    await async_workers.launched(coordinator, body)
    settle.assert_awaited_once_with(
        {
            "thread_id": "worker",
            "run_id": "run-1",
            "status": "error",
            "metadata": None,
            "kwargs": {"context": {"origin": "github"}},
            "error": "boom",
        }
    )


@pytest.mark.parametrize(
    ("endpoint", "outcome"),
    [
        ("prepare", outcome)
        for outcome in (
            "disconnect",
            "disconnect_cancel",
            "cancel",
            "success",
            "unknown",
            "failure",
        )
    ]
    + [("operation", "finish"), ("run_ended", "finish")],
)
async def test_only_preparation_is_cancelled_on_disconnect(
    monkeypatch: pytest.MonkeyPatch, endpoint: str, outcome: str
) -> None:
    from runtime_api.endpoint import UnknownEndpointError

    started = asyncio.Event()
    finish = asyncio.Event()
    cleaning_up = asyncio.Event()
    allow_cleanup = asyncio.Event()
    cleaned_up = asyncio.Event()
    messages: asyncio.Queue[Message] = asyncio.Queue()
    messages.put_nowait({"type": "http.request", "body": b"{}", "more_body": False})
    sent: list[Message] = []

    async def graph(run: RemoteRun, name: str, body: JsonValue) -> JsonValue:
        try:
            started.set()
            if outcome == "finish":
                await finish.wait()
            if outcome in ("disconnect", "disconnect_cancel", "cancel"):
                await asyncio.Event().wait()
            if outcome == "unknown":
                raise UnknownEndpointError(name)
            if outcome == "failure":
                raise RuntimeError("checkout failed")
            return {"prepared": True}
        finally:
            cleaning_up.set()
            if outcome == "disconnect_cancel":
                await allow_cleanup.wait()
            await asyncio.sleep(0)
            cleaned_up.set()

    async def send(message: Message) -> None:
        sent.append(message)

    monkeypatch.setattr(server, "_graphs", lambda: {RUN.assistant_id: graph})
    scope: Scope = {
        "type": "http",
        "method": "POST",
        "path": f"/agent-api/{endpoint}",
        "headers": [],
        "path_params": {"endpoint": endpoint},
        "state": {"remote_run": RUN},
    }
    task = asyncio.create_task(server.api_endpoint(scope, messages.get, send))
    await asyncio.wait_for(started.wait(), 5)
    if outcome in ("disconnect", "disconnect_cancel", "finish"):
        messages.put_nowait({"type": "http.disconnect"})
    if outcome == "finish":
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        finish.set()
    if outcome == "disconnect_cancel":
        await asyncio.wait_for(cleaning_up.wait(), 5)
        task.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not task.done()
        allow_cleanup.set()
    if outcome in ("cancel", "disconnect_cancel"):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
    else:
        await asyncio.wait_for(task, 5)
    assert cleaned_up.is_set()
    if outcome in ("disconnect", "disconnect_cancel", "cancel"):
        assert sent == []
    else:
        assert (
            sent[0]["status"]
            == {"success": 200, "finish": 200, "unknown": 404, "failure": 500}[outcome]
        )
        assert (
            json.loads(sent[1]["body"])
            == {
                "success": {"prepared": True},
                "finish": {"prepared": True},
                "unknown": {"detail": "Unknown endpoint prepare"},
                "failure": {"error": "RuntimeError", "message": "checkout failed"},
            }[outcome]
        )


@pytest.mark.parametrize(
    ("name", "arguments", "method"),
    [
        (
            "walkthrough_plan_chunk",
            {"title": "Change", "show": [], "explanation": "Why"},
            "plan_chunk",
        ),
        ("walkthrough_split_hunks", {"files": []}, "split"),
        ("walkthrough_move_to_other", {"files": []}, "move_to_other"),
    ],
)
@pytest.mark.parametrize("moved", [False, True])
async def test_walkthrough_errors_end_only_a_scout_with_a_stale_head(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    arguments: dict[str, JsonValue],
    method: str,
    moved: bool,
) -> None:
    from unittest.mock import AsyncMock

    from langchain_core.tools import tool

    from openswe.tools import plan_walkthrough
    from openswe.walkthrough.plan import RangeError
    from openswe.walkthrough.record import PlanMovedError

    error = (
        PlanMovedError("the pull request moved on; start from its new head")
        if moved
        else RangeError("another planner just placed some of these lines; check again")
    )
    workspace = AsyncMock()
    getattr(workspace, method).side_effect = error
    monkeypatch.setattr(plan_walkthrough, "_workspace", AsyncMock(return_value=workspace))
    run = RUN.model_copy(update={"thread_id": "scout"})
    parts = _Offering(tool(getattr(plan_walkthrough, name)))
    state: dict[str, JsonValue] = {"scout_nothing_to_plan": False}

    result = await parts.operate(
        RunOperation(name=name, arguments=arguments, state=state, request_id="call-1"), run
    )

    # The flag is what ends the scout's run, in MDA's loop.
    if moved:
        assert result.state == {"scout_nothing_to_plan": True}
        assert json.loads(str(result.content))["success"] is False
    else:
        assert result.state == {}
        assert json.loads(str(result.content)) == {"success": False, "error": str(error)}


async def test_a_runs_sandbox_and_its_committer_are_read_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Who commits in the sandbox is read alongside the sandbox, not after it."""
    from runtime_api.sandbox_setup import GitIdentity

    from openswe.agent_api import run_sandbox
    from openswe.sandboxes.managed import ManagedSandbox
    from openswe.sandboxes.providers.langsmith import LangSmithCreateOptions

    started: dict[str, asyncio.Event] = {"sandbox": asyncio.Event(), "identity": asyncio.Event()}
    sandbox = ManagedSandbox(
        create=LangSmithCreateOptions(
            fs_capacity_bytes=1, idle_ttl_seconds=1, delete_after_stop_seconds=1
        ),
        sandbox_id="sandbox-1",
    )
    identity = GitIdentity(name="Ada", email="ada@users.noreply.github.com")

    async def managed(_self: run_sandbox.RunSandbox) -> ManagedSandbox:
        started["sandbox"].set()
        await started["identity"].wait()
        return sandbox

    async def git_identity(_self: run_sandbox.RunSandbox) -> GitIdentity:
        started["identity"].set()
        await started["sandbox"].wait()
        return identity

    monkeypatch.setattr(run_sandbox.RunSandbox, "managed", managed)
    monkeypatch.setattr(run_sandbox.RunSandbox, "git_identity", git_identity)

    # Each read waits for the other to start: read one after the other, they never finish.
    spec = await asyncio.wait_for(
        run_sandbox.RunSandbox({"configurable": {"thread_id": "t1"}}, reviews=False).spec(),
        timeout=5,
    )

    assert spec is not None
    assert spec.sandbox_id == "sandbox-1"
    assert spec.git_identity == identity


@pytest.mark.parametrize(
    ("configurable", "sandbox", "reviews", "expected"),
    [
        ({"repo": {"owner": "org", "name": "app"}}, {}, False, ["org/app"]),
        # The thread already worked in its sandbox.
        ({"repo": {"owner": "org", "name": "app"}}, {"sandbox_id": "sandbox-1"}, False, []),
        # A task worker's sandbox is its coordinator's.
        ({"repo": {"owner": "org", "name": "app"}}, {"thread_id": "coordinator"}, False, []),
        ({"repo": {"owner": "org", "name": "app"}}, {}, True, []),
        ({"repo": {"owner": "org", "name": "app"}, "eval": True}, {}, False, []),
        ({}, {}, False, []),
    ],
)
async def test_only_a_threads_new_sandbox_refreshes_its_repositorys_checkout(
    monkeypatch: pytest.MonkeyPatch,
    configurable: dict[str, object],
    sandbox: dict[str, str],
    reviews: bool,
    expected: list[str],
) -> None:
    from openswe.agent_api import run_sandbox
    from openswe.sandboxes.managed import ManagedSandbox
    from openswe.sandboxes.providers.langsmith import LangSmithCreateOptions

    async def managed(_self: run_sandbox.RunSandbox) -> ManagedSandbox:
        return ManagedSandbox(
            create=LangSmithCreateOptions(
                fs_capacity_bytes=1, idle_ttl_seconds=1, delete_after_stop_seconds=1
            ),
            **sandbox,
        )

    async def git_identity(_self: run_sandbox.RunSandbox) -> GitIdentity:
        return GitIdentity()

    monkeypatch.setattr(run_sandbox.RunSandbox, "managed", managed)
    monkeypatch.setattr(run_sandbox.RunSandbox, "git_identity", git_identity)

    spec = await run_sandbox.RunSandbox(
        {"configurable": {"thread_id": "t1", **configurable}}, reviews=reviews
    ).spec()

    assert spec.refresh_checkouts == expected


@pytest.mark.parametrize("fails", [False, True])
async def test_a_failed_sandbox_read_drops_its_committer_read(
    monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    """A failed sandbox read stops the committer read, and fails with its own error."""
    from runtime_api.sandbox_setup import GitIdentity

    from openswe.agent_api import run_sandbox

    reading = asyncio.Event()
    ended: list[str] = []

    async def managed(_self: run_sandbox.RunSandbox) -> None:
        await reading.wait()
        raise LookupError("the sandbox could not be read")

    async def git_identity(_self: run_sandbox.RunSandbox) -> GitIdentity:
        reading.set()
        try:
            if fails:
                raise RuntimeError("the owner could not be read")
            await asyncio.Event().wait()
        finally:
            ended.append("read")
        return GitIdentity()

    monkeypatch.setattr(run_sandbox.RunSandbox, "managed", managed)
    monkeypatch.setattr(run_sandbox.RunSandbox, "git_identity", git_identity)

    with pytest.raises(LookupError):
        await asyncio.wait_for(
            run_sandbox.RunSandbox({"configurable": {"thread_id": "t1"}}, reviews=False).spec(),
            timeout=5,
        )

    assert ended == ["read"]


async def test_cancelling_a_run_start_while_it_drops_the_committer_read_still_cancels_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stopping the committer read after a failed sandbox read doesn't swallow the run start's
    own cancellation."""
    from runtime_api.sandbox_setup import GitIdentity

    from openswe.agent_api import run_sandbox

    reading = asyncio.Event()
    dropping = asyncio.Event()
    release = asyncio.Event()

    async def managed(_self: run_sandbox.RunSandbox) -> None:
        await reading.wait()
        raise LookupError("the sandbox could not be read")

    async def git_identity(_self: run_sandbox.RunSandbox) -> GitIdentity:
        reading.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            dropping.set()
            await release.wait()
            raise
        return GitIdentity()

    monkeypatch.setattr(run_sandbox.RunSandbox, "managed", managed)
    monkeypatch.setattr(run_sandbox.RunSandbox, "git_identity", git_identity)

    start = asyncio.ensure_future(
        run_sandbox.RunSandbox({"configurable": {"thread_id": "t1"}}, reviews=False).spec()
    )
    await asyncio.wait_for(dropping.wait(), timeout=5)
    start.cancel()
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(start, timeout=5)


async def test_langsmith_cloud_run_delegates_to_credential_isolated_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from openswe.agent_api import run_sandbox

    create = AsyncMock(return_value="managed-cloud")
    monkeypatch.setattr(run_sandbox.ManagedSandbox, "for_thread", create)
    result = await run_sandbox.RunSandbox(
        {
            "configurable": {
                "thread_id": "cloud-thread",
                "github_linked": False,
                "user_id": "019abcde-0000-7000-8000-000000000001",
            }
        },
        reviews=False,
    ).managed()
    assert result == "managed-cloud"
    assert create.call_args.args[0] == "cloud-thread"


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ({"visibility": "private"}, "private"),
        ({"visibility": "public"}, "public"),
        ({}, "public"),
        ({"visibility": "shared"}, "private"),
    ],
)
async def test_a_runs_trace_names_its_threads_visibility(
    monkeypatch: pytest.MonkeyPatch, metadata: dict[str, object], expected: str
) -> None:
    """A thread that names no visibility is public and one naming any other is private,
    as access checks treat them."""
    from openswe.agent_api import run_catalog

    async def thread(thread_id: str) -> dict[str, object]:
        return {"thread_id": thread_id, "metadata": metadata}

    monkeypatch.setattr(run_catalog, "read_thread", thread)

    assert await run_catalog.RunCatalog.thread_visibility("t") == expected


async def test_an_unindexed_threads_run_names_no_visibility(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A thread that can't be read leaves the trace without a visibility, not a guess."""
    from openswe.agent_api import run_catalog

    async def missing(thread_id: str) -> dict[str, object]:
        raise LookupError(thread_id)

    monkeypatch.setattr(run_catalog, "read_thread", missing)

    assert await run_catalog.RunCatalog.thread_visibility("t") is None


@pytest.mark.usefixtures("registry_db")
async def test_a_tool_results_images_are_kept_once_for_the_state_read_to_link() -> None:
    import base64

    from langchain_core.messages import ToolMessage, message_to_dict
    from runtime_api.loop import ToolResultReport

    from openswe.threads import index
    from openswe.threads.attachments import ThreadAttachments

    shot = b"\x89PNG" + bytes(range(256)) * 32
    result = ToolMessage(
        content=[
            {"type": "text", "text": "Screenshot of the page."},
            {"type": "image", "base64": base64.b64encode(shot).decode(), "mime_type": "image/png"},
        ],
        tool_call_id="shot-1",
    )
    report = ToolResultReport(
        run_id="run-1", name="screenshot", tool_call_id="shot-1", result=message_to_dict(result)
    )
    # A report that lands after its thread was deleted keeps nothing.
    await TokenRun.answer(AgentKind(), RUN, "tool_result", report.model_dump(mode="json"))
    assert (await ThreadAttachments.of(RUN.thread_id)).listed == {}

    await index.create(RUN.thread_id, runtime="mda", metadata={"source": "dashboard"})
    # A report delivered again stores nothing new.
    for _ in range(2):
        await TokenRun.answer(AgentKind(), RUN, "tool_result", report.model_dump(mode="json"))

    stored = await ThreadAttachments.of(RUN.thread_id)
    [(key, [copy])] = stored.listed.items()
    assert key == ("shot-1", 0)
    assert (copy.mime_type, copy.size) == ("image/png", len(shot))
