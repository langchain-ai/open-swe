"""What changed around a person since Robin last checked in with them.

Signals are what Robin already knows from links it records: the person's open pull
requests and what happened on them, reviews requested from them, and Slack threads that
mentioned them. They are a starting point for the check-in run, which looks further with
its own tools; nothing here decides what to tell the person.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final, Self

from fastapi import HTTPException

from openswe.dashboard.repo_access import require_repo_access_for_user
from openswe.github.pull_requests import PullRequest
from openswe.slack.thread_mentions import SlackThreadMention
from openswe.threads.index import IndexedThread
from openswe.users import User
from openswe.webhooks.event_log import EventLog, LoggedEvent
from openswe.webhooks.event_subscriptions import EventSummary

logger = logging.getLogger(__name__)

_MAX_PULL_REQUESTS: Final = 20
_MAX_EVENTS: Final = 40
_MAX_EVENTS_PER_PULL_REQUEST: Final = 5
_MAX_REVIEW_REQUESTS: Final = 10
_MAX_MENTIONS: Final = 10
_TEXT_CHARS: Final = 200


def _plain(value: str) -> str:
    # The prompt fences signals in a tag; text people wrote must not be able to close it.
    return " ".join(value.replace("<", "").replace(">", "").split())[:_TEXT_CHARS]


@dataclass(frozen=True)
class PullRequestSignal:
    label: str
    url: str
    title: str
    state: str
    updates: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class CheckInSignals:
    """What changed around one person since ``since``."""

    since: datetime
    pull_requests: list[PullRequestSignal] = field(default_factory=list)
    review_requests: list[str] = field(default_factory=list)
    mentions: list[str] = field(default_factory=list)
    active_threads: int = 0

    @property
    def changed(self) -> bool:
        """Whether someone else did something since ``since`` that the check-in should look at.

        The person's own Robin threads don't count: they know about them, and the daily check-in
        still looks at them."""
        return bool(
            self.review_requests
            or self.mentions
            or any(pull.updates for pull in self.pull_requests)
        )

    def headline(self) -> str:
        """What changed, counted for a notification, or empty when nothing did."""
        # A mention row is kept per Slack thread, so mentions count threads, not messages.
        parts = [
            f"{count} {one if count == 1 else many}"
            for count, one, many in (
                (
                    sum(len(pull.updates) for pull in self.pull_requests),
                    "pull request update",
                    "pull request updates",
                ),
                (len(self.review_requests), "review request", "review requests"),
                (len(self.mentions), "Slack thread mentioning you", "Slack threads mentioning you"),
            )
            if count
        ]
        if len(parts) < 2:
            return "".join(parts)
        return f"{', '.join(parts[:-1])} and {parts[-1]}"

    def counts(self) -> dict[str, int]:
        return {
            "pull_requests": len(self.pull_requests),
            "pull_request_updates": sum(len(pull.updates) for pull in self.pull_requests),
            "review_requests": len(self.review_requests),
            "mentions": len(self.mentions),
            "active_threads": self.active_threads,
        }

    @classmethod
    async def gather(cls, user: User, threads: list[IndexedThread], since: datetime) -> Self:
        """Signals for ``user`` from their ``threads`` and what Robin recorded since ``since``.

        Pull requests and review requests need the person's GitHub login, and each
        repository is checked against their own GitHub access before anything from it is used.
        """
        active_threads = sum(1 for thread in threads if thread.updated_at >= since)
        mentions = [
            cls._mention(mention)
            for mention in await SlackThreadMention.since(user.id, since, limit=_MAX_MENTIONS)
        ]
        login = user.github_login
        if not login:
            return cls(since=since, mentions=mentions, active_threads=active_threads)
        pulls = await cls._readable(
            login,
            await PullRequest.open_for_person(
                user.id,
                login,
                [thread.thread_id for thread in threads],
                limit=_MAX_PULL_REQUESTS,
            ),
        )
        events = await EventLog.on_pull_requests(
            [pull.id for pull in pulls],
            viewer_id=user.id,
            since=since,
            per_pull_request=_MAX_EVENTS_PER_PULL_REQUEST,
            limit=_MAX_EVENTS,
        )
        review_requests = [
            line
            for event in await EventLog.review_requests(
                login, viewer_id=user.id, since=since, limit=_MAX_REVIEW_REQUESTS
            )
            if (line := await cls._readable_update(login, event))
        ]
        return cls(
            since=since,
            pull_requests=[
                PullRequestSignal(
                    label=pull.label,
                    url=pull.url,
                    title=_plain(pull.title),
                    state=pull.state,
                    updates=[
                        line
                        for event in events
                        if event.pull_request_id == pull.id and (line := cls._update(event))
                    ],
                )
                for pull in pulls
            ],
            review_requests=review_requests,
            mentions=mentions,
            active_threads=active_threads,
        )

    @staticmethod
    async def _readable(login: str, pulls: list[PullRequest]) -> list[PullRequest]:
        """The pull requests in repositories ``login`` can read on GitHub."""
        readable: dict[str, bool] = {}
        for pull in pulls:
            repository = pull.repo_full_name
            if repository not in readable:
                try:
                    await require_repo_access_for_user(login, repository)
                    readable[repository] = True
                except HTTPException:
                    readable[repository] = False
        return [pull for pull in pulls if readable[pull.repo_full_name]]

    @classmethod
    async def _readable_update(cls, login: str, event: LoggedEvent) -> str:
        summary = EventSummary.of(event)
        repository = summary.target.removeprefix("https://github.com/").split("/pull/")[0]
        try:
            await require_repo_access_for_user(login, repository)
        except HTTPException:
            return ""
        # Robin assigns reviewers for people, so a request it sent still concerns them.
        return cls._line(event)

    @classmethod
    def _update(cls, event: LoggedEvent) -> str:
        """One line for ``event``, or empty for Robin's own activity."""
        return "" if EventSummary.of(event).from_open_swe else cls._line(event)

    @staticmethod
    def _line(event: LoggedEvent) -> str:
        summary = EventSummary.of(event)
        parts = [
            event.received_at.strftime("%m-%d %H:%M"),
            event.event_type,
            summary.sender,
            summary.status,
            summary.target if summary.target != summary.link else "",
            summary.link,
        ]
        return _plain(" ".join(part for part in parts if part))

    @staticmethod
    def _mention(mention: SlackThreadMention) -> str:
        url = (
            f"https://app.slack.com/client/{mention.team_id}/{mention.channel_id}"
            f"/thread/{mention.channel_id}-{mention.thread_ts}"
        )
        return f"{mention.updated_at.strftime('%m-%d %H:%M')} {url}"
