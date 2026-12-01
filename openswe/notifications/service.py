"""Durable app-first notifications with acknowledged delivery and Slack fallback."""

import logging
from datetime import UTC, datetime, timedelta
from typing import Self
from uuid import UUID, uuid7

from pydantic import BaseModel, computed_field
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from openswe.database import postgres
from openswe.jobs import queue
from openswe.notifications.models import Notification
from openswe.slack.dm import DmOrigin, post_dm
from openswe.slack.http import SlackRequestError
from openswe.ui_invalidations.topics import Topic
from openswe.users import User
from openswe.utils.dashboard_links import dashboard_base_url

logger = logging.getLogger(__name__)
JOB_KIND = "notification-fallback"
FALLBACK_DELAY = timedelta(seconds=60)
DESKTOP_FALLBACK_DELAY = timedelta(hours=8)
DESKTOP_RECENT = timedelta(days=7)
_PERMANENT_SLACK_ERRORS = frozenset(
    {"user_not_found", "account_inactive", "cannot_dm_bot", "user_disabled", "channel_not_found"}
)


class AppNotification(BaseModel):
    id: UUID
    title: str
    body: str
    url: str

    @computed_field
    @property
    def path(self) -> str | None:
        """The in-app route for ``url``; ``None`` when it points outside the dashboard."""
        base = dashboard_base_url()
        if not base or not self.url.startswith(f"{base}/"):
            return None
        return self.url.removeprefix(base)

    @classmethod
    async def send(
        cls,
        recipient: User,
        *,
        key: str,
        title: str,
        body: str,
        url: str,
        fallback_text: str,
        origin: DmOrigin | None = None,
        by: UUID | None = None,
        urgent: bool = False,
    ) -> None:
        """Queue ``title`` for ``recipient``, once per ``key``; Slack gets it if the app doesn't.

        A recent desktop user waits hours for the Slack copy, unless ``urgent``: the app
        can't show it, as when the notice is that they've been signed out.
        """
        async with postgres.session() as session:
            await session.execute(
                insert(Notification)
                .values(
                    id=uuid7(),
                    recipient_id=recipient.id,
                    dedupe_key=key,
                    title=title,
                    body=body,
                    url=url,
                    fallback_text=fallback_text,
                    origin=origin.model_dump(mode="json") if origin else None,
                    created_by=by,
                    updated_by=by,
                )
                .on_conflict_do_nothing(
                    index_elements=[Notification.recipient_id, Notification.dedupe_key]
                )
            )
            await Topic.NOTIFICATIONS.invalidate(session, key=str(recipient.id))
        await queue.schedule(
            JOB_KIND,
            {"recipient_id": str(recipient.id), "key": key},
            due_at=datetime.now(UTC)
            + (
                DESKTOP_FALLBACK_DELAY
                if not urgent and recipient.used_desktop_within(DESKTOP_RECENT)
                else FALLBACK_DELAY
            ),
            key=f"{JOB_KIND}:{recipient.id}:{key}",
            by=by,
            replace=False,
        )

    @classmethod
    async def pending(cls, recipient: UUID, *, session: AsyncSession | None = None) -> list[Self]:
        async with postgres.session(session) as session:
            rows = await session.scalars(
                select(Notification)
                .where(
                    Notification.recipient_id == recipient,
                    Notification.delivered_at.is_(None),
                    Notification.fallback_sent_at.is_(None),
                    Notification.resolved_at.is_(None),
                )
                .order_by(Notification.created_at)
                .limit(50)
            )
            return [cls.model_validate(row, from_attributes=True) for row in rows]

    @classmethod
    async def acknowledge(
        cls, recipient: UUID, notification_id: UUID, *, session: AsyncSession | None = None
    ) -> bool:
        async with postgres.session(session) as session:
            acknowledged_id = await session.scalar(
                update(Notification)
                .where(
                    Notification.id == notification_id,
                    Notification.recipient_id == recipient,
                    Notification.fallback_sent_at.is_(None),
                    Notification.resolved_at.is_(None),
                )
                .values(
                    delivered_at=func.clock_timestamp(),
                    updated_at=func.clock_timestamp(),
                    updated_by=recipient,
                )
                .returning(Notification.id)
            )
            if acknowledged_id is not None:
                await Topic.NOTIFICATIONS.invalidate(session, key=str(recipient))
            return acknowledged_id is not None

    @classmethod
    async def resolve(cls, recipient: UUID, *, key_prefix: str) -> None:
        """Retire obsolete notices without recording delivery or forgetting deduplication."""
        async with postgres.session() as session:
            await session.execute(
                update(Notification)
                .where(
                    Notification.recipient_id == recipient,
                    Notification.dedupe_key.startswith(key_prefix, autoescape=True),
                    Notification.resolved_at.is_(None),
                )
                .values(
                    resolved_at=func.clock_timestamp(),
                    updated_at=func.clock_timestamp(),
                    updated_by=recipient,
                )
            )
            await Topic.NOTIFICATIONS.invalidate(session, key=str(recipient))

    @classmethod
    async def deliver_fallback(cls, recipient_id: UUID, key: str) -> None:
        """DM the recipient on Slack unless the app already confirmed delivery."""
        async with postgres.session() as session:
            row = await session.scalar(
                select(Notification).where(
                    Notification.recipient_id == recipient_id,
                    Notification.dedupe_key == key,
                    Notification.delivered_at.is_(None),
                    Notification.fallback_sent_at.is_(None),
                    Notification.resolved_at.is_(None),
                )
            )
        if row is None:
            return
        recipient = await User.get(recipient_id)
        if recipient is None or not recipient.slack_user_id:
            logger.info(
                "Notification has no Slack fallback", extra={"notification_id": str(row.id)}
            )
            return
        origin = DmOrigin.model_validate(row.origin) if row.origin else None
        try:
            await post_dm(recipient.slack_user_id, row.fallback_text, origin=origin)
        except SlackRequestError as exc:
            if exc.code not in _PERMANENT_SLACK_ERRORS:
                raise
            logger.warning(
                "Notification fallback cannot be delivered",
                extra={"notification_id": str(row.id), "slack_error": exc.code},
            )
            return
        async with postgres.session() as session:
            await session.execute(
                update(Notification)
                .where(Notification.id == row.id)
                .values(
                    fallback_sent_at=func.clock_timestamp(),
                    updated_at=func.clock_timestamp(),
                    updated_by=None,
                )
            )
            await Topic.NOTIFICATIONS.invalidate(session, key=str(recipient_id))
