"""Structured settings preserve dashboard validation and private audience boundaries."""

from collections.abc import Callable
from unittest.mock import AsyncMock

import pytest
from runtime_api.model_catalog import NEON_MODEL_ID
from sqlalchemy.exc import DBAPIError

from openswe.agent_api.runs import run_config
from openswe.agent_api.tokens import RemoteRun
from openswe.audit_logs import tools as audit_tools
from openswe.audit_logs.models import AuditLog
from openswe.dashboard import user_preferences
from openswe.dashboard.execution_defaults import EXECUTION_DEFAULTS, ExecutionDefaults
from openswe.dashboard.settings import (
    SettingsUpdate,
    get_instance_settings,
    upsert_instance_settings,
)
from openswe.dashboard.settings_records import INSTANCE_SETTINGS
from openswe.run_config import RunConfig
from openswe.tools import settings as module
from openswe.tools.settings import SettingsResource, patch_settings, read_settings
from openswe.users import User

pytestmark = pytest.mark.usefixtures("registry_db")


@pytest.fixture(autouse=True)
def private_admin(grant_tool_access: Callable[..., None], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLOWED_GITHUB_USERS", "person,other")
    monkeypatch.setenv("ALLOWED_GITHUB_ORGS", "")
    grant_tool_access(private=True, owner=True, admin=True, admin_surface=True, direct=True)


async def test_all_global_fields_are_discoverable_and_roundtrip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_FALLBACK_MODEL_ID", "anthropic:claude-opus-5-5")
    result = await read_settings("instance", schema_only=True)
    assert set(result["schema"]["properties"]) == set(SettingsUpdate.model_fields)
    dormant = {
        "default_agent_model": "google_genai:gemini-4-carbon",
        "default_agent_reasoning_effort": "high",
        "default_agent_routing_balanced_model": NEON_MODEL_ID,
        "default_agent_routing_balanced_reasoning_effort": "medium",
    }
    await INSTANCE_SETTINGS.put(
        "",
        {
            "pr_summaries": False,
            "fallback_models": {"xai": "xai:retired", "anthropic": None},
            **dormant,
        },
    )
    result = await read_settings("instance")
    assert result["values"]["fallback_models"] == {"anthropic": None}
    assert result["effective"]["fallback_models"]["openai"] == "anthropic:claude-opus-5-5"
    assert result["effective"]["fallback_models"]["anthropic"] is None
    version = result["version"]
    with pytest.raises(ValueError):
        await patch_settings(
            "instance",
            {
                key: dormant[key]
                for key in ("default_agent_model", "default_agent_reasoning_effort")
            },
            version,
        )
    await patch_settings(
        "instance",
        {"org_guidelines": "Keep this", "review_browser_domains": ["EXAMPLE.COM"]},
        version,
    )
    stored = await get_instance_settings()
    assert stored["org_guidelines"] == "Keep this"
    assert stored["pr_summaries"] is False
    assert stored["fallback_models"] == {"anthropic": None}
    assert stored["review_browser_domains"] == ["example.com"]
    assert stored.agent_routing_models["balanced"][0] != NEON_MODEL_ID
    raw = await INSTANCE_SETTINGS.get()
    assert raw is not None
    assert {key: raw.get(key) for key in dormant} == dormant
    version = (await read_settings("instance"))["version"]
    await patch_settings("instance", {"org_guidelines": None}, version)
    assert (await get_instance_settings())["org_guidelines"] is None
    flags = await read_settings("feature_flags")
    assert flags["values"]["slack_bot_trigger_mode"] is None
    assert flags["effective"]["slack_bot_trigger_mode"] == "mentions"
    await patch_settings("feature_flags", {"slack_bot_trigger_mode": "true"}, flags["version"])
    assert (await get_instance_settings())["slack_bot_trigger_mode"] == "true"
    assert (await get_instance_settings())["pr_summaries"] is False


async def test_model_only_backup_patch_keeps_effort_only_for_unchanged_models() -> None:
    sol = "openai:gpt-6.2-sol"
    opus = "anthropic:claude-opus-5-5"
    await upsert_instance_settings(
        SettingsUpdate(
            fallback_models={"anthropic": sol, "google_genai": sol, "openai": opus},
            fallback_reasoning_efforts={
                "anthropic": "high",
                "google_genai": "high",
                "openai": "max",
            },
        )
    )
    version = (await read_settings("instance"))["version"]
    await patch_settings(
        "instance",
        {"fallback_models": {"anthropic": None, "google_genai": opus, "openai": opus}},
        version,
    )
    stored = await get_instance_settings()
    assert stored.fallbacks.chosen == {"anthropic": None, "google_genai": opus, "openai": opus}
    assert stored.fallbacks.reasoning_efforts == {"openai": "max"}


async def test_execution_schema_and_partial_write_preserve_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEFAULT_SANDBOX_VCPUS", "4")
    monkeypatch.setenv("DEFAULT_SANDBOX_MEM_BYTES", "8589934592")
    monkeypatch.setenv("DEFAULT_SANDBOX_SNAPSHOT_FS_CAPACITY_BYTES", "34359738368")
    await EXECUTION_DEFAULTS.records.put("", {"create_params": {"retired_option": True}})
    assert set((await read_settings("execution", schema_only=True))["schema"]["properties"]) == set(
        ExecutionDefaults.model_fields
    )
    result = await read_settings("execution")
    sizes = {"vcpus": 4, "mem_bytes": 8589934592, "fs_capacity_bytes": 34359738368}
    assert {key: result["values"][key] for key in sizes} == dict.fromkeys(sizes)
    assert {key: result["effective"][key] for key in sizes} == sizes
    assert result["values"]["create_params"] == {}
    with pytest.raises(ValueError):
        await patch_settings(
            "execution", {"create_params": {"retired_option": True}}, result["version"]
        )
    await patch_settings("execution", {"prompt": "Robin guidance"}, result["version"])
    assert (await EXECUTION_DEFAULTS.load()).prompt == "Robin guidance"
    with pytest.raises(ValueError, match="Settings changed"):
        await patch_settings("execution", {"prompt": "stale"}, result["version"])


@pytest.mark.parametrize("key", ["idle_ttl_seconds", "delete_after_stop_seconds"])
async def test_execution_read_allows_repairing_a_saved_invalid_timeout(key: str) -> None:
    invalid = {"create_params": {key: "30m"}}
    with pytest.raises(ValueError, match=key):
        ExecutionDefaults.model_validate(invalid)
    await EXECUTION_DEFAULTS.records.put("", invalid)
    result = await read_settings("execution")
    assert result["values"]["create_params"] == {key: "30m"}
    await patch_settings("execution", {"create_params": {key: 1800}}, result["version"])
    assert (await EXECUTION_DEFAULTS.load()).create_params == {key: 1800}


@pytest.mark.parametrize("changes", [{"not_a_setting": True}, {"pr_summaries": "yes"}, {}])
async def test_unknown_fields_and_wrong_types_are_refused(changes: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        await patch_settings("instance", changes, "missing")
    assert (await INSTANCE_SETTINGS.snapshot()).version == "missing"


async def test_cross_field_validation_preserved() -> None:
    with pytest.raises(ValueError):
        await patch_settings("instance", {"review_shadow_percent": 101}, "missing")
    with pytest.raises(ValueError):
        await patch_settings(
            "instance", {"review_browser_domains": ["https://example.com"]}, "missing"
        )


async def test_dashboard_write_and_racing_write_reject_stale_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await patch_settings("instance", {"pr_summaries": False}, "missing")
    version = (await INSTANCE_SETTINGS.snapshot()).version
    await upsert_instance_settings(SettingsUpdate(org_guidelines="Dashboard write"))
    with pytest.raises(ValueError, match="Settings changed"):
        await patch_settings("instance", {"pr_summaries": True}, version)
    original = INSTANCE_SETTINGS.put

    async def racing_put(
        key: str, value: dict[str, object], *, expected_version: str | None = None
    ) -> None:
        await original(key, {"org_guidelines": "concurrent"})
        await original(key, value, expected_version=expected_version)

    version = (await INSTANCE_SETTINGS.snapshot()).version
    monkeypatch.setattr(INSTANCE_SETTINGS, "put", racing_put)
    with pytest.raises(ValueError, match="Settings changed"):
        await patch_settings("instance", {"pr_summaries": True}, version)
    assert (await INSTANCE_SETTINGS.get())["org_guidelines"] == "concurrent"


async def test_shared_admin_writes_are_ack_only_and_reads_refused(
    grant_tool_access: Callable[..., None],
) -> None:
    grant_tool_access(admin=True, sole=True)
    assert await patch_settings("instance", {"org_guidelines": "private guidance"}, "missing") == {
        "ok": True,
        "resource": "instance",
        "scope": "instance",
    }
    assert (await read_settings("instance"))["ok"] is False
    assert (await read_settings("instance", schema_only=True))["ok"] is False
    grant_tool_access(admin=True)
    assert (await patch_settings("instance", {"org_guidelines": "no"}, "missing"))["ok"] is False


async def test_shared_validation_does_not_echo_invalid_model_choices(
    grant_tool_access: Callable[..., None],
) -> None:
    patch = {
        "default_agent_model": "private-invalid-model",
        "default_agent_reasoning_effort": "high",
    }
    grant_tool_access(admin=True, sole=True)
    with pytest.raises(ValueError, match="Invalid settings patch") as error:
        await patch_settings("instance", patch, "missing")
    assert "private-invalid-model" not in str(error.value)
    assert "default_agent_model" not in str(error.value)
    grant_tool_access(private=True, owner=True, admin=True, admin_surface=True, direct=True)
    with pytest.raises(ValueError, match="unsupported agent model"):
        await patch_settings("instance", patch, "missing")


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize(
    ("resource", "patch", "field", "error_type"),
    [
        ("instance", {"pr_summaries": "private-input"}, "pr_summaries", "bool_type"),
        ("execution", {"prompt": ["private-input"]}, "prompt", "string_type"),
    ],
)
async def test_validation_details_follow_the_authorized_audience(
    grant_tool_access: Callable[..., None],
    shared: bool,
    resource: str,
    patch: dict[str, object],
    field: str,
    error_type: str,
) -> None:
    if shared:
        grant_tool_access(admin=True, sole=True)
    with pytest.raises(ValueError, match="Invalid settings patch") as error:
        await patch_settings(resource, patch, "missing")
    message = str(error.value)
    assert "private-input" not in message
    assert (field in message) is (not shared)
    assert (error_type in message) is (not shared)
    assert "Settings changed" not in message


async def test_nonadmin_toggle_and_personal_scope(
    grant_tool_access: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await User.sign_in("github", "person", login="person")
    cfg = RunConfig(github_login="person", github_linked=True)
    monkeypatch.setattr(module, "configurable", lambda: cfg)
    monkeypatch.setattr(module, "actor_is_admin", AsyncMock(return_value=False))
    grant_tool_access(private=True, owner=True, direct=True)
    with pytest.raises(ValueError, match="enable personal_settings_tools_enabled"):
        await read_settings("profile", schema_only=True)
    await INSTANCE_SETTINGS.put("", {"personal_settings_tools_enabled": True})
    with pytest.raises(ValueError, match="enable personal_settings_tools_enabled"):
        await patch_settings("profile", {"branch_prefix": "blocked/"})
    cfg = RunConfig.from_config(
        run_config(
            RemoteRun(
                thread_id="settings-run",
                assistant_id="agent",
                configurable={
                    "github_login": "person",
                    "personal_settings_tools_enabled": True,
                },
            )
        )
    )
    await patch_settings("profile", {"branch_prefix": "personal/"})
    values = (await read_settings("profile"))["values"]
    assert isinstance(values, dict)
    assert values["branch_prefix"] == "personal/"
    assert "email" not in values and "access_token" not in values
    await patch_settings("preferences", {"auto_show_changes": False})
    assert (await read_settings("preferences"))["values"]["auto_show_changes"] is False
    await patch_settings("user_preferences", {"concierge_mode": True})
    assert (await read_settings("user_preferences"))["values"]["concierge_mode"] is True
    with pytest.raises(ValueError, match="resource schema"):
        await patch_settings("user_preferences", {"proactive_thread_id": "t1"})
    await patch_settings("instructions", {"instructions": "My instructions"})
    assert (await read_settings("instructions"))["values"]["instructions"] == "My instructions"
    assert (await read_settings("profile", user_id=user.id))["ok"] is False
    assert (await read_settings("instance", schema_only=True))["ok"] is False
    assert (await patch_settings("instance", {"personal_settings_tools_enabled": True}, "missing"))[
        "ok"
    ] is False
    cfg.personal_settings_tools_enabled = False
    with pytest.raises(ValueError, match="enable personal_settings_tools_enabled"):
        await patch_settings("profile", {"branch_prefix": "blocked/"})


async def test_failed_preference_read_does_not_write_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await User.sign_in("github", "other", login="other")
    monkeypatch.setattr(module, "actor_is_admin", AsyncMock(return_value=True))
    monkeypatch.setattr(
        user_preferences.USER_PREFERENCES, "get", AsyncMock(side_effect=RuntimeError("down"))
    )
    writer = AsyncMock()
    monkeypatch.setattr(module, "set_user_preferences", writer)
    with pytest.raises(RuntimeError, match="down"):
        await patch_settings("preferences", {"auto_show_changes": False}, user_id=user.id)
    writer.assert_not_awaited()


async def test_admin_can_access_other_person_without_toggle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await User.sign_in("github", "other", login="other")
    monkeypatch.setattr(module, "actor_is_admin", AsyncMock(return_value=True))
    entries: list[AuditLog] = []

    async def append(entry: AuditLog) -> None:
        entries.append(entry)

    monkeypatch.setattr(audit_tools, "append_safely", append)
    await patch_settings("instructions", {"instructions": "User guidance"}, user_id=user.id)
    assert (await read_settings("instructions", user_id=user.id))["values"][
        "instructions"
    ] == "User guidance"
    await patch_settings(
        "profile",
        {"experimental_background_callbacks": True, "branch_prefix": "private-secret"},
        user_id=user.id,
    )
    await patch_settings("user_preferences", {"concierge_mode": True}, user_id=user.id)
    profile, preferences = entries[1:]
    assert profile.enrichments.settings_changes == {
        "experimental_background_callbacks": {"before": None, "after": True}
    }
    assert preferences.enrichments.settings_changes == {
        "concierge_mode": {"before": None, "after": True}
    }
    for entry in (profile, preferences):
        assert entry.operation_succeeded is True
        assert entry.enrichments.settings_scope == "personal"
        assert entry.enrichments.resource_ids == [str(user.id)]
        assert "private-secret" not in entry.model_dump_json()
    with pytest.raises(DBAPIError, match="unsupported Unicode escape sequence"):
        await patch_settings(
            "profile",
            {"concierge_mode": False, "branch_prefix": "invalid\u0000prefix"},
            user_id=user.id,
        )
    failed = entries[-1]
    stored = await User.get(user.id)
    assert stored is not None and stored.typed_preferences.concierge_mode is False
    assert failed.operation_succeeded is False
    assert failed.enrichments.settings_changes == {
        "concierge_mode": {"before": True, "after": False}
    }


def test_all_resource_schemas_use_model_fields() -> None:
    for resource in SettingsResource:
        assert set(resource.schema()["properties"]) == resource.fields
        assert resource.schema()["additionalProperties"] is False


async def test_unlinked_person_cannot_use_a_stale_owner_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    person = await User.sign_in("github", "person", login="person")
    monkeypatch.setattr(module, "actor_is_admin", AsyncMock(return_value=False))
    monkeypatch.setattr(
        module,
        "configurable",
        lambda: RunConfig(
            user_id=str(person.id),
            github_login="stale-owner",
            github_linked=False,
            personal_settings_tools_enabled=True,
        ),
    )
    await patch_settings("instructions", {"instructions": "Own private guidance"})
    result = await read_settings("instructions")
    assert result["user_id"] == str(person.id)
    assert result["values"] == {"instructions": "Own private guidance"}
