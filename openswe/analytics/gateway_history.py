"""A person's Robin spend, read from the gateway's own trace of its calls.

The gateway traces every call into its workspace's ``gateway`` project with the cost
it priced and who the call was for: the same calls and prices its spend caps count.
It is read with the person's own LangSmith login, so they see what LangSmith lets them.
"""

import asyncio
import json
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from math import ceil
from typing import Final, Literal, NotRequired, TypedDict

import httpx2
from fastapi import HTTPException
from pydantic import BaseModel, Field, ValidationError

from openswe.analytics.queries import period_start
from openswe.dashboard.langsmith_oauth import langsmith_issuer
from openswe.dashboard.principal import DashboardPrincipal
from openswe.utils.http_pool import pooled_transport
from openswe.utils.langsmith import resolve_tenant_id

logger = logging.getLogger(__name__)

GATEWAY_PROJECT: Final = "gateway"
DAYS: Final = 30
_MAX_CHART_STRIDE_DAYS: Final = 7
SpendPeriod = Literal["24h", "7d", "30d", "all"]
# The chart query scans a busy project, and the history moves slowly: a person who
# reloads the page runs it at most once per five minutes. Whether they may still see the
# project is checked on every read.
_KEEP_SECONDS: Final = 300.0
_TOTAL: Final = "00000000-0000-4000-8000-000000000001"
_ROUTES: Final = "00000000-0000-4000-8000-000000000002"


class ChartPoint(TypedDict):
    timestamp: str
    series_id: str
    group: NotRequired[str | None]
    value: NotRequired[float | str | None]


class SpendAmounts(BaseModel):
    # Calls Auto chose a model for: what Robin's budget counts.
    auto_usd: Decimal = Field(ge=0)
    # Robin's other calls: a model the person picked, and calls the gateway saw no route
    # for. The person's own caps count these.
    other_usd: Decimal = Field(ge=0)


class DailySpend(SpendAmounts):
    day: date
    starts_at: datetime | None = Field(default=None, exclude_if=lambda value: value is None)


class HourlySpend(SpendAmounts):
    hour: datetime


@dataclass(frozen=True)
class SpendWindow:
    start: datetime
    end: datetime
    stride: timedelta

    @classmethod
    async def for_period(cls, period: SpendPeriod | None, project_start: str | None) -> SpendWindow:
        now = datetime.now(UTC).replace(second=0, microsecond=0)
        today = now.replace(hour=0, minute=0)
        if period is None:
            return cls(
                today - timedelta(days=DAYS - 1), today + timedelta(days=1), timedelta(days=1)
            )
        if period == "all":
            if project_start is None:
                raise ValueError("Missing gateway project start time")
            start = datetime.fromisoformat(project_start)
            start = start.replace(tzinfo=start.tzinfo or UTC).astimezone(UTC)
            start = min(start.replace(hour=0, minute=0, second=0, microsecond=0), today)
            stride_days = min(
                _MAX_CHART_STRIDE_DAYS, max(1, ceil((now - start) / timedelta(days=DAYS)))
            )
            return cls(start, now, timedelta(days=stride_days))
        stride = timedelta(hours=1) if period == "24h" else timedelta(days=1)
        return cls(period_start(period, as_of=now), now, stride)


class GatewaySpendHistory(BaseModel):
    status: Literal["ready", "sign_in_required", "forbidden", "unavailable"]
    days: list[DailySpend] = Field(default_factory=list)
    hours: list[HourlySpend] = Field(default_factory=list, exclude_if=lambda hours: not hours)

    @classmethod
    async def for_person(
        cls, principal: DashboardPrincipal, period: SpendPeriod | None = None
    ) -> GatewaySpendHistory:
        try:
            caller = await principal.langsmith_caller()
            if caller is None:
                return cls(status="sign_in_required")
            token, subject = caller
            workspace = await resolve_tenant_id()
            if workspace is None:
                logger.warning("Gateway spend history has no LangSmith workspace to read")
                return cls(status="unavailable")
            return await cls._read(token, subject, workspace, period)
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
    async def _read(
        cls, token: str, subject: str, workspace: str, period: SpendPeriod | None
    ) -> GatewaySpendHistory:
        headers = {"Authorization": f"Bearer {token}", "X-Tenant-Id": workspace}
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
            cache_key = (subject, project, period)
            kept = _KEPT.get(cache_key)
            if kept is not None and loop.time() - kept[0] < _KEEP_SECONDS:
                return kept[1]
            window = await SpendWindow.for_period(period, projects[0].get("start_time"))
            response = await client.post(
                langsmith_issuer() + "/charts/preview",
                headers=headers,
                json=await cls._chart(project, subject, window),
            )
            if response.status_code == 401:
                return cls(status="sign_in_required")
            if response.status_code == 403:
                return cls(status="forbidden")
            response.raise_for_status()
        history = await cls._from_points(response.json()["data"], window)
        _KEPT[cache_key] = (loop.time(), history)
        return history

    @staticmethod
    async def _chart(project: str, subject: str, window: SpendWindow) -> dict[str, object]:
        """Cost of the person's Robin calls, in total and by the route they took.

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
                "start_time": window.start.isoformat(),
                "end_time": window.end.isoformat(),
                "stride": {"days": window.stride.days} if window.stride.days else {"hours": 1},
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

    @classmethod
    async def _from_points(
        cls, points: list[ChartPoint], window: SpendWindow
    ) -> GatewaySpendHistory:
        total: dict[datetime, Decimal] = defaultdict(Decimal)
        auto: dict[datetime, Decimal] = defaultdict(Decimal)
        for point in points:
            stamp = datetime.fromisoformat(point["timestamp"])
            stamp = stamp.replace(tzinfo=stamp.tzinfo or UTC).astimezone(UTC)
            if stamp >= window.end or stamp + window.stride <= window.start:
                continue
            value = Decimal(str(point.get("value") or 0))
            if point["series_id"] == _TOTAL:
                total[stamp] += value
            elif point["series_id"] == _ROUTES and point.get("group") == "auto":
                auto[stamp] += value

        history = cls(status="ready")
        starts = set(total) | set(auto)
        if starts:
            first = min(starts)
            stamp = first + ((window.start - first) // window.stride) * window.stride
        else:
            stamp = window.start
        while stamp < window.end:
            starts.add(stamp)
            stamp += window.stride
        for stamp in sorted(starts):
            auto_usd = min(auto[stamp], total[stamp])
            other_usd = max(total[stamp] - auto[stamp], Decimal(0))
            if window.stride.days:
                history.days.append(
                    DailySpend(
                        day=stamp.date(),
                        starts_at=stamp if stamp.time() != time.min else None,
                        auto_usd=auto_usd,
                        other_usd=other_usd,
                    )
                )
            else:
                history.hours.append(
                    HourlySpend(hour=stamp, auto_usd=auto_usd, other_usd=other_usd)
                )
        return history


_KEPT: dict[tuple[str, str, SpendPeriod | None], tuple[float, GatewaySpendHistory]] = {}
