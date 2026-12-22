import asyncio
from collections.abc import Callable

import pytest
from pydantic import ValidationError
from runtime_api.models import PROVIDER_FALLBACK_MODELS
from sqlalchemy.ext.asyncio import AsyncSession

from openswe.dashboard.settings import (
    REVIEW_SCOUT_FALLBACK_MODEL,
    Settings,
    SettingsUpdate,
    get_settings,
    upsert_instance_settings,
)
from openswe.dashboard.settings_records import INSTANCE_SETTINGS
from openswe.tools.manage_model_defaults import manage_model_defaults
from openswe.utils.json_types import JsonObject
from tests.support.models import TestModels


def test_review_scout_ignores_balanced_routing_tier() -> None:
    settings = Settings(
        {
            "default_agent_routing_balanced_model": TestModels.PERFORMANCE,
            "default_agent_routing_balanced_reasoning_effort": "high",
        }
    )
    assert settings.review_scout_model == REVIEW_SCOUT_FALLBACK_MODEL


def test_review_scout_uses_its_own_setting_and_falls_back_when_invalid() -> None:
    configured = Settings(
        {
            "default_review_scout_model": TestModels.PERFORMANCE,
            "default_review_scout_reasoning_effort": "medium",
        }
    )
    assert configured.review_scout_model == (TestModels.PERFORMANCE, "medium")

    invalid = Settings(
        {
            "default_review_scout_model": "bogus:model",
            "default_review_scout_reasoning_effort": "low",
        }
    )
    assert invalid.review_scout_model == REVIEW_SCOUT_FALLBACK_MODEL


@pytest.mark.usefixtures("registry_db")
async def test_manage_model_defaults_sets_and_resets_review_scout(
    grant_tool_access: Callable[..., None],
) -> None:
    grant_tool_access(admin=True, admin_surface=True)
    await upsert_instance_settings(SettingsUpdate(org_guidelines="Keep me"))

    updated = await manage_model_defaults("set", "review_scout", TestModels.PERFORMANCE, "medium")
    assert updated["effective"]["review_scout"] == {
        "model": TestModels.PERFORMANCE,
        "reasoning_effort": "medium",
    }
    assert (await get_settings())["org_guidelines"] == "Keep me"

    with pytest.raises(ValidationError):
        await manage_model_defaults("set", "review_scout", "bogus:model", "low")

    await manage_model_defaults("set", "review_scout")
    assert (await get_settings()).review_scout_model == REVIEW_SCOUT_FALLBACK_MODEL


@pytest.mark.usefixtures("registry_db")
async def test_manage_model_defaults_sets_disables_and_clears_a_providers_backup(
    grant_tool_access: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    grant_tool_access(admin=True, admin_surface=True)
    monkeypatch.delenv("LLM_FALLBACK_MODEL_ID", raising=False)
    await upsert_instance_settings(SettingsUpdate(org_guidelines="Keep me"))

    def backup(result: dict[str, object], provider: str) -> object:
        backups = result["backups"]
        assert isinstance(backups, dict)
        return backups[provider]

    read = await manage_model_defaults("read")
    assert backup(read, "fireworks") == {
        "model": None,
        "reasoning_effort": None,
        "source": "default",
    }

    await manage_model_defaults(
        "set_backup", model=TestModels.OPENAI, reasoning_effort="high", provider="fireworks"
    )
    disabled = await manage_model_defaults("disable_backup", provider="anthropic")
    configured = {"model": TestModels.OPENAI, "reasoning_effort": "high", "source": "setting"}
    assert backup(disabled, "fireworks") == configured
    assert backup(disabled, "anthropic") == {
        "model": None,
        "reasoning_effort": None,
        "source": "setting",
    }
    assert (await get_settings())["org_guidelines"] == "Keep me"

    with pytest.raises(ValidationError, match="another provider"):
        await manage_model_defaults("set_backup", model=TestModels.FIREWORKS, provider="fireworks")
    with pytest.raises(ValidationError, match="not supported by backup model"):
        await manage_model_defaults(
            "set_backup", model=TestModels.OPENAI, reasoning_effort="invalid", provider="fireworks"
        )

    cleared = await manage_model_defaults("clear_backup", provider="anthropic")
    assert backup(cleared, "anthropic") == {
        "model": PROVIDER_FALLBACK_MODELS["anthropic"],
        "reasoning_effort": None,
        "source": "default",
    }
    assert backup(cleared, "fireworks") == configured
    monkeypatch.setenv("LLM_FALLBACK_MODEL_ID", TestModels.FIREWORKS)
    cleared = await manage_model_defaults("clear_backup", provider="fireworks")
    assert backup(cleared, "anthropic") == {
        "model": TestModels.FIREWORKS,
        "reasoning_effort": None,
        "source": "env",
    }
    assert (await get_settings()).response()["fallback_reasoning_efforts"] == {}


@pytest.mark.usefixtures("registry_db")
async def test_manage_model_defaults_enforces_sole_writer_and_admin_access(
    grant_tool_access: Callable[..., None],
) -> None:
    grant_tool_access(admin=True, sole=True)
    assert await manage_model_defaults("set", "review_scout", TestModels.PERFORMANCE, "medium") == {
        "ok": True,
        "scope": "instance",
    }
    assert "not available in this thread" in str((await manage_model_defaults("read"))["error"])


@pytest.mark.usefixtures("registry_db")
async def test_manage_model_defaults_preserves_concurrent_role_updates(
    grant_tool_access: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    grant_tool_access(admin=True, admin_surface=True)
    real_lock = INSTANCE_SETTINGS.lock
    first_locked = asyncio.Event()
    second_entered = asyncio.Event()
    calls = 0

    async def overlapping_lock(key: str = "", *, session: AsyncSession) -> JsonObject:
        nonlocal calls
        calls += 1
        call_num = calls
        if call_num == 1:
            row = await real_lock(key, session=session)
            first_locked.set()
            await second_entered.wait()
            return row
        await first_locked.wait()
        second_entered.set()
        return await real_lock(key, session=session)

    monkeypatch.setattr(INSTANCE_SETTINGS, "lock", overlapping_lock)
    async with asyncio.timeout(10):
        await asyncio.gather(
            manage_model_defaults("set", "reviewer", TestModels.PERFORMANCE, "high"),
            manage_model_defaults("set", "review_scout", TestModels.PERFORMANCE, "medium"),
        )

    effective = await get_settings()
    assert effective.default_model("reviewer") == (TestModels.PERFORMANCE, "high")
    assert effective.review_scout_model == (TestModels.PERFORMANCE, "medium")
