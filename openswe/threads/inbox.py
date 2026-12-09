"""What is sent to a thread while its agent runs, read before each model call.

The notes Slack and background work leave for the thread wait on its message queue;
events the thread subscribed to and task messages wait as event matches and task
messages. A run reads all of them before each model call, so the agent sees them
without waiting for the run to end, and only they travel: the conversation stays with
the run. A person's own follow-ups never wait here: each is a queued run of its own,
which the live run takes into its conversation (MDA's steering).

Reading takes nothing, and asks the run for nothing but who it is and how its plan
reads the inbox (``InboxSpec``): the backend keeps what each thread is owed. All of it
stays owed until the run says the model call it read it for goes ahead (``receive``),
or names it received on its next read, so a run that ends first leaves it for the next.
A run started to carry events receives them as it is prepared.
"""

import logging
from collections.abc import Collection
from dataclasses import dataclass, field
from uuid import UUID

from runtime_api.catalog import InboxSpec
from sqlalchemy import false, select
from sqlalchemy.orm import aliased

from openswe.database import postgres
from openswe.input_messages import RunMessage
from openswe.message_queue import QueuedMessage
from openswe.tasks.messages import TaskMessage
from openswe.webhooks.event_matches import EventMatch

logger = logging.getLogger(__name__)


@dataclass
class Taken:
    """What a run read from its thread's inbox."""

    messages: list[RunMessage] = field(default_factory=list)
    # The queue entries the queued ones among ``messages`` came from.
    queued: list[int] = field(default_factory=list)
    # The event matches and task messages among ``messages``.
    events: list[UUID] = field(default_factory=list)


class ThreadInbox:
    """One thread's inbox, read as each run's ``InboxSpec`` says."""

    def __init__(
        self,
        thread_id: str,
        *,
        background_requester_id: UUID | None = None,
        requester_id: UUID | None = None,
    ) -> None:
        self.thread_id = thread_id
        self._requester_scopes = {background_requester_id}
        if background_requester_id is None and requester_id is not None:
            self._requester_scopes.add(requester_id)

    async def read(self, spec: InboxSpec) -> Taken:
        """What this requester scope is owed, for the run's next model call."""
        try:
            messages, pending, queued = await self._rows(spec)
        except Exception:
            # What a read whose every part failed took: nothing, all still owed.
            logger.exception("Reading the inbox failed", extra={"agent_thread_id": self.thread_id})
            return Taken()
        matches = await self._event_matches(pending)
        taken = Taken()
        self._follow_ups(taken, queued)
        taken.messages[:0] = TaskMessage.messages(messages)
        taken.messages.extend(EventMatch.messages(matches))
        taken.events.extend(
            [*(message.id for message in messages), *(match.id for match in matches)]
        )
        return taken

    async def _rows(
        self, spec: InboxSpec
    ) -> tuple[list[TaskMessage], list[EventMatch], list[QueuedMessage]]:
        """The thread's owed task messages, pending event matches and queued messages.

        One statement, as the run's model call waits on each round trip: each part is a
        subquery, and ``FULL JOIN ... ON false`` returns each of its rows beside NULLs
        for the other parts.
        """
        queued_select = QueuedMessage.for_thread_select(self.thread_id)
        async with postgres.session() as session:
            if not spec.events:
                return [], [], list(await session.scalars(queued_select))
            task = aliased(
                TaskMessage, TaskMessage.owed_select(self.thread_id).order_by(None).subquery()
            )
            match = aliased(
                EventMatch, EventMatch.pending_select(self.thread_id).order_by(None).subquery()
            )
            queued = aliased(QueuedMessage, queued_select.order_by(None).subquery())
            rows = await session.execute(
                select(task, match, queued)
                .select_from(task)
                .join(match, false(), full=True)
                .join(queued, false(), full=True)
                # Each part's own order; the rows of the other parts sort last in it.
                .order_by(task.matched_at, task.id, match.matched_at, match.id, queued.seq)
            )
            messages: list[TaskMessage] = []
            pending: list[EventMatch] = []
            follow_ups: list[QueuedMessage] = []
            for message, event, follow_up in rows.tuples():
                if message is not None:
                    messages.append(message)
                if event is not None:
                    pending.append(event)
                if follow_up is not None:
                    follow_ups.append(follow_up)
        return messages, pending, follow_ups

    async def _event_matches(self, pending: list[EventMatch]) -> list[EventMatch]:
        """The ``pending`` matches this thread may read and this requester scope is owed."""
        try:
            return [
                match
                for match in await EventMatch.readable_among(pending)
                if match.background_requester_id in self._requester_scopes
            ]
        except Exception:
            logger.warning(
                "Loading owed event matches failed",
                extra={"agent_thread_id": self.thread_id},
                exc_info=True,
            )
            return []

    def _follow_ups(self, taken: Taken, queued: list[QueuedMessage]) -> None:
        """The ``queued`` messages, oldest first, as their writers built them."""
        try:
            # A snapshot: what this call reads, whatever is queued meanwhile.
            for message in queued:
                if (delivered := message.delivered) is not None:
                    taken.messages.append(delivered)
            taken.queued = [message.seq for message in queued]
        except Exception:
            logger.exception(
                "Reading queued follow-ups failed", extra={"agent_thread_id": self.thread_id}
            )

    async def receive(self, queued: Collection[int] = (), events: Collection[UUID] = ()) -> None:
        """A run holds ``queued`` follow-ups and ``events``: none is owed again."""
        await QueuedMessage.remove(self.thread_id, queued)
        if events:
            await TaskMessage.received(self.thread_id, events)
            for requester_id in self._requester_scopes:
                await EventMatch.received(
                    self.thread_id, events, background_requester_id=requester_id
                )
