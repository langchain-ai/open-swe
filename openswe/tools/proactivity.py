"""Record proactive suggestions and the person's answers, and act on accepted automation offers."""

import logging
from typing import Annotated, Literal

from fastapi import HTTPException
from langgraph.config import get_config
from pydantic import Field

from openswe.analytics.posthog import ProactivityAnalytics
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


@access(Policy(trusted="private", actor="owner"))
async def record_proactive_offer(
    kind: Literal["automation", "one_off"],
    position: Annotated[int, Field(ge=1, le=100)],
) -> dict[str, object]:
    """Record one suggestion prepared for the private check-in reply, surfacing the check-in."""
    config = get_config()
    cfg = RunConfig.from_config(config)
    metadata = config.get("metadata") or {}
    check_in_id = metadata.get("proactive_check_in_id")
    headline = metadata.get("proactive_check_in_headline")
    subject = RunAuth.of(cfg).person.subject
    if not cfg.proactive_check_in or not isinstance(check_in_id, str) or not subject:
        return {"ok": False, "error": "This is only available during a proactive check-in"}
    person = await ThreadIdentity(subject).user()
    if person is None or not person.typed_preferences.experimental_proactivity:
        return {"ok": False, "error": "Proactivity is not on for this person"}
    logger.info(
        "Proactive offer recorded",
        extra={"check_in_id": check_in_id, "offer_position": position, "offer_kind": kind},
    )
    await ProactivityAnalytics.record(
        person.id,
        "Proactive Offer Recorded",
        check_in_id=check_in_id,
        offer_position=position,
        offer_kind=kind,
    )
    if cfg.thread_id:
        await ProactivityEngine.for_user(person).surface(
            cfg.thread_id, check_in_id, headline if isinstance(headline, str) else ""
        )
    return {"ok": True}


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


@access(Policy(trusted="private", actor="owner"))
async def answer_proactive_offer(
    position: Annotated[int, Field(ge=1, le=100)],
    kind: Literal["automation", "one_off"],
    answer: Literal["accepted", "declined"],
) -> dict[str, object]:
    """Record the person's answer to one numbered suggestion from their latest check-in."""
    cfg = RunConfig.from_config(get_config())
    subject = RunAuth.of(cfg).person.subject
    person = await ThreadIdentity(subject).user() if subject else None
    if person is None or not cfg.thread_id:
        return {"ok": False, "error": "This is only available in your own check-in thread"}
    try:
        await ProactivityEngine.for_user(person).answered(
            cfg.thread_id, position=position, kind=kind, answer=answer
        )
    except OfferRefused as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True}
