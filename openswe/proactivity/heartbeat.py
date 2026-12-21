"""Robin's proactive heartbeat: keep track of a person's work and offer help where it moved.

Once an hour, the tick job queues one staggered per-person job for every opted-in person across the
hour so heartbeats do not all land at ``:00``. A beat outside 5am to midnight on a weekday in their
Slack timezone, or while Slack says they are out of office, does nothing. Without a Slack timezone,
only UTC weekdays are eligible.
Otherwise it starts a run in the person's hidden heartbeat thread that goes through their work
streams in their user memory and updates them, searches their data sources (starting from what
Robin recorded since the last beat, ``CheckInSignals``) for where Robin can help, and suggests
that help in the thread about it; it never acts without the person saying yes.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import ClassVar, Final, Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from openswe.database import postgres
from openswe.dispatch import dispatch_agent_run, follow_up_configurable
from openswe.input_messages import InputMessageContext, SystemIdentity
from openswe.jobs import queue
from openswe.jobs.queue import Job
from openswe.notifications.service import AppNotification
from openswe.proactivity.proactivity_engine import ProactivityEngine, check_in_id
from openswe.proactivity.signals import CheckInSignals
from openswe.prompts import prompt
from openswe.slack.availability import ReviewerAvailability, WorkHours
from openswe.threads.identity import ThreadIdentity
from openswe.threads.index import IndexedThread, ThreadSearch
from openswe.threads.runs import start_dashboard_thread
from openswe.threads.store import THREADS
from openswe.threads.summary import (
    thread_is_owner,
    thread_is_private,
    thread_is_unlisted,
    thread_source,
)
from openswe.users import User, UserPreferences, UserPreferencesPatch

logger = logging.getLogger(__name__)

LOOKBACK: Final = timedelta(days=7)
# How far back the first beat looks.
FIRST_CHECK_IN_SINCE: Final = timedelta(days=1)
CHECK_IN_THREAD_TITLE: Final = "Robin heartbeat"
CHECK_IN_HOURS: Final = WorkHours(5, 24)
_MAX_THREADS: Final = 20
_SEARCH_PAGE: Final = 50
_SEARCH_SCAN_CAP: Final = 500
# Offset from the top of the hour and span across which opted-in people are spread.
_STAGGER_LEAD: Final = timedelta(minutes=1)
_STAGGER_WINDOW: Final = timedelta(minutes=55)
_SYSTEM: Final[SystemIdentity] = {
    "id": "system:proactive-heartbeat",
    "display_name": "Robin heartbeat",
    "platform": "open-swe",
}

# How a beat ended for one person.
type BeatOutcome = Literal["started", "checking_in", "busy", "away"]


@dataclass(frozen=True)
class ProactiveHeartbeat:
    JOB: ClassVar[str] = "proactive_heartbeat"
    PERSON_JOB: ClassVar[str] = "proactive_heartbeat_person"
    MANUAL_JOB: ClassVar[str] = "proactive_heartbeat_manual"
    SCHEDULE: ClassVar[str] = "0 * * * *"

    engine: ProactivityEngine
    now: datetime
    manual: bool = False

    @staticmethod
    def _stagger_offset(index: int, total: int) -> timedelta:
        """Place person ``index`` of ``total`` evenly across the hour, off ``:00``."""
        return _STAGGER_LEAD + (_STAGGER_WINDOW * index) / total

    @classmethod
    async def run(cls, job: Job) -> None:
        """Queue staggered per-person beats for every person opted into proactivity."""
        logger.info("Proactive heartbeat tick started", extra={"job_id": str(job.id)})
        async with postgres.session() as session:
            user_ids = list(
                await session.scalars(
                    select(User.id)
                    .where(User.preferences.contains({"experimental_proactivity": True}))
                    .order_by(User.id)
                )
            )
        now = datetime.now(UTC)
        hour = now.strftime("%Y%m%d%H")
        total = len(user_ids)
        if user_ids:
            async with postgres.transaction() as conn:
                for index, user_id in enumerate(user_ids):
                    await queue.schedule(
                        cls.PERSON_JOB,
                        {"user_id": str(user_id)},
                        due_at=now + cls._stagger_offset(index, total),
                        key=f"{cls.PERSON_JOB}:{user_id}:{hour}",
                        replace=False,
                        conn=conn,
                    )
        logger.info(
            "Proactive heartbeat tick finished",
            extra={"job_id": str(job.id), "opted_in_count": total},
        )

    @classmethod
    async def run_scheduled(cls, job: Job) -> None:
        """Beat once for one person at their staggered slot in the hour."""
        await cls._run_person(UUID(str(job.payload["user_id"])), datetime.now(UTC), manual=False)

    @classmethod
    async def trigger(cls, user: User, *, conn: AsyncConnection | None = None) -> None:
        """Queue one beat for this person; triggers while one is queued or running join it."""
        await queue.schedule(
            cls.MANUAL_JOB,
            {"user_id": str(user.id)},
            key=f"{cls.MANUAL_JOB}:{user.id}",
            by=user.id,
            replace=False,
            conn=conn,
        )

    @classmethod
    async def turned_on(
        cls,
        user: User,
        *,
        was_on: bool,
        preferences: UserPreferences,
        conn: AsyncConnection | None = None,
    ) -> None:
        """Beat right away for someone who just turned Proactive Robin on.

        Otherwise their first beat waits for the next hourly one in their check-in hours."""
        if preferences.experimental_proactivity and not was_on:
            await cls.trigger(user, conn=conn)

    @classmethod
    async def run_for(cls, job: Job) -> None:
        """Beat once for the one person who asked for it from their settings."""
        await cls._run_person(UUID(str(job.payload["user_id"])), datetime.now(UTC), manual=True)

    @classmethod
    async def _run_person(cls, user_id: UUID, now: datetime, *, manual: bool) -> None:
        try:
            user = await User.get(user_id)
            if user is not None and user.typed_preferences.experimental_proactivity:
                await cls(ProactivityEngine.for_user(user), now, manual=manual).beat()
        except Exception:
            logger.exception(
                "Proactive heartbeat failed",
                extra={
                    "user_id": str(user_id),
                    "manual": manual,
                    "check_in_id": check_in_id(user_id, now.isoformat()),
                },
            )
            if manual:
                raise

    async def beat(self) -> BeatOutcome:
        """Look over this person's work while they work."""
        counts: dict[str, int] = {}
        if self.manual or await self._at_work():
            outcome, counts = await self._check_in_unless_busy()
        else:
            outcome = "away"
        logger.info(
            "Proactive heartbeat finished",
            extra={
                "user_id": str(self.engine.user.id),
                "outcome": outcome,
                "manual": self.manual,
                "check_in_id": check_in_id(self.engine.user.id, self.now.isoformat()),
                **counts,
            },
        )
        return outcome

    async def _at_work(self) -> bool:
        """Use local check-in hours, or UTC weekdays when the timezone is unknown."""
        availability = await ReviewerAvailability.for_user(
            self.engine.user, on_shift_at=self.now, hours=CHECK_IN_HOURS
        )
        if availability.out_of_office is True:
            return False
        if availability.zone is None:
            return self.now.astimezone(UTC).weekday() < 5
        return availability.on_shift(self.now)

    async def _check_in_unless_busy(self) -> tuple[BeatOutcome, dict[str, int]]:
        """How the beat ended, and the signals it gathered."""
        thread = await self.engine.own_thread(
            self.engine.user.typed_preferences.proactive_thread_id, unlisted=True
        )
        threads = await self._recent_threads()
        signals = await CheckInSignals.gather(self.engine.user, threads, self._since())
        if thread is not None and self.engine.busy(thread):
            outcome: BeatOutcome = "busy"
        else:
            outcome = await self._check_in(
                prompt(
                    "proactivity/heartbeat",
                    now=self.now.isoformat(timespec="minutes"),
                    since=signals.since.isoformat(timespec="minutes"),
                    signals=signals,
                    threads=[
                        {
                            "id": recent.thread_id,
                            "title": str(recent.metadata.get("title") or "Untitled thread")
                            .replace("<", "")
                            .replace(">", ""),
                            "updated": recent.updated_at.date().isoformat(),
                            "resolved": recent.metadata.get("resolved") is True,
                            "active": recent.updated_at >= signals.since,
                        }
                        for recent in threads
                    ],
                ),
                thread,
            )
        return outcome, signals.counts()

    def _since(self) -> datetime:
        """When the last check-in started, or ``FIRST_CHECK_IN_SINCE`` ago for the first."""
        checked_at = self.engine.user.typed_preferences.proactive_checked_at
        if checked_at:
            try:
                return datetime.fromisoformat(checked_at)
            except ValueError:
                logger.warning("Unreadable proactive_checked_at", extra={"value": checked_at})
        return self.now - FIRST_CHECK_IN_SINCE

    async def _check_in(self, check_in: str, thread: IndexedThread | None) -> BeatOutcome:
        """Start the beat's run in the hidden heartbeat thread, which the person never sees."""
        context: InputMessageContext = {
            "sender_id": _SYSTEM["id"],
            "surface": "automation",
            "kind": "system",
        }
        checked_at = self.now.isoformat()
        await AppNotification.resolve(self.engine.user.id, key_prefix="proactive-offer:")
        check_in_run = {"proactive_check_in": True}
        metadata = {"proactive_check_in_id": check_in_id(self.engine.user.id, checked_at)}
        if thread is not None:
            await dispatch_agent_run(
                thread.thread_id,
                check_in,
                {**follow_up_configurable(thread.metadata, thread.thread_id), **check_in_run},
                source=thread_source(thread.metadata),
                thread_title=None,
                context=context,
                systems=[_SYSTEM],
                metadata={"proactive_review": "checking_in", **metadata},
                multitask_strategy="enqueue",
                on_behalf_of=self.engine.user.id,
            )
            outcome: BeatOutcome = "checking_in"
            patch = UserPreferencesPatch(proactive_checked_at=checked_at)
        else:
            thread_id = await start_dashboard_thread(
                self.engine.login,
                self.engine.user.email or None,
                title=CHECK_IN_THREAD_TITLE,
                prompt=check_in,
                repos=[],
                visibility="private",
                unlisted=True,
                context=context,
                systems=[_SYSTEM],
                run_metadata={"proactive_review": "started", **metadata},
                run_configurable=check_in_run,
                on_behalf_of=self.engine.user.id,
                # It reads their user memory and data sources, so its runs act as them.
                acts_as_person=True,
            )
            outcome = "started"
            patch = UserPreferencesPatch(
                proactive_thread_id=thread_id, proactive_checked_at=checked_at
            )
        await self.engine.user.merge_preferences(patch)
        return outcome

    async def _recent_threads(self) -> list[IndexedThread]:
        """The person's own threads active within ``LOOKBACK``, newest activity first."""
        login, threads = self.engine.login, dict[str, IndexedThread]()
        check_in_thread_id = self.engine.user.typed_preferences.proactive_thread_id
        searches = await ThreadIdentity(login).participant_search_filters(
            self.engine.user.email or None
        )
        for metadata in searches:
            # Exclusions can't be expressed as a metadata filter, so page until enough pass.
            found = 0
            for offset in range(0, _SEARCH_SCAN_CAP, _SEARCH_PAGE):
                page = await THREADS.search(
                    ThreadSearch(
                        metadata=metadata,
                        sort_by="updated_at",
                        activity_order=True,
                        limit=_SEARCH_PAGE,
                        offset=offset,
                    )
                )
                for thread in page:
                    meta = thread.metadata
                    if (
                        thread.updated_at < self.now - LOOKBACK
                        or thread_is_unlisted(meta)
                        or meta.get("admin_thread") is True
                        or thread_source(meta) == "schedule"
                        or meta.get("thread_category") == "automation"
                        or (thread_is_private(meta) and not thread_is_owner(meta, login))
                        or thread.thread_id == check_in_thread_id
                    ):
                        continue
                    threads.setdefault(thread.thread_id, thread)
                    found += 1
                if (
                    len(page) < _SEARCH_PAGE
                    or found >= _MAX_THREADS
                    or page[-1].updated_at < self.now - LOOKBACK
                ):
                    break
        ordered = sorted(threads.values(), key=lambda thread: thread.updated_at, reverse=True)
        return ordered[:_MAX_THREADS]
