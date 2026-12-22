"""Read global model defaults and backup models privately or change them through authorized
admin writes."""

from typing import Literal

from runtime_api.models import MODEL_PROVIDERS

from openswe.audit_logs.tools import audit_tool
from openswe.dashboard.settings import Settings, get_instance_settings
from openswe.tools.access import Policy, access, ack
from openswe.tools.mcp_exposure import expose_mcp

type ModelDefaultRole = Literal[
    "agent",
    "agent_subagent",
    "thread_title",
    "reviewer",
    "reviewer_subagent",
    "review_scout",
]

_READ = Policy(trusted="admin_surface", actor="admin")
_WRITE = Policy(trusted="admin_surface", actor="admin", sole=ack("scope"))

_ROLE_FIELDS: dict[ModelDefaultRole, tuple[str, str]] = {
    "agent": ("default_agent_model", "default_agent_reasoning_effort"),
    "agent_subagent": ("default_agent_subagent_model", "default_agent_subagent_reasoning_effort"),
    "thread_title": ("default_thread_title_model", "default_thread_title_reasoning_effort"),
    "reviewer": ("default_reviewer_model", "default_reviewer_reasoning_effort"),
    "reviewer_subagent": (
        "default_reviewer_subagent_model",
        "default_reviewer_subagent_reasoning_effort",
    ),
    "review_scout": ("default_review_scout_model", "default_review_scout_reasoning_effort"),
}


type ModelDefaultsAction = Literal["read", "set", "set_backup", "disable_backup", "clear_backup"]


@audit_tool(reads={"read"})
@expose_mcp(access="admin")
@access(_WRITE, per_call=lambda args: _READ if args.get("action") == "read" else _WRITE)
async def manage_model_defaults(
    action: ModelDefaultsAction,
    role: ModelDefaultRole | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    provider: str | None = None,
) -> dict[str, object]:
    """Read or set global default models and reasoning efforts for Robin roles, and each
    model provider's backup model.

    A model call switches to its provider's backup model while that provider keeps failing
    transiently. ``set_backup`` makes ``model`` (another provider's) ``provider``'s backup
    at the optional ``reasoning_effort`` (omit it to use the default effort).
    ``disable_backup`` gives ``provider`` no backup, and ``clear_backup`` restores the
    deployment's default. ``read`` shows each provider's backup and where it comes from:
    ``setting`` (an admin's choice), ``env`` (the deployment's) or ``default`` (built in).
    """
    if action == "set":
        if role is None:
            raise ValueError("Provide a role to set")
        if provider is not None:
            raise ValueError("Omit provider when setting a role's model")
        model_field, effort_field = _ROLE_FIELDS[role]
        await Settings.patch({model_field: model, effort_field: reasoning_effort})
    elif action == "read":
        if any(arg is not None for arg in (role, model, reasoning_effort, provider)):
            raise ValueError("Omit role, model, reasoning_effort, and provider when reading")
    else:
        if provider is None:
            raise ValueError("Provide the provider whose backup model to change")
        if role is not None:
            raise ValueError("Omit role when changing a backup model")
        if action == "set_backup":
            if model is None:
                raise ValueError("Provide the backup model, or use disable_backup for none")
            await Settings.choose_fallback_model(provider, model, reasoning_effort)
        elif model is not None or reasoning_effort is not None:
            raise ValueError(f"Omit model and reasoning_effort for {action}")
        elif action == "disable_backup":
            await Settings.choose_fallback_model(provider, None)
        else:
            await Settings.reset_fallback_model(provider)

    effective = await get_instance_settings()
    fallbacks = effective.fallbacks
    return {
        "scope": "instance",
        "effective": {
            name: {
                "model": effective.get(model_field),
                "reasoning_effort": effective.get(effort_field),
            }
            for name, (model_field, effort_field) in _ROLE_FIELDS.items()
        },
        "backups": {
            name: {
                "model": fallbacks.for_provider(name),
                "reasoning_effort": fallbacks.reasoning_efforts.get(name),
                "source": fallbacks.source(name),
            }
            for name in MODEL_PROVIDERS
        },
    }
