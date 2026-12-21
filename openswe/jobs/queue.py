"""The job queue: work due at a time, once or on a cron schedule, run by ``JobWorker``.

Background work and timers live here instead of in Agent Server runs and crons, so
they need no graph: a job names a ``kind``, whose handler the worker calls with
the job's ``payload``.
"""

import json
import logging
import uuid
from collections.abc import Mapping
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Final, Self
from zoneinfo import ZoneInfo

from croniter import croniter
from pydantic import BaseModel, JsonValue
from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from openswe.database.postgres import transaction

logger = logging.getLogger(__name__)

# How long a worker holds a claimed job; another replica takes it after that.
CLAIM_TTL: Final = timedelta(minutes=2)
MAX_ATTEMPTS: Final = 5
_RETRY_BASE: Final = timedelta(seconds=30)
_RETRY_CAP: Final = timedelta(hours=1)

_COLUMNS: Final = (
    "id, kind, payload, due_at, cron, timezone, key, metadata, attempts, created_at, "
    "claim_token, locked_until"
)


# Set by every write the worker makes on its own: no person caused it.
_SYSTEM_WRITE: Final = "updated_at = clock_timestamp(), updated_by = NULL"


class Hold(Enum):
    """What a running job learns when it renews its claim."""

    HELD = "held"
    REPLACED = "replaced"
    CANCELLED = "cancelled"
    LOST = "lost"


class Job(BaseModel):
    id: uuid.UUID
    kind: str
    payload: dict[str, JsonValue]
    due_at: datetime
    cron: str | None
    timezone: str
    key: str | None
    metadata: dict[str, JsonValue]
    attempts: int
    created_at: datetime
    # The claim a worker's run holds this job under; ``None`` while it waits.
    claim_token: uuid.UUID | None = None
    locked_until: datetime | None = None
    # When this claim took the job over from one whose lease ran out: its worker
    # died or stalled mid-run.
    lapsed_lease: datetime | None = None
    claimed_at: datetime | None = None

    @classmethod
    def from_row(cls, row: RowMapping) -> Self:
        return cls.model_validate(dict(row))

    @property
    def underway(self) -> bool:
        """Whether a worker holds this job or it is due for one now."""
        return self.claim_token is not None or self.due_at <= datetime.now(UTC)

    def next_fire_after(self, moment: datetime) -> datetime:
        if self.cron is None:
            raise ValueError("A one-shot job has no next fire time")
        # Explicit equal ranges preserve croniter 6's full-cycle meaning of max/step.
        fields = self.cron.lower().split()
        for index, (field, maximum) in enumerate(
            zip(fields, (59, 23, 31, 12, 6, 59, 2099), strict=False)
        ):
            segments = []
            for segment in field.split(","):
                start, slash, step = segment.partition("/")
                if slash and (
                    (start.isdigit() and int(start) == maximum)
                    or (index, start) in ((3, "dec"), (4, "sat"))
                ):
                    segment = f"{maximum}-{maximum}/{step}"
                segments.append(segment)
            fields[index] = ",".join(segments)
        local = moment.astimezone(ZoneInfo(self.timezone))
        return (
            croniter(self._preserve_day_wildcards(fields), local).get_next(datetime).astimezone(UTC)
        )

    @staticmethod
    def _preserve_day_wildcards(fields: list[str]) -> str:
        """Keep croniter 7's full-day-range behavior alongside wildcard steps."""
        expression = " ".join(fields)
        if len(fields) < 5:
            return expression
        month_day, week_day = fields[2], fields[4]
        if "*" in (month_day, week_day) or not ("*" in month_day or "*" in week_day):
            return expression
        expanded, nth_weekdays = croniter.expand(expression)
        if "*" in week_day and expanded[2] == list(range(1, 32)):
            fields[2] = "*"
        if "*" in month_day and not nth_weekdays and expanded[4] == list(range(7)):
            fields[4] = "*"
        return " ".join(fields)

    async def hold(self) -> Hold:
        """Renew this run's claim, unless the job was replaced or cancelled meanwhile."""
        replaced = None
        async with transaction() as conn:
            renewed = await conn.scalar(
                text(
                    "UPDATE job SET locked_until = clock_timestamp() + CAST(:ttl AS interval), "
                    f"{_SYSTEM_WRITE} WHERE id = :id AND claim_token = :token "
                    "AND locked_until > clock_timestamp() RETURNING locked_until"
                ),
                {"id": self.id, "token": self.claim_token, "ttl": CLAIM_TTL},
            )
            if renewed is None:
                replaced = await conn.scalar(
                    text(
                        "SELECT claim_token IS DISTINCT FROM CAST(:token AS uuid) "
                        "AND coalesce(clock_timestamp() < CAST(:lease_until AS timestamptz), false) "
                        "FROM job WHERE id = :id"
                    ),
                    {"id": self.id, "token": self.claim_token, "lease_until": self.locked_until},
                )
        if renewed is not None:
            self.locked_until = renewed
            return Hold.HELD
        if replaced is None:
            return Hold.CANCELLED
        return Hold.REPLACED if replaced else Hold.LOST

    async def release(self, *, interrupted: bool = False) -> None:
        """Release this claim, preserving recovery state when work may have started."""
        async with transaction() as conn:
            await conn.execute(
                text(
                    "UPDATE job SET locked_until = CASE WHEN :interrupted "
                    "THEN clock_timestamp() ELSE NULL END, claim_token = NULL, "
                    f"{_SYSTEM_WRITE} WHERE id = :id AND claim_token = :token"
                ),
                {
                    "id": self.id,
                    "token": self.claim_token,
                    "interrupted": interrupted or self.lapsed_lease is not None,
                },
            )

    async def held(self, *, session: AsyncSession) -> bool:
        """Lock and verify this run's unexpired queue claim before publishing."""
        if self.claim_token is None:
            return False
        return (
            await session.scalar(
                text(
                    "SELECT 1 FROM job WHERE id = :id AND claim_token = :token "
                    "AND locked_until > clock_timestamp() FOR UPDATE"
                ),
                {"id": self.id, "token": self.claim_token},
            )
            is not None
        )

    async def reschedule(self, payload: Mapping[str, JsonValue], *, due_at: datetime) -> None:
        """Schedule another pass without overwriting a replacement job's payload."""
        async with transaction() as conn:
            await conn.execute(
                text(
                    "UPDATE job SET due_at = :due_at, payload = CAST(:payload AS jsonb), "
                    f"{_SYSTEM_WRITE} WHERE id = :id AND claim_token = :token "
                    "AND locked_until > clock_timestamp()"
                ),
                {
                    "id": self.id,
                    "token": self.claim_token,
                    "due_at": due_at,
                    "payload": json.dumps(dict(payload)),
                },
            )

    async def finish(self, *, conn: AsyncConnection | None = None) -> None:
        """Finish a live one-shot claim, or move a cron job to its next fire time."""
        async with transaction() if conn is None else nullcontext(conn) as conn:
            # A job queued again while this ran holds no claim of this run's, and stays.
            if self.cron is None:
                # Made due again while it ran (``coalesce``): run once more instead.
                rerun = (
                    await conn.execute(
                        text(
                            "UPDATE job SET attempts = 0, locked_until = NULL, claim_token = NULL, "
                            f"{_SYSTEM_WRITE} WHERE id = :id AND claim_token = :token "
                            "AND locked_until > clock_timestamp() AND due_at > :due_at RETURNING 1"
                        ),
                        {"id": self.id, "token": self.claim_token, "due_at": self.due_at},
                    )
                ).first()
                if rerun is None:
                    await conn.execute(
                        text(
                            "DELETE FROM job WHERE id = :id AND claim_token = :token "
                            "AND locked_until > clock_timestamp()"
                        ),
                        {"id": self.id, "token": self.claim_token},
                    )
                return
            await conn.execute(
                text(
                    "UPDATE job SET due_at = :due_at, attempts = 0, locked_until = NULL, "
                    f"claim_token = NULL, {_SYSTEM_WRITE} WHERE id = :id AND claim_token = :token"
                ),
                {
                    "id": self.id,
                    "token": self.claim_token,
                    "due_at": self.next_fire_after(datetime.now(UTC)),
                },
            )

    async def stop(self) -> None:
        """Delete this job for good, unless it was queued again while this run held it."""
        async with transaction() as conn:
            await conn.execute(
                text("DELETE FROM job WHERE id = :id AND claim_token = :token"),
                {"id": self.id, "token": self.claim_token},
            )

    async def retry_later(
        self, *, minimum_delay: timedelta = timedelta(), conn: AsyncConnection | None = None
    ) -> None:
        """After a failure: back off a one-shot job, or skip a cron job to its next fire time."""
        if self.cron is not None:
            await self.finish(conn=conn)
            return
        attempts = self.attempts + 1
        if attempts >= MAX_ATTEMPTS:
            logger.error(
                "Job gave up after repeated failures",
                extra={"job_id": str(self.id), "job_kind": self.kind, "attempts": attempts},
            )
            await self.finish(conn=conn)
            return
        delay = max(minimum_delay, min(_RETRY_BASE * 2 ** (attempts - 1), _RETRY_CAP))
        async with transaction() if conn is None else nullcontext(conn) as conn:
            await conn.execute(
                text(
                    "UPDATE job SET due_at = clock_timestamp() + CAST(:delay AS interval), "
                    "attempts = :attempts, locked_until = NULL, claim_token = NULL, "
                    f"{_SYSTEM_WRITE} WHERE id = :id AND claim_token = :token"
                ),
                {"id": self.id, "token": self.claim_token, "delay": delay, "attempts": attempts},
            )


async def schedule(
    kind: str,
    payload: Mapping[str, JsonValue] | None = None,
    *,
    due_at: datetime | None = None,
    cron: str | None = None,
    timezone: str = "UTC",
    key: str | None = None,
    metadata: Mapping[str, JsonValue] | None = None,
    by: uuid.UUID | None = None,
    replace: bool = True,
    conn: AsyncConnection | None = None,
) -> Job:
    """Queue a job; one with ``key`` replaces the job queued under that key before.

    With ``replace=False``, an existing keyed job keeps its payload, schedule and claim.
    ``by`` is the person whose action queued it, ``None`` for the system's own work.
    A supplied ``conn`` keeps the job in the caller's transaction.
    """
    if conn is None:
        async with transaction() as connection:
            return await schedule(
                kind,
                payload,
                due_at=due_at,
                cron=cron,
                timezone=timezone,
                key=key,
                metadata=metadata,
                by=by,
                replace=replace,
                conn=connection,
            )
    if cron is not None and not croniter.is_valid(cron):
        raise ValueError(f"Invalid cron schedule: {cron}")
    job = Job(
        id=uuid.uuid7(),
        kind=kind,
        payload=dict(payload or {}),
        due_at=due_at or datetime.now(UTC),
        cron=cron,
        timezone=timezone,
        key=key,
        metadata=dict(metadata or {}),
        attempts=0,
        created_at=datetime.now(UTC),
    )
    if cron is not None and due_at is None:
        job.due_at = job.next_fire_after(datetime.now(UTC))
    updates = (
        "kind = EXCLUDED.kind, payload = EXCLUDED.payload, "
        "due_at = EXCLUDED.due_at, cron = EXCLUDED.cron, "
        "timezone = EXCLUDED.timezone, metadata = EXCLUDED.metadata, "
        "attempts = 0, locked_until = NULL, claim_token = NULL, "
        "updated_at = clock_timestamp(), updated_by = EXCLUDED.updated_by"
        if replace
        else "key = EXCLUDED.key"
    )
    row = (
        (
            await conn.execute(
                text(
                    f"""
                INSERT INTO job (id, kind, payload, due_at, cron, timezone, key, metadata,
                                 created_by, updated_by)
                VALUES (:id, :kind, CAST(:payload AS jsonb), :due_at, :cron, :timezone,
                        :key, CAST(:metadata AS jsonb), :by, :by)
                ON CONFLICT (key) DO UPDATE SET {updates}
                RETURNING {_COLUMNS}
                """
                ),
                {
                    **job.model_dump(include={"id", "kind", "due_at", "cron", "timezone", "key"}),
                    "payload": json.dumps(job.payload),
                    "metadata": json.dumps(job.metadata),
                    "by": by,
                },
            )
        )
        .mappings()
        .one()
    )
    return Job.from_row(row)


async def coalesce(
    kind: str,
    payload: Mapping[str, JsonValue],
    *,
    key: str,
    due_at: datetime | None = None,
) -> None:
    """Queue keyed work that any number of triggers can share.

    A trigger can bring the job forward but never puts it off, so a slow trigger
    (a retry minutes out) never holds back a prompt one. A job still waiting under
    ``key`` covers this trigger and runs no later than it asks, taking its payload when it
    brings the job forward. One a worker is running
    may have read its inputs before the trigger, so it becomes due again while keeping
    its claim: no other worker starts it meanwhile, and ``Job.finish`` releases it to
    run once more.
    """
    due = due_at or datetime.now(UTC)
    while True:
        job = await schedule(kind, payload, due_at=due, key=key, replace=False)
        async with transaction() as conn:
            if job.claim_token is None:
                await conn.execute(
                    text(
                        "UPDATE job SET due_at = :due_at, payload = CAST(:payload AS jsonb), "
                        f"{_SYSTEM_WRITE} "
                        "WHERE id = :id AND claim_token IS NULL AND due_at > :due_at"
                    ),
                    {"id": job.id, "due_at": due, "payload": json.dumps(dict(payload))},
                )
                return
            # A due time still ahead is a rerun already asked for; one behind is the run's own.
            rerun = (
                await conn.execute(
                    text(
                        "UPDATE job SET due_at = CASE WHEN due_at > clock_timestamp() "
                        "THEN least(due_at, greatest(:due_at, clock_timestamp())) "
                        "ELSE greatest(:due_at, clock_timestamp()) END, "
                        f"payload = CAST(:payload AS jsonb), {_SYSTEM_WRITE} "
                        "WHERE id = :id AND claim_token = :token RETURNING 1"
                    ),
                    {
                        "id": job.id,
                        "token": job.claim_token,
                        "due_at": due,
                        "payload": json.dumps(dict(payload)),
                    },
                )
            ).first()
        if rerun is not None:
            return
        # The run finished or changed hands since: queue against what is there now.


async def find(metadata: Mapping[str, JsonValue], *, limit: int = 100) -> list[Job]:
    """Jobs whose metadata contains ``metadata``."""
    async with transaction() as conn:
        rows = (
            await conn.execute(
                text(
                    f"SELECT {_COLUMNS} FROM job WHERE metadata @> CAST(:filter AS jsonb) "
                    "ORDER BY due_at LIMIT :limit"
                ),
                {"filter": json.dumps(dict(metadata)), "limit": limit},
            )
        ).mappings()
        return [Job.from_row(row) for row in rows]


async def get(key: str, *, conn: AsyncConnection | None = None) -> Job | None:
    async with transaction() if conn is None else nullcontext(conn) as conn:
        row = (
            (await conn.execute(text(f"SELECT {_COLUMNS} FROM job WHERE key = :key"), {"key": key}))
            .mappings()
            .first()
        )
    return None if row is None else Job.from_row(row)


async def run_now(key: str, *, by: uuid.UUID | None = None) -> None:
    """Make the job queued under ``key`` due now; one a worker holds is already running."""
    async with transaction() as conn:
        await conn.execute(
            text(
                "UPDATE job SET due_at = least(due_at, clock_timestamp()), "
                "updated_at = clock_timestamp(), updated_by = :by "
                "WHERE key = :key AND claim_token IS NULL"
            ),
            {"key": key, "by": by},
        )


async def cancel(job_id: uuid.UUID) -> bool:
    """Cancel a job; whether there was one."""
    async with transaction() as conn:
        result = await conn.execute(text("DELETE FROM job WHERE id = :id"), {"id": job_id})
    return bool(result.rowcount)


async def cancel_key(key: str) -> None:
    async with transaction() as conn:
        await conn.execute(text("DELETE FROM job WHERE key = :key"), {"key": key})


async def cancel_matching(metadata: Mapping[str, JsonValue]) -> int:
    """Cancel every job whose metadata contains ``metadata``; how many there were."""
    async with transaction() as conn:
        result = await conn.execute(
            text("DELETE FROM job WHERE metadata @> CAST(:filter AS jsonb)"),
            {"filter": json.dumps(dict(metadata))},
        )
        return result.rowcount


async def claim_due(limit: int, *, kinds: list[str] | None = None) -> list[Job]:
    """Take up to ``limit`` due jobs no other worker holds."""
    async with transaction() as conn:
        rows = (
            await conn.execute(
                text(
                    f"""
                    WITH due AS (
                        SELECT id, locked_until AS lapsed_lease FROM job
                        WHERE due_at <= clock_timestamp()
                            AND (locked_until IS NULL OR locked_until < clock_timestamp())
                            AND (CAST(:kinds AS text[]) IS NULL
                                 OR kind = ANY(CAST(:kinds AS text[])))
                        ORDER BY due_at
                        LIMIT :limit
                        FOR UPDATE SKIP LOCKED
                    )
                    UPDATE job SET locked_until = clock_timestamp() + CAST(:ttl AS interval),
                        claim_token = gen_random_uuid(), {_SYSTEM_WRITE}
                    FROM due WHERE job.id = due.id
                    RETURNING {", ".join(f"job.{c.strip()}" for c in _COLUMNS.split(","))},
                        due.lapsed_lease, job.updated_at AS claimed_at
                    """
                ),
                {"limit": limit, "ttl": CLAIM_TTL, "kinds": kinds},
            )
        ).mappings()
        return [Job.from_row(row) for row in rows]
