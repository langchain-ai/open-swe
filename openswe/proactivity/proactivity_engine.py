"""Which automations Robin may offer a person, and the automation an accepted offer creates.

A playbook may be offered until the person has an automation of it, known by its prompt
rather than its name, and not again within ``OFFER_COOLDOWN`` of the last time it was
offered. A playbook with a subject, such as the topic a watch follows, counts each subject
apart: one per subject, not per person.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Self

from openswe.proactivity.playbooks import Playbook
from openswe.schedules import store as schedules
from openswe.threads.index import IndexedThread
from openswe.users import User, UserPreferencesPatch

logger = logging.getLogger(__name__)

OFFER_COOLDOWN = timedelta(days=14)


class OfferRefused(Exception):
    """The engine does not allow this offer."""


@dataclass(frozen=True)
class ProactiveCandidate:
    playbook: Playbook
    # What the engine found in the person's threads; empty when only their content can show it.
    evidence: str
    # What this person's automations and recent offers of this playbook already cover.
    covered: tuple[str, ...] = ()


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

    async def candidates(
        self, threads: list[IndexedThread], now: datetime
    ) -> list[ProactiveCandidate]:
        """Playbooks with evidence that still have something new to offer this person."""
        automations = await self._automation_prompts()
        recent = [
            key
            for key, at in self.user.typed_preferences.proactive_offered_at.items()
            if now - datetime.fromisoformat(at) < OFFER_COOLDOWN
        ]
        candidates: list[ProactiveCandidate] = []
        for playbook in await Playbook.catalog():
            covered = playbook.covered(automations, recent)
            if not playbook.subject and covered:
                continue
            evidence = playbook.evidence_in(threads, now)
            if evidence is not None:
                candidates.append(ProactiveCandidate(playbook, evidence, covered))
        return candidates

    async def offered(self, playbook: Playbook, subject: str, now: datetime) -> None:
        offered_at = {
            **self.user.typed_preferences.proactive_offered_at,
            playbook.offer_key(subject): now.isoformat(),
        }
        await self.user.merge_preferences(UserPreferencesPatch(proactive_offered_at=offered_at))

    async def accepted(
        self,
        playbook_id: str,
        *,
        subject: str,
        details: str,
        cron: str | None = None,
        timezone: str = "UTC",
    ) -> dict[str, object]:
        """Create the playbook's automation for this person."""
        playbook = await Playbook.named(playbook_id)
        if playbook is None:
            raise OfferRefused(f"no playbook named {playbook_id}")
        if playbook.subject and not playbook.subject_of(subject):
            raise OfferRefused(f"{playbook.id} needs a subject: {playbook.subject}")
        name = playbook.automation_name(subject)
        if not playbook.admits(subject, playbook.covered(await self._automation_prompts(), [])):
            raise OfferRefused(f"an existing automation already covers {name}")
        return await schedules.create_agent_schedule(
            self.login,
            schedules.ScheduleCreateBody(
                prompt=playbook.automation_prompt(playbook.subject_of(subject), details),
                triggers=[schedules.ScheduleTrigger(cron=cron or playbook.cron, timezone=timezone)],
                name=name,
            ),
            email=self.user.email or None,
        )

    async def _automation_prompts(self) -> list[str]:
        try:
            automations = await schedules.list_agent_schedules(self.login)
        except Exception:
            logger.warning("Could not list automations for proactivity", exc_info=True)
            return []
        return [
            str(automation["prompt"])
            for automation in automations
            if automation.get("system") is not True and automation.get("prompt")
        ]
