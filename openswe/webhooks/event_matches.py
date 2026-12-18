"""Events owed to a thread, until a run of it says it holds them.

A matched event is written here before any run is started for it, and it counts
as delivered only once a run of the thread received it: a run it started, once
that run begins, or a running one, once the model call it read the event for goes
ahead (``received``). LangGraph's own run queue is never trusted with it: an
``interrupt`` run cancels every queued run on the thread, so whichever run comes
next delivers what is still owed in its requester scope, oldest first.
"""

import logging
from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from typing import Literal, Self
from uuid import UUID, uuid7

from fastapi import HTTPException
from pydantic import BaseModel, JsonValue, ValidationError
from sqlalchemy import Select, Text, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from openswe.database import postgres
from openswe.database.orm import NOW, Base
from openswe.dispatch import create_durable_run, dispatch_client
from openswe.input_messages import (
    EVENT_MESSAGE_PREFIX,
    RunMessage,
    Surface,
    SystemIdentity,
    build_input_messages,
)
from openswe.run_config import RunConfig
from openswe.threads.wake_budget import MONITOR_WAKES
from openswe.webhooks.event_log import (
    ADMIN_ONLY_SOURCES,
    RETAINED_DAYS,
    EventVisibility,
    WebhookSource,
)

logger = logging.getLogger(__name__)

type MultitaskStrategy = Literal["enqueue", "interrupt"]
# ``sandbox`` is output a monitor the thread started in its sandbox emitted; ``handoff``
# reports how a run of another thread this one sent work to ended (``RoutedWork``).
type EventSource = WebhookSource | Literal["sandbox", "subscription_timeout", "handoff"]

_SYSTEM: SystemIdentity = {
    "id": "system:event-subscription",
    "display_name": "Event listener",
    "platform": "open-swe",
}
_MONITOR_SYSTEM: SystemIdentity = {
    "id": "system:monitor",
    "display_name": "Monitor",
    "platform": "open-swe",
}
_RETAINED = timedelta(days=RETAINED_DAYS)
EVENT_MATCH_KIND = "event_match"
_MAX_ATTEMPTS = 3


class _Thread(BaseModel):
    status: str = ""


class EventAudience(BaseModel):
    repository: str | None
    visibility: EventVisibility
    visible_to_user_id: UUID | None
    slack_channel_id: str | None = None

    async def allows(self, cfg: RunConfig) -> bool:
        from openswe.threads.identity import ThreadIdentity
        from openswe.tools.access import resolve_access
        from openswe.webhooks.event_subscriptions import EventSubscription

        await EventSubscription.require_access(cfg, self.repository)
        if self.slack_channel_id:
            from openswe.slack.channels import SlackChannel

            channel = await SlackChannel.load(self.slack_channel_id, use_cache=False)
            if channel is None or not channel.details.publishes_events:
                return False
        access = await resolve_access(cfg)
        if self.visibility == "admin":
            return access.admin_thread
        if self.visibility == "private":
            if not access.private or not access.owner:
                return False
            user = await ThreadIdentity(
                f"user:{cfg.user_id}" if cfg.user_id else cfg.github_login or ""
            ).user()
            return user is not None and user.id == self.visible_to_user_id
        return True


class EventMatch(Base):
    __tablename__ = "event_match"

    thread_id: Mapped[str]
    source: Mapped[EventSource] = mapped_column(Text)
    delivery_id: Mapped[str]
    content: Mapped[str]
    run_config: Mapped[dict[str, JsonValue]] = mapped_column(JSONB)
    subscription_id: Mapped[UUID | None] = mapped_column(default=None)
    id: Mapped[UUID] = mapped_column(primary_key=True, default_factory=uuid7)
    delivery_attempts: Mapped[int] = mapped_column(server_default="0", init=False)
    matched_at: Mapped[datetime | None] = mapped_column(server_default=NOW, init=False)
    delivered_at: Mapped[datetime | None] = mapped_column(default=None, init=False)

    async def record(self, session: AsyncSession) -> bool:
        """Save in ``session``; ``False`` when the thread already owes or holds this delivery."""
        cls = type(self)
        # PostgreSQL text columns reject NUL bytes, which sandbox monitor output can emit.
        self.content = self.content.replace("\x00", "")
        await session.execute(delete(cls).where(cls.matched_at < func.now() - _RETAINED))
        recorded = await session.scalar(
            insert(cls)
            .values(
                id=self.id,
                thread_id=self.thread_id,
                subscription_id=self.subscription_id,
                source=self.source,
                delivery_id=self.delivery_id,
                content=self.content,
                run_config=self.run_config,
            )
            .on_conflict_do_nothing(
                index_elements=["thread_id", "source", "delivery_id"],
                # A literal: once asyncpg reuses a generic plan, a bound "" no
                # longer matches the partial index's predicate.
                index_where=text("delivery_id <> ''"),
            )
            .returning(cls.id)
        )
        return recorded is not None

    @classmethod
    async def _pending(cls, thread_id: str) -> list[Self]:
        async with postgres.session() as session:
            rows = await session.scalars(cls.pending_select(thread_id))
            matches = list(rows)
        return matches

    @classmethod
    def pending_select(cls, thread_id: str) -> Select[Self]:
        """Matches no run has received yet, oldest first, readable or not."""
        return (
            select(cls)
            .where(
                cls.thread_id == thread_id,
                cls.matched_at >= func.now() - _RETAINED,
                cls.delivered_at.is_(None),
            )
            .order_by(cls.matched_at, cls.id)
        )

    @classmethod
    async def owed(cls, thread_id: str) -> list[Self]:
        """Readable matches no run has received yet, oldest first."""
        return await cls.readable_among(await cls._pending(thread_id))

    @classmethod
    async def readable_among(cls, matches: Sequence[Self]) -> list[Self]:
        """The ``matches`` their thread may read, in order."""
        return [match for match in matches if await match.readable()]

    async def readable(self) -> bool:
        from openswe.tools.access import resolve_access

        if self.source == "sandbox":
            return True
        cfg = RunConfig.from_config({"configurable": self.run_config})
        if cfg.thread_id != self.thread_id:
            return False
        if self.source in ("subscription_timeout", "handoff"):
            return True
        try:
            audience = EventAudience.model_validate(self.run_config.get("_event_audience"))
            if self.source in ADMIN_ONLY_SOURCES and not (await resolve_access(cfg)).admin_thread:
                return False
            return await audience.allows(cfg)
        except HTTPException, PermissionError, RuntimeError, ValidationError:
            logger.info("Event match access refused", extra={"event_match_id": str(self.id)})
            return False

    @property
    def background_requester_id(self) -> UUID | None:
        return RunConfig.from_config({"configurable": self.run_config}).background_requester_id

    @classmethod
    async def received(
        cls,
        thread_id: str,
        match_ids: Collection[UUID],
        *,
        background_requester_id: UUID | None = None,
    ) -> None:
        """A run of ``thread_id`` holds ``match_ids``: none is owed again."""
        if not match_ids:
            return
        async with postgres.session() as session:
            await session.execute(
                update(cls)
                .where(
                    cls.thread_id == thread_id,
                    cls.id.in_(list(match_ids)),
                    cls.run_config["background_requester_id"].as_string()
                    == (str(background_requester_id) if background_requester_id else None),
                    cls.delivered_at.is_(None),
                )
                .values(delivered_at=func.now())
            )

    @classmethod
    def messages(cls, matches: Sequence[Self]) -> list[RunMessage]:
        introduced: set[str] = set()
        messages: list[RunMessage] = []
        for match in matches:
            data: dict[str, str] = {"event_match": str(match.id)}
            system, surface = match.sender
            built = build_input_messages(
                match.content,
                {
                    "sender_id": system["id"],
                    "surface": surface,
                    "kind": "system",
                    "data": data,
                },
                systems=[system],
                injected_dynamic_context_hashes=introduced,
            )
            built[-1]["id"] = f"{EVENT_MESSAGE_PREFIX}{match.id}"
            messages.extend(built)
        return messages

    @property
    def sender(self) -> tuple[SystemIdentity, Surface]:
        if self.source == "sandbox":
            return _MONITOR_SYSTEM, "automation"
        if self.source in ("robin", "human_review", "reviewer", "subscription_timeout", "handoff"):
            return _SYSTEM, "automation"
        return _SYSTEM, self.source

    @classmethod
    async def deliver(
        cls,
        thread_id: str,
        strategy: MultitaskStrategy,
        *,
        interrupting: Collection[UUID | None] = (),
    ) -> bool:
        """Start a run carrying one requester scope; ``False`` when no scope can wake.

        Each run carries one requester scope's events, oldest first. ``enqueue``
        leaves a busy thread alone: its next model call takes what its scope is owed,
        and the completion webhook calls this again once it finishes. ``interrupt``
        starts only an ``interrupting`` scope, the one whose event asked to stop the
        current work; the rest wait for that run to finish. A scope whose run is
        refused, as when its requester lost access, does not hold up the others. A
        match that ``_MAX_ATTEMPTS`` runs failed to deliver no longer starts one, so a
        thread whose runs keep failing is not retried forever.
        Raises ``NotFoundError`` when the thread is gone.
        """
        readable = {match.id for match in await cls.owed(thread_id)}
        client = dispatch_client()
        async with postgres.transaction() as lock:
            await lock.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                {"key": f"{EVENT_MATCH_KIND}:{thread_id}"},
            )
            if strategy == "enqueue":
                thread = _Thread.model_validate(await client.threads.get(thread_id))
                if thread.status == "busy":
                    return False
            scopes: dict[UUID | None, list[Self]] = {}
            for match in await cls._pending(thread_id):
                if match.id in readable:
                    scopes.setdefault(match.background_requester_id, []).append(match)
            for scope, owed in scopes.items():
                if strategy == "interrupt" and interrupting and scope not in interrupting:
                    continue
                if await cls._start(thread_id, owed, strategy):
                    return True
        if strategy == "interrupt" and interrupting:
            # No interrupting scope could start, so nothing stops the current work.
            return await cls.deliver(thread_id, "enqueue")
        return False

    @classmethod
    async def _start(cls, thread_id: str, owed: list[Self], strategy: MultitaskStrategy) -> bool:
        """Start a run carrying ``owed``, one scope's events; ``False`` when it may not."""
        client = dispatch_client()
        if all(match.delivery_attempts >= _MAX_ATTEMPTS for match in owed):
            return False
        # Monitor output alone may start only so many runs between human
        # messages; past that it waits for a run a person starts.
        budget: tuple[str, int] | None = None
        if all(match.source == "sandbox" for match in owed):
            generation, count = await MONITOR_WAKES.used(client, thread_id)
            if count >= MONITOR_WAKES.limit:
                return False
            await MONITOR_WAKES.record(client, thread_id, generation, count + 1)
            budget = generation, count
        owed_ids = [match.id for match in owed]
        async with postgres.session() as session:
            await session.execute(
                update(cls)
                .where(cls.id.in_(owed_ids))
                .values(delivery_attempts=cls.delivery_attempts + 1)
            )
        latest = owed[-1]
        try:
            await create_durable_run(
                thread_id,
                "agent",
                input={"messages": cls.messages(owed)},
                config={"configurable": latest.run_config},
                metadata={
                    "kind": EVENT_MATCH_KIND,
                    "event_match_ids": [str(match_id) for match_id in owed_ids],
                    # What woke the thread, for splitting event-started runs on
                    # dashboards. A run can carry several events; this is the newest.
                    "event_source": latest.source,
                },
                source=latest.source,
                thread_title=None,
                client=client,
                multitask_strategy=strategy,
                if_not_exists="reject",
            )
        except (HTTPException, PermissionError) as exc:
            if isinstance(exc, HTTPException) and exc.status_code not in (401, 403):
                raise
            logger.info(
                "Event match run refused for its requester",
                extra={
                    "agent_thread_id": thread_id,
                    "background_requester_id": str(latest.background_requester_id),
                },
            )
            if budget is not None:
                await MONITOR_WAKES.record(client, thread_id, *budget)
            return False
        return True

    @classmethod
    async def forget(cls, thread_id: str) -> None:
        async with postgres.session() as session:
            await session.execute(delete(cls).where(cls.thread_id == thread_id))
