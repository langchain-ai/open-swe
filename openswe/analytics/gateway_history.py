"""A person's daily Robin spend, read from the gateway's own trace of its calls.

The gateway traces every call into its workspace's ``gateway`` project with the cost
it priced and who the call was for: the same calls and prices its spend caps count.
It is read with the person's own LangSmith login, so they see what LangSmith lets them.
"""

import asyncio
import json
import logging
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Final, Literal

import httpx2
from fastapi import HTTPException
from pydantic import BaseModel, Field, ValidationError

from openswe.dashboard.langsmith_oauth import langsmith_issuer
from openswe.dashboard.principal import DashboardPrincipal
from openswe.utils.http_pool import pooled_transport
from openswe.utils.langsmith import resolve_tenant_id

logger = logging.getLogger(__name__)

GATEWAY_PROJECT: Final = "gateway"
DAYS: Final = 30
# The chart query scans a busy project, and the history moves slowly: a person who
# reloads the page runs it at most once per five minutes. Whether they may still see the
# project is checked on every read.
_KEEP_SECONDS: Final = 300.0
_TOTAL: Final = "00000000-0000-4000-8000-000000000001"
_ROUTES: Final = "00000000-0000-4000-8000-000000000002"


class DailySpend(BaseModel):
    day: date
    # Calls Auto chose a model for: what Robin's budget counts.
    auto_usd: Decimal = Field(ge=0)
    # Robin's other calls: a model the person picked, and calls the gateway saw no route
    # for. The person's own caps count these.
    other_usd: Decimal = Field(ge=0)


class GatewaySpendHistory(BaseModel):
    status: Literal["ready", "sign_in_required", "forbidden", "unavailable"]
    days: list[DailySpend] = Field(default_factory=list)

    @classmethod
    async def for_person(cls, principal: DashboardPrincipal) -> GatewaySpendHistory:
        try:
            caller = await principal.langsmith_caller()
            if caller is None:
                return cls(status="sign_in_required")
            token, subject = caller
            workspace = await resolve_tenant_id()
            if workspace is None:
                logger.warning("Gateway spend history has no LangSmith workspace to read")
                return cls(status="unavailable")
            return await cls._read(token, subject, workspace)
        except HTTPException as exc:
            logger.warning(
                "Gateway spend history authorization failed",
                extra={"status_code": exc.status_code},
            )
            return cls(
                status="sign_in_required" if exc.status_code in {401, 403} else "unavailable"
            )
        except (httpx2.HTTPError, ValidationError, ValueError, KeyError) as exc:
            logger.warning(
                "Gateway spend history unavailable", extra={"error_type": type(exc).__name__}
            )
            return cls(status="unavailable")

    @classmethod
    async def _read(cls, token: str, subject: str, workspace: str) -> GatewaySpendHistory:
        headers = {"Authorization": f"Bearer {token}", "X-Tenant-Id": workspace}
        today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        start = today - timedelta(days=DAYS - 1)
        async with httpx2.AsyncClient(
            timeout=httpx2.Timeout(15.0, connect=5.0), transport=pooled_transport()
        ) as client:
            response = await client.get(
                langsmith_issuer() + "/sessions",
                headers=headers,
                params={"name": GATEWAY_PROJECT, "limit": 1},
            )
            if response.status_code == 401:
                return cls(status="sign_in_required")
            if response.status_code == 403:
                return cls(status="forbidden")
            response.raise_for_status()
            projects = response.json()
            if not projects:
                return cls(status="unavailable")
            # The project lookup above runs as the person on every read, so losing access
            # to the project stops what was kept; only the costly chart query is kept.
            project = str(projects[0]["id"])
            loop = asyncio.get_running_loop()
            kept = _KEPT.get((subject, project))
            if kept is not None and loop.time() - kept[0] < _KEEP_SECONDS:
                return kept[1]
            response = await client.post(
                langsmith_issuer() + "/charts/preview",
                headers=headers,
                json=await cls._chart(project, subject, start, today + timedelta(days=1)),
            )
            if response.status_code == 401:
                return cls(status="sign_in_required")
            if response.status_code == 403:
                return cls(status="forbidden")
            response.raise_for_status()
        total: dict[date, Decimal] = defaultdict(Decimal)
        auto: dict[date, Decimal] = defaultdict(Decimal)
        for point in response.json()["data"]:
            day = datetime.fromisoformat(point["timestamp"]).date()
            value = Decimal(str(point.get("value") or 0))
            if point["series_id"] == _TOTAL:
                total[day] += value
            elif point["series_id"] == _ROUTES and point.get("group") == "auto":
                auto[day] += value
        history = cls(status="ready", days=await cls._days(total, auto, start))
        _KEPT[(subject, project)] = (loop.time(), history)
        return history

    @staticmethod
    async def _chart(
        project: str, subject: str, start: datetime, end: datetime
    ) -> dict[str, object]:
        """Daily cost of the person's Robin calls, in total and by the route they took.

        Auto comes from grouping by route rather than a third metadata match: metadata
        key and value matches combined three deep don't hold each key to its own value.
        """
        robin = (
            "and("
            f'and(eq(metadata_key, "gateway.user_id"), eq(metadata_value, {json.dumps(subject)})), '
            'and(eq(metadata_key, "gateway.service"), eq(metadata_value, "robin")))'
        )
        filters = {"session": [project], "filter": robin}
        return {
            "bucket_info": {
                "start_time": start.isoformat(),
                "end_time": end.isoformat(),
                "stride": {"days": 1},
            },
            "chart": {
                "title": "Robin spend",
                "chart_type": "bar",
                "series": [
                    {"id": _TOTAL, "name": "total", "metric": "total_cost", "filters": filters},
                    {
                        "id": _ROUTES,
                        "name": "by route",
                        "metric": "total_cost",
                        "filters": filters,
                        "group_by": {"attribute": "metadata", "path": "gateway.model_route"},
                    },
                ],
            },
        }

    @staticmethod
    async def _days(
        total: dict[date, Decimal], auto: dict[date, Decimal], start: datetime
    ) -> list[DailySpend]:
        days = [(start + timedelta(days=offset)).date() for offset in range(DAYS)]
        return [
            DailySpend(
                day=day,
                auto_usd=min(auto.get(day, Decimal(0)), total.get(day, Decimal(0))),
                other_usd=max(total.get(day, Decimal(0)) - auto.get(day, Decimal(0)), Decimal(0)),
            )
            for day in days
        ]


_KEPT: dict[tuple[str, str], tuple[float, GatewaySpendHistory]] = {}
