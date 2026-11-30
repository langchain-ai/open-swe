"""Trigger the proactive heartbeat for yourself, without waiting for its schedule."""

from fastapi import APIRouter, HTTPException

from openswe.audit_logs.middleware import audit_endpoint
from openswe.dashboard.deps import DashboardReadDep
from openswe.proactivity.heartbeat import ProactiveHeartbeat

router = APIRouter(prefix="/proactivity", tags=["proactivity"])


@router.post("/trigger")
@audit_endpoint
async def api_trigger_proactivity(reader: DashboardReadDep) -> dict[str, bool]:
    if not reader.user.typed_preferences.experimental_proactivity:
        raise HTTPException(409, "Proactive Robin is off")
    await ProactiveHeartbeat.trigger(reader.user)
    return {"ok": True}
