"""An agent turn's preparation and the record of its start, with the services they read faked.

Covers the identity data ``record_agent_run`` hands to ``record_agent_invocation_usage``
across public and private thread scopes, including the public GitHub profile lookup
hit / null-name / failure / cache paths, and the system prompt a thread keeps from
one turn to the next.
"""

import json
import logging
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime
from runtime_api.loop import RunStarted

import openswe.server as server
from openswe.agent_api import agent
from openswe.agent_api.tokens import AgentTurnSettings, RunSettings
from openswe.execution import ExecutionProfile
from openswe.middleware.prepare_run import PrepareRunState
from openswe.prompt import SystemPrompt, TurnContext, construct_system_prompt
from openswe.prompts import prompt as prompt_text
from openswe.sandboxes.providers.langsmith import LangSmithCreateOptions, TimeoutLangSmithSandbox
from openswe.utils import ttl_cache

_INSTALLATION_TOKEN = "installation-token"


class _FakeResponse:
    def __init__(self, status_code: int, payload: Any = None) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> Any:
        if self._payload is None:
            raise json.JSONDecodeError("empty", "", 0)
        return self._payload


class _FakeGitHubClient:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self._responses = list(responses)
        self.requests: list[str] = []

    async def __aenter__(self) -> _FakeGitHubClient:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.requests.append(url)
        return self._responses.pop(0)


class _ReadyProxy:
    def follow(self, _sandbox_id: object) -> None:
        pass

    async def ready(self) -> Any:
        return MagicMock()


@pytest.fixture(autouse=True)
def _clear_public_profile_cache() -> None:
    ttl_cache.clear()


@pytest.fixture
def github_client(monkeypatch: pytest.MonkeyPatch) -> _FakeGitHubClient:
    client = _FakeGitHubClient([])
    import openswe.utils.authorship as authorship

    monkeypatch.setattr(authorship.httpx2, "AsyncClient", lambda *a, **kw: client)
    return client


def _turn(config: dict[str, Any], *, credential_login: str | None = None) -> AgentTurnSettings:
    return AgentTurnSettings(
        profile_login=config["configurable"].get("github_login"),
        credential_login=credential_login,
        title_model_id="openai:gpt-5",
    )


def _middleware(config: dict[str, Any]) -> server.PrepareAgentRunMiddleware:
    return server.PrepareAgentRunMiddleware(
        cast(Any, config), _turn(config), repo_instructions=None
    )


@pytest.fixture
def prepare_harness(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    # Public threads resolve the bot installation token; private threads resolve
    # the verified owner's OAuth token.
    harness: dict[str, Any] = {"recorded": None, "github_token": _INSTALLATION_TOKEN}

    async def fake_resolve_github_token(config: Any, thread_id: str) -> tuple[str, str | None]:
        return harness["github_token"], None

    monkeypatch.setattr(server, "resolve_github_token", fake_resolve_github_token)

    async def fake_record_agent_invocation_usage(**kwargs: Any) -> None:
        harness["recorded"] = kwargs

    monkeypatch.setattr(server, "record_agent_invocation_usage", fake_record_agent_invocation_usage)
    monkeypatch.setattr(server, "schedule_thread_title_generation", lambda **kwargs: None)

    monkeypatch.setattr(
        server, "get_or_create_sandbox_backend_proxy", lambda thread_id: _ReadyProxy()
    )
    monkeypatch.setattr(server, "get_sandbox_metadata", AsyncMock(return_value={}))

    async def fake_work_dir(backend: Any) -> str:
        return "/workspace"

    monkeypatch.setattr(server, "resolve_sandbox_work_dir", fake_work_dir)
    monkeypatch.setattr(server, "cached_settings", AsyncMock(return_value={}))
    monkeypatch.setattr(server, "_resolve_prompt_default_repo", _async_none)
    monkeypatch.setattr(server, "_resolve_user_custom_instructions", _async_none)
    monkeypatch.setattr(server, "_thread_participant_identities", _async_list)
    monkeypatch.setattr(
        server, "construct_system_prompt", lambda *args, **kwargs: SystemPrompt("system prompt", "")
    )

    class _Threads:
        async def get(self, thread_id: str) -> dict[str, Any]:
            return {"thread_id": thread_id, "metadata": harness["thread_metadata"]}

        async def update(self, **kwargs: Any) -> None:
            harness["thread_update"] = kwargs

    monkeypatch.setattr(server, "client", MagicMock(threads=_Threads()))
    return harness


async def _async_none(*args: Any, **kwargs: Any) -> None:
    return None


async def _async_list(*args: Any, **kwargs: Any) -> list[Any]:
    return []


def _slack_config(**extra: Any) -> dict[str, Any]:
    configurable: dict[str, Any] = {
        "thread_id": "thread-1",
        "source": "slack",
        "github_login": "mason-gh",
        "invocation_id": "inv-1",
        "slack_thread": {
            "channel_id": "C1",
            "thread_ts": "1.2",
            "triggering_user_id": "U1",
            "triggering_user_name": "Mason Slack",
        },
    }
    configurable.update(extra)
    return {"configurable": configurable}


async def _record(config: dict[str, Any], turn: AgentTurnSettings) -> None:
    started = RunStarted(run_id="run-1", model_id="openai:gpt-5")
    await server.record_agent_run(cast(Any, config), turn, started, carried=False)


async def test_a_thread_that_cannot_be_updated_still_records_the_runs_usage(
    prepare_harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Usage records the run's completion only once its start is there."""
    monkeypatch.setattr(server.client.threads, "update", AsyncMock(side_effect=RuntimeError))

    await _record(_slack_config(), _turn(_slack_config()))

    assert prepare_harness["recorded"]["invocation_id"] == "inv-1"


async def test_an_automation_runs_usage_is_its_creators(
    prepare_harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An automation run has no sender of its own, so usage credits whoever created it."""
    from openswe.run_config import RunConfig
    from openswe.users import User, UserIdentity

    creator = User(
        identities=[
            UserIdentity(provider="github", external_id="7", login="alice"),
            UserIdentity(provider="slack", external_id="U7", email="alice@example.com"),
        ]
    )
    monkeypatch.setattr(RunConfig, "automation_creator", AsyncMock(return_value=creator))
    prepare_harness["thread_metadata"] = {"owner_type": "system", "visibility": "public"}
    config = {
        "configurable": {
            "thread_id": "thread-1",
            "source": "schedule",
            "schedule_id": "sched-1",
            "invocation_id": "inv-1",
        }
    }

    await _record(config, _turn(config))

    recorded = prepare_harness["recorded"]
    assert recorded["github_login"] == "alice"
    assert recorded["user_email"] == "alice@example.com"


async def test_an_automation_runs_usage_uses_the_creator_recorded_on_its_thread(
    prepare_harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The creator recorded on the thread at dispatch wins, so a deleted automation still credits them."""
    from uuid import uuid4

    from openswe.schedules import store
    from openswe.users import User, UserIdentity

    creator = User(
        id=uuid4(),
        identities=[
            UserIdentity(provider="github", external_id="7", login="alice"),
            UserIdentity(provider="slack", external_id="U7", email="alice@example.com"),
        ],
    )

    async def by_id(user_id: Any) -> User | None:
        return creator if user_id == creator.id else None

    monkeypatch.setattr(User, "get", by_id)
    reread = AsyncMock(return_value=None)
    monkeypatch.setattr(store, "get_agent_schedule", reread)
    prepare_harness["thread_metadata"] = {
        "owner_type": "system",
        "visibility": "public",
        "schedule_id": "sched-1",
        "automation_creator_user_id": str(creator.id),
    }
    monkeypatch.setattr(
        store,
        "schedule_thread_metadata",
        AsyncMock(return_value=prepare_harness["thread_metadata"]),
    )
    config = {
        "configurable": {
            "thread_id": "thread-1",
            "source": "schedule",
            "schedule_id": "sched-1",
            "automation_creator_user_id": str(uuid4()),
            "invocation_id": "inv-1",
        }
    }

    await _record(config, _turn(config))

    recorded = prepare_harness["recorded"]
    assert recorded["github_login"] == "alice"
    assert recorded["user_email"] == "alice@example.com"
    reread.assert_not_awaited()


async def test_private_scope_uses_oauth_identity_and_skips_public_lookup(
    prepare_harness: dict[str, Any], github_client: _FakeGitHubClient
) -> None:
    prepare_harness["github_token"] = "oauth-token"
    prepare_harness["thread_metadata"] = {"visibility": "private", "owner_login": "mason-gh"}
    github_client._responses.append(
        _FakeResponse(
            200, {"id": 7, "login": "mason-gh", "name": "Mason", "email": "m@example.com"}
        )
    )

    config = _slack_config()
    await _record(config, _turn(config, credential_login="mason-gh"))

    assert github_client.requests == ["https://api.github.com/user"]
    recorded = prepare_harness["recorded"]
    assert recorded["github_user_id"] == 7
    assert recorded["display_name"] == "Mason"
    assert recorded["display_name_source"] == "github"


async def test_public_scope_resolves_profile_via_installation_token(
    prepare_harness: dict[str, Any], github_client: _FakeGitHubClient, monkeypatch
) -> None:
    prepare_harness["thread_metadata"] = {"visibility": "public"}

    async def fake_token(**kwargs: Any) -> str:
        return _INSTALLATION_TOKEN

    monkeypatch.setattr("openswe.github.app.get_github_app_installation_token", fake_token)
    github_client._responses.extend(
        [
            _FakeResponse(401, {"message": "Bad credentials"}),
            _FakeResponse(200, {"id": 99, "login": "mason-gh", "name": "Mason Example"}),
        ]
    )

    config = _slack_config()
    await _record(config, _turn(config))

    assert github_client.requests == [
        "https://api.github.com/user",
        "https://api.github.com/users/mason-gh",
    ]
    recorded = prepare_harness["recorded"]
    assert recorded["github_user_id"] == 99
    assert recorded["display_name"] == "Mason Example"
    assert recorded["display_name_source"] == "github"

    # A second run on another thread reuses the cached profile lookup.
    config = _slack_config(thread_id="thread-2", invocation_id="inv-2")
    github_client._responses.append(_FakeResponse(401, {"message": "Bad credentials"}))
    await _record(config, _turn(config))
    assert github_client.requests == [
        "https://api.github.com/user",
        "https://api.github.com/users/mason-gh",
        "https://api.github.com/user",
    ]
    assert prepare_harness["recorded"]["github_user_id"] == 99


@pytest.mark.parametrize(
    ("worker", "pending_files", "opened", "expected"),
    [
        (True, False, "sandbox-test", "/workspace"),
        (False, True, "sandbox-test", "/workspace"),
        (True, False, None, "/home/robin"),
    ],
)
async def test_prepare_probes_only_when_mda_did_not_open_the_bound_sandbox(
    prepare_harness: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
    worker: bool,
    pending_files: bool,
    opened: str | None,
    expected: str,
) -> None:
    prepare_harness["thread_metadata"] = {}
    host = {"sandbox_owner": "mda", "sandbox_id": "sandbox-test"}
    bound: dict[str, object] = {**host}
    if worker:
        bound = {
            "sandbox_id": "sandbox-test",
            "task_id": "task-1",
            "sandbox_host_thread_id": "host",
        }
    if pending_files:
        bound["slack_files_pending"] = [{"path": "/workspace/.open-swe/slack-files/brief.txt"}]
    metadata = {"thread-1": bound, "host": host}
    monkeypatch.setattr(server, "get_sandbox_metadata", AsyncMock(side_effect=metadata.__getitem__))
    monkeypatch.setattr(agent, "load_thread_settings", AsyncMock(return_value={}))
    probe = AsyncMock(return_value="/home/robin")
    monkeypatch.setattr(server, "resolve_sandbox_work_dir", probe)
    upload = AsyncMock()
    monkeypatch.setattr(server, "upload_files", upload)
    attach = AsyncMock(return_value=MagicMock())
    proxy = _ReadyProxy()
    monkeypatch.setattr(proxy, "ready", attach)
    monkeypatch.setattr(server, "get_or_create_sandbox_backend_proxy", lambda _: proxy)

    config = cast(RunnableConfig, _slack_config(github_login=None))
    turn = AgentTurnSettings(
        title_model_id="openai:gpt-5", coordinator_thread_id="host" if worker else None
    )
    [prepare] = await agent.AgentKind().preparation(
        config, RunSettings(agent=turn), sandbox_id=opened
    )
    prepared = await prepare.abefore_agent({"messages": [HumanMessage("Help me")]}, Runtime())

    assert prepared is not None and prepared["work_dir"] == expected
    if pending_files:
        upload.assert_awaited_once_with("thread-1", bound, attach.return_value)
    if opened is not None:
        probe.assert_not_awaited()
        if not pending_files:
            attach.assert_not_awaited()


async def test_a_run_without_memory_keeps_the_prompt_and_gets_a_note(
    prepare_harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "construct_system_prompt", construct_system_prompt)
    config = {"configurable": {"thread_id": "thread-1", "source": "github"}}
    kept = cast(
        PrepareRunState,
        {
            **construct_system_prompt(repo_guidance=False).state(),
            "messages": [HumanMessage("Check the change")],
        },
    )

    def prepare(memory_guidance: bool) -> server.PrepareAgentRunMiddleware:
        return server.PrepareAgentRunMiddleware(
            cast(RunnableConfig, config),
            _turn(config),
            repo_instructions=None,
            memory_guidance=memory_guidance,
        )

    without = await prepare(False)._prepare(kept, Runtime())

    assert "rendered_system_prompt" not in without
    told = [message["content"] for message in cast(list[dict[str, str]], without["messages"])]
    assert AnyContext("environment", "Memory is not available") in told
    back = cast(
        PrepareRunState,
        {**kept, "messages": [*kept["messages"], *(HumanMessage(text) for text in told)]},
    )
    with_memory = await prepare(True)._prepare(back, Runtime())
    environment = [
        message["content"]
        for message in cast(list[dict[str, str]], with_memory["messages"])
        if message["content"] == AnyContext("environment", "")
    ]
    assert environment and "Memory is not available" not in environment[0]


async def test_a_thread_keeps_its_system_prompt_while_each_turn_says_where_it_came_from(
    prepare_harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any change to the system prompt misses the model provider's cache for the whole thread."""
    monkeypatch.setattr(server, "construct_system_prompt", construct_system_prompt)
    monkeypatch.setattr(server, "cached_settings", AsyncMock(return_value={}))
    prepare_harness["thread_metadata"] = {}
    backend = TimeoutLangSmithSandbox(MagicMock(name="sandbox-test"))
    proxy = _ReadyProxy()
    monkeypatch.setattr(proxy, "ready", AsyncMock(return_value=backend))
    monkeypatch.setattr(server, "get_or_create_sandbox_backend_proxy", lambda _: proxy)
    runtime = cast(Runtime[Any], MagicMock())
    asked = HumanMessage(content="Fix the login", id="human-1")

    from_slack = await _middleware(_slack_config())._prepare(
        cast(PrepareRunState, {"messages": [asked]}), runtime
    )
    said = cast(list[dict[str, str]], from_slack["messages"])
    first_reset = backend._git_identity_pending
    assert first_reset is not None
    told = [HumanMessage(content=message["content"]) for message in said]
    later = cast(
        PrepareRunState,
        {
            **{key: value for key, value in from_slack.items() if key != "messages"},
            "messages": [asked, *told, AIMessage(content="Done."), HumanMessage("And signup?")],
        },
    )
    dashboard = {"thread_id": "thread-1", "source": "dashboard", "invocation_id": "inv-2"}
    from_dashboard = await _middleware({"configurable": dashboard})._prepare(later, runtime)
    assert backend._git_identity_pending is not None
    assert backend._git_identity_pending != first_reset

    system_prompt = cast(str, from_slack["rendered_system_prompt"])
    assert "triggered from Slack" not in system_prompt and "/workspace" not in system_prompt
    assert [message["content"] for message in said] == [
        AnyContext("environment", "/workspace"),
        AnyContext("source", "triggered from Slack"),
    ]
    # Only what changed is told again, and the prompt is not rendered again.
    assert "rendered_system_prompt" not in from_dashboard
    assert [
        message["content"] for message in cast(list[dict[str, str]], from_dashboard["messages"])
    ] == [AnyContext("source", "handled in the dashboard")]

    # A thread whose prompt came from before it was fixed for good renders it once more.
    legacy = {**later, "system_prompt_fixed": None}
    rerendered = await _middleware({"configurable": dashboard})._prepare(
        cast(PrepareRunState, legacy), runtime
    )
    assert rerendered["rendered_system_prompt"] == system_prompt

    profile = ExecutionProfile(
        create=LangSmithCreateOptions.resolve(),
        instructions="Global execution guidance.",
        repos=["acme/global"],
    )
    with ExecutionProfile.bind(profile):
        activated = await _middleware({"configurable": dashboard})._prepare(later, runtime)
        active = cast(PrepareRunState, {**later, **activated})
        activated_prompt = activated["rendered_system_prompt"]
        assert isinstance(activated_prompt, str)
        assert "Global execution guidance." in activated_prompt
        assert active["rendered_thread_prompt"] == later["rendered_thread_prompt"]
        unchanged = await _middleware({"configurable": dashboard})._prepare(active, runtime)
        assert "rendered_system_prompt" not in unchanged
    edited = profile.model_copy(update={"instructions": "Updated global guidance."})
    with ExecutionProfile.bind(edited):
        updated = await _middleware({"configurable": dashboard})._prepare(active, runtime)
        updated_prompt = updated["rendered_system_prompt"]
        assert isinstance(updated_prompt, str)
        assert "Updated global guidance." in updated_prompt
        assert updated["rendered_thread_prompt"] == later["rendered_thread_prompt"]
    pre_segment = dict(later)
    pre_segment.pop("rendered_execution_prompt", None)
    pre_segment.pop("rendered_thread_prompt", None)
    with ExecutionProfile.bind(profile):
        migrated = await _middleware({"configurable": dashboard})._prepare(
            cast(PrepareRunState, pre_segment), runtime
        )
        migrated_prompt = migrated["rendered_system_prompt"]
        assert isinstance(migrated_prompt, str)
        assert "Global execution guidance." in migrated_prompt
        assert migrated["rendered_thread_prompt"] == later["rendered_thread_prompt"]


def test_threads_share_their_system_prompt_up_to_what_only_each_says() -> None:
    """A new thread's first call reads the shared part from the cache another wrote."""
    first = construct_system_prompt(
        dashboard_base_url="https://dashboard.invalid",
        artifact_url="https://dashboard.invalid/threads/1/plan",
        default_repo={"owner": "acme", "name": "api"},
        repo_custom_instructions="Run make test.",
        admin=True,
        sole_writer=True,
        continued_from_collaborative=True,
    )
    second = construct_system_prompt(
        dashboard_base_url="https://dashboard.invalid",
        artifact_url="https://dashboard.invalid/threads/2/plan",
    )

    assert first.shared == second.shared
    assert "https://dashboard.invalid/threads/1/plan" in first.thread


class AnyContext:
    """A ``run`` context block with ``context_id`` that says ``text``."""

    def __init__(self, context_id: str, text: str) -> None:
        self._opening = f'<dynamic-context kind="run" id="{context_id}">'
        self._text = text

    def __eq__(self, other: object) -> bool:
        return isinstance(other, str) and other.startswith(self._opening) and self._text in other

    def __repr__(self) -> str:
        return f"AnyContext({self._opening!r}, {self._text!r})"


def test_repository_workflows_come_only_with_a_repository() -> None:
    """A thread with no repository leaves out the repository and pull request workflows."""
    with_repo = construct_system_prompt(repo_guidance=True)
    without = construct_system_prompt(repo_guidance=False)
    for heading in (
        "### Committing Changes and Opening Pull Requests",
        "### Dependencies",
        "### Working with Code",
        "Before any task that changes code, follow the repository setup steps",
    ):
        assert heading in with_repo.shared
        assert heading not in without.shared
    assert "No repository is bound to this thread" not in with_repo.shared
    assert "No repository is bound to this thread" in without.shared
    assert "`open_pull_request` tool" in without.shared
    assert len(without.shared) < len(with_repo.shared) - 10_000

    assert "#### Repository Setup Steps" in TurnContext(working_dir="/work").environment()
    bare = TurnContext(working_dir="/work", repo_guidance=False)
    assert "#### Repository Setup Steps" not in bare.environment()
    assert "/work/<repo>" in bare.environment()
    assert bare.source_guidance() == TurnContext(working_dir="/work").source_guidance()


def test_a_prompt_kept_from_before_the_guidance_was_conditional_carries_it() -> None:
    without = construct_system_prompt(repo_guidance=False)
    assert without.state()["rendered_prompt_repo_guidance"] is False
    assert SystemPrompt.from_state(without.state()) == without
    # A prompt with the guidance keeps the state a thread from before this change has.
    legacy = construct_system_prompt().state()
    assert "rendered_prompt_repo_guidance" not in legacy
    kept = SystemPrompt.from_state(legacy)
    assert kept is not None and kept.repo_guidance
    assert SystemPrompt.execution_update(legacy, None, execution="") == {}


def test_appended_repository_workflows_match_the_system_prompt() -> None:
    block = TurnContext(working_dir="/work", repo_guidance_context=True).messages(set())[0]
    assert block["content"] == AnyContext("repo-guidance", "now works in a repository")
    shared = construct_system_prompt(repo_guidance=True).shared
    for section in ("system/dependencies", "system/commit-pr", "system/working-with-code"):
        text = prompt_text(section)
        assert text in shared
        assert text in block["content"]
    setup = prompt_text("system/repository-setup")
    assert setup in shared and setup in block["content"]
    assert TurnContext(working_dir="/work").messages(set()) == TurnContext(
        working_dir="/work", repo_guidance_context=False
    ).messages(set())


async def test_a_thread_given_a_repository_later_keeps_its_prompt_and_is_told_once(
    prepare_harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Binding a repository mid-thread appends the workflows and leaves the prompt as it was."""
    monkeypatch.setattr(server, "construct_system_prompt", construct_system_prompt)

    async def run_repo(cfg: Any) -> dict[str, str] | None:
        return cfg.repo.model_dump() if cfg.repo else None

    monkeypatch.setattr(server, "_resolve_prompt_default_repo", run_repo)
    prepare_harness["thread_metadata"] = {}
    runtime = cast(Runtime[Any], MagicMock())
    dashboard = {"thread_id": "thread-1", "source": "dashboard", "github_login": "mason-gh"}

    def turn(state: dict[str, Any], prepared: dict[str, Any], ask: str) -> dict[str, Any]:
        told = [HumanMessage(content=m["content"]) for m in prepared.get("messages", [])]
        return {
            **state,
            **{key: value for key, value in prepared.items() if key != "messages"},
            "messages": [*state.get("messages", []), *told, HumanMessage(ask)],
        }

    async def prepare(state: dict[str, Any], invocation: str, **extra: Any) -> dict[str, Any]:
        config = {"configurable": {**dashboard, "invocation_id": invocation, **extra}}
        return await _middleware(config)._prepare(cast(PrepareRunState, state), runtime)

    first: dict[str, Any] = {"messages": [HumanMessage("Summarize this doc", id="h1")]}
    unbound = await prepare(first, "i1")
    unbound_prompt = cast(str, unbound["rendered_system_prompt"])
    assert unbound["rendered_prompt_repo_guidance"] is False
    assert "### Committing Changes and Opening Pull Requests" not in unbound_prompt
    [environment, _source] = [m["content"] for m in cast(list[dict[str, str]], unbound["messages"])]
    assert "#### Repository Setup Steps" not in environment

    second = turn(first, unbound, "Thanks")
    still = await prepare(second, "i2")
    assert "rendered_system_prompt" not in still
    assert "messages" not in still

    third = turn(second, still, "Now fix the login bug")
    bound = await prepare(third, "i3", repo={"owner": "acme", "name": "api"})
    assert not {"rendered_system_prompt", "rendered_thread_prompt"} & bound.keys()
    assert bound["repo_guidance_appended"] is True
    assert [m["content"] for m in cast(list[dict[str, str]], bound["messages"])] == [
        AnyContext("repo-guidance", "### Committing Changes and Opening Pull Requests"),
        AnyContext("environment", "#### Repository Setup Steps"),
    ]

    # Later runs, with or without a repository, add nothing while the block is in view.
    fourth = turn(third, bound, "And signup?")
    kept = await prepare(fourth, "i4")
    assert "rendered_system_prompt" not in kept
    assert "messages" not in kept

    fifth = turn(fourth, kept, "Check the login tests")
    other = await prepare(fifth, "i5", repo={"owner": "acme", "name": "web"})
    assert "rendered_system_prompt" not in other
    assert "messages" not in other
    assert fifth["rendered_system_prompt"] == unbound_prompt


@pytest.mark.parametrize(
    ("github_linked", "event_triggered", "requires_full_url"),
    [(True, False, False), (False, False, True), (True, True, True)],
)
async def test_repository_url_guard_follows_sandbox_github_authorization(
    prepare_harness: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
    github_linked: bool,
    event_triggered: bool,
    requires_full_url: bool,
) -> None:
    monkeypatch.setenv("ALLOWED_GITHUB_ORGS", "langchain-ai")
    login = "mason-gh" if github_linked else "user:00000000-0000-0000-0000-000000000001"
    metadata = {"visibility": "private", "owner_type": "user", "owner_login": login}
    if event_triggered:
        metadata["thread_category"] = "automation"
    prepare_harness["thread_metadata"] = metadata
    prepare_harness["github_token"] = "oauth-token" if github_linked else ""
    monkeypatch.setattr(server, "get_sandbox_metadata", AsyncMock(return_value=metadata))
    config: RunnableConfig = {
        "configurable": {
            "thread_id": "thread-1",
            "source": "schedule" if event_triggered else "dashboard",
            "github_login": login,
            "github_linked": github_linked,
            "invocation_id": "i1",
        }
    }
    turn = AgentTurnSettings(
        profile_login=login, credential_login=login, title_model_id="openai:gpt-5"
    )
    middleware = server.PrepareAgentRunMiddleware(config, turn, repo_instructions=None)
    prepared = await middleware._prepare({"messages": []}, MagicMock())
    source = next(
        m["content"]
        for m in cast(list[dict[str, str]], prepared["messages"])
        if AnyContext("source", "") == m["content"]
    )

    assert (
        "includes its full `https://github.com/<owner>/<repo>` URL" in source
    ) is requires_full_url


async def test_a_thread_rendered_with_a_repository_gets_no_appended_workflows(
    prepare_harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "construct_system_prompt", construct_system_prompt)

    async def run_repo(cfg: Any) -> dict[str, str] | None:
        return cfg.repo.model_dump() if cfg.repo else None

    monkeypatch.setattr(server, "_resolve_prompt_default_repo", run_repo)
    prepare_harness["thread_metadata"] = {}
    config = {
        "configurable": {
            "thread_id": "thread-1",
            "source": "dashboard",
            "github_login": "mason-gh",
            "invocation_id": "i1",
            "repo": {"owner": "acme", "name": "api"},
        }
    }
    prepared = await _middleware(config)._prepare(
        {"messages": [HumanMessage("Fix the login bug", id="h1")]},
        cast(Runtime[Any], MagicMock()),
    )
    assert "rendered_prompt_repo_guidance" not in prepared
    assert "repo_guidance_appended" not in prepared
    assert "### Committing Changes and Opening Pull Requests" in cast(
        str, prepared["rendered_system_prompt"]
    )
    assert [m["content"] for m in cast(list[dict[str, str]], prepared["messages"])] == [
        AnyContext("environment", "#### Repository Setup Steps"),
        AnyContext("source", ""),
    ]


async def test_a_run_logs_the_route_and_arm_it_started_on(
    prepare_harness: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    config = _slack_config()
    started = RunStarted(
        run_id="run-1",
        model_id="anthropic:claude-opus-5-5",
        model_route="performance",
        model_experiment="router",
    )
    with caplog.at_level(logging.INFO, logger=server.logger.name):
        await server.record_agent_run(cast(Any, config), _turn(config), started, carried=False)

    record = next(r for r in caplog.records if r.getMessage() == "Agent run started")
    assert (record.model_route, record.model_experiment, record.model_id) == (
        "performance",
        "router",
        "anthropic:claude-opus-5-5",
    )
