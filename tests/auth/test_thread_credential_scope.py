import importlib
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from runtime_api.sandbox_setup import GitIdentity

from openswe import credential_scope
from openswe.agent_api.connections import (
    ACTING_USER_KEY,
    TENANT_RUN_KEY,
    carrying,
    operation_connections,
)
from openswe.dashboard import profiles
from openswe.github import thread_token
from openswe.github import token as auth
from openswe.github.http import GitHubClient
from openswe.tasks.schemas import ThreadMetadata
from tests.conftest import serve_threads_from


@pytest.fixture
def thread_metadata(monkeypatch):
    metadata = {"visibility": "public", "owner_type": "user", "owner_login": "alice"}
    serve_threads_from(monkeypatch, AsyncMock(side_effect=lambda _id: {"metadata": metadata}))
    return metadata


@pytest.fixture
def credentials(monkeypatch):
    thread_token._GITHUB_TOKEN_CACHE.clear()
    user = AsyncMock(return_value="personal-token")
    monkeypatch.setattr(profiles, "get_valid_access_token", user)
    monkeypatch.setattr(profiles, "get_oauth_token_record", AsyncMock(return_value={}))
    monkeypatch.setattr(
        auth,
        "get_github_app_installation_token_with_expiry",
        AsyncMock(return_value=("bot-token", None)),
    )
    return user


def config(source="dashboard", login="alice"):
    return {
        "configurable": {
            "thread_id": "thread-1",
            "source": source,
            "github_login": login,
            "visibility": "private",
            "owner_type": "system",
            "owner_login": login,
        }
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["dashboard", "slack", "linear", "github", "schedule"])
@pytest.mark.parametrize("visibility", ["public", None])
@pytest.mark.parametrize("login", ["alice", ""])
async def test_public_threads_never_resolve_personal_github_auth(
    source,
    visibility,
    login,
    thread_metadata,
    credentials,
):
    if visibility is None:
        thread_metadata.pop("visibility")
    else:
        thread_metadata["visibility"] = visibility
    thread_token.cache_github_token_for_thread(
        "thread-1", "old-personal-token", principal="login:alice"
    )
    assert await auth.resolve_github_token(config(source, login=login), "thread-1") == (
        "bot-token",
        None,
    )
    assert thread_token.get_github_token(config(source, login=login)) == "bot-token"
    credentials.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["dashboard", "slack", "linear", "github"])
@pytest.mark.parametrize("actor", ["alice", "bob"])
async def test_public_pr_is_opened_as_the_thread_owner(
    monkeypatch, thread_metadata, credentials, actor, source
):
    opr = importlib.import_module("openswe.tools.open_pull_request")
    monkeypatch.setattr("openswe.run_config.get_config", lambda: config(source=source, login=actor))
    credentials.side_effect = {"alice": "alice-token", "bob": "bob-token"}.get
    bot = AsyncMock(return_value="bot-token")
    monkeypatch.setattr(opr, "get_github_app_installation_token", bot)
    assert await opr._resolve_pr_author_token() == ("alice-token", "user")
    bot.assert_not_awaited()


@pytest.mark.asyncio
async def test_public_pr_preserves_owner_login_case(monkeypatch, thread_metadata, credentials):
    opr = importlib.import_module("openswe.tools.open_pull_request")
    thread_metadata.update(owner_type="user", owner_login="Alice")
    credentials.side_effect = {"Alice": "alice-token", "Bob": "bob-token"}.get
    monkeypatch.setattr("openswe.run_config.get_config", lambda: config(login="Bob"))
    assert await opr._resolve_pr_author_token() == ("alice-token", "user")


@pytest.mark.asyncio
async def test_pinned_owner_wins_over_a_recycled_owner_login(
    monkeypatch, thread_metadata, credentials
):
    """A login the owner gave up, now someone else's, never opens the owner's PRs."""
    opr = importlib.import_module("openswe.tools.open_pull_request")
    owner_id = "01a0ac0d-35b2-74be-bf3c-94de8522386a"
    thread_metadata.update(owner_login="alice", owner_user_id=owner_id)
    owner = AsyncMock(return_value=SimpleNamespace(github_login="alice-renamed"))
    monkeypatch.setattr("openswe.tasks.schemas.User.get", owner)
    credentials.side_effect = {"alice": "squatter-token", "alice-renamed": "alice-token"}.get
    monkeypatch.setattr("openswe.run_config.get_config", lambda: config(login="bob"))
    assert await opr._resolve_pr_author_token() == ("alice-token", "user")
    assert str(owner.await_args.args[0]) == owner_id


@pytest.mark.asyncio
async def test_older_public_owned_pr_uses_owner(monkeypatch, thread_metadata, credentials):
    opr = importlib.import_module("openswe.tools.open_pull_request")
    thread_metadata.pop("owner_type")
    credentials.side_effect = {"alice": "alice-token", "Bob": "bob-token"}.get
    monkeypatch.setattr(
        profiles, "get_oauth_token_record", AsyncMock(return_value={"login": "alice"})
    )
    monkeypatch.setattr("openswe.run_config.get_config", lambda: config(login="Bob"))
    assert await opr._resolve_pr_author_token() == ("alice-token", "user")


@pytest.mark.asyncio
async def test_public_pr_does_not_fall_back_to_requester_or_bot(
    monkeypatch, thread_metadata, credentials
):
    opr = importlib.import_module("openswe.tools.open_pull_request")
    monkeypatch.setattr("openswe.run_config.get_config", lambda: config(login="bob"))
    credentials.side_effect = {"bob": "bob-token"}.get
    bot = AsyncMock(return_value="bot-token")
    monkeypatch.setattr(opr, "get_github_app_installation_token", bot)
    with pytest.raises(auth.GitHubUserAuthRequired):
        await opr._resolve_pr_author_token()
    bot.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("owner", "granted_login", "expected"),
    [
        ("bob", "Bob", "granted-token"),
        ("alice", "bob", "alice-token"),
        ("bob", "mallory", "bob-token"),
    ],
)
async def test_the_runs_github_grant_opens_only_its_requesters_own_pr(
    monkeypatch, thread_metadata, credentials, owner, granted_login, expected
):
    opr = importlib.import_module("openswe.tools.open_pull_request")
    monkeypatch.setenv("MDA_GITHUB_USER_CONNECTION", "open-swe-github-test")
    monkeypatch.setattr("openswe.run_config.get_config", lambda: config(login="bob"))
    thread_metadata["owner_login"] = owner
    credentials.side_effect = {"alice": "alice-token", "bob": "bob-token"}.get
    monkeypatch.setattr(GitHubClient, "viewer_login", AsyncMock(return_value=granted_login))
    with carrying({"open-swe-github-test": "granted-token"}):
        assert await opr._resolve_pr_author_token() == (expected, "user")


@pytest.mark.parametrize(
    ("slug", "metadata", "named"),
    [
        ("open-swe-github-test", {ACTING_USER_KEY: "user-1"}, ["open-swe-github-test"]),
        # A run that acts as no one, such as a background task's completion or a wakeup
        # attributed to a person, is MDA's channel service on a channel's thread, which
        # reads no user connections, and elsewhere the backend's own key, one principal
        # all such runs share.
        ("open-swe-github-test", {}, []),
        ("open-swe-github-test", {"user_id": "user-1"}, []),
        # MDA's tenant ingress resolves a user connection to another principal than the
        # person's, so a run started through it reads none.
        ("open-swe-github-test", {ACTING_USER_KEY: "user-1", TENANT_RUN_KEY: True}, []),
        # A setting MDA would refuse leaves the operation as it was without it.
        ("mda/github-token", {ACTING_USER_KEY: "user-1"}, []),
        ("Open-Swe-GitHub", {ACTING_USER_KEY: "user-1"}, []),
    ],
)
def test_a_run_names_a_persons_connection_only_when_it_acts_for_one(
    monkeypatch, slug, metadata, named
):
    monkeypatch.setenv("MDA_GITHUB_USER_CONNECTION", slug)
    run = {"configurable": {}, "metadata": metadata}

    assert [ref.slug for ref in operation_connections("open_pull_request", run)] == named


@pytest.mark.asyncio
@pytest.mark.parametrize("actor", [None, "", " "])
async def test_public_owned_pr_needs_no_authenticated_requester(
    monkeypatch, thread_metadata, credentials, actor
):
    opr = importlib.import_module("openswe.tools.open_pull_request")
    monkeypatch.setattr("openswe.run_config.get_config", lambda: config(login=actor))
    assert await opr._resolve_pr_author_token() == ("personal-token", "user")
    credentials.assert_awaited_once_with("alice")


@pytest.mark.asyncio
async def test_private_pr_rejects_another_requester(monkeypatch, thread_metadata, credentials):
    opr = importlib.import_module("openswe.tools.open_pull_request")
    thread_metadata["visibility"] = "private"
    monkeypatch.setattr("openswe.run_config.get_config", lambda: config(login="bob"))
    with pytest.raises(RuntimeError, match="private thread owner"):
        await opr._resolve_pr_author_token()
    credentials.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["public", "private", "legacy", "system", "unowned"])
async def test_background_completion_publishes_only_as_a_pinned_identity(
    monkeypatch, thread_metadata, credentials, scope
):
    opr = importlib.import_module("openswe.tools.open_pull_request")
    if scope == "private":
        thread_metadata["visibility"] = "private"
    elif scope == "system":
        thread_metadata.update(owner_type="system")
        thread_metadata.pop("owner_login")
    elif scope in ("legacy", "unowned"):
        thread_metadata.pop("owner_type")
        if scope == "unowned":
            thread_metadata.pop("owner_login")
    run_config = config()
    run_config["configurable"]["background_task_completion"] = True
    monkeypatch.setattr("openswe.run_config.get_config", lambda: run_config)
    monkeypatch.setattr(
        opr, "get_github_app_installation_token", AsyncMock(return_value="bot-token")
    )
    if scope in ("system", "unowned"):
        assert await opr._resolve_pr_author_token() == ("bot-token", "bot")
        credentials.assert_not_awaited()
        return
    assert await opr._resolve_pr_author_token() == ("personal-token", "user")
    credentials.assert_awaited_once_with("alice")


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["dashboard", "slack"])
async def test_user_followup_can_publish_after_background_completion(
    monkeypatch, thread_metadata, credentials, source
):
    from openswe.dispatch import prepare_run_config

    opr = importlib.import_module("openswe.tools.open_pull_request")
    background_config = config(source=source)
    background_config["configurable"]["background_task_completion"] = True
    background_config = prepare_run_config(background_config, None)
    monkeypatch.setattr("openswe.run_config.get_config", lambda: background_config)

    credentials.side_effect = {"alice": "alice-token", "bob": "bob-token"}.get
    assert await opr._resolve_pr_author_token() == ("alice-token", "user")

    followup = prepare_run_config(config(source=source, login="bob"), None)
    background_config["configurable"].update(followup["configurable"])

    assert await opr._resolve_pr_author_token() == ("alice-token", "user")


@pytest.mark.asyncio
@pytest.mark.parametrize("removed_bot", [False, True])
async def test_system_pr_uses_bot_even_with_a_triggering_user(
    monkeypatch, thread_metadata, credentials, removed_bot
):
    opr = importlib.import_module("openswe.tools.open_pull_request")
    thread_metadata.update(owner_type="system")
    thread_metadata.pop("owner_login")
    if removed_bot:
        thread_metadata["source_context"] = {
            "slack_thread": {"team_id": "T123", "triggering_bot_id": "B123"}
        }
    monkeypatch.setattr("openswe.run_config.get_config", config)
    monkeypatch.setattr(
        opr, "get_github_app_installation_token", AsyncMock(return_value="bot-token")
    )
    if removed_bot:
        with pytest.raises(RuntimeError, match="authenticated requester"):
            await opr._resolve_pr_author_token()
    else:
        assert await opr._resolve_pr_author_token() == ("bot-token", "bot")
    assert await auth.resolve_github_token(config(), "thread-1") == ("bot-token", None)
    credentials.assert_not_awaited()


@pytest.mark.asyncio
async def test_user_owned_pr_requires_saved_initiator(monkeypatch, thread_metadata, credentials):
    opr = importlib.import_module("openswe.tools.open_pull_request")
    thread_metadata.update(owner_type="user")
    thread_metadata.pop("owner_login")
    monkeypatch.setattr("openswe.run_config.get_config", config)
    with pytest.raises(RuntimeError, match="owner"):
        await opr._resolve_pr_author_token()
    credentials.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_type", [True, "unknown"])
async def test_invalid_owner_type_cannot_resolve_credentials(
    owner_type, thread_metadata, credentials
):
    thread_metadata["owner_type"] = owner_type
    with pytest.raises(RuntimeError, match="owner type"):
        await auth.resolve_github_token(config(), "thread-1")
    credentials.assert_not_awaited()


@pytest.mark.asyncio
async def test_system_thread_cannot_use_private_credentials(thread_metadata, credentials):
    thread_metadata.update(owner_type="system", visibility="private")
    with pytest.raises(RuntimeError, match="System threads"):
        await auth.resolve_github_token(config(), "thread-1")
    credentials.assert_not_awaited()


@pytest.mark.asyncio
async def test_private_thread_uses_its_owners_auth(thread_metadata, credentials):
    thread_metadata["visibility"] = "private"
    credentials.side_effect = lambda login: "personal-token" if login == "Alice" else None
    assert await auth.resolve_github_token(config(login="Alice"), "thread-1") == (
        "personal-token",
        None,
    )
    credentials.assert_awaited_once_with("Alice")


@pytest.mark.asyncio
@pytest.mark.parametrize("visibility", [None, "unknown", True])
async def test_invalid_visibility_does_not_enable_personal_credentials(
    visibility, thread_metadata, credentials
):
    thread_metadata["visibility"] = visibility
    with pytest.raises(RuntimeError, match="visibility"):
        await auth.resolve_github_token(config(), "thread-1")
    credentials.assert_not_awaited()


@pytest.mark.asyncio
async def test_public_thread_requires_app_auth_even_when_user_token_exists(
    monkeypatch, thread_metadata, credentials
):
    monkeypatch.setattr(
        auth, "get_github_app_installation_token_with_expiry", AsyncMock(return_value=(None, None))
    )
    with pytest.raises(RuntimeError, match="GitHub App"):
        await auth.resolve_github_token(config(), "thread-1")
    credentials.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [None, "", "bob"])
async def test_private_thread_rejects_missing_or_different_owner(
    owner,
    thread_metadata,
    credentials,
):
    thread_metadata.update(visibility="private", owner_login=owner)
    with pytest.raises(RuntimeError, match="owner"):
        await auth.resolve_github_token(config(), "thread-1")
    credentials.assert_not_awaited()


@pytest.mark.asyncio
async def test_private_thread_does_not_fall_back_to_bot(
    monkeypatch,
    thread_metadata,
    credentials,
):
    thread_metadata["visibility"] = "private"
    credentials.return_value = None
    with pytest.raises(auth.GitHubUserAuthRequired):
        await auth.resolve_github_token(config(), "thread-1")


@pytest.mark.asyncio
async def test_metadata_lookup_failure_cannot_use_personal_credentials(
    monkeypatch,
    credentials,
):
    serve_threads_from(monkeypatch, AsyncMock(side_effect=RuntimeError("store unavailable")))
    with pytest.raises(RuntimeError, match="store unavailable"):
        await auth.resolve_github_token(config(), "thread-1")
    credentials.assert_not_awaited()


@pytest.mark.asyncio
async def test_github_webhook_context_always_uses_workspace_bot(monkeypatch, credentials):
    from openswe.webhooks import common

    monkeypatch.setattr(
        common,
        "get_github_app_installation_token_with_expiry",
        AsyncMock(return_value=("bot-token", None)),
    )
    assert (
        await common.get_or_resolve_thread_github_token("thread-1", "alice@example.com")
        == "bot-token"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("run", ["background_completion", "no_requester"])
async def test_public_pr_opens_as_the_owner_whoever_started_the_run(
    monkeypatch, thread_metadata, credentials, run
):
    opr = importlib.import_module("openswe.tools.open_pull_request")
    credentials.side_effect = {"alice": "alice-token", "bob": "bob-token"}.get
    run_config = config(login=None if run == "no_requester" else "bob")
    run_config["configurable"]["background_task_completion"] = run == "background_completion"
    monkeypatch.setattr("openswe.run_config.get_config", lambda: run_config)

    assert await opr._resolve_pr_author_token() == ("alice-token", "user")


@pytest.mark.asyncio
async def test_system_thread_pr_opens_as_the_app(monkeypatch, thread_metadata, credentials):
    opr = importlib.import_module("openswe.tools.open_pull_request")
    thread_metadata.update(owner_type="system")
    thread_metadata.pop("owner_login")
    monkeypatch.setattr(
        opr, "get_github_app_installation_token", AsyncMock(return_value="bot-token")
    )
    monkeypatch.setattr("openswe.run_config.get_config", lambda: config(login="alice"))
    assert await opr._resolve_pr_author_token() == ("bot-token", "bot")


@pytest.mark.parametrize("visibility", ["public", "private"])
@pytest.mark.parametrize("provider", ["github", "langsmith"])
async def test_ask_channel_prs_require_the_persons_linked_github_credentials(
    monkeypatch, thread_metadata, credentials, visibility, provider
):
    opr = importlib.import_module("openswe.tools.open_pull_request")
    thread_metadata.update(
        visibility=visibility,
        participant_logins=["alice"],
        source_context={"slack_thread": {"channel_id": "CASK", "thread_ts": "1.0"}},
    )
    run_config = config(source="slack")
    run_config["configurable"].update(
        github_linked=provider == "github", user_id="22de45b4-a7bf-4da1-a5ff-14d5263b713c"
    )
    monkeypatch.setattr("openswe.run_config.get_config", lambda: run_config)
    monkeypatch.setattr(
        credential_scope.INTEGRATIONS, "listens_to_channel", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        opr, "get_github_app_installation_token", AsyncMock(return_value="bot-token")
    )
    if provider == "langsmith":
        with pytest.raises(PermissionError, match="GitHub is not linked"):
            await opr._resolve_pr_author_token()
        credentials.assert_not_awaited()
        return
    expected = ("personal-token", "user")
    assert await opr._resolve_pr_author_token() == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["ask", "channel", "button", "background"])
@pytest.mark.parametrize("owner_type", ["user", "system"])
@pytest.mark.parametrize("login", ["bob", "carol", ""])
async def test_slack_pr_preflight_requires_the_authenticated_requester(
    monkeypatch, thread_metadata, credentials, trigger, owner_type, login
):
    opr = importlib.import_module("openswe.tools.open_pull_request")
    thread_metadata.update(
        owner_type=owner_type,
        source_context={"slack_thread": {"channel_id": "CASK", "thread_ts": "1.0"}},
    )
    run_config = config(source="slack", login=login)
    run_config["configurable"].update(
        background_task_completion=trigger == "background",
        slack_option_selection=trigger == "button",
        user_id="22de45b4-a7bf-4da1-a5ff-14d5263b713c" if login else None,
    )
    if trigger == "background":
        run_config["configurable"].pop("user_id")
        if login:
            run_config["configurable"]["background_requester_id"] = (
                "22de45b4-a7bf-4da1-a5ff-14d5263b713c"
            )
    if not login and trigger in {"channel", "background"}:
        run_config["configurable"]["github_login"] = "alice"
    monkeypatch.setattr("openswe.run_config.get_config", lambda: run_config)
    monkeypatch.setattr(
        credential_scope.INTEGRATIONS,
        "listens_to_channel",
        AsyncMock(return_value=trigger == "ask"),
    )
    credentials.side_effect = {"alice": "alice-token", "bob": "bob-token"}.get
    app = AsyncMock(return_value="bot-token")
    monkeypatch.setattr(opr, "get_github_app_installation_token", app)
    if not login:
        with pytest.raises(RuntimeError, match="authenticated requester"):
            await opr._resolve_pr_author_token()
        credentials.assert_not_awaited()
    elif login == "carol":
        with pytest.raises(auth.GitHubUserAuthRequired):
            await opr._resolve_pr_author_token()
        credentials.assert_awaited_once_with("carol")
    else:
        assert await opr._resolve_pr_author_token() == ("bob-token", "user")
        credentials.assert_awaited_once_with("bob")
    app.assert_not_awaited()


async def test_shared_slack_worker_cannot_open_a_pr_as_its_inherited_owner(
    monkeypatch, thread_metadata, credentials
):
    opr = importlib.import_module("openswe.tools.open_pull_request")
    thread_metadata["sandbox_host_thread_id"] = "coordinator"
    monkeypatch.setattr(
        "openswe.sandboxes.state.get_sandbox_metadata",
        AsyncMock(return_value={"source": "slack"}),
    )
    monkeypatch.setattr("openswe.run_config.get_config", config)

    with pytest.raises(PermissionError, match="from the shared Slack conversation"):
        await opr._resolve_pr_author_token()
    credentials.assert_not_awaited()


@pytest.mark.parametrize("channel_id", ["CDESTINATION", "D123"])
@pytest.mark.parametrize("worker", [False, True])
async def test_slack_sandbox_does_not_attribute_channel_commits_to_the_original_owner(
    monkeypatch, channel_id, worker
):
    owner = SimpleNamespace(display_name="Alice", github_login="alice")
    monkeypatch.setattr(ThreadMetadata, "owner_if_any", AsyncMock(return_value=owner))
    moved = {
        "source": "slack",
        "source_context": {"slack_thread": {"channel_id": channel_id, "thread_ts": "2.0"}},
    }
    monkeypatch.setattr(
        "openswe.sandboxes.state.get_sandbox_metadata", AsyncMock(return_value=moved)
    )
    thread = ThreadMetadata.model_validate(
        {"sandbox_host_thread_id": "coordinator"} if worker else moved
    )
    expected = (
        GitIdentity()
        if channel_id == "CDESTINATION"
        else GitIdentity(name="Alice", email="alice@users.noreply.github.com")
    )
    assert await thread.git_identity() == expected


def unlinked(user_id="user-1"):
    """A run from someone signed in with LangSmith who has no linked GitHub account."""
    run = config(source="slack", login="")
    run["configurable"].update(github_linked=False, user_id=user_id)
    return run


@pytest.mark.asyncio
@pytest.mark.parametrize("visibility", ["public", None])
@pytest.mark.parametrize("user_id", ["user-1", None])
async def test_unlinked_person_in_a_public_thread_runs_as_the_bot(
    thread_metadata, visibility, user_id
):
    """Without a linked GitHub account, a public thread still gets Robin's bot scope, like
    everyone else's public threads, rather than refusing every integration."""
    if visibility is None:
        thread_metadata.pop("visibility")
    assert await credential_scope.private_credential_login(unlinked(user_id)) is None


@pytest.mark.asyncio
async def test_private_merge_queue_watchdog_uses_bot_scope(thread_metadata):
    thread_metadata.update(visibility="private", owner_login="alice", merge_queue_watchdog=True)
    assert await credential_scope.private_credential_login(config(login="alice")) is None
    with pytest.raises(PermissionError, match="cannot author pull requests"):
        await credential_scope.RunAuth.from_config(config(login="alice")).pr_author_login()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "owner",
    [{"owner_login": "user:user-1"}, {"owner_login": "alice", "owner_user_id": "user-1"}],
    ids=["unlinked", "linked-since-the-run-started"],
)
async def test_unlinked_owner_of_a_private_thread_uses_their_own_integrations(
    thread_metadata, owner
):
    thread_metadata.update(visibility="private", **owner)
    assert await credential_scope.private_credential_login(unlinked()) == "user:user-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("owner", "user_id"),
    [("user:user-2", "user-1"), ("user:user-1", None), ("alice", "user-1")],
)
async def test_unlinked_person_cannot_use_someone_elses_private_thread(
    thread_metadata, owner, user_id
):
    thread_metadata.update(visibility="private", owner_login=owner, owner_user_id="user-2")
    with pytest.raises(PermissionError, match="private thread owner"):
        await credential_scope.private_credential_login(unlinked(user_id))


@pytest.mark.asyncio
async def test_unlinked_person_in_a_public_thread_still_loads_the_bot_kit(
    monkeypatch, thread_metadata
):
    """The run's integration tools are the bot kit, not none at all."""
    import openswe.server as server

    server._integrations.clear()
    bot_tool = SimpleNamespace(name="bot-tool", metadata=None)
    load = AsyncMock(return_value=server.MCPTools([bot_tool]))
    monkeypatch.setattr(server, "_run_mcp_tools", load)

    assert await server.integration_tools(unlinked()) == {"bot-tool": bot_tool}
    load.assert_awaited_once_with("thread-1", None, connectable=False, lookup="miss")


@pytest.mark.asyncio
@pytest.mark.parametrize("bound_thread", ["thread-1", "thread-2"])
async def test_signed_owner_ids_are_compared_but_the_login_rule_still_decides(
    thread_metadata, caplog, bound_thread
):
    """The owner relinked GitHub, so their thread's ``owner_login`` is a login they no
    longer use. Their signed ids still match; until runs compare ids, the run is refused
    and the disagreement logged, and only for the thread the auth was signed for."""
    from openswe.run_auth import RunAuth, RunOwner, RunPerson

    owner_id = "01a0ac0d-35b2-74be-bf3c-94de8522386a"
    thread_metadata.update(visibility="private", owner_login="alice-old", owner_user_id=owner_id)
    signed = RunAuth(
        thread_id=bound_thread,
        person=RunPerson(user_id=owner_id, github_login="alice"),
        owner=RunOwner(type="user", user_id=owner_id),
    )
    caplog.set_level(logging.INFO, logger="openswe.run_auth")
    with RunAuth.bind(signed), pytest.raises(RuntimeError, match="private thread owner"):
        await credential_scope.private_credential_login(config())

    logged = [record.getMessage() for record in caplog.records]
    if bound_thread == "thread-1":
        assert "Run owner check by id disagrees with the check by login" in logged
    else:
        assert "Signed run auth is for another thread or person" in logged
        assert not any(message.startswith("Run owner check by id") for message in logged)
