"""What Robin may offer a person, and the automation an accepted offer creates.

An offer is one recurring task, known by a short subject. It is not offered again within
``OFFER_COOLDOWN`` of the last time, nor once the person has an automation of that name.
One-off help with a thread cools down per thread, and a thread the heartbeat looked at and
passed on only for ``PASS_COOLDOWN``.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Self

from openswe.prompts import prompt
from openswe.schedules import store as schedules
from openswe.threads.index import IndexedThread
from openswe.users import User, UserPreferencesPatch

logger = logging.getLogger(__name__)

OFFER_COOLDOWN = timedelta(days=14)
PASS_COOLDOWN = timedelta(days=1)
# A thread needs to have been quiet this long before Robin offers to help finish it.
ONE_OFF_QUIET = timedelta(days=1)
SUBJECT_CHARS = 60
_EXISTING_CHARS = 300


class OfferRefused(Exception):
    """The engine does not allow this offer."""


def subject_of(subject: str) -> str:
    return " ".join(subject.split())[:SUBJECT_CHARS].strip()


def automation_name(subject: str) -> str:
    return f"Robin: {subject_of(subject)}"


@dataclass(frozen=True)
class ProactivityEngine:
    user: User
    login: str

    @classmethod
    async def for_login(cls, login: str) -> Self | None:
        """The engine for this person, once they opted into proactivity."""
        user = await User.for_login("github", login) if login else None
        if user is None or not user.typed_preferences.experimental_proactivity:
            return None
        return cls(user, login)

    @classmethod
    def for_user(cls, user: User) -> Self:
        return cls(user, user.github_login or f"user:{user.id}")

    @staticmethod
    def offer_key(subject: str) -> str:
        return f"automation:{subject_of(subject).casefold()}"

    @staticmethod
    def one_off_key(thread_id: str) -> str:
        return f"thread:{thread_id}"

    @staticmethod
    def pass_key(thread_id: str) -> str:
        return f"passed:thread:{thread_id}"

    def recent_offers(self, now: datetime) -> dict[str, str]:
        """The offers made to this person still within their cooldown, by offer key."""
        return {
            key: at
            for key, at in self.user.typed_preferences.proactive_offered_at.items()
            if now - datetime.fromisoformat(at)
            < (PASS_COOLDOWN if key.startswith("passed:") else OFFER_COOLDOWN)
        }

    def one_off_threads(self, threads: list[IndexedThread], now: datetime) -> list[IndexedThread]:
        """Unresolved threads gone quiet that Robin has not offered to help with lately."""
        recent = self.recent_offers(now)
        return [
            thread
            for thread in threads
            if thread.metadata.get("resolved") is not True
            and thread.updated_at <= now - ONE_OFF_QUIET
            and self.one_off_key(thread.thread_id) not in recent
            and self.pass_key(thread.thread_id) not in recent
        ]

    async def existing(self, now: datetime) -> list[str]:
        """What this person already has or was recently offered, for the heartbeat to skip."""
        automations = [
            " ".join(f"{automation.get('name') or ''}: {automation['prompt']}".split())[
                :_EXISTING_CHARS
            ]
            for automation in await self._automations()
        ]
        offers = [
            key.partition(":")[2]
            for key in self.recent_offers(now)
            if not key.startswith(("thread:", "passed:"))
        ]
        return automations + offers

    async def covers(self, subject: str, now: datetime) -> bool:
        """Whether this person has, or was recently offered, an automation of ``subject``."""
        return self.offer_key(subject) in self.recent_offers(now) or await self._has(subject)

    async def offered(self, now: datetime, *keys: str) -> None:
        """Record offers, dropping those whose cooldown has passed."""
        offered_at = {**self.recent_offers(now), **dict.fromkeys(keys, now.isoformat())}
        await self.user.merge_preferences(UserPreferencesPatch(proactive_offered_at=offered_at))
        # The patch replaces the whole map, so a second offer in the same beat must build on this one.
        self.user.preferences = {**self.user.preferences, "proactive_offered_at": offered_at}

    async def accepted(
        self, *, subject: str, details: str, cron: str, timezone: str
    ) -> dict[str, object]:
        """Create the automation the person agreed to."""
        subject = subject_of(subject)
        if not subject or not details.strip():
            raise OfferRefused("an automation needs a subject and the task it does")
        name = automation_name(subject)
        if await self._has(subject):
            raise OfferRefused(f"they already have {name}")
        return await schedules.create_agent_schedule(
            self.login,
            schedules.ScheduleCreateBody(
                prompt=prompt("proactivity/automation", subject=subject, details=details.strip()),
                triggers=[schedules.ScheduleTrigger(cron=cron, timezone=timezone)],
                name=name,
            ),
            email=self.user.email or None,
        )

    async def _has(self, subject: str) -> bool:
        name = automation_name(subject).casefold()
        return any(
            str(automation.get("name") or "").casefold() == name
            for automation in await self._automations()
        )

    async def _automations(self) -> list[dict[str, object]]:
        try:
            automations = await schedules.list_agent_schedules(self.login)
        except Exception:
            logger.warning("Could not list automations for proactivity", exc_info=True)
            return []
        return [
            automation
            for automation in automations
            if automation.get("system") is not True and automation.get("prompt")
        ]
