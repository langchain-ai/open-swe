"""Offer the person help from a heartbeat, and act on accepted automation offers."""

import logging
from typing import Annotated

from fastapi import HTTPException
from langgraph.config import get_config
from pydantic import Field

from openswe.audit_logs.tools import audit_tool
from openswe.dashboard.agent_overrides import resolve_github_login
from openswe.proactivity.proactivity_engine import OfferRefused, ProactivityEngine
from openswe.run_auth import RunAuth
from openswe.run_config import RunConfig
from openswe.schedules.store import TriggerConfig
from openswe.threads.identity import ThreadIdentity
from openswe.tools.access import Policy, access, ack
from openswe.utils.json_types import as_json_object

logger = logging.getLogger(__name__)

_OWN_PRIVATE_THREAD = Policy(trusted="private", actor="owner", sole=ack(), direct=True)


@audit_tool()
@access(Policy(trusted="private", actor="owner"))
async def record_proactive_offer(
    target: Annotated[str, Field(min_length=1, max_length=1000)],
    offer: Annotated[str, Field(min_length=1, max_length=1000)],
) -> dict[str, object]:
    """Offer the person help with one work item, in the thread about it, and notify them."""
    config = get_config()
    cfg = RunConfig.from_config(config)
    metadata = config.get("metadata") or {}
    check_in_id = metadata.get("proactive_check_in_id")
    subject = RunAuth.of(cfg).person.subject
    if not cfg.proactive_check_in or not isinstance(check_in_id, str) or not subject:
        return {"ok": False, "error": "This is only available during a proactive heartbeat"}
    person = await ThreadIdentity(subject).user()
    if person is None or not person.typed_preferences.experimental_proactivity:
        return {"ok": False, "error": "Proactivity is not on for this person"}
    try:
        thread_id = await ProactivityEngine.for_user(person).offer(
            target, offer, check_in_id=check_in_id
        )
    except OfferRefused as exc:
        return {"ok": False, "error": str(exc)}
    except HTTPException as exc:
        return {"ok": False, "error": str(exc.detail)}
    logger.info(
        "Proactive offer recorded",
        extra={"check_in_id": check_in_id, "offer_thread_id": thread_id},
    )
    return {"ok": True, "thread_id": thread_id}


@audit_tool()
@access(_OWN_PRIVATE_THREAD)
async def accept_proactive_offer(
    subject: str,
    details: str,
    triggers: list[TriggerConfig],
) -> dict[str, object]:
    """Implement the `accept_proactive_offer` tool."""
    config = get_config()
    engine = await ProactivityEngine.for_login(
        await resolve_github_login(as_json_object(config)) or ""
    )
    if engine is None:
        return {"ok": False, "error": "Proactivity is not on for this person here"}
    try:
        automation = await engine.accepted(subject=subject, details=details, triggers=triggers)
    except OfferRefused as exc:
        return {"ok": False, "error": str(exc)}
    except HTTPException as exc:
        return {"ok": False, "error": str(exc.detail)}
    return {"ok": True, "automation": automation}
