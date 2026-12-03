"""Robin's proactive check-in: gather what changed around a person and suggest what to do.

Once an hour, one job beats for every opted-in person. A beat
outside their working hours in their Slack timezone, or while Slack says they are out of
office, does nothing. Without a Slack timezone, only UTC weekdays are eligible.
Otherwise it gathers signals
Robin already recorded since the last check-in (``CheckInSignals``). When something
changed, or a day has passed since the last check-in, it starts a run in the person's
private check-in thread with those signals. That run looks further with its own
tools and suggests what Robin could do; it never acts without the person saying yes.
Earlier check-ins and the person's answers stay in that thread, so the run sees what it
already suggested.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import ClassVar, Final, Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from openswe.analytics.posthog import ProactivityAnalytics
from openswe.database import postgres
from openswe.dispatch import dispatch_agent_run, follow_up_configurable
from openswe.input_messages import InputMessageContext, SystemIdentity
from openswe.jobs import queue
from openswe.jobs.queue import Job
from openswe.proactivity.proactivity_engine import ProactivityEngine
from openswe.proactivity.signals import CheckInSignals
from openswe.prompts import prompt
from openswe.slack.availability import ReviewerAvailability
from openswe.threads.index import IndexedThread, ThreadSearch
from openswe.threads.runs import start_dashboard_thread
from openswe.threads.store import THREADS
from openswe.threads.summary import (
    DASHBOARD_SOURCE,
    thread_is_owner,
    thread_is_private,
    thread_is_unlisted,
    thread_source,
)
from openswe.users import User, UserPreferences, UserPreferencesPatch
from openswe.utils.thread_participants import participant_search_filters

logger = logging.getLogger(__name__)

LOOKBACK: Final = timedelta(days=7)
# A check-in runs at least this often, even when no signal changed, to look further.
FULL_CHECK_IN_AFTER: Final = timedelta(hours=20)
# How far back the first check-in looks.
FIRST_CHECK_IN_SINCE: Final = timedelta(days=1)
CHECK_IN_THREAD_TITLE: Final = "Robin check-ins"
_MAX_THREADS: Final = 20
_SEARCH_PAGE: Final = 50
_SEARCH_SCAN_CAP: Final = 500
_SYSTEM: Final[SystemIdentity] = {
    "id": "system:proactive-heartbeat",
    "display_name": "Robin check-in",
    "platform": "open-swe",
}

# How a beat ended for one person.
type BeatOutcome = Literal["started", "checking_in", "nothing_changed", "busy", "away"]


@dataclass(frozen=True)
class ProactiveHeartbeat:
    JOB: ClassVar[str] = "proactive_heartbeat"
    MANUAL_JOB: ClassVar[str] = "proactive_heartbeat_manual"
    SCHEDULE: ClassVar[str] = "0 * * * *"

    engine: ProactivityEngine
    now: datetime
    manual: bool = False

    @classmethod
    async def run(cls, job: Job) -> None:
        """Beat once for every person who opted into proactivity."""
        logger.info("Proactive heartbeat tick started", extra={"job_id": str(job.id)})
        async with postgres.session() as session:
            user_ids = list(
                await session.scalars(
                    select(User.id).where(
                        User.preferences.contains({"experimental_proactivity": True})
                    )
                )
            )
        now = datetime.now(UTC)
        for user_id in user_ids:
            await cls._run_person(user_id, now, manual=False)
        logger.info(
            "Proactive heartbeat tick finished",
            extra={"job_id": str(job.id), "opted_in_count": len(user_ids)},
        )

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
        """Check in right away with someone who just turned Proactive Robin on.

        Otherwise their first check-in waits for the next hourly beat in their working day."""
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
                    "check_in_id": ProactivityAnalytics.check_in_id(user_id, now.isoformat()),
                },
            )
            await cls._record_beat(user_id, now, manual=manual, outcome="failed")
            if manual:
                raise

    @staticmethod
    async def _record_beat(
        user_id: UUID,
        now: datetime,
        *,
        manual: bool,
        outcome: BeatOutcome | Literal["failed"],
        **counts: int,
    ) -> None:
        at = now.isoformat()
        await ProactivityAnalytics.record(
            user_id,
            "Proactive Beat",
            check_in_id=ProactivityAnalytics.check_in_id(user_id, at),
            timestamp=at,
            outcome=outcome,
            source="manual" if manual else "scheduled",
            **counts,
        )

    async def beat(self) -> BeatOutcome:
        """Check in with this person when something changed, or a day went by, while they work."""
        counts: dict[str, int] = {}
        if self.manual or await self._at_work():
            outcome, counts = await self._check_in_if_due()
        else:
            outcome = "away"
        logger.info(
            "Proactive heartbeat finished",
            extra={
                "user_id": str(self.engine.user.id),
                "outcome": outcome,
                "manual": self.manual,
                "check_in_id": ProactivityAnalytics.check_in_id(
                    self.engine.user.id, self.now.isoformat()
                ),
                **counts,
            },
        )
        await self._record_beat(
            self.engine.user.id, self.now, manual=self.manual, outcome=outcome, **counts
        )
        return outcome

    async def _at_work(self) -> bool:
        """Use local working hours, or UTC weekdays when the timezone is unknown."""
        availability = await ReviewerAvailability.for_user(self.engine.user, on_shift_at=self.now)
        if availability.out_of_office is True:
            return False
        if availability.zone is None:
            return self.now.astimezone(UTC).weekday() < 5
        return availability.on_shift(self.now)

    async def _check_in_if_due(self) -> tuple[BeatOutcome, dict[str, int]]:
        """How the beat ended, and the signals it gathered."""
        thread = await self._check_in_thread()
        threads = await self._recent_threads()
        signals = await CheckInSignals.gather(self.engine.user, threads, self._since())
        if thread is not None and self._busy(thread):
            outcome: BeatOutcome = "busy"
        elif not (signals.changed or self.manual or self._due_for_full_check_in()):
            outcome = "nothing_changed"
        else:
            outcome = await self._check_in(
                prompt(
                    "proactivity/check-in",
                    now=self.now.isoformat(timespec="minutes"),
                    since=signals.since.isoformat(timespec="minutes"),
                    first=thread is None,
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
                signals.headline(),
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

    def _due_for_full_check_in(self) -> bool:
        return self.now - self._since() >= FULL_CHECK_IN_AFTER

    async def _check_in(
        self, check_in: str, thread: IndexedThread | None, headline: str
    ) -> BeatOutcome:
        """Start the check-in run; it surfaces the thread only once it records a suggestion."""
        context: InputMessageContext = {
            "sender_id": _SYSTEM["id"],
            "surface": "automation",
            "kind": "system",
        }
        checked_at = self.now.isoformat()
        check_in_run = {"proactive_check_in": True}
        check_in_id = ProactivityAnalytics.check_in_id(self.engine.user.id, checked_at)
        metadata = {"proactive_check_in_id": check_in_id, "proactive_check_in_headline": headline}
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
                context=context,
                systems=[_SYSTEM],
                run_metadata={"proactive_review": "started", **metadata},
                run_configurable=check_in_run,
            )
            outcome = "started"
            patch = UserPreferencesPatch(
                proactive_thread_id=thread_id, proactive_checked_at=checked_at
            )
        await self.engine.user.merge_preferences(patch)
        return outcome

    async def _check_in_thread(self) -> IndexedThread | None:
        """The person's check-in thread, while it is still their own private dashboard thread."""
        thread_id = self.engine.user.typed_preferences.proactive_thread_id
        thread = await THREADS.get(thread_id) if thread_id else None
        if thread is None:
            return None
        meta = thread.metadata
        if (
            thread_source(meta) != DASHBOARD_SOURCE
            or not thread_is_private(meta)
            or not thread_is_owner(meta, self.engine.login)
            or thread_is_unlisted(meta)
        ):
            return None
        return await THREADS.with_current_run(thread)

    @staticmethod
    def _busy(thread: IndexedThread) -> bool:
        """A check-in or conversation is still going, or waits on the person; a failed run doesn't block."""
        return thread.status in {"busy", "interrupted"} or thread.metadata.get(
            "latest_run_status"
        ) in {
            "pending",
            "running",
        }

    async def _recent_threads(self) -> list[IndexedThread]:
        """The person's own threads active within ``LOOKBACK``, newest activity first."""
        login, threads = self.engine.login, dict[str, IndexedThread]()
        check_in_thread_id = self.engine.user.typed_preferences.proactive_thread_id
        for metadata in participant_search_filters(login, self.engine.user.email or None):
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
