"""Tools for managing automations: a person's own, and every one for admins."""

import logging
from typing import Any

from fastapi import HTTPException
from pydantic.experimental.missing_sentinel import MISSING

from openswe.audit_logs.tools import audit_tool
from openswe.schedules import store as schedules
from openswe.tools.access import Policy, access, ack
from openswe.tools.admin_gate import actor_is_admin, configurable
from openswe.tools.mcp_exposure import expose_mcp

logger = logging.getLogger(__name__)

_READ = Policy(trusted="automation_management")
_WRITE = Policy(trusted="automation_management", sole=ack("automation.id"))


async def _identity() -> tuple[str, str | None] | None:
    cfg = configurable()
    if cfg.source == "schedule" and not cfg.github_login and cfg.github_linked:
        record = await schedules.authorized_admin_schedule(cfg)
        if not record:
            return None
        login = record.get("created_by") or f"system:schedule:{record['id']}"
        return login, record.get("user_email") or None
    login = cfg.github_login if cfg.github_linked else cfg.sender_id
    if not login:
        return None
    return login, cfg.user_email or None


def _error(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, HTTPException):
        return {"ok": False, "error": str(exc.detail)}
    logger.exception("Automation operation failed")
    return {"ok": False, "error": str(exc)}


@expose_mcp()
@access(_READ)
async def list_automations(all_users: bool = False) -> dict[str, Any]:
    """Implement the `list_automations` tool."""
    identity = await _identity()
    if identity is None:
        return {"ok": False, "error": "A linked GitHub account is required"}
    try:
        automations = await schedules.list_agent_schedules(identity[0], all_users=all_users)
    except Exception as exc:
        return _error(exc)
    return {"ok": True, "automations": automations}


@expose_mcp()
@audit_tool()
@access(_WRITE)
async def create_automation(
    prompt: str,
    triggers: list[schedules.TriggerConfig],
    name: str | None = None,
    model_id: str | None = None,
    effort: str | None = None,
    admin_thread: bool = False,
    system: bool = False,
    icon: str | None = None,
) -> dict[str, Any]:
    """Implement the `create_automation` tool."""
    identity = await _identity()
    if identity is None:
        return {"ok": False, "error": "No GitHub identity is available for this admin thread."}
    login, email = identity
    try:
        record = await schedules.create_agent_schedule(
            login,
            schedules.ScheduleCreateBody(
                prompt=prompt,
                triggers=triggers,
                name=name,
                icon=icon,
                model_id=model_id,
                effort=effort,
                admin_thread=admin_thread,
                system=system,
            ),
            email=email,
            allow_admin_thread=await actor_is_admin(configurable()),
            use_system_credentials=(
                configurable().source == "schedule"
                and not configurable().github_login
                and configurable().github_linked
            ),
        )
    except Exception as exc:
        return _error(exc)
    return {"ok": True, "automation": record}


@expose_mcp()
@audit_tool()
@access(_WRITE)
async def update_automation(
    automation_id: str,
    prompt: str | None = None,
    triggers: list[schedules.TriggerConfig] | None = None,
    name: str | None = None,
    model_id: str | None = None,
    effort: str | None = None,
    enabled: bool | None = None,
    admin_thread: bool | None = None,
    system: bool | None = None,
    icon: str | None | MISSING = MISSING,
) -> dict[str, Any]:
    """Implement the `update_automation` tool."""
    identity = await _identity()
    if identity is None:
        return {"ok": False, "error": "No GitHub identity is available for this admin thread."}
    values: dict[str, Any] = {
        "prompt": prompt,
        "triggers": triggers,
        "name": name,
        "model_id": model_id,
        "effort": effort,
        "enabled": enabled,
        "admin_thread": admin_thread,
        "system": system,
    }
    values = {key: value for key, value in values.items() if value is not None}
    if icon is not MISSING:
        values["icon"] = icon
    try:
        record = await schedules.update_agent_schedule(
            automation_id,
            identity[0],
            schedules.ScheduleUpdateBody(**values),
            email=identity[1],
            allow_admin_thread=await actor_is_admin(configurable()),
            use_system_credentials=(
                configurable().source == "schedule"
                and not configurable().github_login
                and configurable().github_linked
            ),
        )
    except Exception as exc:
        return _error(exc)
    return {"ok": True, "automation": record}


@expose_mcp()
@audit_tool()
@access(_WRITE)
async def trigger_automation(automation_id: str) -> dict[str, Any]:
    """Implement the `trigger_automation` tool."""
    try:
        identity = await _identity()
        if identity is None:
            return {"ok": False, "error": "A linked GitHub account is required"}
        result = await schedules.trigger_agent_schedule(
            automation_id, login=identity[0], origin=configurable().origin or "automation"
        )
    except Exception as exc:
        return _error(exc)
    return {"ok": True, **result}


@expose_mcp()
@audit_tool()
@access(_WRITE)
async def delete_automation(automation_id: str) -> dict[str, Any]:
    """Implement the `delete_automation` tool."""
    try:
        identity = await _identity()
        if identity is None:
            return {"ok": False, "error": "A linked GitHub account is required"}
        await schedules.delete_agent_schedule(automation_id, login=identity[0])
    except Exception as exc:
        return _error(exc)
    return {"ok": True, "deleted": True}
