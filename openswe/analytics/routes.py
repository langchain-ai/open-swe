"""Dashboard API for usage, PR and pipeline analytics."""

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from openswe.analytics.gateway import GatewaySpend
from openswe.analytics.gateway_history import GatewaySpendHistory, SpendPeriod
from openswe.analytics.health import UsageHealthPayload
from openswe.analytics.queries import (
    InvalidUsageCursor,
    SortDirection,
    UsageSort,
    usage_leaderboard,
)
from openswe.config import ENV
from openswe.dashboard.deps import ADMIN_DEP, SESSION_DEP, session_is_admin
from openswe.dashboard.principal import DashboardPrincipal

logger = logging.getLogger(__name__)

router = APIRouter(tags=["analytics"])


class DatadogRumConfig(BaseModel):
    application_id: str
    client_token: str
    site: str


class TelemetryConfig(BaseModel):
    environment: str
    segment_write_key: str | None
    datadog_rum: DatadogRumConfig | None


@router.get("/analytics/config")
async def api_telemetry_config() -> TelemetryConfig:
    application_id = ENV.DD_RUM_APPLICATION_ID.get()
    client_token = ENV.DD_RUM_CLIENT_TOKEN.get()
    return TelemetryConfig(
        environment=ENV.DD_ENV.get(),
        segment_write_key=ENV.SEGMENT_BROWSER_WRITE_KEY.get().strip() or None,
        datadog_rum=(
            DatadogRumConfig(
                application_id=application_id,
                client_token=client_token,
                site=ENV.DD_RUM_SITE.get(),
            )
            if application_id and client_token
            else None
        ),
    )


@router.get("/analytics/gateway-spend")
async def api_gateway_spend(session: dict[str, object] = SESSION_DEP) -> GatewaySpend:
    return await GatewaySpend.for_person(DashboardPrincipal.from_session(session))


@router.get("/analytics/gateway-spend/history")
async def api_gateway_spend_history(
    session: dict[str, object] = SESSION_DEP,
    period: SpendPeriod | None = None,
) -> GatewaySpendHistory:
    return await GatewaySpendHistory.for_person(DashboardPrincipal.from_session(session), period)


@router.get("/analytics/usage-health")
async def api_usage_health(
    period: str | None = "30d",
    _session: dict[str, object] = SESSION_DEP,
) -> UsageHealthPayload:
    from asyncpg import PostgresError
    from sqlalchemy.exc import SQLAlchemyError

    try:
        return await UsageHealthPayload.read(period)
    except (SQLAlchemyError, PostgresError, OSError, RuntimeError, ValueError) as exc:
        logger.warning(
            "Usage health report unavailable",
            extra={"analytics_error_type": type(exc).__name__},
        )
        raise HTTPException(503, "Usage analytics is unavailable on this deployment.") from exc


@router.get("/agent-usage-leaderboard")
async def api_agent_usage_leaderboard(
    period: str | None = "30d",
    limit: int = Query(default=10, ge=1, le=100),
    cursor: str | None = None,
    sort: UsageSort = "rank",
    direction: SortDirection = "asc",
    session: dict[str, Any] = SESSION_DEP,
) -> dict[str, Any]:
    from asyncpg import PostgresError
    from sqlalchemy.exc import SQLAlchemyError

    try:
        return await usage_leaderboard(
            period=period,
            limit=limit,
            cursor=cursor,
            sort=sort,
            direction=direction,
            current_login=session["sub"],
            current_email=session.get("email"),
            admin=session_is_admin(session),
        )
    except InvalidUsageCursor as exc:
        logger.info(
            "Usage analytics request rejected",
            extra={"analytics_error_type": type(exc).__name__, "analytics_error": str(exc)},
        )
        raise HTTPException(400, str(exc)) from exc
    except (SQLAlchemyError, PostgresError, OSError, RuntimeError, ValueError) as exc:
        logger.warning(
            "Usage analytics report unavailable",
            extra={"analytics_error_type": type(exc).__name__, "analytics_error": str(exc)},
        )
        raise HTTPException(503, "Usage analytics is unavailable on this deployment.") from exc


@router.get("/analytics/pr-merge-rate-by-model")
async def api_pr_merge_rate_by_model(
    period: str | None = "30d",
    maturity_days: int | None = Query(default=None, ge=1, le=365),
    session: dict[str, Any] = SESSION_DEP,
) -> dict[str, Any]:
    from asyncpg import PostgresError
    from sqlalchemy.exc import SQLAlchemyError

    from openswe.analytics.queries import pr_merge_rate_by_model

    try:
        return await pr_merge_rate_by_model(
            period=period,
            maturity_days=maturity_days,
            admin=session_is_admin(session),
        )
    except (SQLAlchemyError, PostgresError, OSError, RuntimeError, ValueError) as exc:
        logger.warning(
            "PR analytics report unavailable",
            extra={"analytics_error_type": type(exc).__name__},
        )
        raise HTTPException(503, "PR analytics is unavailable on this deployment.") from exc


@router.get("/analytics/readiness")
async def api_analytics_readiness(
    _admin: dict[str, Any] = ADMIN_DEP,
) -> dict[str, Any]:
    from openswe.database.analytics import readiness

    return await readiness()


@router.get("/analytics/outbox-status")
async def api_analytics_outbox_status(
    _admin: dict[str, Any] = ADMIN_DEP,
) -> dict[str, Any]:
    from openswe.analytics.outbox import outbox_status

    return await outbox_status()
