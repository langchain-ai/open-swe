"""The starter offers, one Markdown file each under ``resources/prompts/proactivity/playbooks``."""

import re
from collections.abc import Sequence
from datetime import datetime, timedelta
from importlib import resources
from typing import Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field

from openswe.prompts import prompt
from openswe.threads.index import IndexedThread

_DIRECTORY = "proactivity/playbooks"
_FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n(.*)\Z", re.DOTALL)

BUSY_DAY_THREADS = 4
STALLED_AFTER = timedelta(days=3)
SUBJECT_CHARS = 60
COVERAGE_CHARS = 300
_MARK = "\x00"

# What has to hold in the person's threads before the heartbeat may weigh the offer;
# ``threads`` leaves the whole judgment to the heartbeat's model.
type Evidence = Literal["threads", "busy_day", "stalled_threads"]


class Playbook(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    name: str
    evidence: Evidence
    signal: str
    offer: str
    never: str
    cron: str
    # What tells one of this playbook's automations from another; empty when a person has one.
    subject: str = ""
    # Robin drafts the automation's task for the person to confirm word for word.
    drafted: bool = False
    # The prompt every run of the automation it creates starts from.
    run_prompt: str = Field(min_length=1)

    def subject_of(self, subject: str) -> str:
        """The subject an offer of this playbook is about; empty when it takes none."""
        return " ".join(subject.split())[:SUBJECT_CHARS].strip() if self.subject else ""

    def automation_name(self, subject: str = "") -> str:
        subject = self.subject_of(subject)
        return f"Robin: {self.name} — {subject}" if subject else f"Robin: {self.name}"

    def offer_key(self, subject: str = "") -> str:
        subject = self.subject_of(subject)
        return f"{self.id}:{subject.casefold()}" if subject else self.id

    def automation_prompt(self, subject: str, details: str) -> str:
        """The prompt of the automation an accepted offer of this playbook creates."""
        return prompt(
            "proactivity/automation", run_prompt=self.run_prompt, subject=subject, details=details
        )

    def coverage(self, automation_prompt: str) -> tuple[str, str] | None:
        """The subject and description of an automation of this playbook; ``None`` for another's."""
        if automation_prompt.strip() == self.run_prompt:
            return "", ""
        head = self.automation_prompt("", _MARK).partition(_MARK)[0]
        if not automation_prompt.startswith(head):
            return None
        body = automation_prompt.removeprefix(head)
        label = self.automation_prompt(_MARK, "").removeprefix(head).partition(_MARK)[0]
        subject = ""
        if body.startswith(label):
            line, _, body = body.removeprefix(label).partition("\n")
            subject = self.subject_of(line)
        return subject, " ".join(body.split())[:COVERAGE_CHARS]

    def covered(
        self, automation_prompts: Sequence[str], offer_keys: Sequence[str]
    ) -> tuple[str, ...]:
        """The subjects and descriptions the person's automations and recent offers cover.

        A playbook without a subject is covered by any one of them, as ``("",)``.
        """
        found = [c for p in automation_prompts if (c := self.coverage(p)) is not None]
        if not self.subject:
            return ("",) if found or self.id in offer_keys else ()
        keyed = f"{self.id}:"
        return tuple(
            [entry for subject, description in found for entry in (subject, description) if entry]
            + [key.removeprefix(keyed) for key in offer_keys if key.startswith(keyed)]
        )

    def admits(self, subject: str, covered: Sequence[str]) -> bool:
        """Whether an offer about ``subject`` is new, given what is already ``covered``."""
        subject = self.subject_of(subject)
        if self.subject and not subject:
            return False
        return subject.casefold() not in {entry.casefold() for entry in covered}

    @classmethod
    async def catalog(cls) -> tuple[Self, ...]:
        root = resources.files("openswe.resources").joinpath("prompts", *_DIRECTORY.split("/"))
        names = sorted(
            entry.name.removesuffix(".md") for entry in root.iterdir() if entry.name.endswith(".md")
        )
        return tuple([await cls.load(name) for name in names])

    @classmethod
    async def load(cls, playbook_id: str) -> Self:
        match = _FRONTMATTER.match(prompt(f"{_DIRECTORY}/{playbook_id}") + "\n")
        if match is None:
            raise ValueError(f"playbook {playbook_id!r} has no frontmatter")
        front = yaml.safe_load(match.group(1))
        return cls.model_validate(
            {**front, "id": playbook_id, "run_prompt": match.group(2).strip()}
        )

    @classmethod
    async def named(cls, playbook_id: str) -> Self | None:
        return next((p for p in await cls.catalog() if p.id == playbook_id), None)

    def evidence_in(self, threads: Sequence[IndexedThread], now: datetime) -> str | None:
        """What backs this offer in the person's threads; ``None`` when nothing does."""
        match self.evidence:
            case "threads":
                return ""
            case "busy_day":
                active = sum(1 for t in threads if t.updated_at >= now - timedelta(days=1))
                if active < BUSY_DAY_THREADS:
                    return None
                return f"{active} threads active in the last day"
            case "stalled_threads":
                stalled = sum(
                    1
                    for thread in threads
                    if thread.metadata.get("resolved") is not True
                    and thread.updated_at <= now - STALLED_AFTER
                )
                if not stalled:
                    return None
                return f"{stalled} unresolved threads quiet for {STALLED_AFTER.days}+ days"
