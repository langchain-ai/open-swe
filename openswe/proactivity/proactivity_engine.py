"""Who Robin may be proactive for, and the automation an accepted suggestion creates.

What Robin already suggested, and how the person answered, is in their check-in thread,
which every check-in reads before suggesting anything again.
"""

import logging
from dataclasses import dataclass
from typing import Self

from openswe.prompts import prompt
from openswe.schedules import store as schedules
from openswe.users import User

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
