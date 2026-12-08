"""Durable at-least-once analytics delivery."""

import logging
import random
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from openswe.analytics.events import EventEnvelope
from openswe.analytics.ingestion import ingest
from openswe.analytics.segment import SegmentDelivery
from openswe.config import ENV
from openswe.database import transaction
from openswe.database.analytics import record_capture

logger = logging.getLogger(__name__)

_ERROR_LIMIT = 500


class DeliveryFailure:
    """What a failed delivery records in ``last_error``, so a dead letter says why.

    A database error keeps the driver's class, SQLSTATE, constraint or table and first
    message line, but not SQLAlchemy's rendering of the statement and its parameters.
    Anything else keeps only its class: its message could carry event content.
    """

    @classmethod
    def describe(cls, exc: Exception) -> str:
        if not isinstance(exc, DBAPIError) or exc.orig is None:
            return type(exc).__name__
        # SQLAlchemy's asyncpg adapter wraps the driver's exception as its cause.
        driver = exc.orig.__cause__ or exc.orig
        parts = [f"{type(exc).__name__}: {type(driver).__name__}"]
        for label, attribute in (
            ("sqlstate", "sqlstate"),
            ("constraint", "constraint_name"),
            ("table", "table_name"),
        ):
            if value := getattr(driver, attribute, None):
                parts.append(f"{label}={value}")
        message = str(driver).strip().splitlines()
        if message:
            parts.append(message[0])
        return " | ".join(parts)[:_ERROR_LIMIT]


async def enqueue(event: EventEnvelope) -> bool:
    async with transaction() as conn:
        result = await conn.execute(
            text(
                "INSERT INTO outbox (event_id, workspace_id, event_body) VALUES "
                "(:event_id, :workspace_id, CAST(:event_body AS jsonb)) ON CONFLICT DO NOTHING "
                "RETURNING event_id"
            ),
            {
                "event_id": event.event_id,
                "workspace_id": event.workspace_id,
                "event_body": event.model_dump_json(),
            },
        )
        inserted = result.scalar_one_or_none() is not None
        if inserted:
            await record_capture(conn)
        return inserted


async def _claim(limit: int = 50) -> list[dict[str, Any]]:
    async with transaction() as conn:
        result = await conn.execute(
            text(
                """
                WITH candidates AS (
                    SELECT event_id FROM outbox
                    WHERE state IN ('pending', 'delivering')
                      AND next_attempt_at <= clock_timestamp()
                      AND (state = 'pending' OR locked_at < clock_timestamp() - interval '5 minutes')
                    ORDER BY created_at
                    FOR UPDATE SKIP LOCKED
                    LIMIT :limit
                )
                UPDATE outbox AS target
                SET state = 'delivering', locked_at = clock_timestamp(),
                    attempts = attempts + 1, updated_at = clock_timestamp()
                FROM candidates
                WHERE target.event_id = candidates.event_id
                RETURNING target.event_id, target.event_body, target.attempts
                """
            ),
            {"limit": min(max(limit, 1), 100)},
        )
        return [dict(row) for row in result.mappings()]


def _delay(attempt: int) -> float:
    base = min(3600.0, 2.0 ** min(attempt, 12))
    return base * random.uniform(0.5, 1.5)


async def _ack(event_id: UUID) -> None:
    async with transaction() as conn:
        await conn.execute(
            text(
                "UPDATE outbox SET state = 'acknowledged', acknowledged_at = clock_timestamp(), "
                "locked_at = NULL, last_error = NULL, updated_at = clock_timestamp() "
                "WHERE event_id = :event_id"
            ),
            {"event_id": event_id},
        )


async def _fail(event_id: UUID, attempt: int, exc: Exception) -> None:
    exhausted = attempt >= ENV.ANALYTICS_OUTBOX_MAX_ATTEMPTS.get_int(10)
    message = DeliveryFailure.describe(exc)
    async with transaction() as conn:
        await conn.execute(
            text(
                "UPDATE outbox SET state = :state, dead_lettered_at = CASE WHEN :exhausted "
                "THEN clock_timestamp() ELSE NULL END, next_attempt_at = :next_attempt_at, "
                "locked_at = NULL, last_error = :error, updated_at = clock_timestamp() "
                "WHERE event_id = :event_id"
            ),
            {
                "state": "dead_letter" if exhausted else "pending",
                "exhausted": exhausted,
                "next_attempt_at": datetime.now(UTC) + timedelta(seconds=_delay(attempt)),
                "error": message,
                "event_id": event_id,
            },
        )


async def deliver_batch() -> int:
    delivered = 0
    for record in await _claim():
        event_id = UUID(str(record["event_id"]))
        try:
            event = EventEnvelope.model_validate(record["event_body"])
            await ingest(event)
            try:
                await SegmentDelivery.enqueue_event(event)
            except Exception as exc:
                logger.warning(
                    "Segment lifecycle capture failed",
                    extra={"analytics_event_id": str(event_id), "error_type": type(exc).__name__},
                )
            await _ack(event_id)
            delivered += 1
        except Exception as exc:  # noqa: BLE001
            await _fail(event_id, int(record["attempts"]), exc)
            logger.warning(
                "Analytics delivery failed",
                extra={
                    "analytics_event_id": str(event_id),
                    "analytics_attempt": record["attempts"],
                },
                exc_info=True,
            )
    return delivered


async def outbox_status(stale_minutes: int = 15) -> dict[str, int]:
    async with transaction() as conn:
        result = await conn.execute(
            text(
                "SELECT count(*) FILTER (WHERE state = 'pending') AS pending, count(*) FILTER "
                "(WHERE state = 'dead_letter') AS dead_letters, count(*) FILTER (WHERE state IN "
                "('pending', 'delivering') AND created_at < clock_timestamp() - "
                "(:stale_minutes * interval '1 minute')) AS stale FROM outbox"
            ),
            {"stale_minutes": min(max(stale_minutes, 1), 1440)},
        )
        row = result.mappings().one()
        return {key: int(row[key] or 0) for key in ("pending", "dead_letters", "stale")}
