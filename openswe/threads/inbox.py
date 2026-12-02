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

import asyncio
import logging
from collections.abc import Collection
from dataclasses import dataclass, field
from uuid import UUID

from runtime_api.catalog import InboxSpec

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
        taken = Taken()
        # Each read takes a connection of its own.
        messages, matches, _ = await asyncio.gather(
            self._task_messages(spec),
            self._event_matches(spec),
            self._follow_ups(taken),
        )
        taken.messages[:0] = TaskMessage.messages(messages)
        taken.messages.extend(EventMatch.messages(matches))
        taken.events.extend(
            [*(message.id for message in messages), *(match.id for match in matches)]
        )
        return taken

    async def _task_messages(self, spec: InboxSpec) -> list[TaskMessage]:
        if not spec.events:
            return []
        try:
            return await TaskMessage.owed(self.thread_id)
        except Exception:
            logger.warning(
                "Loading owed task messages failed",
                extra={"agent_thread_id": self.thread_id},
                exc_info=True,
            )
            return []

    async def _event_matches(self, spec: InboxSpec) -> list[EventMatch]:
        if not spec.events:
            return []
        try:
            return [
                match
                for match in await EventMatch.owed(self.thread_id)
                if match.background_requester_id in self._requester_scopes
            ]
        except Exception:
            logger.warning(
                "Loading owed event matches failed",
                extra={"agent_thread_id": self.thread_id},
                exc_info=True,
            )
            return []

    async def _follow_ups(self, taken: Taken) -> None:
        try:
            await self._read_follow_ups(taken)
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

    async def _read_follow_ups(self, taken: Taken) -> None:
        """The messages queued for the thread, oldest first, as their writers built them."""
        # A snapshot: what this call reads, whatever is queued meanwhile.
        queued = await QueuedMessage.for_thread(self.thread_id)
        for message in queued:
            if (delivered := message.delivered) is not None:
                taken.messages.append(delivered)
        taken.queued = [message.seq for message in queued]
