"""Append-only log of verified GitHub, Slack, Linear, and deployment deliveries, and Robin's own events.

Sources in ``ADMIN_ONLY_SOURCES`` are listed and subscribable only from admin threads.
"""

import asyncio
import json
import logging
import os
import time
from datetime import UTC, date, datetime, timedelta
from typing import Literal, Self
from urllib.parse import parse_qs
from uuid import UUID

from fastapi import Request
from pydantic import BaseModel, JsonValue, ValidationError, field_validator
from sqlalchemy import text

from openswe import event_claims
from openswe.database import transaction
from openswe.github.pull_request_key import PullRequestKey
from openswe.slack.payloads import SlackEventEnvelope
from openswe.slack.pr_links import event_pull_requests

logger = logging.getLogger(__name__)

type EventVisibility = Literal["public", "private", "admin"]

type WebhookSource = Literal[
    "github", "slack", "linear", "deployment", "robin", "human_review", "reviewer"
]

ADMIN_ONLY_SOURCES: frozenset[WebhookSource] = frozenset({"robin", "human_review", "reviewer"})

RETAINED_DAYS = 14
_TABLE = "event_log"
_ROTATE_INTERVAL_SECONDS = 3600
# Longer than any sender keeps retrying one delivery.
_DELIVERY_WINDOW = timedelta(hours=24)

# ``source:event_type`` pairs, comma-separated, logged and dropped before the event log.
# Incident mitigation: CI deliveries overwhelm the database, so they are dropped by default.
DROPPED_EVENTS: frozenset[str] = frozenset(
    event.strip()
    for event in os.getenv(
        "DROPPED_EVENTS",
        "github:check_run,github:check_suite,github:status,github:workflow_run",
    ).split(",")
    if event.strip()
)


_ROTATED_AT: float | None = None
_ROTATION_LOCK = asyncio.Lock()
_POSTHOG_TASKS: set[asyncio.Task[None]] = set()

_INSERT = text(
    f"""
    INSERT INTO {_TABLE} (
        source, endpoint, event_type, delivery_id, payload,
        user_id, repository_id, pull_request_id, visibility, visible_to_user_id
    )
    SELECT
        :source, :endpoint, :event_type, :delivery_id, CAST(:payload AS jsonb),
        COALESCE(
            (SELECT user_id FROM user_identity
             WHERE provider = 'github' AND external_id = :github_user_id),
            (SELECT user_id FROM user_identity
             WHERE provider = 'slack' AND external_id = :slack_user_id),
            (SELECT user_id FROM user_identity
             WHERE email <> '' AND lower(email) = lower(CAST(:email AS text)) LIMIT 1)
        ),
        repository.id,
        (SELECT id FROM pull_request
         WHERE repository_id = repository.id AND number = :pull_request_number),
        :visibility, CAST(:visible_to_user_id AS uuid)
    FROM (SELECT 1) AS delivery
    LEFT JOIN repository ON repository.key = lower(CAST(:github_repository AS text))
    RETURNING source, event_type, delivery_id, received_at,
        user_id, repository_id, pull_request_id, visibility, visible_to_user_id
    """
)

_VISIBLE = """
    (visibility = 'public'
     OR (visibility = 'private' AND visible_to_user_id = CAST(:viewer_id AS uuid))
     OR (visibility = 'admin' AND :admin))
"""

_EVENT_KINDS = text(
    f"""
    SELECT CASE WHEN source = 'workspace' THEN 'robin' ELSE source END AS source,
        event_type, count(*) AS count, max(received_at) AS last_received_at
    FROM {_TABLE}
    WHERE {_VISIBLE} AND received_at >= :since
      AND (CAST(:source AS text) IS NULL OR source = :source
           OR (:source = 'robin' AND source = 'workspace'))
      AND (CAST(:repository_id AS uuid) IS NULL OR repository_id = :repository_id)
      AND NOT (source = ANY(CAST(:hidden_sources AS text[])))
      AND (CAST(:event_type AS text) = ''
           OR event_type = :event_type
           OR starts_with(event_type, :event_type || '.'))
    GROUP BY 1, 2
    ORDER BY 1, 2
    """
)

_LATEST_PAYLOAD = text(
    f"""
    SELECT payload
    FROM {_TABLE}
    WHERE {_VISIBLE} AND (source = :source OR (:source = 'robin' AND source = 'workspace'))
      AND event_type = :event_type AND received_at >= :since
      AND (CAST(:repository_id AS uuid) IS NULL OR repository_id = :repository_id)
    ORDER BY received_at DESC
    LIMIT 1
    """
)
_SHAPE_DEPTH = 6

_EVENT_COLUMNS = """
    source, event_type, delivery_id, received_at, user_id, repository_id,
    pull_request_id, payload, visibility, visible_to_user_id
"""

# Bots and CI report on a pull request; they aren't someone else doing something on it.
_PULL_REQUEST_EVENTS = text(
    f"""
    SELECT {_EVENT_COLUMNS}
    FROM (
        SELECT {_EVENT_COLUMNS},
            row_number() OVER (PARTITION BY pull_request_id ORDER BY received_at DESC) AS recency
        FROM {_TABLE}
        WHERE {_VISIBLE} AND source = 'github' AND received_at >= :since
          AND pull_request_id = ANY(CAST(:pull_request_ids AS uuid[]))
          AND (user_id IS NULL OR user_id <> CAST(:viewer_id AS uuid))
          AND split_part(event_type, '.', 1)
              NOT IN ('check_run', 'check_suite', 'status', 'workflow_run')
          AND coalesce(payload -> 'sender' ->> 'type', '') <> 'Bot'
    ) AS ranked
    WHERE recency <= :per_pull_request
    ORDER BY received_at DESC
    LIMIT :limit
    """
)

_REVIEW_REQUESTS = text(
    f"""
    SELECT {_EVENT_COLUMNS}
    FROM {_TABLE}
    WHERE {_VISIBLE} AND source = 'github' AND received_at >= :since
      AND event_type = 'pull_request.review_requested'
      AND lower(payload -> 'requested_reviewer' ->> 'login') = lower(:login)
    ORDER BY received_at DESC
    LIMIT :limit
    """
)


class EventSourceRecord(BaseModel):
    source: WebhookSource

    @field_validator("source", mode="before")
    @classmethod
    def stored_source(cls, source: object) -> object:
        return "robin" if source == "workspace" else source


class LoggedEvent(EventSourceRecord):
    """A row as written, with the links resolved on insert."""

    source: WebhookSource
    event_type: str
    delivery_id: str
    received_at: datetime
    user_id: UUID | None
    repository_id: UUID | None
    pull_request_id: UUID | None
    payload: JsonValue
    visibility: EventVisibility = "public"
    visible_to_user_id: UUID | None = None

    @property
    def base_event_type(self) -> str:
        """``event_type`` without its ``.<action>`` suffix, e.g. ``pull_request``."""
        return self.event_type.partition(".")[0]


class EventKind(EventSourceRecord):
    source: WebhookSource
    event_type: str
    count: int
    last_received_at: datetime
    payload_shape: JsonValue = None


class EventLogQuery(BaseModel):
    """Filters on ``event_log``'s indexed columns; each set one must match exactly."""

    start_time: datetime
    end_time: datetime
    source: WebhookSource | None = None
    event_type: str = ""
    event_type_prefix: str = ""
    delivery_id: str = ""
    user_id: UUID | None = None
    repository_id: UUID | None = None
    pull_request_id: UUID | None = None
    limit: int = 50
    cursor: str | None = None
    """``received_at|ctid`` of the last row of the previous page."""


class SearchedEvent(LoggedEvent):
    """A logged row with the names of the rows it links to."""

    user_name: str | None = None
    repository_name: str | None = None
    pull_request_name: str | None = None
    pull_request_title: str | None = None


class EventLogPage(BaseModel):
    items: list[SearchedEvent]
    cursor: str | None


class EventUser(BaseModel):
    id: UUID
    display_name: str
    logins: str


_USER_SEARCH = text(
    """
    SELECT users.id, users.display_name,
        coalesce(string_agg(DISTINCT user_identity.login, ', '), '') AS logins
    FROM users LEFT JOIN user_identity ON user_identity.user_id = users.id
    WHERE users.display_name ILIKE :pattern OR user_identity.login ILIKE :pattern
       OR user_identity.email ILIKE :pattern
    GROUP BY users.id
    ORDER BY users.display_name
    LIMIT 20
    """
)


class EventRefs(BaseModel):
    """External identifiers a delivery names, resolved into row links on insert."""

    github_repository: str = ""
    github_owner: str = ""
    github_user_id: str = ""
    pull_request_number: int | None = None
    slack_user_id: str = ""
    slack_channel_id: str = ""
    email: str = ""

    @property
    def pull_request(self) -> PullRequestKey | None:
        owner, _, repo = self.github_repository.partition("/")
        if not owner or not repo or self.pull_request_number is None:
            return None
        return PullRequestKey.of(owner, repo, self.pull_request_number)

    @classmethod
    def github(cls, body: bytes) -> Self:
        try:
            delivery = _GitHubDelivery.model_validate_json(body)
        except ValidationError:
            logger.debug("GitHub delivery names no linkable rows", exc_info=True)
            return cls()
        number = delivery.pull_request.number if delivery.pull_request else None
        if number is None and delivery.issue and delivery.issue.pull_request:
            number = delivery.issue.number
        if number is None:
            number = next(
                (
                    check.pull_requests[0].number
                    for check in (delivery.check_run, delivery.check_suite, delivery.workflow_run)
                    if check and check.pull_requests
                ),
                None,
            )
        owner = (
            (delivery.repository.owner if delivery.repository else None)
            or delivery.organization
            or (delivery.installation.account if delivery.installation else None)
        )
        return cls(
            github_repository=delivery.repository.full_name if delivery.repository else "",
            github_owner=owner.login if owner else "",
            github_user_id=str(delivery.sender.id)
            if delivery.sender and delivery.sender.id
            else "",
            pull_request_number=number,
        )

    @classmethod
    def slack(cls, envelope: SlackEventEnvelope) -> Self:
        event = envelope.event
        if event is None:
            return cls()
        message = event.message if event.subtype == "message_changed" else event
        refs = event_pull_requests(envelope)
        ref = refs[0] if len(refs) == 1 else None
        return cls(
            github_repository=f"{ref.owner}/{ref.repo}" if ref else "",
            pull_request_number=ref.number if ref else None,
            slack_user_id=message.user
            if message and isinstance(message.user, str)
            else event.resolve_user_id(),
            slack_channel_id=event.resolve_channel_id(),
        )

    @classmethod
    def linear(cls, body: bytes) -> Self:
        try:
            delivery = _LinearDelivery.model_validate_json(body)
        except ValidationError:
            logger.debug("Linear delivery names no linkable rows", exc_info=True)
            return cls()
        email = delivery.data.user.email if delivery.data and delivery.data.user else ""
        if not email and delivery.actor:
            email = delivery.actor.email
        return cls(email=email)


class _GitHubAccount(BaseModel):
    id: int | None = None
    login: str = ""


class _GitHubInstallation(BaseModel):
    account: _GitHubAccount | None = None


class _GitHubRepository(BaseModel):
    full_name: str = ""
    owner: _GitHubAccount | None = None


class _GitHubPullRequest(BaseModel):
    number: int | None = None


class _GitHubIssue(BaseModel):
    number: int | None = None
    pull_request: JsonValue = None


class _GitHubCheck(BaseModel):
    pull_requests: list[_GitHubPullRequest] = []


class _GitHubDelivery(BaseModel):
    repository: _GitHubRepository | None = None
    sender: _GitHubAccount | None = None
    organization: _GitHubAccount | None = None
    installation: _GitHubInstallation | None = None
    pull_request: _GitHubPullRequest | None = None
    issue: _GitHubIssue | None = None
    check_run: _GitHubCheck | None = None
    check_suite: _GitHubCheck | None = None
    workflow_run: _GitHubCheck | None = None


class _LinearUser(BaseModel):
    email: str = ""


class _LinearData(BaseModel):
    user: _LinearUser | None = None


class _LinearDelivery(BaseModel):
    actor: _LinearUser | None = None
    data: _LinearData | None = None


class EventLog:
    @staticmethod
    def dropped(source: str, event_type: str, delivery_id: str = "", action: str = "") -> bool:
        """Whether ``DROPPED_EVENTS`` drops the event, by its type or its type and action,
        with a log line when it does."""
        names = {f"{source}:{event_type}"}
        if action:
            names.add(f"{source}:{event_type}.{action}")
        if names.isdisjoint(DROPPED_EVENTS):
            return False
        logger.info(
            "Dropping event of a dropped event type",
            extra={
                "webhook_source": source,
                "webhook_event_type": event_type,
                "webhook_action": action,
                "webhook_delivery": delivery_id,
            },
        )
        return True

    @staticmethod
    def _action(request: Request, body: bytes) -> str:
        payload = EventLog._decode(request, body)
        action = payload.get("action") if isinstance(payload, dict) else None
        return action if isinstance(action, str) else ""

    @classmethod
    async def record(
        cls,
        request: Request,
        body: bytes,
        source: WebhookSource,
        *,
        event_type: str = "",
        delivery_id: str = "",
        refs: EventRefs | None = None,
        visibility: EventVisibility = "public",
        visible_to_user_id: UUID | None = None,
        once: bool = False,
    ) -> bool:
        """Log, then wake subscribed threads.

        Never raises; False asks the sender to retry storage or unfinished matching.
        Dropped events count as handled.
        """
        if cls.dropped(source, event_type, delivery_id, cls._action(request, body)):
            return True
        if source == "slack":
            from openswe.slack.channels import SlackChannel

            channel_id = refs.slack_channel_id if refs else ""
            try:
                channel = await SlackChannel.load(channel_id)
            except Exception:
                logger.warning("Checking event log Slack channel failed", exc_info=True)
                return True
            if channel is None:
                return False
            if not channel.details.publishes_events:
                return True
        payload = cls._decode(request, body)
        action = payload.get("action") if isinstance(payload, dict) else None
        if event_type and isinstance(action, str) and action:
            event_type = f"{event_type}.{action}"
        return await cls.append(
            source,
            payload,
            endpoint=request.url.path,
            event_type=event_type,
            delivery_id=delivery_id,
            refs=refs,
            visibility=visibility,
            visible_to_user_id=visible_to_user_id,
            once=once,
        )

    @classmethod
    async def append(
        cls,
        source: WebhookSource,
        payload: JsonValue,
        *,
        endpoint: str = "",
        event_type: str,
        delivery_id: str,
        refs: EventRefs | None = None,
        visibility: EventVisibility = "public",
        visible_to_user_id: UUID | None = None,
        once: bool = False,
    ) -> bool:
        """Store one event and wake subscribed threads; ``record`` for a webhook request.

        Never raises. False means storage or retryable matching failed.
        """
        from openswe.webhooks.event_subscriptions import EventSubscription  # noqa: PLC0415

        try:
            await cls.ensure_partitions()
        except Exception:  # noqa: BLE001
            logger.warning("Rotating event log partitions failed", exc_info=True)
        try:
            async with transaction() as conn:
                row = None
                if once:
                    await conn.execute(
                        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                        {"key": f"event_log:{source}:{delivery_id}"},
                    )
                    row = (
                        (
                            await conn.execute(
                                text(
                                    "SELECT * FROM event_log WHERE source = :source "
                                    "AND delivery_id = :delivery_id "
                                    "AND received_at >= statement_timestamp() - CAST(:ttl AS interval) "
                                    "ORDER BY received_at DESC LIMIT 1"
                                ),
                                {
                                    "source": source,
                                    "delivery_id": delivery_id,
                                    "ttl": _DELIVERY_WINDOW,
                                },
                            )
                        )
                        .mappings()
                        .first()
                    )
                inserted = row is None
                if inserted:
                    result = await conn.execute(
                        _INSERT,
                        {
                            "source": source,
                            "endpoint": endpoint,
                            "event_type": event_type,
                            "delivery_id": delivery_id,
                            "payload": json.dumps(payload),
                            "visibility": visibility,
                            "visible_to_user_id": visible_to_user_id,
                            **(refs or EventRefs()).model_dump(),
                        },
                    )
                    row = result.mappings().one()
        except Exception:  # noqa: BLE001
            logger.warning(
                "Recording an event in the event log failed",
                extra={"webhook_source": source, "webhook_endpoint": endpoint},
                exc_info=True,
            )
            return False
        from openswe.analytics.posthog import record_webhook

        event = LoggedEvent.model_validate({"payload": payload, **row})
        if inserted:
            task = asyncio.create_task(record_webhook(event))
            _POSTHOG_TASKS.add(task)
            task.add_done_callback(_POSTHOG_TASKS.discard)
        if not once:
            await EventSubscription.deliver(event)
            return True
        completion_key = f"{source}:{delivery_id}:{event.received_at.isoformat()}"
        try:
            if await event_claims.held("event_log_matched", completion_key):
                return True
            if not await EventSubscription.deliver(event):
                return False
            await event_claims.claim("event_log_matched", completion_key, ttl=_DELIVERY_WINDOW)
        except Exception:  # noqa: BLE001
            logger.warning(
                "Recording event matching completion failed",
                extra={"webhook_source": source, "event_delivery_id": delivery_id},
                exc_info=True,
            )
            return False
        return True

    @classmethod
    async def record_once(
        cls,
        request: Request,
        body: bytes,
        source: WebhookSource,
        *,
        event_type: str,
        delivery_id: str,
        refs: EventRefs | None = None,
        visibility: EventVisibility = "public",
        visible_to_user_id: UUID | None = None,
    ) -> bool:
        """Store once in 24 hours, replaying unfinished matches when the sender retries."""
        return await cls.record(
            request,
            body,
            source,
            event_type=event_type,
            delivery_id=delivery_id,
            refs=refs,
            visibility=visibility,
            visible_to_user_id=visible_to_user_id,
            once=True,
        )

    @classmethod
    async def kinds(
        cls,
        since: datetime,
        *,
        source: WebhookSource | None = None,
        event_type: str = "",
        admin: bool = False,
        viewer_id: UUID | None = None,
        repository_id: UUID | None = None,
    ) -> list[EventKind]:
        """Every distinct source and event type received since ``since``.

        ``event_type`` narrows to that type and its ``.<action>`` variants. With
        ``source``, an exact match also gets the newest payload's shape: keys and value
        types, never values. ``ADMIN_ONLY_SOURCES`` are left out unless ``admin``.
        """
        await cls.ensure_partitions()
        params = {
            "viewer_id": viewer_id,
            "repository_id": repository_id,
            "admin": admin,
            "since": since,
            "source": source,
            "event_type": event_type,
            "hidden_sources": [] if admin else [*sorted(ADMIN_ONLY_SOURCES), "workspace"],
        }
        async with transaction() as conn:
            rows = await conn.execute(_EVENT_KINDS, params)
            kinds = [EventKind.model_validate(dict(row)) for row in rows.mappings()]
            if source is None or not any(kind.event_type == event_type for kind in kinds):
                return kinds
            payload = await conn.scalar(_LATEST_PAYLOAD, params)
        return [
            kind.model_copy(update={"payload_shape": cls.shape(payload)})
            if kind.event_type == event_type
            else kind
            for kind in kinds
        ]

    @classmethod
    async def on_pull_requests(
        cls,
        pull_request_ids: list[UUID],
        *,
        viewer_id: UUID,
        since: datetime,
        per_pull_request: int,
        limit: int,
    ) -> list[LoggedEvent]:
        """What people did on these pull requests since ``since`` that ``viewer_id`` may see,
        newest first and at most ``per_pull_request`` each, leaving out their own activity."""
        if not pull_request_ids:
            return []
        await cls.ensure_partitions()
        params = {
            "pull_request_ids": [str(id_) for id_ in pull_request_ids],
            "viewer_id": viewer_id,
            "admin": False,
            "since": since,
            "per_pull_request": per_pull_request,
            "limit": limit,
        }
        async with transaction() as conn:
            rows = await conn.execute(_PULL_REQUEST_EVENTS, params)
            return [LoggedEvent.model_validate(dict(row)) for row in rows.mappings()]

    @classmethod
    async def review_requests(
        cls, login: str, *, viewer_id: UUID, since: datetime, limit: int
    ) -> list[LoggedEvent]:
        """Reviews requested from GitHub user ``login`` since ``since``, newest first."""
        await cls.ensure_partitions()
        params = {
            "login": login,
            "viewer_id": viewer_id,
            "admin": False,
            "since": since,
            "limit": limit,
        }
        async with transaction() as conn:
            rows = await conn.execute(_REVIEW_REQUESTS, params)
            return [LoggedEvent.model_validate(dict(row)) for row in rows.mappings()]

    @classmethod
    async def search(cls, query: EventLogQuery) -> EventLogPage:
        """Rows of every visibility matching ``query``, newest first, for installation admins."""
        await cls.ensure_partitions()
        filters = query.model_dump(exclude={"start_time", "end_time", "limit", "cursor"})
        params: dict[str, object] = {
            **filters,
            "start_time": query.start_time,
            "end_time": query.end_time,
        }
        prefix = filters.pop("event_type_prefix")
        clauses = [
            f"e.{column} = :{column}"
            for column, value in filters.items()
            if value is not None and value != ""
        ]
        if query.source == "robin":
            clauses.remove("e.source = :source")
            clauses.append("e.source IN ('robin', 'workspace')")
        if prefix:
            params["event_type_prefix"] = prefix
            clauses.append(
                "(e.event_type = :event_type_prefix"
                " OR starts_with(e.event_type, :event_type_prefix || '.'))"
            )
        if query.cursor:
            cursor_at, _, cursor_ctid = query.cursor.partition("|")
            params["cursor_at"] = datetime.fromisoformat(cursor_at)
            params["cursor_ctid"] = cursor_ctid
            clauses.append(
                "(e.received_at, e.ctid) < (:cursor_at, CAST(CAST(:cursor_ctid AS text) AS tid))"
            )
        sql = text(
            f"""
            SELECT e.ctid::text AS row_ctid, e.source, e.event_type, e.delivery_id, e.received_at, e.user_id,
                e.repository_id, e.pull_request_id, e.payload, e.visibility,
                e.visible_to_user_id, u.display_name AS user_name,
                r.full_name AS repository_name,
                pr.owner || '/' || pr.repo || '#' || pr.number AS pull_request_name,
                pr.title AS pull_request_title
            FROM {_TABLE} e
            LEFT JOIN users u ON u.id = e.user_id
            LEFT JOIN repository r ON r.id = e.repository_id
            LEFT JOIN pull_request pr ON pr.id = e.pull_request_id
            WHERE e.received_at >= :start_time AND e.received_at <= :end_time{"".join(f" AND {c}" for c in clauses)}
            ORDER BY e.received_at DESC, e.ctid DESC
            LIMIT {query.limit + 1}
            """
        )
        async with transaction() as conn:
            rows = (await conn.execute(sql, params)).mappings().all()
        items = [SearchedEvent.model_validate(dict(row)) for row in rows[: query.limit]]
        if len(rows) <= query.limit:
            return EventLogPage(items=items, cursor=None)
        last = rows[query.limit - 1]
        return EventLogPage(
            items=items, cursor=f"{last['received_at'].isoformat()}|{last['row_ctid']}"
        )

    @classmethod
    async def users(cls, query: str) -> list[EventUser]:
        """Up to 20 people whose name, login or email contains ``query``."""
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        async with transaction() as conn:
            rows = await conn.execute(_USER_SEARCH, {"pattern": f"%{escaped}%"})
            return [EventUser.model_validate(dict(row)) for row in rows.mappings()]

    @classmethod
    def shape(cls, value: JsonValue, depth: int = 0) -> JsonValue:
        """``value`` with every leaf replaced by its JSON type name."""
        if isinstance(value, dict):
            if depth >= _SHAPE_DEPTH:
                return "object"
            return {key: cls.shape(item, depth + 1) for key, item in value.items()}
        if isinstance(value, list):
            return [cls.shape(value[0], depth + 1)] if value else []
        if isinstance(value, bool):
            return "boolean"
        if isinstance(value, (int, float)):
            return "number"
        if value is None:
            return "null"
        return "string"

    @classmethod
    async def ensure_partitions(cls) -> None:
        """Rotate at most once an hour per process; call before every read or write."""
        global _ROTATED_AT
        if cls._rotated_recently():
            return
        async with _ROTATION_LOCK:
            if cls._rotated_recently():
                return
            await cls.rotate_partitions()
            _ROTATED_AT = time.monotonic()

    @staticmethod
    def _rotated_recently() -> bool:
        return _ROTATED_AT is not None and time.monotonic() - _ROTATED_AT < _ROTATE_INTERVAL_SECONDS

    @classmethod
    async def rotate_partitions(cls, today: date | None = None) -> None:
        """Create today's and tomorrow's partitions and drop those older than the window."""
        today = today or datetime.now(UTC).date()
        oldest = today - timedelta(days=RETAINED_DAYS - 1)
        async with transaction() as conn:
            await conn.execute(text(f"SELECT pg_advisory_xact_lock(hashtext('{_TABLE}'))"))
            for day in (today, today + timedelta(days=1)):
                await conn.execute(
                    text(
                        f"CREATE TABLE IF NOT EXISTS {cls._partition(day)} PARTITION OF {_TABLE} "
                        f"FOR VALUES FROM ('{day.isoformat()} 00:00+00') "
                        f"TO ('{(day + timedelta(days=1)).isoformat()} 00:00+00')"
                    )
                )
            partitions = await conn.execute(
                text(
                    "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
                    f"WHERE i.inhparent = '{_TABLE}'::regclass"
                )
            )
            for name in partitions.scalars().all():
                if date.fromisoformat(name.removeprefix(f"{_TABLE}_")) < oldest:
                    await conn.execute(text(f"DROP TABLE {name}"))

    @staticmethod
    def _partition(day: date) -> str:
        return f"{_TABLE}_{day.strftime('%Y%m%d')}"

    @staticmethod
    def _decode(request: Request, body: bytes) -> JsonValue:
        decoded = body.decode("utf-8", errors="replace")
        if request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded"):
            return {key: values[-1] for key, values in parse_qs(decoded).items()}
        try:
            return json.loads(decoded)
        except json.JSONDecodeError:
            return decoded
