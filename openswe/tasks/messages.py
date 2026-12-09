"""Durable task messages, retained until a run of their recipient receives them."""

import logging
from collections.abc import Collection, Sequence
from datetime import UTC, datetime, timedelta
from typing import Literal, Self
from uuid import NAMESPACE_URL, UUID, uuid5, uuid7

from pydantic import BaseModel, JsonValue, ValidationError
from sqlalchemy import ColumnElement, ForeignKey, Select, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from openswe.database import postgres
from openswe.database.orm import NOW, Base
from openswe.dispatch import create_durable_run, dispatch_client
from openswe.input_messages import (
    EVENT_MESSAGE_PREFIX,
    RunMessage,
    SystemIdentity,
    build_input_messages,
)
from openswe.jobs import queue
from openswe.jobs.queue import Job
from openswe.tasks.presentation import TaskEventMetadata
from openswe.tasks.store import Task, TaskDelegation

logger = logging.getLogger(__name__)
TASK_MESSAGE_KIND = "task_message"
RETRY_JOB_KIND = "task_message_delivery"
_RETRY_DELAY = timedelta(seconds=30)
_RETAINED = timedelta(days=7)
_MAX_ATTEMPTS = 3
_SYSTEM: SystemIdentity = {
    "id": "system:event-subscription",
    "display_name": "Task coordination",
    "platform": "open-swe",
}


class _Thread(BaseModel):
    status: str = ""


class TaskMessage(Base):
    __tablename__ = "task_message"

    task_id: Mapped[UUID] = mapped_column(ForeignKey("task.id", ondelete="CASCADE"))
    thread_id: Mapped[str]
    delivery_id: Mapped[str]
    content: Mapped[str]
    run_config: Mapped[dict[str, JsonValue]] = mapped_column(JSONB)
    task_event: Mapped[dict[str, JsonValue] | None] = mapped_column(JSONB, default=None)
    id: Mapped[UUID] = mapped_column(primary_key=True, default_factory=uuid7)
    delivery_attempts: Mapped[int] = mapped_column(server_default="0", init=False)
    matched_at: Mapped[datetime | None] = mapped_column(server_default=NOW, init=False)
    delivered_at: Mapped[datetime | None] = mapped_column(default=None, init=False)

    async def record(self, session: AsyncSession) -> bool:
        cls = type(self)
        self.id = uuid5(
            NAMESPACE_URL, f"task-message:{self.task_id}:{self.thread_id}:{self.delivery_id}"
        )
        await session.execute(delete(cls).where(cls.delivered_at < func.now() - _RETAINED))
        recorded = await session.scalar(
            insert(cls)
            .values(
                id=self.id,
                task_id=self.task_id,
                thread_id=self.thread_id,
                delivery_id=self.delivery_id,
                content=self.content,
                run_config=self.run_config,
                task_event=self.task_event,
            )
            .on_conflict_do_nothing(index_elements=["thread_id", "delivery_id"])
            .returning(cls.id)
        )
        return recorded is not None

    @classmethod
    async def owed(cls, thread_id: str) -> list[Self]:
        """Messages no run of the thread has received yet, oldest first.

        Read before each model call, so it leaves pruning delivered messages to ``record``.
        """
        async with postgres.session() as session:
            return list(await session.scalars(cls.owed_select(thread_id)))

    @classmethod
    def owed_select(cls, thread_id: str) -> Select[Self]:
        """The query ``owed`` runs, for a caller reading it alongside others."""
        return (
            select(cls)
            .where(cls.thread_id == thread_id, cls.delivered_at.is_(None))
            .order_by(cls.matched_at, cls.id)
        )

    @classmethod
    async def received(cls, thread_id: str, message_ids: Collection[UUID]) -> None:
        """A run of ``thread_id`` holds ``message_ids``: none is owed again."""
        if not message_ids:
            return
        async with postgres.session() as session:
            await session.execute(
                update(cls)
                .where(
                    cls.thread_id == thread_id,
                    cls.id.in_(list(message_ids)),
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
            if match.task_event is not None:
                try:
                    data["task_event"] = TaskEventMetadata.model_validate(
                        match.task_event
                    ).model_dump_json()
                except ValidationError:
                    logger.warning(
                        "Delivering a task message without unreadable display metadata",
                        exc_info=True,
                        extra={"message_id": str(match.id), "agent_thread_id": match.thread_id},
                    )
            built = build_input_messages(
                match.content,
                {
                    "sender_id": _SYSTEM["id"],
                    "surface": "automation",
                    "kind": "system",
                    "data": data,
                },
                systems=[_SYSTEM],
                injected_dynamic_context_hashes=introduced,
            )
            built[-1]["id"] = f"{EVENT_MESSAGE_PREFIX}{match.id}"
            messages.extend(built)
        return messages

    @classmethod
    async def deliver_to(cls, thread_id: str) -> None:
        try:
            await cls.deliver(thread_id, "enqueue")
        except Exception:
            logger.warning(
                "Could not deliver pending task messages",
                extra={"agent_thread_id": thread_id},
                exc_info=True,
            )

    @classmethod
    async def recorded(cls, thread_id: str, delivery_id: str) -> bool:
        async with postgres.session() as session:
            found = await session.scalar(
                select(cls.id)
                .where(cls.thread_id == thread_id, cls.delivery_id == delivery_id)
                .limit(1)
            )
        return found is not None

    @classmethod
    async def recorded_deliveries(
        cls, thread_id: str, delivery_ids: Collection[str], *, session: AsyncSession
    ) -> set[str]:
        if not delivery_ids:
            return set()
        return set(
            await session.scalars(
                select(cls.delivery_id).where(
                    cls.thread_id == thread_id, cls.delivery_id.in_(delivery_ids)
                )
            )
        )

    @classmethod
    async def _any_undelivered(cls, thread_id: str, *conditions: ColumnElement[bool]) -> bool:
        async with postgres.session() as session:
            found = await session.scalar(
                select(cls.id)
                .where(cls.thread_id == thread_id, cls.delivered_at.is_(None), *conditions)
                .limit(1)
            )
        return found is not None

    @classmethod
    async def awaiting_delivery(
        cls, thread_id: str, *, since: datetime | None, session: AsyncSession | None = None
    ) -> bool:
        """Whether a message has yet to reach a run of the thread.

        Only messages recorded after ``since`` count, when given. A message that ran out of
        delivery attempts awaits nothing.
        """
        recent = [] if since is None else [cls.matched_at >= since]
        async with postgres.session(session) as db:
            return (
                await db.scalar(
                    select(cls.id)
                    .where(
                        cls.thread_id == thread_id,
                        cls.delivered_at.is_(None),
                        cls.delivery_attempts < _MAX_ATTEMPTS,
                        *recent,
                    )
                    .limit(1)
                )
                is not None
            )

    @classmethod
    async def deliver(cls, thread_id: str, strategy: Literal["enqueue", "interrupt"]) -> bool:
        try:
            return await cls._deliver(thread_id, strategy)
        except Exception:
            try:
                await cls._schedule_retry(thread_id, strategy)
            except Exception:
                logger.exception(
                    "Could not schedule task message delivery retry",
                    extra={"agent_thread_id": thread_id},
                )
            raise

    @classmethod
    async def _schedule_retry(
        cls, thread_id: str, strategy: Literal["enqueue", "interrupt"]
    ) -> None:
        owed = await cls.owed(thread_id)
        task = await Task.of_thread(thread_id)
        if not any(message.delivery_attempts < _MAX_ATTEMPTS for message in owed) or task is None:
            return
        await queue.schedule(
            RETRY_JOB_KIND,
            {
                "thread_id": thread_id,
                "strategy": strategy,
                "message_ids": [str(message.id) for message in owed],
            },
            key=f"{RETRY_JOB_KIND}:{thread_id}:{owed[-1].id}",
            due_at=datetime.now(UTC) + _RETRY_DELAY,
            metadata={
                "kind": RETRY_JOB_KIND,
                "thread_id": thread_id,
            },
            replace=False,
        )

    @classmethod
    async def retry(cls, job: Job) -> None:
        thread_id = job.payload["thread_id"]
        strategy = job.payload["strategy"]
        message_ids = job.payload["message_ids"]
        if (
            not isinstance(thread_id, str)
            or not isinstance(strategy, str)
            or strategy not in ("enqueue", "interrupt")
            or not isinstance(message_ids, list)
        ):
            raise ValueError("Invalid task message delivery job")
        ids = [UUID(message_id) for message_id in message_ids if isinstance(message_id, str)]
        if len(ids) != len(message_ids):
            raise ValueError("Invalid task message ids")
        try:
            await cls._deliver(thread_id, strategy, message_ids=ids)
        except Exception:
            if job.attempts + 1 >= queue.MAX_ATTEMPTS:
                async with postgres.session() as session:
                    await session.execute(
                        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                        {"key": f"event_match:{thread_id}"},
                    )
                    await session.execute(
                        update(cls)
                        .where(
                            cls.thread_id == thread_id,
                            cls.id.in_(ids),
                            cls.delivered_at.is_(None),
                            cls.delivery_attempts < _MAX_ATTEMPTS,
                        )
                        .values(delivery_attempts=_MAX_ATTEMPTS)
                    )
            raise

    @classmethod
    async def _deliver(
        cls,
        thread_id: str,
        strategy: Literal["enqueue", "interrupt"],
        *,
        message_ids: Collection[UUID] | None = None,
    ) -> bool:
        if not await cls._any_undelivered(thread_id):
            return False
        client = dispatch_client()
        async with postgres.transaction() as lock:
            await lock.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                {"key": f"event_match:{thread_id}"},
            )
            delegation = await TaskDelegation.get(thread_id)
            if delegation is not None and delegation.cancelled:
                return False
            if strategy == "enqueue":
                thread = _Thread.model_validate(await client.threads.get(thread_id))
                if thread.status == "busy":
                    return False
            owed = [
                message
                for message in await cls.owed(thread_id)
                if message_ids is None or message.id in message_ids
            ]
            if all(message.delivery_attempts >= _MAX_ATTEMPTS for message in owed):
                return False
            owed_ids = [message.id for message in owed]
            async with postgres.session() as session:
                await session.execute(
                    update(cls)
                    .where(cls.id.in_(owed_ids))
                    .values(delivery_attempts=cls.delivery_attempts + 1)
                )
            latest = owed[-1]
            await create_durable_run(
                thread_id,
                "agent",
                input={"messages": cls.messages(owed)},
                config={"configurable": latest.run_config},
                metadata={
                    "kind": TASK_MESSAGE_KIND,
                    "event_match_ids": [str(message_id) for message_id in owed_ids],
                },
                source="task",
                thread_title=None,
                client=client,
                multitask_strategy=strategy,
                if_not_exists="reject",
            )
            return True

    @classmethod
    async def withdraw(cls, thread_id: str, *, sender_thread_id: str) -> None:
        """Discard what one sender still owes the thread."""
        async with postgres.session() as session:
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                {"key": f"event_match:{thread_id}"},
            )
            await session.execute(
                delete(cls).where(
                    cls.thread_id == thread_id,
                    cls.delivered_at.is_(None),
                    func.jsonb_extract_path_text(cls.task_event, "sender_thread_id")
                    == sender_thread_id,
                )
            )

    @classmethod
    async def pending_threads(
        cls, thread_ids: Sequence[str], *, session: AsyncSession | None = None
    ) -> set[str]:
        if not thread_ids:
            return set()
        async with postgres.session(session) as session:
            return set(
                await session.scalars(
                    select(cls.thread_id).where(
                        cls.thread_id.in_(thread_ids),
                        cls.delivered_at.is_(None),
                        cls.delivery_attempts < _MAX_ATTEMPTS,
                    )
                )
            )

    @classmethod
    async def forget(cls, thread_id: str) -> None:
        async with postgres.session() as session:
            await session.execute(delete(cls).where(cls.thread_id == thread_id))
        await queue.cancel_matching({"kind": RETRY_JOB_KIND, "thread_id": thread_id})
