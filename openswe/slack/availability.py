import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Final, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field

from openswe.prompts import prompt
from openswe.slack.client import get_slack_user_info
from openswe.users import User
from openswe.utils.jev import JEV

logger = logging.getLogger(__name__)

_WORK_DAYS = frozenset(range(5))


@dataclass(frozen=True, slots=True)
class WorkHours:
    """Weekday local hours, from ``start`` up to but not including ``end`` (24 is midnight)."""

    start: int
    end: int

    def contain(self, local: datetime) -> bool:
        return local.weekday() in _WORK_DAYS and self.start <= local.hour < self.end

    def start_on(self, day: date, zone: ZoneInfo) -> datetime:
        return datetime.combine(day, time(self.start), tzinfo=zone)


WORK_HOURS: Final = WorkHours(9, 18)


class SlackProfile(BaseModel):
    model_config = ConfigDict(extra="ignore")

    display_name: str = ""
    real_name: str = ""
    status_text: str = ""
    status_emoji: str = ""
    status_expiration: int = 0


class SlackUserInfo(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = ""
    real_name: str = ""
    tz: str = ""
    profile: SlackProfile = Field(default_factory=SlackProfile)

    @property
    def display_name(self) -> str:
        return (
            self.profile.display_name.strip()
            or self.profile.real_name.strip()
            or self.real_name.strip()
            or self.name.strip()
        )

    async def out_of_office(self, now: datetime) -> bool | None:
        names = (self.profile.display_name, self.profile.real_name, self.real_name, self.name)
        if any(re.search(r"\booo\b", name, re.I) for name in names):
            return True
        status = self.profile
        if status.status_expiration and status.status_expiration <= now.timestamp():
            return False
        if not status.status_text.strip() and not status.status_emoji.strip():
            return False
        choice = await JEV.choose_one(
            status.model_dump_json(include={"status_text", "status_emoji"}),
            question="out_of_office",
            instructions=prompt("slack/availability-instructions", now=now.isoformat()),
            criteria={
                "out_of_office": prompt("slack/availability-away"),
                "not_out_of_office": prompt("slack/availability-present"),
            },
        )
        return None if choice is None else choice == "out_of_office"


@dataclass(frozen=True, slots=True)
class ReviewerAvailability:
    """Slack out-of-office status and Mon–Fri working hours in the person's timezone."""

    zone: ZoneInfo | None
    out_of_office: bool | None = False
    hours: WorkHours = WORK_HOURS

    @property
    def zone_name(self) -> str:
        return self.zone.key if self.zone is not None else ""

    def on_shift(self, now: datetime) -> bool:
        if self.zone is None:
            return True
        return self.hours.contain(now.astimezone(self.zone))

    def next_start(self, now: datetime) -> datetime:
        """``now`` while on shift, otherwise when the next work day starts."""
        if self.zone is None or self.on_shift(now):
            return now
        local = now.astimezone(self.zone)
        for offset in range(8):
            day = local.date() + timedelta(days=offset)
            start = self.hours.start_on(day, self.zone)
            if day.weekday() in _WORK_DAYS and start > local:
                return start.astimezone(UTC)
        raise AssertionError("a work day starts within a week")

    @classmethod
    async def for_user(
        cls, user: User, *, on_shift_at: datetime | None = None, hours: WorkHours = WORK_HOURS
    ) -> Self:
        if not user.slack_user_id:
            return cls(None, hours=hours)
        info = await get_slack_user_info(user.slack_user_id)
        if info is None:
            return cls(None, None, hours)
        profile = SlackUserInfo.model_validate(info)
        zone = None
        if profile.tz:
            try:
                zone = ZoneInfo(profile.tz)
            except ZoneInfoNotFoundError, ValueError:
                logger.warning(
                    "Unknown Slack timezone; treating the person as always on shift",
                    extra={"slack_user_id": user.slack_user_id, "slack_timezone": profile.tz},
                )
        availability = cls(zone, hours=hours)
        if on_shift_at is not None and not availability.on_shift(on_shift_at):
            return cls(zone, None, hours)
        return cls(zone, await profile.out_of_office(on_shift_at or datetime.now(UTC)), hours)
