"""Who Robin may be proactive for, the help it offers them, and the automation an accepted offer creates.

What Robin knows of the person's work, and what it already offered them, is in their user
memory, which every heartbeat reads before offering anything.
"""

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Self
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import JsonValue

from openswe.config import ENV
from openswe.dispatch import dispatch_agent_run, follow_up_configurable
from openswe.github.pull_request_context import parse_pull_request_url
from openswe.github.pull_requests import PullRequest
from openswe.input_messages import InputMessageContext, SystemIdentity
from openswe.notifications.service import AppNotification
from openswe.prompts import prompt
from openswe.schedules import store as schedules
from openswe.threads.index import IndexedThread, ThreadSearch
from openswe.threads.pr_fixes import find_pr_threads
from openswe.threads.read_state import THREAD_READ_STATES
from openswe.threads.runs import start_dashboard_thread
from openswe.threads.store import THREADS
from openswe.threads.summary import (
    DASHBOARD_SOURCE,
    thread_is_owner,
    thread_is_private,
    thread_is_unlisted,
    thread_source,
)
from openswe.users import User
from openswe.utils.dashboard_links import dashboard_thread_url

logger = logging.getLogger(__name__)

SUBJECT_CHARS = 60
OFFER_CHARS: Final = 300
# A thread the person wrote in this recently is theirs to steer; the offer waits for a later beat.
OFFER_QUIET_FOR: Final = timedelta(minutes=15)
_OFFER_LINK_SOURCE: Final = "proactive_offer"
# The Slack or Linear link a thread an offer started is about, so later offers about it go there.
_OFFER_TARGET_KEY: Final = "proactive_offer_target"
_TITLE_CHARS: Final = 80
# The only Slack and Linear links an offer may be about. The heartbeat picks them after reading
# untrusted content, so only these shapes pass, rebuilt from their parts.
_SLACK_HOST: Final = re.compile(r"(?:[a-z0-9-]+\.){1,2}slack\.com")
_SLACK_ARCHIVE: Final = re.compile(r"/archives/([CGD][A-Z0-9]+)/p([0-9]{10,20})/?")
_SLACK_CLIENT: Final = re.compile(
    r"/client/(T[A-Z0-9]+)/([CGD][A-Z0-9]+)/thread/\2-([0-9]{10}\.[0-9]{6})/?"
)
_LINEAR_ISSUE: Final = re.compile(
    r"/([a-z0-9-]+)/issue/([A-Za-z][A-Za-z0-9]*-[0-9]+)(?:/[A-Za-z0-9-]*)?/?"
)
_OFFER_SYSTEM: Final[SystemIdentity] = {
    "id": "system:proactive-offer",
    "display_name": "Robin heartbeat",
    "platform": "open-swe",
}
_OFFER_CONTEXT: Final[InputMessageContext] = {
    "sender_id": _OFFER_SYSTEM["id"],
    "surface": "automation",
    "kind": "system",
}


class OfferRefused(Exception):
    """The engine does not allow this offer."""


def subject_of(subject: str) -> str:
    return " ".join(subject.split())[:SUBJECT_CHARS].strip()


def automation_name(subject: str) -> str:
    return f"Robin: {subject_of(subject)}"


def check_in_id(user_id: UUID, checked_at: str) -> str:
    """A stable id for one heartbeat, shared by its logs and run metadata."""
    return str(uuid5(NAMESPACE_URL, f"robin:check-in:{user_id}:{checked_at}"))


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

    async def own_thread(self, thread_id: str, *, unlisted: bool) -> IndexedThread | None:
        """``thread_id`` with its current run, while it is the person's own private dashboard thread.

        ``unlisted`` says whether it must be hidden from their thread list, like the heartbeat's,
        or listed, like the threads they work in."""
        thread = await THREADS.get(thread_id) if thread_id else None
        if thread is None:
            return None
        meta = thread.metadata
        if (
            thread_source(meta) != DASHBOARD_SOURCE
            or not thread_is_private(meta)
            or not thread_is_owner(meta, self.login)
            or thread_is_unlisted(meta) is not unlisted
            or thread.runtime == "local"
            # One made before threads were tenant-scoped; a new one is.
            or (ENV.MDA_TENANT_SCOPED_THREADS.get_bool() and not thread.tenant_scoped)
        ):
            return None
        return await THREADS.with_current_run(thread)

    @staticmethod
    def busy(thread: IndexedThread) -> bool:
        """A run is still going in the thread, or waits on the person; a failed run doesn't count."""
        return thread.status in {"busy", "interrupted"} or thread.metadata.get(
            "latest_run_status"
        ) in {"pending", "running"}

    async def offer(self, target: str, offer: str, *, check_in_id: str) -> str:
        """Ask the person, in the thread about ``target``, whether Robin should do ``offer``; its id.

        A pull request's offer goes to the person's own private thread that worked on it, or to a
        new one linked to it. A Slack or Linear link's goes to the private thread an earlier offer
        about it started, or a new one. Any other ``target`` must be one of their own threads."""
        target = target.strip()
        offer = " ".join(offer.replace("<", "").replace(">", "").split())[:OFFER_CHARS]
        if not offer:
            raise OfferRefused("an offer needs the help it proposes")
        pull = parse_pull_request_url(target)
        linked = None if pull else self._linked_item(target)
        if pull is not None:
            owner, repo, number = pull
            label = f"{owner}/{repo}#{number}"
            message = prompt(
                "proactivity/offer",
                target=f"https://github.com/{owner}/{repo}/pull/{number}",
                offer=offer,
            )
            thread = await self._pull_request_thread(owner, repo, number)
            thread_id = (
                await self._post(thread, message, check_in_id=check_in_id)
                if thread is not None
                else await self._start_pull_request_thread(
                    owner, repo, number, message=message, check_in_id=check_in_id
                )
            )
        elif linked is not None:
            url, label = linked
            message = prompt("proactivity/offer", target=url, offer=offer)
            thread = await self._linked_thread(url)
            thread_id = (
                await self._post(thread, message, check_in_id=check_in_id)
                if thread is not None
                else await self._start_thread(
                    offer[:_TITLE_CHARS],
                    message,
                    check_in_id=check_in_id,
                    repos=[],
                    metadata={_OFFER_TARGET_KEY: url},
                )
            )
        else:
            thread = await self.own_thread(target, unlisted=False)
            if thread is None:
                raise OfferRefused(
                    "target must be a pull request URL, a Slack or Linear link, or the id of one "
                    "of their own private dashboard threads"
                )
            label = str(thread.metadata.get("title") or "your thread")
            message = prompt("proactivity/offer", target=thread.thread_id, offer=offer)
            thread_id = await self._post(thread, message, check_in_id=check_in_id)
        await self.surface(
            thread_id, key=f"proactive-offer:{check_in_id}:{thread_id}", label=label, offer=offer
        )
        return thread_id

    async def _pull_request_thread(
        self, owner: str, repo: str, number: int
    ) -> IndexedThread | None:
        """The person's own private dashboard thread for the pull request, the one that opened it first.

        A shared thread never gets an offer: the heartbeat writes it from their private work."""
        if not self.user.github_login:
            raise OfferRefused("pull request offers need a linked GitHub account")
        threads = await find_pr_threads(owner, repo, number, self.login, self.user.email or None)
        for candidate in threads:
            if (thread := await self.own_thread(candidate.thread_id, unlisted=False)) is not None:
                return thread
        return None

    @staticmethod
    def _linked_item(target: str) -> tuple[str, str] | None:
        """A Slack thread or Linear issue link rebuilt from its validated parts, and what it is.

        None for anything else, including a link with a query, fragment, credentials or port."""
        try:
            url = urlsplit(target)
            port = url.port
        except ValueError:
            return None
        host = url.hostname or ""
        if url.scheme != "https" or port is not None or url.username or url.password:
            return None
        if _SLACK_HOST.fullmatch(host):
            if archive := _SLACK_ARCHIVE.fullmatch(url.path):
                channel, ts = archive.groups()
                return f"https://{host}/archives/{channel}/p{ts}", "a Slack thread"
            if host == "app.slack.com" and (client := _SLACK_CLIENT.fullmatch(url.path)):
                team, channel, ts = client.groups()
                return (
                    f"https://app.slack.com/client/{team}/{channel}/thread/{channel}-{ts}",
                    "a Slack thread",
                )
        if host == "linear.app" and (issue := _LINEAR_ISSUE.fullmatch(url.path)):
            workspace, key = issue.group(1), issue.group(2).upper()
            return f"https://linear.app/{workspace}/issue/{key}", f"Linear issue {key}"
        return None

    async def _linked_thread(self, url: str) -> IndexedThread | None:
        """The person's private thread an earlier offer about the Slack or Linear ``url`` started."""
        found = await THREADS.search(
            ThreadSearch(metadata={_OFFER_TARGET_KEY: url}, sort_by="updated_at", limit=20)
        )
        for candidate in found:
            if (thread := await self.own_thread(candidate.thread_id, unlisted=False)) is not None:
                return thread
        return None

    async def _start_pull_request_thread(
        self, owner: str, repo: str, number: int, *, message: str, check_in_id: str
    ) -> str:
        url = f"https://github.com/{owner}/{repo}/pull/{number}"
        thread_id = await self._start_thread(
            f"{owner}/{repo}#{number}",
            message,
            check_in_id=check_in_id,
            repos=[f"{owner}/{repo}"],
            metadata={"pr_url": url, "pr_number": number},
        )
        await PullRequest(owner=owner, repo=repo, number=number).link_thread(
            thread_id, source=_OFFER_LINK_SOURCE
        )
        return thread_id

    async def _start_thread(
        self,
        title: str,
        message: str,
        *,
        check_in_id: str,
        repos: list[str],
        metadata: dict[str, JsonValue],
    ) -> str:
        """A new private thread of the person's whose first run asks about the offer."""
        thread_id = await start_dashboard_thread(
            self.login,
            self.user.email or None,
            title=title,
            prompt=message,
            repos=repos,
            visibility="private",
            context=_OFFER_CONTEXT,
            systems=[_OFFER_SYSTEM],
            run_metadata={"proactive_check_in_id": check_in_id},
            on_behalf_of=self.user.id,
            # Later offers reuse it only as one of theirs (``own_thread``), which acts as them.
            acts_as_person=True,
        )
        await THREADS.update(thread_id, metadata)
        return thread_id

    async def _post(self, thread: IndexedThread, message: str, *, check_in_id: str) -> str:
        """Queue the offer in ``thread``, unless a run or the person is busy there."""
        if self.busy(thread):
            raise OfferRefused("a run is going in that thread; offer again on a later beat")
        if thread.updated_at >= datetime.now(UTC) - OFFER_QUIET_FOR:
            raise OfferRefused("they are working in that thread; offer again on a later beat")
        await dispatch_agent_run(
            thread.thread_id,
            message,
            follow_up_configurable(thread.metadata, thread.thread_id),
            source=thread_source(thread.metadata),
            thread_title=None,
            context=_OFFER_CONTEXT,
            systems=[_OFFER_SYSTEM],
            metadata={"proactive_check_in_id": check_in_id},
            multitask_strategy="enqueue",
            on_behalf_of=self.user.id,
        )
        return thread.thread_id

    async def surface(self, thread_id: str, *, key: str, label: str, offer: str) -> None:
        """Bring a thread with an offer to the person: unread, on top and notified once per ``key``."""
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        # A system run leaves the thread's activity time alone; the offer should surface it.
        await THREADS.update(thread_id, {"updated_at_ms": now_ms})
        # Only a run the person asked for marks its reply unread, and no one asked for this one.
        await THREAD_READ_STATES.set(
            self.login, thread_id, viewed=False, run_id=None, viewed_at_ms=now_ms
        )
        await THREADS.unarchive(thread_id)
        url = dashboard_thread_url(thread_id)
        if url is None:
            return
        title = f"Robin can help with {label}"
        await AppNotification.send(
            self.user,
            key=key,
            title=title,
            body=offer,
            url=url,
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
