"""Deployment-wide usage health from observed analytics projections."""

from datetime import UTC, datetime, timedelta
from math import ceil
from typing import Literal, Self

from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection

from openswe.analytics.queries import period_start
from openswe.database import connection
from openswe.database.analytics import reporting_metadata, workspace_id

_CACHE_PRESERVATION_ADDED_AT = datetime(2026, 11, 10, 3, 9, 59, tzinfo=UTC)

_CACHE_SQL = """
WITH observations AS (
    SELECT r.input_tokens, r.cache_read_tokens,
        r.input_tokens >= 0
            AND r.cache_read_tokens >= 0 AND r.cache_read_tokens <= r.input_tokens AS observed
    FROM run_projection r
    WHERE r.workspace_id = :workspace_id
      AND r.started_at >= :start AND r.started_at <= :as_of
)
SELECT
    sum(input_tokens) FILTER (WHERE observed) AS prompt_tokens,
    sum(cache_read_tokens) FILTER (WHERE observed) AS cache_read_tokens,
    count(*) FILTER (WHERE observed) AS observed_runs,
    count(*) FILTER (WHERE observed IS NOT TRUE) AS missing_usage_runs
FROM observations
"""


# One row per 24-hour window ending at as_of (bucket 0 is the latest), plus a period-wide
# row (bucket IS NULL). Chart and summary share the windows, so a person's runs either side
# of midnight count once in both. People are counted as the leaderboard counts them: aliases
# folded into one person, bot accounts left out. Cost covers every run, a bot's or an
# unattributed one's too, since all of it is spent.
_ACTIVITY_SQL = """
WITH runs AS (
    SELECT greatest(ceil(extract(epoch FROM (:as_of - r.started_at)) / 86400) - 1, 0)::int
            AS bucket,
        COALESCE(a.person_id, r.user_id) AS person_id,
        CASE WHEN c.status IN ('complete', 'partial') THEN c.cost_usd END AS cost_usd
    FROM run_projection r
    LEFT JOIN identity_aliases a
      ON a.workspace_id = r.workspace_id AND a.alias_person_id = r.user_id
    LEFT JOIN latest_cost_projection c
      ON c.workspace_id = r.workspace_id AND c.run_id = r.run_id
    WHERE r.workspace_id = :workspace_id
      AND r.started_at >= :start AND r.started_at <= :as_of
), attributed AS (
    SELECT runs.*,
        runs.person_id IS NOT NULL
            AND COALESCE(lower(d.github_login) NOT LIKE '%[bot]', true) AS human
    FROM runs
    LEFT JOIN identity_directory d
      ON d.workspace_id = :workspace_id AND d.person_id = runs.person_id
)
SELECT bucket,
    count(DISTINCT person_id) FILTER (WHERE human) AS active_people,
    COALESCE(sum(cost_usd), 0)::float AS cost_usd,
    count(*) FILTER (WHERE cost_usd IS NULL) AS runs_without_cost
FROM attributed
GROUP BY GROUPING SETS ((bucket), ())
ORDER BY bucket DESC NULLS LAST
"""


class UsageHealthMetadata(BaseModel):
    reporting_cutover_at: datetime | None
    collection_started_at: datetime | None
    last_processed_at: datetime | None
    data_source: Literal["event_projections"]
    completeness: Literal["not_started", "observed_events_only"]
    has_pending_events: bool
    has_failed_events: bool


class CacheHealth(BaseModel):
    hit_rate: float | None
    prompt_tokens: int | None
    cache_read_tokens: int | None
    preservation_added_at: datetime
    data_note: str = (
        "Older runs and some providers may omit cache counters. "
        "Only runs reporting both counters are included; "
        "run summaries may still contain partially reported messages."
    )
    period_predates_fix: bool
    missing_usage_runs: int
    observed_runs: int


class CacheObservation(BaseModel):
    prompt_tokens: int | None
    cache_read_tokens: int | None
    observed_runs: int
    missing_usage_runs: int

    async def hit_rate(self) -> float | None:
        if not self.prompt_tokens or self.cache_read_tokens is None:
            return None
        return self.cache_read_tokens / self.prompt_tokens


class ActivityDay(BaseModel):
    # End of the 24-hour window; the latest window ends at the payload's as_of.
    ends_at: datetime
    active_people: int
    cost_usd: float
    runs_without_cost: int


class ActivityHealth(BaseModel):
    """Who used Robin and what it cost per person who did, day by day."""

    days: list[ActivityDay]
    # Distinct people across the whole period, not the sum of the days.
    active_people: int
    cost_usd: float
    runs_without_cost: int
    # The period's cost over its person-days, so quiet weekends weigh as little as they cost.
    cost_per_active_person_day: float | None
    avg_daily_active_people: float | None
    definition: str = (
        "Active: people with a Robin run that day, PR reviews and automations included, "
        "bots excluded. Cost covers every run, including bots' and unattributed ones. "
        "Days are 24-hour windows ending now."
    )

    @classmethod
    async def read(
        cls,
        conn: AsyncConnection,
        *,
        start: datetime,
        as_of: datetime,
        collection_started_at: datetime | None,
    ) -> Self:
        rows = (
            await conn.execute(
                text(_ACTIVITY_SQL),
                {"workspace_id": workspace_id(), "start": start, "as_of": as_of},
            )
        ).mappings()
        days: list[ActivityDay] = []
        total: RowMapping | None = None
        for row in rows:
            if row["bucket"] is None:
                total = row
                continue
            days.append(
                ActivityDay(
                    ends_at=as_of - timedelta(days=row["bucket"]),
                    active_people=row["active_people"],
                    cost_usd=row["cost_usd"],
                    runs_without_cost=row["runs_without_cost"],
                )
            )
        person_days = sum(day.active_people for day in days)
        covered_from = (
            max(start, collection_started_at)
            if collection_started_at is not None and collection_started_at <= as_of
            else None
        )
        if days:
            first_window_start = days[0].ends_at - timedelta(days=1)
            covered_from = max(start, min(covered_from or first_window_start, first_window_start))
        # Windows touched since coverage began, empty ones included, matching the chart.
        day_count = max(ceil((as_of - covered_from) / timedelta(days=1)), 1) if covered_from else 0
        cost = total["cost_usd"] if total else 0.0
        return cls(
            days=days,
            active_people=total["active_people"] if total else 0,
            cost_usd=cost,
            runs_without_cost=total["runs_without_cost"] if total else 0,
            cost_per_active_person_day=cost / person_days if person_days else None,
            avg_daily_active_people=person_days / day_count if day_count else None,
        )


class UsageHealthPayload(UsageHealthMetadata):
    period: str
    as_of: datetime
    cache: CacheHealth
    activity: ActivityHealth

    @classmethod
    async def read(cls, period: str | None, *, as_of: datetime | None = None) -> UsageHealthPayload:
        normalized = period if period in {"24h", "7d", "30d", "all"} else "30d"
        as_of = as_of or datetime.now(UTC)
        requested_start = period_start(normalized, as_of=as_of)
        async with connection() as conn:
            await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            metadata = UsageHealthMetadata.model_validate(await reporting_metadata(conn))
            if metadata.reporting_cutover_at is None:
                raise RuntimeError("analytics reporting has not been activated")
            start = max(requested_start, metadata.reporting_cutover_at)
            rows = await conn.execute(
                text(_CACHE_SQL),
                {
                    "workspace_id": workspace_id(),
                    "start": start,
                    "as_of": as_of,
                },
            )
            total = CacheObservation.model_validate(dict(rows.mappings().one()))
            activity = await ActivityHealth.read(
                conn, start=start, as_of=as_of, collection_started_at=metadata.collection_started_at
            )
        return cls(
            activity=activity,
            **metadata.model_dump(),
            period=normalized,
            as_of=as_of,
            cache=CacheHealth(
                hit_rate=await total.hit_rate(),
                prompt_tokens=total.prompt_tokens,
                cache_read_tokens=total.cache_read_tokens,
                preservation_added_at=_CACHE_PRESERVATION_ADDED_AT,
                period_predates_fix=start < _CACHE_PRESERVATION_ADDED_AT,
                missing_usage_runs=total.missing_usage_runs,
                observed_runs=total.observed_runs,
            ),
        )
