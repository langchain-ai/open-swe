import importlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid7
from xml.etree import ElementTree

import pytest
from pydantic import JsonValue
from sqlalchemy import text

from openswe import completion, credential_scope
from openswe.agent_api.connections import ACTING_USER_KEY, SENDER_USER_KEY
from openswe.database import postgres
from openswe.github.pull_requests import PullRequest
from openswe.slack import thinking as slack_thinking
from openswe.threads import runtimes
from openswe.trace_metadata import MODEL_KEY_FIELD, ROBIN_MODEL_KEY
from openswe.ui_invalidations import Topic, outbox
from openswe.users import User
from openswe.users.models import UserIdentity
from tests.conftest import serve_runs_from

pytestmark = pytest.mark.usefixtures("registry_db")


dispatch = importlib.import_module("openswe.dispatch")

_ABSOLUTE = "https://open-swe-v3-abc.us.langgraph.app/webhooks/run-complete"


class _FakeRuns:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []

    async def create(self, thread_id: str, assistant_id: str, **kwargs: Any) -> dict[str, str]:
        self.created.append({"thread_id": thread_id, "assistant_id": assistant_id, **kwargs})
        return {"run_id": "run-1"}


class _FakeThreads:
    def __init__(self) -> None:
        self.metadata: dict[str, Any] = {}
        self.messages: list[dict[str, Any]] = []

    async def get(self, thread_id: str) -> dict[str, Any]:
        return {"thread_id": thread_id, "metadata": self.metadata}

    async def get_state(self, thread_id: str) -> dict[str, Any]:
        return {"values": {"messages": self.messages}}

    async def update(self, *, thread_id: str, metadata: dict[str, Any]) -> None:
        self.metadata = metadata


class _FakeClient:
    def __init__(self) -> None:
        self.runs = _FakeRuns()
        self.threads = _FakeThreads()


@pytest.mark.parametrize(
    ("source", "captured", "override", "expected"),
    [
        ("slack", None, None, "slack"),
        ("github_review_reply", "slack", None, "github"),
        ("dashboard", "slack", None, "dashboard"),
        ("schedule", "github", None, "schedule"),
        ("api", "slack", None, "api"),
        ("claude_code", None, None, "claude_code"),
        ("incidents_agent", None, None, "incidents_agent"),
        ("eval", None, None, "eval"),
        ("task", "github", None, "github"),
        ("wakeup", "dashboard", None, "dashboard"),
        ("sandbox", None, None, "automation"),
        ("slack", "slack", "github", "github"),
    ],
)
async def test_create_durable_run_applies_defaults(
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    captured: str | None,
    override: str | None,
    expected: str,
) -> None:
    client = _FakeClient()
    monkeypatch.setattr(dispatch, "COMPLETION_WEBHOOK_URL", "https://app/webhooks/run-complete")

    run = await dispatch.create_durable_run(
        "thread-1",
        "agent",
        input={"messages": [{"role": "user", "content": "hi"}]},
        source=source,
        origin=override,
        thread_title=None,
        config={
            "configurable": {
                "thread_id": "thread-1",
                "source": "slack",
                "origin": captured,
                "slack_thread": {
                    "channel_id": "C123",
                    "channel_context": {"name": "team-openswe"},
                },
            },
            "metadata": {"kind": "test", "channel": "slack"},
        },
        client=client,
    )

    assert run == {"run_id": "run-1"}
    created = client.runs.created[0]
    assert created["durability"] == "async"
    assert created["multitask_strategy"] == "interrupt"
    assert created["if_not_exists"] == "create"
    assert created["webhook"] == "https://app/webhooks/run-complete"
    # Old-format, in the modes a thread view joins any run in, kept for that join.
    assert created["config"]["configurable"]["__event_streaming_v2"] is False
    assert created["stream_mode"] == [
        "updates",
        "messages-tuple",
        "custom",
        "tools",
        "lifecycle",
    ]
    assert created["stream_subgraphs"] is True
    assert created["stream_resumable"] is True
    invocation_id = created["config"]["configurable"]["invocation_id"]
    assert (
        created["config"]["metadata"].items()
        >= {
            "kind": "test",
            "slack_channel_id": "C123",
            "slack_channel_name": "team-openswe",
            "invocation_id": invocation_id,
            "invocation_started_at": created["config"]["configurable"]["invocation_started_at"],
        }.items()
    )
    assert created["metadata"] == created["config"]["metadata"]
    assert created["metadata"]["origin"] == expected
    assert created["config"]["configurable"]["origin"] == expected
    assert created["config"]["configurable"]["source"] == "slack"
    assert created["metadata"]["channel"] == "slack"
    assert created["config"]["configurable"]["thread_id"] == "thread-1"
    assert "prepare_run_id" not in created["config"]["configurable"]
    assert "prepare_run_id" not in created["metadata"]
    assert isinstance(invocation_id, str)


async def test_a_runs_api_run_streams_as_its_client_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run the runs routes queue keeps its client's stream, and its marker is sent off:
    its thread may keep it on from an earlier run."""
    client = _FakeClient()
    stream = {"stream_mode": ["values", "messages-tuple"], "stream_resumable": True}

    await dispatch.create_durable_run(
        "thread-1",
        "agent",
        input={"messages": [{"role": "user", "content": "hi"}]},
        source="dashboard",
        thread_title=None,
        config={"configurable": {"thread_id": "thread-1"}},
        client=client,
        multitask_strategy="enqueue",
        run_format=dispatch.RunFormat.of(stream),
    )

    [created] = client.runs.created
    assert created["config"]["configurable"]["__event_streaming_v2"] is False
    assert created["stream_mode"] == ["values", "messages-tuple"]
    assert created["stream_resumable"] is True
    assert "stream_subgraphs" not in created


async def test_run_metadata_uses_users_id_across_slack_and_github(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = uuid7()
    langsmith_id = uuid7()
    user = User(
        id=user_id,
        identities=[
            UserIdentity(provider="github", external_id="2001", login="mason-gh"),
            UserIdentity(provider="slack", external_id="U123", email="mason@example.com"),
            UserIdentity(provider="langsmith", external_id=str(langsmith_id)),
        ],
    )

    without_github = User(
        id=uuid7(),
        identities=[UserIdentity(provider="slack", external_id="U456", email="ana@example.com")],
    )

    async def by_identity(provider: str, external_id: str) -> User | None:
        if (provider, external_id) == ("slack", "U456"):
            return without_github
        return user if (provider, external_id) in {("slack", "U123"), ("github", "2001")} else None

    async def by_login(provider: str, login: str) -> User | None:
        return user if (provider, login) == ("github", "mason-gh") else None

    monkeypatch.setattr(User, "for_identity", by_identity)
    monkeypatch.setattr(User, "for_login", by_login)
    client = _FakeClient()

    for source, configurable in (
        ("slack", {"slack_thread": {"triggering_user_id": "U123"}}),
        ("github", {"github_user_id": "2001", "github_login": "mason-gh"}),
        ("dashboard", {"github_login": "mason-gh"}),
    ):
        await dispatch.create_durable_run(
            "thread-1",
            "agent",
            input={"messages": []},
            source=source,
            thread_title=None,
            config={"configurable": configurable},
            client=client,
        )
        created = client.runs.created[-1]
        assert created["metadata"]["user_id"] == str(user_id)
        assert created["config"]["metadata"]["user_id"] == str(user_id)
        assert created["metadata"]["billing_bucket"] == "user"
        assert "billed_user_id" not in created["metadata"]
        assert created["metadata"]["billed_robin_user_id"] == str(user_id)
        assert created["metadata"]["billed_user_email"] == "mason@example.com"
        assert created["metadata"]["user_email"] == "mason@example.com"
        assert created["metadata"]["ls_repo_provider"] == "github"
        assert created["metadata"]["ls_attribution_identifier"] == "mason-gh"
        # Attributed to the person, but a run the backend starts acts as no one, and bills
        # no one.
        assert ACTING_USER_KEY not in created["metadata"]
        assert SENDER_USER_KEY not in created["metadata"]

    await dispatch.create_durable_run(
        "thread-1",
        "agent",
        input={"messages": []},
        source="slack",
        thread_title=None,
        config={"configurable": {"slack_thread": {"triggering_user_id": "U456"}}},
        client=client,
    )
    assert "ls_attribution_identifier" not in client.runs.created[-1]["metadata"]

    # A follow-up the person sent themselves acts as them.
    await dispatch.create_durable_run(
        "thread-1",
        "agent",
        input={"messages": []},
        source="dashboard",
        thread_title=None,
        config={"configurable": {"github_login": "mason-gh"}},
        client=client,
        as_sender=True,
    )
    sent = client.runs.created[-1]
    assert sent["metadata"][ACTING_USER_KEY] == str(user_id)
    assert sent["config"]["metadata"][ACTING_USER_KEY] == str(user_id)
    assert sent["config"]["metadata"][SENDER_USER_KEY] == str(user_id)

    # Background work the person set up for themselves acts as them, but sent nothing.
    for on_behalf_of, acts in ((user_id, True), (uuid7(), False)):
        await dispatch.create_durable_run(
            "thread-1",
            "agent",
            input={"messages": []},
            source="schedule",
            thread_title=None,
            config={"configurable": {"github_login": "mason-gh"}},
            client=client,
            on_behalf_of=on_behalf_of,
        )
        background = client.runs.created[-1]["metadata"]
        assert background.get(ACTING_USER_KEY) == (str(user_id) if acts else None)
        assert SENDER_USER_KEY not in background

    await dispatch.create_durable_run(
        "thread-1",
        "agent",
        input={"messages": []},
        source="slack",
        thread_title=None,
        config={"configurable": {"slack_thread": {"triggering_user_id": "unknown"}}},
        metadata={
            "user_id": str(user_id),
            "user_email": "previous@example.com",
            "billed_user_id": str(langsmith_id),
            "billed_robin_user_id": str(user_id),
            "billed_user_email": "previous@example.com",
            "billing_bucket": "user",
            "channel": "slack",
            ACTING_USER_KEY: str(user_id),
            SENDER_USER_KEY: str(user_id),
            "ls_attribution_identifier": "previous-person",
            "ls_git_repo": "wrong/default",
            "ls_git_branch": "main",
            "open_swe_git_commits": [{"repo": "wrong/default", "commit": "a" * 40}],
        },
        client=client,
    )
    unknown = client.runs.created[-1]["metadata"]
    assert "user_id" not in unknown
    assert "billed_user_id" not in unknown
    assert "user_email" not in unknown
    assert unknown["billing_bucket"] == "channel"
    assert "billed_robin_user_id" not in unknown
    assert "billed_user_email" not in unknown
    # Only the backend says whom a run acts as, never its caller.
    assert ACTING_USER_KEY not in unknown
    assert SENDER_USER_KEY not in unknown
    assert "ls_attribution_identifier" not in unknown
    assert "ls_git_repo" not in unknown
    assert "ls_git_branch" not in unknown
    assert "open_swe_git_commits" not in unknown

    await dispatch.create_durable_run(
        "thread-1",
        "agent",
        input={"messages": []},
        source="slack",
        thread_title=None,
        config={
            "configurable": {
                "background_task_completion": True,
                "github_login": "mason-gh",
                "slack_thread": {"triggering_user_id": "U123"},
            },
            "metadata": {"user_id": str(user_id)},
        },
        client=client,
    )
    completion = client.runs.created[-1]
    assert completion["metadata"]["billing_bucket"] == "system"
    assert "billed_robin_user_id" not in completion["metadata"]
    assert "user_id" not in completion["metadata"]
    assert "user_id" not in completion["config"]["configurable"]

    monkeypatch.setattr(User, "get", AsyncMock(return_value=user))
    await dispatch.create_durable_run(
        "thread-1",
        "agent",
        input={"messages": []},
        source="slack",
        thread_title=None,
        config={
            "configurable": {
                "background_task_completion": True,
                "background_billed_user_id": str(user_id),
            }
        },
        client=client,
    )
    attributed = client.runs.created[-1]
    assert attributed["metadata"]["billing_bucket"] == "user"
    assert attributed["metadata"]["billed_robin_user_id"] == str(user_id)
    assert "user_id" not in attributed["metadata"]
    assert ACTING_USER_KEY not in attributed["metadata"]
    assert SENDER_USER_KEY not in attributed["metadata"]

    # Without GitHub, the thread's user_id is all MDA can authorize the run by.
    await dispatch.create_durable_run(
        "thread-1",
        "agent",
        input={"messages": []},
        source="dashboard",
        thread_title=None,
        config={
            "configurable": {
                "background_task_completion": True,
                "background_billed_user_id": str(user_id),
                "github_linked": False,
                "user_id": str(user_id),
            }
        },
        client=client,
    )
    unlinked = client.runs.created[-1]
    assert unlinked["config"]["configurable"]["user_id"] == str(user_id)
    assert ACTING_USER_KEY not in unlinked["metadata"]


@pytest.mark.parametrize("channel", [None, "slack"])
async def test_billing_survives_service_principal_and_failed_run(
    monkeypatch: pytest.MonkeyPatch, channel: str | None
) -> None:
    actor_id, langsmith_id = uuid7(), uuid7()
    actor = User(
        id=actor_id,
        identities=[UserIdentity(provider="langsmith", external_id=str(langsmith_id))],
    )
    monkeypatch.setattr(User, "get", AsyncMock(return_value=actor))
    context = AsyncMock(return_value={"graph": "agent"})
    monkeypatch.setattr(runtimes, "remote_run_context", context)
    runtime = runtimes.MdaRuntime("http://mda.test")
    rewritten = await runtime.run_payload(
        "thread-1",
        {
            "assistant_id": "agent",
            "metadata": {
                "user_id": "langsmith:tenant:tenant-id",
                "billed_user_id": str(uuid7()),
                ACTING_USER_KEY: str(actor_id),
                "billed_robin_user_id": str(uuid7()),
                "created_by": "system",
            },
            "config": {
                "metadata": {
                    "billed_user_email": "previous@example.com",
                    "billed_user_id": str(uuid7()),
                    "billing_bucket": "user",
                    "created_by": "system",
                    "kind": "preserved",
                }
            },
        },
        thread_metadata={"channel": channel} if channel else {},
    )
    metadata = rewritten["metadata"]
    assert isinstance(metadata, dict)
    assert "billed_user_id" not in metadata
    assert metadata["billing_bucket"] == "user"
    assert metadata["billed_robin_user_id"] == str(actor_id)
    assert metadata["user_id"] == str(actor_id)
    assert metadata["created_by"] is None
    assert metadata["kind"] == "preserved"
    assert rewritten["config"] == {
        "metadata": {
            **actor.billing_trace_metadata(),
            "created_by": None,
            "owner_ls_user_id": None,
            "visibility": "private",
            "kind": "preserved",
            "origin": "automation",
        }
    }

    assert context.call_args.kwargs["metadata"]["user_id"] == str(actor_id)

    unattributed = await runtime.run_payload(
        "thread-1",
        {
            "assistant_id": "agent",
            "metadata": {"user_id": "langsmith:tenant:tenant-id", "billed_user_id": "legacy"},
            "config": {"metadata": {"user_id": "stale-user", "billed_user_id": "legacy"}},
        },
        thread_metadata={"channel": channel} if channel else {},
    )
    assert unattributed["metadata"] == {
        "kind": "agent",
        "origin": "automation",
        "billing_bucket": "channel" if channel else "system",
        "created_by": None,
        "owner_ls_user_id": None,
        "visibility": "private",
    }
    assert unattributed["config"] == {"metadata": unattributed["metadata"]}
    assert "user_id" not in context.call_args.kwargs["metadata"]

    context.side_effect = RuntimeError("catalog failed before runtime starts")
    with pytest.raises(RuntimeError, match="catalog failed"):
        await runtime.run_payload("thread-1", rewritten, thread_metadata={})
    assert context.call_args.kwargs["metadata"]["user_id"] == str(actor_id)


async def test_run_token_names_only_the_sender_the_run_is_billed_to(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    person, other = User(id=uuid7()), User(id=uuid7())
    monkeypatch.setattr(User, "get", AsyncMock(return_value=person))
    context = AsyncMock(return_value={"graph": "agent"})
    monkeypatch.setattr(runtimes, "remote_run_context", context)
    runtime = runtimes.MdaRuntime("http://mda.test")

    async def token_sender(assistant_id: str, metadata: dict[str, JsonValue]) -> JsonValue:
        rewritten = await runtime.run_payload(
            "thread-1",
            {"assistant_id": assistant_id, "metadata": metadata, "config": {"metadata": metadata}},
            thread_metadata={},
        )
        config, run_metadata = rewritten["config"], rewritten["metadata"]
        assert isinstance(config, dict) and isinstance(config["metadata"], dict)
        assert isinstance(run_metadata, dict)
        # Neither the run nor its traces keep a sender the token drops.
        assert config["metadata"].get(SENDER_USER_KEY) == run_metadata.get(SENDER_USER_KEY)
        return context.call_args.kwargs["metadata"].get(SENDER_USER_KEY)

    mine, theirs = str(person.id), str(other.id)
    billed_to_me, billed_to_them = person.billing_trace_metadata(), other.billing_trace_metadata()
    assert await token_sender("agent", {**billed_to_me, SENDER_USER_KEY: mine}) == mine
    assert (
        await token_sender("agent", {**billed_to_me, ACTING_USER_KEY: mine, SENDER_USER_KEY: mine})
        == mine
    )
    # A caller naming someone else is never trusted to spend their budget.
    assert await token_sender("agent", {**billed_to_me, SENDER_USER_KEY: theirs}) is None
    assert await token_sender("agent", {SENDER_USER_KEY: theirs}) is None
    assert (
        await token_sender(
            "agent", {**billed_to_them, ACTING_USER_KEY: mine, SENDER_USER_KEY: theirs}
        )
        is None
    )
    assert (
        await token_sender(
            "reviewer", {**billed_to_them, ACTING_USER_KEY: mine, SENDER_USER_KEY: theirs}
        )
        is None
    )


@pytest.mark.parametrize("kind", ["reviewer", "review-scout"])
@pytest.mark.parametrize("linked", [True, False])
async def test_review_billing_uses_pr_author_not_requester(
    monkeypatch: pytest.MonkeyPatch, kind: str, linked: bool
) -> None:
    author_id, langsmith_id, requester_id = uuid7(), uuid7(), uuid7()
    author = User(
        id=author_id,
        identities=[UserIdentity(provider="langsmith", external_id=str(langsmith_id))]
        if linked
        else [],
    )
    requester = User(
        id=requester_id,
        identities=[UserIdentity(provider="github", external_id="3001", login="requester")],
    )
    monkeypatch.setattr(
        PullRequest,
        "get",
        AsyncMock(return_value=SimpleNamespace(author_user_id=author_id, author="author")),
    )
    monkeypatch.setattr(
        User, "get", AsyncMock(side_effect=lambda id: author if id == author_id else requester)
    )
    monkeypatch.setattr(User, "for_login", AsyncMock(return_value=requester))
    prepared = await dispatch.prepare_durable_run(
        kind,
        {
            "configurable": {
                "user_id": str(requester_id),
                "github_login": "requester",
                "repo": {"owner": "org", "name": "repo"},
                "pr_number": 1,
            }
        },
        None,
        source="dashboard",
        as_sender=True,
    )
    metadata = prepared["metadata"]
    assert "billed_user_id" not in metadata
    assert metadata["billing_bucket"] == "user"
    assert metadata["billed_robin_user_id"] == str(author_id)
    assert metadata["user_id"] == str(author_id)
    assert "ls_attribution_identifier" not in metadata
    assert prepared["configurable"]["user_id"] == str(requester_id)
    assert metadata[ACTING_USER_KEY] == str(requester_id)
    # Reviews count as shared spend: attributed to the author, paid with Robin's key.
    assert metadata[MODEL_KEY_FIELD] == ROBIN_MODEL_KEY

    monkeypatch.setattr(PullRequest, "get", AsyncMock(return_value=None))
    unresolved = await dispatch.prepare_durable_run(
        kind, prepared, None, source="dashboard", as_sender=True
    )
    assert unresolved["metadata"]["billing_bucket"] == "system"
    assert "user_id" not in unresolved["metadata"]
    assert unresolved["metadata"][ACTING_USER_KEY] == str(requester_id)
    assert unresolved["configurable"]["user_id"] == str(requester_id)
    assert "billed_robin_user_id" not in unresolved["metadata"]
    assert "ls_attribution_identifier" not in unresolved["metadata"]
    assert unresolved["metadata"][MODEL_KEY_FIELD] == ROBIN_MODEL_KEY


@pytest.mark.parametrize("status", ["success", "error", "timeout", "interrupted"])
async def test_pr_agent_completion_invalidates_review_without_a_github_event(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    client = _FakeClient()
    monkeypatch.setattr(completion, "langgraph_client", lambda: client)
    requester = User(id=uuid7())
    monkeypatch.setattr(User, "for_login", AsyncMock(return_value=requester))
    await dispatch.create_durable_run(
        "thread-1",
        "agent",
        input={"messages": []},
        source="dashboard",
        thread_title=None,
        config={
            "configurable": {
                "github_login": "requester",
                "repo": {"owner": "org", "name": "repo"},
                "pr_number": 1,
            }
        },
        client=client,
    )
    created = client.runs.created[-1]
    assert created["metadata"]["billed_robin_user_id"] == str(requester.id)
    topic = Topic.PULL_REQUESTS.keyed("org/repo/1")
    assert await outbox.invalidated_since({topic: 60}) == {topic}
    async with postgres.transaction() as conn:
        await conn.execute(
            text("DELETE FROM ui_invalidation WHERE topic = :topic"), {"topic": topic}
        )

    await completion.handle_run_completion(
        {
            "thread_id": "thread-1",
            "run_id": "run-1",
            "status": status,
            "metadata": created["metadata"],
        }
    )

    assert await outbox.invalidated_since({topic: 60}) == {topic}


@pytest.mark.asyncio
async def test_create_durable_run_preserves_existing_prepare_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    monkeypatch.setattr(dispatch, "COMPLETION_WEBHOOK_URL", None)

    await dispatch.create_durable_run(
        "thread-1",
        "agent",
        input={"messages": []},
        source="schedule",
        thread_title=None,
        config={"configurable": {"prepare_run_id": "existing"}},
        client=client,
    )

    created = client.runs.created[0]
    assert "webhook" not in created
    assert created["config"]["configurable"]["invocation_id"] == "existing"
    assert "prepare_run_id" not in created["config"]["configurable"]
    assert "prepare_run_id" not in created["metadata"]


def test_langsmith_system_followup_runs_without_github() -> None:
    configurable = dispatch.follow_up_configurable(
        {
            "owner_login": "user:019abcde-0000-7000-8000-000000000001",
            "github_login": "admin",
            "repo": {"owner": "private", "name": "repo"},
        },
        "thread-1",
    )
    assert configurable["github_linked"] is False
    assert configurable["auth_provider"] == "langsmith"
    assert configurable["user_id"] == "019abcde-0000-7000-8000-000000000001"
    assert configurable["repo_explicitly_none"] is True
    assert "github_login" not in configurable
    assert "repo" not in configurable


async def test_private_followup_acts_as_github_linked_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metadata = {"owner_login": "octocat", "owner_type": "user", "visibility": "private"}
    configurable = dispatch.follow_up_configurable(metadata, "thread-1")
    assert configurable["github_login"] == "octocat"

    async def read_thread(thread_id: str) -> dict[str, dict[str, str]]:
        assert thread_id == "thread-1"
        return {"metadata": metadata}

    monkeypatch.setattr("openswe.utils.thread_reads.read_thread", read_thread)
    assert (
        await credential_scope.private_credential_login({"configurable": configurable}) == "octocat"
    )


def test_followup_keeps_saved_github_login_and_skips_public_owner() -> None:
    private = dispatch.follow_up_configurable(
        {"owner_login": "octocat", "github_login": "other", "visibility": "private"},
        "thread-1",
    )
    assert private["github_login"] == "other"
    public = dispatch.follow_up_configurable(
        {"owner_login": "octocat", "visibility": "public"}, "thread-1"
    )
    assert "github_login" not in public


def test_prepare_run_config_rejects_conflicting_invocation_ids() -> None:
    with pytest.raises(ValueError, match="conflicts"):
        dispatch.prepare_run_config(
            {
                "configurable": {
                    "invocation_id": "invocation-1",
                    "prepare_run_id": "invocation-2",
                }
            },
            None,
        )


@pytest.mark.usefixtures("registry_db")
async def test_dispatch_keys_a_linked_slack_sender_on_their_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALLOWED_GITHUB_USERS", "mason-gh")
    user = await User.sign_in("github", "2001", login="mason-gh")
    await user.link("slack", "U123", team_id="T1")

    run_input = await dispatch.dispatch_input(
        "hello",
        "slack",
        {
            "slack_thread": {
                "triggering_user_id": "U123",
                "channel_id": "C123",
                "channel_context": {
                    "name": "eng",
                    "topic": "description-only-routing topic",
                    "purpose": "description-only-routing purpose",
                    "description": "description-only-routing description",
                },
            }
        },
    )

    envelope = ElementTree.fromstring(run_input["messages"][-1]["content"])
    assert envelope.attrib["sender"] == f"user:{user.id}"
    assert "description-only-routing" not in str(run_input)


async def test_dispatch_uses_moved_slack_destination_from_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = AsyncMock()
    client.runs.create.return_value = {"run_id": "run-1"}
    client.runs.list.return_value = [{"run_id": "run-1"}]
    client.threads.get.return_value = {
        "metadata": {"source_context": {"slack_thread": {"channel_id": "C2", "thread_ts": "2.0"}}}
    }
    serve_runs_from(monkeypatch, client)
    set_status = AsyncMock(return_value=True)
    monkeypatch.setattr(slack_thinking, "set_slack_thread_status", set_status)
    await dispatch.create_durable_run(
        "thread-1",
        "agent",
        input={"messages": []},
        source="slack",
        thread_title=None,
        client=client,
        config={"configurable": {"slack_thread": {"channel_id": "C1", "thread_ts": "1.0"}}},
    )
    client.threads.get.assert_awaited_once_with("thread-1")
    set_status.assert_awaited_once_with("C2", "2.0", "Thinking...")


async def test_dispatch_reads_task_state_if_run_finishes_before_status_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = AsyncMock()
    client.runs.create.return_value = {"run_id": "run-1"}
    client.runs.list.return_value = []
    client.threads.get.return_value = {
        "metadata": {
            "running_background_tasks": ["cmd-1"],
            "source_context": {"slack_thread": {"channel_id": "C1", "thread_ts": "1.0"}},
        }
    }
    serve_runs_from(monkeypatch, client)
    set_status = AsyncMock()
    monkeypatch.setattr(slack_thinking, "set_slack_thread_status", set_status)
    await dispatch.create_durable_run(
        "thread-1",
        "agent",
        input={"messages": []},
        source="slack",
        thread_title=None,
        client=client,
        config={"configurable": {"slack_thread": {"channel_id": "C1", "thread_ts": "1.0"}}},
    )
    client.threads.get.assert_awaited_once_with("thread-1")
    set_status.assert_awaited_once_with("C1", "1.0", "Waiting for background tasks…")


@pytest.mark.parametrize("system_billing", [True, False])
async def test_system_billing_is_server_owned(monkeypatch, system_billing):
    from openswe.dashboard import langsmith_oauth

    operator = User(id=uuid7())
    monkeypatch.setattr(User, "for_login", AsyncMock(return_value=operator))
    monkeypatch.setattr(langsmith_oauth, "langsmith_oauth_configured", lambda: True)
    revoked = AsyncMock(return_value=None)
    monkeypatch.setattr(langsmith_oauth, "langsmith_access_token", revoked)
    context = AsyncMock(return_value={"graph": "agent"})
    monkeypatch.setattr(runtimes, "remote_run_context", context)
    client = _FakeClient()
    await dispatch.dispatch_agent_run(
        "thread-1",
        None,
        {"user_id": str(operator.id), "github_login": "queue-operator"},
        input={"messages": []},
        client=client,
        thread_title=None,
        source="dashboard",
        origin="automation",
        system_billing=system_billing,
        metadata={"billing_bucket": "system", MODEL_KEY_FIELD: ROBIN_MODEL_KEY},
    )
    await runtimes.MdaRuntime("http://mda.test").run_payload(
        "thread-1", client.runs.created[0], thread_metadata={}
    )
    token_metadata = context.call_args.kwargs["metadata"]
    assert token_metadata["billing_bucket"] == ("system" if system_billing else "user")
    assert context.call_args.args[0]["user_id"] == str(operator.id)
    access = langsmith_oauth.LangSmithModelAccess.for_run({"metadata": token_metadata})
    if system_billing:
        assert "billed_robin_user_id" not in token_metadata
        assert (await access.credential()).kind == "deployment"
        revoked.assert_not_awaited()
    else:
        assert MODEL_KEY_FIELD not in token_metadata
        assert access.user_id == operator.id
