from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from openswe.agent_api.run_catalog import RunCatalog
from openswe.agent_api.run_kinds import RunKind
from openswe.agent_api.tokens import AGENT_TURN_KEY, AgentTurnSettings, RemoteRun
from openswe.dashboard import settings
from openswe.sandboxes.tool_runtime import ToolSurface
from openswe.threads import runtimes
from openswe.threads.store import THREADS
from openswe.users import User
from openswe.users.models import UserIdentity


@pytest.mark.parametrize(
    "state", ["linked", "unlinked", "system", "unavailable", "legacy", "ambiguous"]
)
async def test_run_starts_with_stored_owners_langsmith_identity(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    owner_id, ls_user_id = uuid4(), uuid4()
    owner = User(
        id=owner_id,
        identities=[UserIdentity(provider="langsmith", external_id=str(ls_user_id))]
        if state in {"linked", "legacy"}
        else [
            UserIdentity(provider="langsmith", external_id=str(uuid4())),
            UserIdentity(provider="langsmith", external_id=str(uuid4())),
        ]
        if state == "ambiguous"
        else [],
    )
    get_owner = AsyncMock(return_value=owner)
    monkeypatch.setattr(User, "get", get_owner)
    handle_holder = AsyncMock(return_value=owner)
    monkeypatch.setattr(User, "for_login", handle_holder)
    get_thread = AsyncMock(
        return_value=SimpleNamespace(
            metadata={
                "owner_type": "system" if state == "system" else "user",
                "owner_user_id": str(owner_id) if state != "legacy" else None,
                "owner_login": "reassigned-handle",
                "visibility": "public",
            }
        ),
        side_effect=RuntimeError("unavailable") if state == "unavailable" else None,
    )
    monkeypatch.setattr(THREADS, "get", get_thread)
    start = AsyncMock(return_value={"graph": "agent"})
    monkeypatch.setattr(runtimes, "remote_run_context", start)
    rewritten = await runtimes.MdaRuntime("http://mda.test").run_payload(
        "original-thread",
        {
            "assistant_id": "agent",
            "metadata": {
                "owner_ls_user_id": "caller",
                "visibility": "caller",
                "user_id": str(uuid4()),
                "origin": "github",
            },
            "config": {"configurable": {"source": "slack", "origin": "slack"}},
        },
        thread_metadata={"source": "slack", "origin": "slack"},
    )
    assert rewritten["metadata"]["origin"] == "github"
    assert rewritten["config"]["metadata"]["origin"] == "github"
    assert start.await_args.args[0]["origin"] == "github"
    assert start.await_args.kwargs["metadata"]["origin"] == "github"
    expected = str(ls_user_id) if state == "linked" else None
    assert rewritten["metadata"]["owner_ls_user_id"] == expected
    assert rewritten["config"]["metadata"]["owner_ls_user_id"] == expected
    assert rewritten["context"]["owner_ls_user_id"] == expected
    # A thread that can't be read is traced as private, so policies hiding private traces hide it.
    visibility = "private" if state == "unavailable" else "public"
    assert rewritten["metadata"]["visibility"] == visibility
    assert rewritten["config"]["metadata"]["visibility"] == visibility
    assert rewritten["context"]["visibility"] == visibility
    # Never nests in a trace the thread kept from an earlier dashboard send.
    assert rewritten["context"]["langsmith-trace"] == ""
    assert rewritten["context"]["langsmith-metadata"] == {}
    handle_holder.assert_not_awaited()
    if state in {"linked", "unlinked", "ambiguous"}:
        get_owner.assert_awaited_once_with(owner_id)
    else:
        get_owner.assert_not_awaited()


@pytest.mark.parametrize(
    ("assistant_id", "run_kind", "config_kind", "thread_kind", "expected"),
    [
        ("agent", None, None, None, "agent"),
        ("agent", "thread_wakeup", None, None, "thread_wakeup"),
        ("reviewer", None, None, "reviewer", "reviewer"),
        ("reviewer", None, None, "reviewer-shadow", "reviewer-shadow"),
        ("agent", "task_message", "follow_up", "review_chat", "task_message"),
        ("agent", None, "follow_up", "review_chat", "follow_up"),
    ],
)
async def test_run_is_stamped_with_its_kind(
    monkeypatch: pytest.MonkeyPatch,
    assistant_id: str,
    run_kind: str | None,
    config_kind: str | None,
    thread_kind: str | None,
    expected: str,
) -> None:
    input_kind = "context" if config_kind else "system" if run_kind else "human"
    monkeypatch.setattr(THREADS, "get", AsyncMock(return_value=None))
    start = AsyncMock(return_value={"graph": assistant_id})
    monkeypatch.setattr(runtimes, "remote_run_context", start)
    rewritten = await runtimes.MdaRuntime("http://mda.test").run_payload(
        "thread",
        {
            "assistant_id": assistant_id,
            "input": {
                "messages": [
                    {
                        "role": "user",
                        "content": "message",
                        "additional_kwargs": {
                            "open_swe_provenance": {"kind": input_kind, "sender": "user:alice"}
                        },
                    }
                ]
            },
            "metadata": {"kind": run_kind, "human_input": input_kind != "human"},
            "config": {
                "configurable": {"source": "slack"},
                "metadata": {"kind": config_kind} if config_kind else {},
            },
        },
        thread_metadata={"kind": thread_kind} if thread_kind else {},
    )
    metadata = rewritten["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["kind"] == expected
    assert metadata.get("human_input") == (True if input_kind == "human" else None)
    assert start.await_args is not None
    signed = start.await_args.kwargs["metadata"]
    assert signed.get("human_input") == (True if input_kind == "human" else None)
    assert rewritten["config"]["metadata"]["kind"] == expected


@pytest.mark.parametrize(
    ("enabled", "actor", "audience"),
    [
        (None, "canonical", "private"),
        (True, "canonical", "private"),
        (False, "legacy", "private"),
        (True, "unlinked", "private"),
        (True, "system", "private"),
        (True, "canonical", "collaborator"),
        (True, "canonical", "public"),
        (True, "canonical", "unowned"),
        (True, "canonical", "unavailable"),
        (True, "canonical", "system"),
    ],
)
async def test_catalog_snapshots_only_effective_feature_flags(
    monkeypatch: pytest.MonkeyPatch, enabled: bool | None, actor: str, audience: str
) -> None:
    owner_id = uuid4()
    sender_id = uuid4() if audience == "collaborator" else owner_id
    monkeypatch.setattr(
        "openswe.agent_api.run_catalog.read_thread",
        AsyncMock(
            return_value={
                "thread_id": "t",
                "metadata": {
                    "visibility": "public" if audience == "public" else "private",
                    "owner_type": "system" if audience == "system" else "user",
                    "owner_user_id": str(owner_id) if audience != "unowned" else None,
                },
            },
            side_effect=LookupError("unavailable") if audience == "unavailable" else None,
        ),
    )
    person = User(
        id=sender_id,
        preferences={
            **(
                {"concierge_mode": enabled, "experimental_proactivity": enabled}
                if enabled is not None
                else {}
            ),
            "thread_title_instructions": "private-instructions",
            "proactive_thread_id": "private-thread",
            "future_flag": True,
        },
    )
    lookup = AsyncMock(return_value=person)
    legacy = AsyncMock(return_value=person)
    monkeypatch.setattr(User, "get", lookup)
    monkeypatch.setattr(User, "for_login", legacy)
    monkeypatch.setattr(
        settings.INSTANCE_SETTINGS,
        "get",
        AsyncMock(
            return_value={
                "review_draft_prs": enabled,
                "pr_summaries": enabled,
                "model_routing_enabled": enabled,
                "slack_bot_trigger_mode": "false" if enabled is False else None,
                "org_guidelines": "private-guidelines",
                "future_flag": True,
            }
        ),
    )
    defaults = await settings.load_instance_settings()
    profile = AsyncMock(
        return_value={
            "experimental_background_callbacks": enabled,
            "concierge_mode": not bool(enabled),
            "thread_title_instructions": "private-profile",
            "future_flag": True,
        }
    )
    monkeypatch.setattr("openswe.agent_api.run_catalog.get_profile", profile)
    configurable = {
        "user_id": str(owner_id),
        "github_login": "sender" if actor != "unlinked" else None,
        "personal_settings_tools_enabled": enabled is True,
    }
    if actor in {"canonical", "system", "unlinked"}:
        configurable[AGENT_TURN_KEY] = AgentTurnSettings(
            title_model_id="openai:gpt-6.1-sol",
            profile_user_id=sender_id if actor != "system" else None,
        ).model_dump(mode="json")
    if actor == "legacy":
        configurable.pop("user_id")
    catalog = RunCatalog(
        RunKind(),
        RemoteRun(thread_id="t", assistant_id="agent", expires_at=1, configurable={}),
        ToolSurface(),
        {"configurable": configurable},
    )
    with defaults.bind():
        assert await settings.get_settings() is defaults
        snapshot = await catalog._feature_flags()
    assert settings.Settings.current() is None
    assert snapshot["instance"] == {
        "review_draft_prs": bool(enabled),
        "implementation_walkthrough_enabled": False,
        "concise_walkthrough_enabled": False,
        "pr_summaries": enabled if enabled is not None else True,
        "review_trace_links": True,
        "model_routing_enabled": enabled if enabled is not None else True,
        "model_routing_split": False,
        "model_selection_enabled": False,
        "fable_enabled": False,
        "expedited_review_enabled": False,
        "baby_sit_on_auto_merge_enabled": False,
        "slack_follow_up_suggestions": False,
        "human_review_auto_merge_enabled": True,
        "slack_bot_trigger_mode": "false" if enabled is False else "mentions",
    }
    assert snapshot["run"] == {"personal_settings_tools_enabled": enabled is True}
    if actor == "system" or audience != "private":
        assert "personal" not in snapshot
        profile.assert_not_awaited()
    else:
        assert snapshot["personal"] == {
            "concierge_mode": bool(enabled),
            "experimental_proactivity": bool(enabled),
            "experimental_background_callbacks": bool(enabled) and actor != "unlinked",
        }
        if actor == "legacy":
            legacy.assert_awaited_once_with("github", "sender")
        else:
            lookup.assert_awaited_once_with(sender_id)
    assert "private-" not in str(snapshot)
    assert "future_flag" not in str(snapshot)
