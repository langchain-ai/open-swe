"""Read safe settings for verified participants in the active thread."""

import asyncio
import logging
from collections.abc import Mapping
from typing import Any

from langgraph.config import get_config

from openswe.credential_scope import private_credential_login
from openswe.dashboard.feature_flags import feature_flag_names
from openswe.dashboard.personal_settings import PROFILE_SETTING_KEYS
from openswe.dashboard.profiles import get_profile, normalize_profile_for_response
from openswe.dashboard.user_instructions import get_user_instructions
from openswe.dashboard.user_preferences import get_user_preferences
from openswe.run_config import RunConfig
from openswe.tools.access import Policy, access
from openswe.tools.mcp_exposure import expose_mcp
from openswe.users import User, UserPreferencesPatch
from openswe.utils.thread_participants import resolve_thread_participant_logins

logger = logging.getLogger(__name__)

_PROFILE_SETTING_KEYS = (
    "auto_fix_ci",
    "auto_human_review_enabled",
    "review_request_dms_enabled",
    "draft_prs",
    "review_draft_prs",
)


def _safe_profile_settings(
    profile: dict[str, Any] | None, *, own_settings: bool = False
) -> dict[str, Any]:
    normalized = normalize_profile_for_response(profile or {})
    keys = PROFILE_SETTING_KEYS if own_settings else _PROFILE_SETTING_KEYS
    return {key: normalized[key] for key in keys if key in normalized}


async def _settings_for_login(login: str, *, own_settings: bool = False) -> dict[str, Any]:
    profile, instruction_record = await asyncio.gather(
        get_profile(login), get_user_instructions(login)
    )
    instructions = instruction_record.get("instructions") if instruction_record else ""
    profile_settings = _safe_profile_settings(profile, own_settings=own_settings)
    if own_settings:
        preferences = await User.preferences_for_login(login)
        profile_settings["concierge_mode"] = preferences.concierge_mode
        profile_settings["personal_listening_channel_id"] = (
            preferences.personal_listening_channel_id
        )
        profile_settings["thread_title_instructions"] = preferences.thread_title_instructions
        profile_settings["default_thread_model"] = preferences.default_thread_model
        profile_settings["default_thread_effort"] = preferences.default_thread_effort
        profile_settings["progress_updates"] = preferences.progress_updates
        profile_settings.update(
            {key: getattr(preferences, key) for key in feature_flag_names(UserPreferencesPatch)}
        )
    return {
        "login": login,
        "profile": profile_settings,
        "instructions": instructions if isinstance(instructions, str) else "",
    }


@expose_mcp()
@access(Policy(trusted="private", actor="owner"))
async def read_user_settings() -> dict[str, Any]:
    """Implement the `read_user_settings` tool."""
    config = get_config()
    if not isinstance(config, Mapping):
        return {"success": False, "error": "Missing run config"}
    try:
        login = RunConfig.from_config(config).mcp_caller or await private_credential_login(config)
    except Exception:
        logger.exception("Could not authorize personal settings read")
        return {"success": False, "error": "Could not verify the active thread requester"}
    if login:
        participant = await _settings_for_login(login, own_settings=True)
        participant["preferences"] = await get_user_preferences(login)
        return {
            "success": True,
            "participants": [participant],
            "unresolved_participant_count": 0,
        }
    try:
        logins, unresolved_count = await resolve_thread_participant_logins(config)
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    participants = await asyncio.gather(*(_settings_for_login(login) for login in sorted(logins)))
    return {
        "success": True,
        "participants": list(participants),
        "unresolved_participant_count": unresolved_count,
    }
