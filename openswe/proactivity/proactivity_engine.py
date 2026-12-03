"""Who Robin may be proactive for, and the automation an accepted suggestion creates.

What Robin already suggested, and how the person answered, is in their check-in thread,
which every check-in reads before suggesting anything again.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Self
from uuid import UUID

from openswe.analytics.capture import fail_soft
from openswe.analytics.posthog import ProactivityAnalytics
from openswe.notifications.service import AppNotification
from openswe.prompts import prompt
from openswe.schedules import store as schedules
from openswe.threads.read_state import THREAD_READ_STATES
from openswe.threads.store import THREADS
from openswe.threads.summary import DASHBOARD_SOURCE, thread_is_owner, thread_source
from openswe.users import User
from openswe.utils.dashboard_links import dashboard_thread_url

logger = logging.getLogger(__name__)

SUBJECT_CHARS = 60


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

    @classmethod
    @fail_soft
    async def record_view(cls, user_id: UUID, thread_id: str, check_in_id: str) -> None:
        if (user := await User.get(user_id)) is not None:
            await cls.record_engagement(
                user, thread_id, "Proactive Check-in Viewed", check_in_id=check_in_id
            )

    @classmethod
    @fail_soft
    async def record_engagement(
        cls,
        user: User,
        thread_id: str,
        event: Literal["Proactive Check-in Viewed", "Proactive Check-in Replied"],
        *,
        check_in_id: str | None = None,
    ) -> None:
        current = await cls.for_user(user).current_check_in(thread_id)
        if current is not None and check_in_id in (None, current):
            await ProactivityAnalytics.record(user.id, event, check_in_id=current)

    async def current_check_in(self, thread_id: str) -> str | None:
        """The latest check-in's id, when ``thread_id`` is the person's own private check-in thread."""
        preferences = self.user.typed_preferences
        if not (
            preferences.experimental_proactivity
            and preferences.proactive_thread_id == thread_id
            and preferences.proactive_checked_at
        ):
            return None
        thread = await THREADS.get(thread_id)
        if thread is None or not (
            thread.metadata.get("visibility") == "private"
            and thread_source(thread.metadata) == DASHBOARD_SOURCE
            and thread_is_owner(thread.metadata, self.login)
        ):
            return None
        return ProactivityAnalytics.check_in_id(self.user.id, preferences.proactive_checked_at)

    async def answered(
        self,
        thread_id: str,
        *,
        position: int,
        kind: Literal["automation", "one_off"],
        answer: Literal["accepted", "declined"],
    ) -> None:
        """Record the person's answer to a numbered suggestion from their latest check-in."""
        check_in_id = await self.current_check_in(thread_id)
        if check_in_id is None:
            raise OfferRefused("this is only available in your own check-in thread")
        await ProactivityAnalytics.record(
            self.user.id,
            "Proactive Offer Accepted" if answer == "accepted" else "Proactive Offer Declined",
            check_in_id=check_in_id,
            offer_position=position,
            offer_kind=kind,
        )

    async def surface(self, thread_id: str, check_in_id: str, headline: str = "") -> None:
        """Bring a check-in that has suggestions to the person: unread, on top and notified.

        A check-in with nothing for them stays quiet, so this waits for its first suggestion."""
        if self.user.typed_preferences.proactive_thread_id != thread_id:
            return
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        # A system run leaves the thread's activity time alone; the check-in should surface it.
        await THREADS.update(thread_id, {"updated_at_ms": now_ms})
        # Only a run the person asked for marks its reply unread, and no one asked for this one.
        await THREAD_READ_STATES.set(
            self.login, thread_id, viewed=False, run_id=None, viewed_at_ms=now_ms
        )
        url = dashboard_thread_url(thread_id)
        if url is None:
            return
        # The headline counts what changed before the run looked; its suggestions may be about
        # something else, so the two are stated separately.
        body = (
            f"New since your last check-in: {headline}. Robin has suggestions for you."
            if headline
            else "Robin has suggestions from what changed in your work."
        )
        await AppNotification.send(
            self.user,
            key=f"proactive-check-in:{check_in_id}",
            title="Robin checked in",
            body=body,
            url=url,
            fallback_text=f"{body} <{url}|Open>",
        )

    async def accepted(
        self, *, subject: str, details: str, triggers: list[schedules.TriggerConfig]
    ) -> dict[str, object]:
        """Create the automation the person agreed to."""
        subject = subject_of(subject)
        if not subject or not details.strip():
            raise OfferRefused("an automation needs a subject and the task it does")
        if not triggers:
            raise OfferRefused("an automation needs at least one trigger")
        name = automation_name(subject)
        if await self._has(subject):
            raise OfferRefused(f"they already have {name}")
        return await schedules.create_agent_schedule(
            self.login,
            schedules.ScheduleCreateBody(
                prompt=prompt("proactivity/automation", subject=subject, details=details.strip()),
                triggers=triggers,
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
