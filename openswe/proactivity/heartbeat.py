"""Robin's daily look across a person's recent threads for recurring work it could take on.

Each weekday one job beats once for every opted-in person. A beat gathers the threads
they were active in and looks at them two ways:

- As a whole, for recurring work: a model describes the one recurring task Robin could
  take on for them, if any, and Robin proposes it.
- One thread at a time, for one-off help: among unresolved threads gone quiet with Robin
  having the last word, the model picks one Robin could help finish and Robin offers to.

An offer lands in the thread it is about when that thread is the person's own private
dashboard thread, and otherwise in a new private thread. Nothing runs until they say yes.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import ClassVar, Final, Literal
from uuid import UUID

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, Field, field_validator
from runtime_api.models import make_model, provider_model_kwargs
from sqlalchemy import select

from openswe.dashboard.settings import get_instance_settings
from openswe.database import postgres
from openswe.dispatch import dispatch_agent_run, follow_up_configurable
from openswe.input_messages import InputMessageContext, SystemIdentity
from openswe.jobs import queue
from openswe.jobs.queue import Job
from openswe.notifications.service import AppNotification
from openswe.proactivity.proactivity_engine import ProactivityEngine, subject_of
from openswe.prompts import prompt
from openswe.threads.index import IndexedThread, ThreadSearch
from openswe.threads.read_state import THREAD_READ_STATES
from openswe.threads.runs import start_dashboard_thread
from openswe.threads.state_messages import WrittenMessage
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
from openswe.utils.thread_participants import participant_search_filters

logger = logging.getLogger(__name__)

LOOKBACK: Final = timedelta(days=7)
QUIET_AFTER: Final = timedelta(days=1)
_MAX_THREADS: Final = 20
_SEARCH_PAGE: Final = 50
_SEARCH_SCAN_CAP: Final = 500
_MESSAGES_PER_THREAD: Final = 6
_MESSAGE_CHARS: Final = 600
_DECISION_TIMEOUT_SECONDS: Final = 180
_DECISION_MAX_TOKENS: Final = 16000
_SYSTEM: Final[SystemIdentity] = {
    "id": "system:proactive-heartbeat",
    "display_name": "Robin heartbeat",
    "platform": "open-swe",
}


class HeartbeatDecision(BaseModel):
    subject: str = Field(default="", description="A short name for the task, or empty for none.")
    task: str = Field(default="", description="What it does, in one or two sentences.")
    schedule: str = Field(default="", description="When it runs, in plain words.")
    thread_id: str = Field(
        default="", description="The thread that shows this work best, or empty."
    )
    reason: str = Field(
        default="", description="One sentence on what in their threads shows the need."
    )

    @field_validator("subject", "task", "schedule", "reason")
    @classmethod
    def _no_markup(cls, value: str) -> str:
        # The proposal fences these in a tag; thread content must not be able to close it.
        return value.replace("<", "").replace(">", "")


class OneOffDecision(BaseModel):
    thread_id: str = Field(
        default="", description="The one thread Robin could help finish, or empty for none."
    )
    help: str = Field(
        default="", description="The one concrete thing Robin would do there, in a sentence."
    )
    reason: str = Field(
        default="", description="One sentence on what in the thread shows it is stuck."
    )

    @field_validator("help", "reason")
    @classmethod
    def _no_markup(cls, value: str) -> str:
        return value.replace("<", "").replace(">", "")


# Why one pass of a beat ended.
type PassOutcome = Literal[
    "offered",
    "no_recent_activity",
    "nothing_stuck",
    "decision_failed",
    "model_none",
    "already_covered",
]


@dataclass(frozen=True)
class BeatOutcome:
    """How a beat ended for one person: its recurring pass and its one-off pass."""

    recurring: PassOutcome | Literal["no_threads"]
    one_off: PassOutcome | Literal["no_threads"]

    @property
    def offered(self) -> bool:
        return "offered" in (self.recurring, self.one_off)


@dataclass(frozen=True)
class ProactiveHeartbeat:
    JOB: ClassVar[str] = "proactive_heartbeat"
    MANUAL_JOB: ClassVar[str] = "proactive_heartbeat_manual"
    SCHEDULE: ClassVar[str] = "0 */3 * * 1-5"

    engine: ProactivityEngine
    now: datetime

    @classmethod
    async def run(cls, _job: Job) -> None:
        """Beat once for every person who opted into proactivity."""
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
            try:
                user = await User.get(user_id)
                if user is not None:
                    await cls(ProactivityEngine.for_user(user), now).beat()
            except Exception:
                logger.exception("Proactive heartbeat failed", extra={"user_id": str(user_id)})

    @classmethod
    async def trigger(cls, user: User) -> None:
        """Queue one beat for this person; triggers while one is queued or running join it."""
        await queue.schedule(
            cls.MANUAL_JOB,
            {"user_id": str(user.id)},
            key=f"{cls.MANUAL_JOB}:{user.id}",
            by=user.id,
            replace=False,
        )

    @classmethod
    async def run_for(cls, job: Job) -> None:
        """Beat once for the one person who asked for it from their settings."""
        user = await User.get(UUID(str(job.payload["user_id"])))
        if user is not None and user.typed_preferences.experimental_proactivity:
            await cls(ProactivityEngine.for_user(user), datetime.now(UTC)).beat()

    async def beat(self) -> BeatOutcome:
        threads = await self._recent_threads()
        if not threads:
            outcome = BeatOutcome(recurring="no_threads", one_off="no_threads")
        else:
            excerpts = await self._excerpts([thread.thread_id for thread in threads])
            outcome = BeatOutcome(
                recurring=(
                    await self._offer_recurring(threads, excerpts)
                    if any(thread.updated_at >= self.now - QUIET_AFTER for thread in threads)
                    else "no_recent_activity"
                ),
                one_off=await self._offer_one_off(threads, excerpts),
            )
        logger.info(
            "Proactive heartbeat finished",
            extra={
                "user_id": str(self.engine.user.id),
                "recurring_outcome": outcome.recurring,
                "one_off_outcome": outcome.one_off,
                "thread_count": len(threads),
            },
        )
        return outcome

    async def _offer_recurring(
        self, threads: list[IndexedThread], excerpts: dict[str, list[dict[str, str]]]
    ) -> PassOutcome:
        """Propose the one automation their threads as a whole show a need for, if any."""
        decision = await self._decide(
            HeartbeatDecision,
            prompt("proactivity/heartbeat", existing=await self.engine.existing(self.now)),
            threads,
            excerpts,
        )
        if decision is None:
            return "decision_failed"
        subject = subject_of(decision.subject)
        if not subject or not decision.task.strip():
            return "model_none"
        if await self.engine.covers(subject, self.now):
            return "already_covered"
        proposal = prompt(
            "proactivity/proposal",
            subject=subject,
            task=decision.task,
            schedule=decision.schedule,
            reason=decision.reason,
        )
        thread_id = await self._deliver(
            proposal,
            next((t for t in threads if t.thread_id == decision.thread_id), None),
            title=f"Suggestion: {subject}",
            since=self.now - QUIET_AFTER,
        )
        key = self.engine.offer_key(subject)
        await self.engine.offered(self.now, key)
        await self._notify(key, f"Robin can take on {subject} for you.", thread_id)
        logger.info(
            "Proactive heartbeat proposed an automation",
            extra={"subject": subject, "agent_thread_id": thread_id},
        )
        return "offered"

    async def _offer_one_off(
        self, threads: list[IndexedThread], excerpts: dict[str, list[dict[str, str]]]
    ) -> PassOutcome:
        """Offer to help finish the one stuck thread Robin could move forward, if any."""
        stuck = [
            thread
            for thread in self.engine.one_off_threads(threads, self.now)
            if (messages := excerpts.get(thread.thread_id)) and messages[-1]["role"] == "robin"
        ]
        if not stuck:
            return "nothing_stuck"
        decision = await self._decide(
            OneOffDecision, prompt("proactivity/one-off"), stuck, excerpts
        )
        if decision is None:
            return "decision_failed"
        target = next((t for t in stuck if t.thread_id == decision.thread_id), None)
        if target is None or not decision.help.strip():
            # A batch the model passed on is not asked about again until the next day.
            await self.engine.offered(self.now, *(self.engine.pass_key(t.thread_id) for t in stuck))
            return "model_none"
        key = self.engine.one_off_key(target.thread_id)
        await self.engine.offered(self.now, key)
        title = self._title(target).replace("<", "").replace(">", "")
        proposal = prompt(
            "proactivity/one-off-proposal",
            title=title,
            url=dashboard_thread_url(target.thread_id) or "",
            help=decision.help,
            reason=decision.reason,
        )
        thread_id = await self._deliver(
            proposal, target, title=f"Suggestion: {title}", since=self.now - LOOKBACK
        )
        await self._notify(key, f"Robin can help finish {title}.", thread_id)
        logger.info(
            "Proactive heartbeat offered one-off help",
            extra={"stuck_thread_id": target.thread_id, "agent_thread_id": thread_id},
        )
        return "offered"

    async def _recent_threads(self) -> list[IndexedThread]:
        """The person's own threads active within ``LOOKBACK``, newest activity first."""
        login, threads = self.engine.login, dict[str, IndexedThread]()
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

    async def _decide[D: BaseModel](
        self,
        schema: type[D],
        system: str,
        threads: list[IndexedThread],
        excerpts: dict[str, list[dict[str, str]]],
    ) -> D | None:
        model_id, effort = (await get_instance_settings()).default_model("agent")
        kwargs = provider_model_kwargs(model_id, effort, max_tokens=_DECISION_MAX_TOKENS)
        # Anthropic can't force a tool call while thinking, but its native schema output can.
        chat = make_model(model_id, **kwargs)
        model = (
            chat.with_structured_output(schema, method="json_schema")
            if model_id.startswith("anthropic:")
            else chat.with_structured_output(schema)
        )
        messages = [
            SystemMessage(content=system),
            HumanMessage(
                content=prompt(
                    "proactivity/heartbeat-threads",
                    threads=[
                        {
                            "id": thread.thread_id,
                            "title": self._title(thread),
                            "updated": thread.updated_at.date().isoformat(),
                            "resolved": thread.metadata.get("resolved") is True,
                            "messages": excerpts.get(thread.thread_id, []),
                        }
                        for thread in threads
                    ],
                )
            ),
        ]
        # Empty callbacks keep the decision out of any run's message stream.
        config: RunnableConfig = {"callbacks": [], "run_name": "proactive-heartbeat"}
        try:
            async with asyncio.timeout(_DECISION_TIMEOUT_SECONDS):
                result = await model.ainvoke(messages, config=config)
        except Exception:
            logger.warning(
                "Proactive heartbeat decision failed",
                extra={"user_id": str(self.engine.user.id)},
                exc_info=True,
            )
            return None
        return result if isinstance(result, schema) else None

    @staticmethod
    def _title(thread: IndexedThread) -> str:
        return str(thread.metadata.get("title") or "Untitled thread")

    @staticmethod
    async def _excerpts(thread_ids: list[str]) -> dict[str, list[dict[str, str]]]:
        """The last messages people and Robin wrote in each thread, oldest first and cut
        short; a thread whose state can't be read has none."""
        read = await asyncio.gather(
            *(WrittenMessage.of_thread(thread_id) for thread_id in thread_ids),
            return_exceptions=True,
        )
        excerpts: dict[str, list[dict[str, str]]] = {}
        for thread_id, written in zip(thread_ids, read, strict=True):
            if isinstance(written, BaseException):
                logger.warning(
                    "Could not read a thread for the heartbeat",
                    exc_info=written,
                    extra={"thread_id": thread_id},
                )
                continue
            excerpts[thread_id] = [
                {
                    "role": "user" if message.role == "user" else "robin",
                    "text": message.text[:_MESSAGE_CHARS],
                }
                for message in written[-_MESSAGES_PER_THREAD:]
            ]
        return excerpts

    async def _deliver(
        self, proposal: str, target: IndexedThread | None, *, title: str, since: datetime
    ) -> str:
        """Start the run that makes the offer, leaving its thread unread; the id of that thread."""
        context: InputMessageContext = {
            "sender_id": _SYSTEM["id"],
            "surface": "automation",
            "kind": "system",
        }
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        if target is not None and self._can_host(target, since):
            await dispatch_agent_run(
                target.thread_id,
                proposal,
                follow_up_configurable(target.metadata, target.thread_id),
                source=thread_source(target.metadata),
                thread_title=None,
                context=context,
                systems=[_SYSTEM],
                multitask_strategy="enqueue",
            )
            # A system run leaves the thread's activity time alone; the offer should surface it.
            await THREADS.update(target.thread_id, {"updated_at_ms": now_ms})
            thread_id = target.thread_id
        else:
            thread_id = await start_dashboard_thread(
                self.engine.login,
                self.engine.user.email or None,
                title=title,
                prompt=proposal,
                repos=[],
                visibility="private",
                context=context,
                systems=[_SYSTEM],
            )
        # Only a run the person asked for marks its reply unread, and no one asked for this one.
        await THREAD_READ_STATES.set(
            self.engine.login, thread_id, viewed=False, run_id=None, viewed_at_ms=now_ms
        )
        return thread_id

    def _can_host(self, thread: IndexedThread, since: datetime) -> bool:
        """Only the person's own private dashboard thread, active ``since`` and not mid-run."""
        meta = thread.metadata
        return (
            thread_source(meta) == DASHBOARD_SOURCE
            and thread_is_private(meta)
            and thread_is_owner(meta, self.engine.login)
            and thread.status == "idle"
            and meta.get("latest_run_status") not in {"pending", "running"}
            and thread.updated_at >= since
        )

    async def _notify(self, key: str, body: str, thread_id: str) -> None:
        url = dashboard_thread_url(thread_id)
        if url is None:
            return
        await AppNotification.send(
            self.engine.user,
            key=f"proactive-offer:{thread_id}:{key}:{self.now.date().isoformat()}",
            title="Robin has a suggestion",
            body=body,
            url=url,
            fallback_text=f"Robin has a suggestion for you: {body} <{url}|Open>",
        )
