"""Global defaults, shared cache invalidation and admin-only writes."""

import asyncio
from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock

import httpx2
import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from runtime_api import models as runtime_models
from runtime_api.models import MODEL_PROVIDERS

from openswe.audit_logs import tools as audit_tools
from openswe.audit_logs.context import current_audit_log
from openswe.audit_logs.models import AuditLog
from openswe.dashboard import oauth, routes, settings, settings_cache
from openswe.dashboard.execution_defaults import EXECUTION_DEFAULTS, ExecutionDefaults
from openswe.dashboard.settings import SettingsUpdate, upsert_instance_settings
from openswe.tools import access as tool_access
from openswe.tools.access import Access
from openswe.tools.mcp_exposure import EXPOSED_TOOLS
from openswe.tools.settings import patch_settings, read_settings
from openswe.users.repository_defaults import RepositoryDefaults
from openswe.utils.json_types import JsonObject
from tests.support.models import TestModels


async def test_a_save_reaches_cached_reads_at_once(registry_db) -> None:
    assert (await settings_cache.cached_settings()).org_review_guidelines is None
    await upsert_instance_settings(SettingsUpdate(org_guidelines="Shared review policy"))
    assert (await settings_cache.cached_settings()).org_review_guidelines == "Shared review policy"
    await settings.INSTANCE_SETTINGS.put(
        "", {"org_guidelines": "Shared review policy", "fallback_models": {"xai": "xai:retired"}}
    )
    await settings.Settings.patch({"org_guidelines": "Updated policy"})
    assert (await settings_cache.cached_settings()).org_review_guidelines == "Updated policy"


async def test_retired_gateway_override_is_not_returned(registry_db) -> None:
    await settings.INSTANCE_SETTINGS.put("", {"gateway_enabled": False, "pr_summaries": False})
    current = await settings.get_settings()
    assert "gateway_enabled" not in current
    assert "gateway_enabled" not in await settings.instance_record()
    assert current["pr_summaries"] is False


@pytest.mark.parametrize("model", ["google_genai:gemini-4-carbon", "google_genai:gemini-4-neon"])
async def test_unrelated_edit_preserves_inactive_defaults(
    registry_db, monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    monkeypatch.setenv("LLM_MODEL_ID", model)
    monkeypatch.setenv("LLM_REASONING_EFFORT", "high")
    saved = {
        "default_agent_model": model,
        "default_agent_reasoning_effort": "high",
        "default_agent_routing_balanced_model": model,
        "default_agent_routing_balanced_reasoning_effort": "high",
        "fallback_models": {"openai": model},
    }
    await settings.INSTANCE_SETTINGS.put("", saved)
    await settings.Settings.patch({"org_guidelines": "Updated policy"})
    cached = await settings_cache.cached_settings()
    expected = (TestModels.DEFAULT, TestModels.DEFAULT_EFFORT)
    assert cached.default_model("agent") == expected
    assert cached.agent_routing_models["balanced"] == expected
    assert model not in cached.fallbacks.chosen.values()
    stored = await settings.INSTANCE_SETTINGS.get()
    assert stored and saved.items() <= stored.items()


@pytest.mark.parametrize("tier", ["fast", "balanced", "performance"])
async def test_neon_opt_in_is_per_routing_tier(registry_db, tier: str) -> None:
    neon = settings.NEON_MODEL_ID
    await settings.INSTANCE_SETTINGS.put(
        "",
        {
            "default_agent_routing_balanced_model": neon,
            "default_agent_routing_balanced_reasoning_effort": "high",
        },
    )
    await settings.Settings.patch(
        {
            f"default_agent_routing_{tier}_model": neon,
            f"default_agent_routing_{tier}_reasoning_effort": "medium",
            "fable_enabled": True,
        }
    )
    await settings.Settings.patch({"org_guidelines": "Other edit"})
    routes = (await settings_cache.cached_settings()).agent_routing_models
    assert routes[tier] == (neon, "medium")
    assert [key for key, pair in routes.items() if pair[0] == neon] == [tier]
    with pytest.raises(ValueError, match="unsupported agent model"):
        SettingsUpdate(default_agent_model=neon, default_agent_reasoning_effort="high")


async def test_a_failed_store_read_is_not_cached(
    registry_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    await upsert_instance_settings(SettingsUpdate(org_guidelines="Shared review policy"))
    real_record = settings.instance_record
    monkeypatch.setattr(
        settings, "instance_record", AsyncMock(side_effect=RuntimeError("unavailable"))
    )
    assert (await settings_cache.cached_settings()).org_review_guidelines is None
    monkeypatch.setattr(settings, "instance_record", real_record)
    assert (await settings_cache.cached_settings()).org_review_guidelines == "Shared review policy"


def test_historical_scoped_repository_defaults_are_ignored() -> None:
    personal = RepositoryDefaults.model_validate(
        {
            "default_repo": "acme/global",
            "workspace_default_repos": {"oss": "acme/private"},
        }
    )
    assert personal.repo_config() == {"owner": "acme", "name": "global"}
    assert (
        RepositoryDefaults.model_validate(
            {
                "workspace_default_repos": {"default": "acme/private"},
            }
        ).repo_config()
        is None
    )


@pytest.mark.parametrize("existing", [False, True])
async def test_execution_defaults_audit_tracks_concurrent_overwrites(
    registry_db, monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    if existing:
        await EXECUTION_DEFAULTS.update(ExecutionDefaults(prompt="Original"))
    patch = EXECUTION_DEFAULTS.records.patch
    both_started = asyncio.Event()
    first_committed = asyncio.Event()

    async def ordered_patch(key: str, changes: JsonObject) -> tuple[JsonObject, JsonObject]:
        if changes["prompt"] == "First":
            await both_started.wait()
            saved = await patch(key, changes)
            first_committed.set()
            return saved
        both_started.set()
        await first_committed.wait()
        return await patch(key, changes)

    async def save(prompt: str) -> AuditLog:
        entry = AuditLog(operation_name="patch_execution_defaults")
        token = current_audit_log.set(entry)
        try:
            await EXECUTION_DEFAULTS.update(ExecutionDefaults(prompt=prompt))
        finally:
            current_audit_log.reset(token)
        return entry

    monkeypatch.setattr(EXECUTION_DEFAULTS.records, "patch", ordered_patch)
    async with asyncio.timeout(10):
        entries = await asyncio.gather(save("First"), save("Original"))
    for entry in entries:
        assert entry.enrichments.settings_scope == "execution"
        assert entry.enrichments.settings_changes == {
            "prompt": {"before": "[REDACTED]", "after": "[REDACTED]"}
        }
    assert (await EXECUTION_DEFAULTS.load()).prompt == "Original"
    assert (await save("Original")).enrichments.settings_changes == {}


@pytest.mark.parametrize("actor,status", [(None, 401), ("member", 403), ("admin", 200)])
async def test_execution_defaults_api_is_admin_only_and_round_trips(
    registry_db, monkeypatch: pytest.MonkeyPatch, actor: str | None, status: int
) -> None:
    monkeypatch.setenv("CONFIGURED_ADMINS", "admin")
    monkeypatch.delenv("DASHBOARD_BASE_URL", raising=False)
    monkeypatch.delenv("DASHBOARD_ALLOWED_ORIGINS", raising=False)
    app = FastAPI()
    app.include_router(routes.router)
    if actor:
        app.dependency_overrides[oauth.require_session] = lambda: {"sub": actor}
    entry = AuditLog(operation_name="patch_execution_defaults")
    token = current_audit_log.set(entry)
    try:
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.patch(
                "/dashboard/api/settings/execution",
                json={
                    "prompt": "Private instructions",
                    "create_params": {"run_config": {"env_vars": {"REGION": "us"}}},
                },
            )
            assert response.status_code == status, response.text
            fetched = await client.get("/dashboard/api/settings/execution")
            assert fetched.status_code == status, fetched.text
            if status == 200:
                assert fetched.json() == response.json()
                assert fetched.json()["prompt"] == "Private instructions"
    finally:
        current_audit_log.reset(token)
    if status != 200:
        assert await EXECUTION_DEFAULTS.load() == ExecutionDefaults()
        assert entry.enrichments.settings_changes is None
    else:
        assert entry.enrichments.settings_scope == "execution"
        assert entry.enrichments.settings_changes == {
            "prompt": {"before": "[REDACTED]", "after": "[REDACTED]"},
            "create_params": {"before": "[REDACTED]", "after": "[REDACTED]"},
        }
        assert "Private instructions" not in entry.model_dump_json()
        assert "REGION" not in entry.model_dump_json()


def test_protected_paths_are_plain_repository_pathspecs() -> None:
    update = SettingsUpdate(protected_paths=[" /CODEOWNERS ", ".github/workflows/", "CODEOWNERS"])
    assert update.protected_paths == ["CODEOWNERS", ".github/workflows/"]
    for path in (":(exclude)src", "../secrets", "a/./b", "line\nbreak", "ci/[yml", "ci/\\"):
        with pytest.raises(ValidationError):
            SettingsUpdate(protected_paths=[path])


@pytest.mark.parametrize(
    ("backups", "error"),
    [
        ({"ollama": TestModels.OPENAI}, "isn't a model provider"),
        ({"ollama": None}, "isn't a model provider"),
        ({"anthropic": "openai:retired"}, "isn't a supported model"),
        ({"openai": TestModels.FABLE}, "cannot be a backup model"),
        ({"anthropic": TestModels.ANTHROPIC_ALT}, "must come from another provider"),
        ({"openai": TestModels.FIREWORKS}, "isn't served through the LangSmith gateway"),
    ],
)
def test_a_backup_model_is_another_gateway_providers_default_capable_model(
    monkeypatch: pytest.MonkeyPatch, backups: dict[str, str | None], error: str
) -> None:
    # As if Fireworks models ran on the deployment's own hosts rather than through the gateway.
    monkeypatch.delitem(runtime_models._GATEWAY_PROVIDER_PATHS, "fireworks")
    with pytest.raises(ValidationError, match=error):
        SettingsUpdate(fallback_models=backups)


def test_backup_models_layer_an_admins_choice_over_the_deployments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    update = SettingsUpdate(fallback_models={"anthropic": None, "fireworks": TestModels.OPENAI})
    assert SettingsUpdate(fallback_models={}).fallback_models is None
    monkeypatch.setenv("LLM_FALLBACK_MODEL_ID", TestModels.ANTHROPIC)
    # A choice the catalog no longer allows falls back to the deployment's.
    stored = settings.Settings(
        {"fallback_models": {**(update.fallback_models or {}), "xai": "xai:retired"}}
    )

    assert stored.response()["fallback_models"] == update.fallback_models
    assert stored.response()["fallback_model_defaults"] == dict.fromkeys(
        MODEL_PROVIDERS, TestModels.ANTHROPIC
    )
    assert {
        provider: (stored.fallbacks.for_provider(provider), stored.fallbacks.source(provider))
        for provider in ("anthropic", "fireworks", "xai")
    } == {
        "anthropic": (None, "setting"),
        "fireworks": (TestModels.OPENAI, "setting"),
        "xai": (TestModels.ANTHROPIC, "env"),
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"slack_channel_ids": ["C123"]},
        {"vcpus": 0},
        {"create_params": {"api_key": "must-not-persist"}},
        {"create_params": {"region": "us"}},
        {"create_params": {"labels": {"team": "infra"}}},
        {"create_params": {"proxy_config": {"rules": "invalid"}}},
        {
            "create_params": {
                "proxy_config": {
                    "rules": [{"headers": [{"name": "Authorization", "value": "secret"}]}]
                }
            }
        },
        {"create_params": {"access_delegation": {"permissions": "invalid"}}},
    ],
)
def test_execution_defaults_reuse_sandbox_validation(changes: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ExecutionDefaults.model_validate(changes)


@pytest.mark.parametrize(
    "patch",
    [patch_settings, EXPOSED_TOOLS["patch_settings"][0]],
    ids=["agent", "mcp"],
)
async def test_execution_defaults_tool_rechecks_admin_access_and_redacts_shared_results(
    registry_db,
    monkeypatch: pytest.MonkeyPatch,
    patch: Callable[..., Awaitable[dict[str, object]]],
) -> None:
    entries: list[AuditLog] = []
    monkeypatch.setattr(AuditLog, "enrich_tool", AsyncMock())
    monkeypatch.setattr(audit_tools, "append_safely", AsyncMock(side_effect=entries.append))
    access = AsyncMock(return_value=Access(admin=True, admin_surface=True))
    monkeypatch.setattr(tool_access, "resolve_access", access)

    async def version() -> str:
        return (await EXECUTION_DEFAULTS.records.snapshot()).version

    await patch("execution", {"prompt": "Private instructions"}, await version())
    assert (await read_settings("execution"))["values"]["prompt"] == "Private instructions"
    access.return_value = Access(admin=True, sole=True)
    assert await patch("execution", {"vcpus": 6}, await version()) == {
        "ok": True,
        "resource": "execution",
        "scope": "execution",
    }
    assert (await read_settings("execution"))["ok"] is False
    access.return_value = Access(sole=True)
    assert (await patch("execution", {"vcpus": 1}, await version()))["ok"] is False
    saved = await EXECUTION_DEFAULTS.load()
    assert saved.vcpus == 6
    assert [entry.operation_succeeded for entry in entries] == [True, True, False]
    assert all("Private instructions" not in entry.model_dump_json() for entry in entries)
