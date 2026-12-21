"""Validated partial updates to ordinary server-backed personal settings."""

from collections.abc import Mapping

from openswe.dashboard.feature_flags import feature_flag_names
from openswe.dashboard.profiles import (
    PROFILES,
    ProfileUpdate,
    get_profile,
    normalize_profile_for_response,
)
from openswe.dashboard.settings import get_settings
from openswe.dashboard.user_preferences import (
    USER_PREFERENCES,
    UserPreferencesUpdate,
    set_user_preferences,
)
from openswe.users import User, UserPreferencesPatch
from openswe.utils.time import now_iso

SQL_FLAG_KEYS = feature_flag_names(UserPreferencesPatch)
SQL_SETTING_KEYS = SQL_FLAG_KEYS | {
    "thread_title_instructions",
    "default_thread_model",
    "default_thread_effort",
    "progress_updates",
    "personal_listening_channel_id",
}

PROFILE_SETTING_KEYS = frozenset(
    {
        "default_repo",
        "base_branch",
        "branch_prefix",
        "auto_fix_ci",
        "auto_human_review_enabled",
        "review_request_dms_enabled",
        "draft_prs",
        "review_draft_prs",
    }
) | feature_flag_names(ProfileUpdate)
PREFERENCE_SETTING_KEYS = frozenset(
    {
        "default_visibility",
        "follow_up_behavior",
        "auto_show_changes",
        "auto_fix_new_prs",
        "poorwill_runtime",
    }
)
type SettingValue = str | bool | None


async def patch_personal_settings(
    login: str, settings: Mapping[str, SettingValue]
) -> dict[str, object]:
    """Validate every requested change before writing either settings record."""
    if not settings:
        raise ValueError("Provide at least one personal setting to update")
    unknown = settings.keys() - PROFILE_SETTING_KEYS - PREFERENCE_SETTING_KEYS - SQL_SETTING_KEYS
    if unknown:
        raise ValueError(f"Unsupported personal settings: {', '.join(sorted(unknown))}")
    profile_patch = {key: value for key, value in settings.items() if key in PROFILE_SETTING_KEYS}
    preferences_patch = {
        key: value for key, value in settings.items() if key in PREFERENCE_SETTING_KEYS
    }
    sql_patch = {key: value for key, value in settings.items() if key in SQL_SETTING_KEYS}
    flag_patch = {
        key: value
        for key, value in settings.items()
        if key in feature_flag_names(ProfileUpdate) | SQL_FLAG_KEYS
    }
    if invalid := [key for key, value in flag_patch.items() if not isinstance(value, bool)]:
        raise ValueError(f"Feature flags must be true or false: {', '.join(sorted(invalid))}")
    (await get_settings()).require_personal_flags(flag_patch)
    sql_update = UserPreferencesPatch.model_validate(sql_patch) if sql_patch else None
    profile = None
    preferences = None
    if profile_patch:
        profile = await get_profile(login) or {}
        merged = {
            **{
                key: value
                for key, value in normalize_profile_for_response(profile).items()
                if key in PROFILE_SETTING_KEYS
            },
            **profile_patch,
        }
        update = ProfileUpdate.model_validate(merged)
        validated = update.model_dump()
        profile_patch = {key: validated[key] for key in profile_patch}
        if "draft_prs" in profile_patch and profile_patch["draft_prs"] is None:
            profile_patch["draft_prs"] = profile.get("draft_prs", True)
    if preferences_patch:
        existing = await USER_PREFERENCES.get(login) or {}
        preferences = UserPreferencesUpdate.model_validate(
            {
                "default_visibility": "private",
                **{key: value for key, value in existing.items() if key in PREFERENCE_SETTING_KEYS},
                **preferences_patch,
            }
        )
    result: dict[str, object] = {}
    if sql_update is not None:
        saved_sql = await User.update_preferences(login, sql_update)
        if saved_sql is None:
            raise ValueError("No Robin user record for this login yet")
        result.update({key: getattr(saved_sql, key) for key in sql_patch})
    if profile is not None:
        await PROFILES.put(
            login, {**profile, **profile_patch, "login": login, "updated_at": now_iso()}
        )
        result.update(profile_patch)
    if preferences is not None:
        saved = await set_user_preferences(login, preferences)
        result.update({key: saved[key] for key in preferences_patch})
    return result
