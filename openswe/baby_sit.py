"""Durable, opt-in PR CI watches for the `/baby-sit` skill."""

import asyncio
import hashlib
import logging
import random
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import UUID, uuid7

import httpx2
from pydantic import BaseModel, ConfigDict, Field
from runtime_api.slack import SlackNotice
from sqlalchemy import Row, Select, func, literal, select, tuple_, update
from sqlalchemy.dialects.postgresql import JSONB

from openswe import event_claims
from openswe.dashboard.settings_cache import cached_settings
from openswe.database import postgres
from openswe.dispatch import dispatch_agent_run
from openswe.github.app import get_github_app_installation_token
from openswe.github.ci import (
    CheckFailure,
    CommitChecks,
    RequiredCheck,
    branch_from_check_payload,
    head_sha_from_check_payload,
    is_completed_ci_payload,
)
from openswe.github.comments import fence_github_comment_body, post_github_comment
from openswe.github.http import (
    GitHubAppUnavailable,
    GitHubClient,
    GitHubError,
    GitHubSignInRequired,
    ReadResult,
    read_result,
)
from openswe.github.org_membership import OPEN_SWE_AUTHOR_LOGINS
from openswe.github.pull_request_status import (
    AutoFixSummary,
    MergeReadyStatus,
    PullRequestCI,
    PullRequestClient,
    QueueRemoval,
)
from openswe.github.pull_requests import PullRequest
from openswe.github.repositories import Repository
from openswe.human_review.requests import HumanReviewRequest
from openswe.input_messages import InputMessageContext, SystemIdentity
from openswe.jobs import queue
from openswe.notifications.service import AppNotification
from openswe.prompts import prompt
from openswe.slack.client import GitHubPrRef, post_slack_thread_reply
from openswe.source_context import SourceContext
from openswe.tasks.store import Task, TaskMembership
from openswe.users import User, is_authorized_github_login
from openswe.utils.dashboard_links import dashboard_thread_url
from openswe.utils.json_types import JsonObject
from openswe.utils.time import now_iso, parse_iso

logger = logging.getLogger(__name__)

_STATE_KEY = "baby_sit"
WATCH_CRON_KIND = "baby_sit_watch"
WATCH_JOB_KIND = "baby_sit"
WATCH_SCHEDULE = "*/10 * * * *"
# The cron is a backstop: completed CI checks wake a watch through webhooks, so a green head
# is rechecked hourly and a pending or failing one every half hour.
READY_RECHECK = timedelta(hours=1)
PENDING_RECHECK = timedelta(minutes=30)
# How long a head with no CI at all waits for its first check before counting as checkless.
FIRST_CHECK_GRACE = timedelta(minutes=30)
# A pull request nobody pushed to for this long is waiting on people, not CI.
IDLE_LIMIT = timedelta(days=3)
MAX_REFRESHES_PER_WATCH = 3
MAX_RETRIES_PER_HEAD = 3
MAX_DEQUEUES_PER_HEAD = 3
MAX_COMMENT_WAKES: Final = 10
MAX_CONSECUTIVE_FIX_PUSHES: Final = 5
MAX_SEEN_COMMENTS: Final = 100
MAX_DELIVERY_IDS = 50
_ROBIN_COMMENT_MARKERS: Final = (
    "<!-- robin-notification -->",
    "<!-- open-swe-reviewer-status",
    "<!-- open-swe-reviewer ",
    "<!-- robin-approves-note",
    "<!-- robin-app-result",
)
_TRUSTED_ASSOCIATIONS: Final = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_PLACEHOLDER_PATTERNS: Final = (
    re.compile(
        r"^.{0,120}\bis (?:working|reviewing)\b[^\n]{0,40}(?:\.{3}|…)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(r"Robin Review:\s*in progress", re.IGNORECASE),
    re.compile(
        r"<!-- This is an auto-generated reply by CodeRabbit -->[\s\S]*?"
        r"(?:Full review|Review) triggered\.",
        re.IGNORECASE,
    ),
)
MAX_ALERT_KEYS = 30
MAX_EVALUATION_ERRORS = 3
WATCH_LOCK_TTL = timedelta(minutes=5)
WATCH_LOCK_WAIT = timedelta(seconds=60)
_WATCH_LOCK_RETRY_BASE_SECONDS = 0.1
_WATCH_LOCK_RETRY_MAX_SECONDS = 2.0
_WATCH_LOCK_SCOPE = "baby_sit_watch"
_WATCHER: SystemIdentity = {
    "id": "system:baby-sit",
    "display_name": "Baby-sit",
    "platform": "open-swe",
}
_WATCHER_CONTEXT: InputMessageContext = {
    "sender_id": _WATCHER["id"],
    "surface": "automation",
    "kind": "system",
}


class BabySitError(Exception):
    """A baby-sit request that cannot be carried out; the message is for the caller."""


class WatchBusy(BabySitError):
    """Another update kept this watch's lock for longer than the caller waits."""

    def __init__(self) -> None:
        super().__init__("A baby-sit update is already in progress")


class WatchOwnedElsewhere(BabySitError):
    """The watch belongs to another task."""

    def __init__(self) -> None:
        super().__init__("This watch belongs to another task")


@asynccontextmanager
async def _watch_lock(key: str, *, wait: timedelta = timedelta(0)) -> AsyncIterator[None]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait.total_seconds()
    attempt = 0
    while not await event_claims.claim(_WATCH_LOCK_SCOPE, key, ttl=WATCH_LOCK_TTL):
        if loop.time() >= deadline:
            raise WatchBusy
        ceiling = min(_WATCH_LOCK_RETRY_MAX_SECONDS, _WATCH_LOCK_RETRY_BASE_SECONDS * 2**attempt)
        await asyncio.sleep(ceiling / 2 + random.uniform(0, ceiling / 2))
        attempt += 1
    try:
        yield
    finally:
        try:
            await event_claims.release(_WATCH_LOCK_SCOPE, key)
        except Exception:
            logger.warning("Failed to release baby-sit lock for %s", key, exc_info=True)


@dataclass(frozen=True, slots=True)
class AutoFixComment:
    """A normalized GitHub review or PR comment candidate for Auto-Fix."""

    key: str
    comment_id: str
    action: str
    review_id: int | None
    author: str
    trusted: bool
    event_at: str
    revision: str
    quoted: str

    @staticmethod
    def _map(value: object) -> Mapping[str, object]:
        return value if isinstance(value, Mapping) else {}

    @classmethod
    def parse(cls, payload: Mapping[str, object], event_type: str) -> AutoFixComment | None:
        sources = {
            "issue_comment": ("issue", "comment", "issue_comment", {"created", "edited"}),
            "pull_request_review_comment": (
                "pull_request",
                "comment",
                "review_comment",
                {"created", "edited"},
            ),
            "pull_request_review": ("pull_request", "review", "review", {"submitted", "edited"}),
        }
        spec = sources.get(event_type)
        action = str(payload.get("action") or "")
        if spec is None or action not in spec[3]:
            return None
        target_key, item_key, kind, _ = spec
        repo_obj = cls._map(payload.get("repository"))
        owner = cls._map(repo_obj.get("owner")).get("login")
        repo = repo_obj.get("name")
        target, item = cls._map(payload.get(target_key)), cls._map(payload.get(item_key))
        number = target.get("number")
        user = cls._map(item.get("user"))
        author, raw_id = user.get("login"), item.get("id")
        if (
            not isinstance(owner, str)
            or not owner
            or not isinstance(repo, str)
            or not repo
            or target.get("state") != "open"
            or (event_type == "issue_comment" and target.get("pull_request") is None)
            or not isinstance(number, int)
            or number < 1
            or not isinstance(author, str)
            or not author
            or raw_id is None
        ):
            return None
        author_lower = author.lower()
        is_bot = user.get("type") == "Bot" or author_lower.endswith("[bot]")
        pr_author = str(cls._map(target.get("user")).get("login") or "").lower()
        raw_body = str(item.get("body") or "").strip()
        body = raw_body[:4000]
        review_state = str(item.get("state") or "").lower() if kind == "review" else ""
        if (
            author_lower in OPEN_SWE_AUTHOR_LOGINS
            or (is_bot and kind == "issue_comment" and action == "edited")
            or (pr_author and author_lower == pr_author)
            or any(marker in raw_body for marker in _ROBIN_COMMENT_MARKERS)
            or (not raw_body and review_state != "changes_requested")
            or cls.is_placeholder(raw_body)
        ):
            return None
        event_at = str(
            item.get("updated_at")
            or item.get("submitted_at")
            or item.get("created_at")
            or now_iso()
        )
        path, line = str(item.get("path") or ""), item.get("line") or item.get("original_line")
        header = author
        if path:
            header += f" on {path}" + (f":{line}" if isinstance(line, int) else "")
        if review_state:
            header += f" ({review_state})"
        if url := str(item.get("html_url") or ""):
            header += f" — {url}"
        quoted = "\n".join(
            [
                f"> {_prompt_scalar(header, 1000)}",
                *(f"> {ln}" for ln in (body or "(no body)").splitlines()[:80]),
            ]
        )
        raw_review_id = raw_id if kind == "review" else item.get("pull_request_review_id")
        return cls(
            key=watch_key(owner, repo, number),
            comment_id=f"{kind}:{raw_id}",
            action=action,
            review_id=raw_review_id if isinstance(raw_review_id, int) else None,
            author=author,
            trusted=str(item.get("author_association") or "").upper() in _TRUSTED_ASSOCIATIONS
            or is_bot,
            event_at=event_at,
            revision=f"{event_at}|{hashlib.sha256(body.encode()).hexdigest()[:16]}",
            quoted=quoted,
        )

    @staticmethod
    def is_placeholder(body: str) -> bool:
        head = body[:1000].strip()
        return any(pattern.search(head) for pattern in _PLACEHOLDER_PATTERNS)


class MergeReady(BaseModel):
    author_id: int
    user_id: UUID
    base: str
    thread_id: str = ""
    refresh_head: str = ""
    refresh_reason: str = ""
    refreshes: int = 0

    @staticmethod
    async def author(user_id: UUID) -> User | None:
        if not (await cached_settings()).baby_sit_on_auto_merge_enabled:
            return None
        user = await User.get(user_id)
        if (
            user
            and user.github_login
            and user.typed_preferences.baby_sit_on_auto_merge
            and await is_authorized_github_login(user.github_login, strict=True)
        ):
            return user
        return None

    @staticmethod
    async def read_status(login: str, ref: GitHubPrRef) -> ReadResult[MergeReadyStatus]:
        try:
            async with GitHubClient.as_user(login) as github:
                result = await read_result(
                    github.repo(ref.owner, ref.repo).pull_request(ref.number).merge_ready_status()
                )
        except GitHubSignInRequired:
            return ReadResult(None, "forbidden")
        if result.value is None:
            return ReadResult(None, "missing" if result.status == "ok" else result.status)
        return ReadResult(result.value, result.status)

    @staticmethod
    async def update_branch(login: str, ref: GitHubPrRef, *, expected_head_sha: str) -> None:
        async with GitHubClient.as_user(login) as github:
            await (
                github.repo(ref.owner, ref.repo)
                .pull_request(ref.number)
                .update_branch(expected_head_sha)
            )

    @classmethod
    async def start(cls, ref: GitHubPrRef, user_id: UUID, installation_id: int) -> str:
        user = await cls.author(user_id)
        if not user or not (author_id := user.github_id) or not user.github_login:
            return "ignored"
        result = await cls.read_status(user.github_login, ref)
        if result.status == "transient":
            raise BabySitError("Cannot verify Merge when ready yet")
        status = result.value
        if (
            not status
            or status.enabler_id != author_id
            or not status.allows(author_id, f"{ref.owner}/{ref.repo}")
        ):
            return "ignored"
        key = watch_key(ref.owner, ref.repo, ref.number)
        async with _watch_lock(key, wait=WATCH_LOCK_WAIT):
            existing = await WATCHES.get(key)
            if existing and existing.active:
                if existing.merge_ready is None:
                    return "ignored"
                if (
                    existing.merge_ready.user_id == user.id
                    and existing.merge_ready.base == status.base
                ):
                    existing.green_at = ""
                    existing.checked_at = ""
                    existing.installation_id = installation_id
                    return await _evaluate_watch(await WATCHES.save(existing), fresh=True)

            same_owner = (
                existing is not None
                and existing.merge_ready is not None
                and existing.merge_ready.user_id == user.id
            )
            carried_thread = (
                existing.merge_ready.thread_id
                if same_owner and existing and existing.merge_ready
                else ""
            )
            now = now_iso()
            watch = BabySitWatch(
                key=key,
                active=True,
                merge_ready=cls(
                    author_id=author_id,
                    user_id=user.id,
                    base=status.base,
                    thread_id=carried_thread,
                ),
                task_id=existing.task_id if same_owner and existing and carried_thread else None,
                thread_id=carried_thread,
                owner=ref.owner.lower(),
                repo=ref.repo.lower(),
                pr_number=ref.number,
                pr_url=ref.url,
                head_sha=status.head,
                head_ref=status.head_ref,
                installation_id=installation_id,
                run_config={
                    "source": "dashboard",
                    "github_login": user.github_login,
                    "user_id": str(user.id),
                },
                source_context=SourceContext(),
                head_moved_at=now,
                queued=status.queued,
                cron_id=existing.cron_id if same_owner and existing else None,
                created_at=existing.created_at if same_owner and existing else now,
                updated_at=now,
            )
            watch = await WATCHES.save(watch)
            try:
                watch.cron_id = await _ensure_watch_job(key)
                watch = await WATCHES.save(watch)
            except Exception:
                if existing is None:
                    try:
                        await queue.cancel_key(_watch_job_key(key))
                    except Exception:
                        logger.warning(
                            "Failed to roll back baby-sit job",
                            extra={"watch_key": key},
                            exc_info=True,
                        )
                    await WATCHES.delete(key)
                raise
            return await _evaluate_watch(watch, fresh=True)


class BabySitState(BaseModel):
    """A watch's working state, kept on its pull request at ``task_state["baby_sit"]``."""

    model_config = ConfigDict(extra="ignore")

    merge_ready: MergeReady | None = None
    active: bool = True
    auto_fix: bool = False
    address_comments: bool = True
    conflicting: bool = False
    seen_comments: dict[str, str] = Field(default_factory=dict)
    comment_wakes: int = 0
    fix_pushes: int = 0
    stopped_reason: str = ""
    head_sha: str = ""
    head_ref: str = ""
    ready_head_sha: str = ""
    green_at: str = ""
    # When the cron or a webhook last read the pull request's CI.
    checked_at: str = ""
    # When the head last moved; empty on watches from before it was kept.
    head_moved_at: str = ""
    # When the watch last started an agent run for a failure, which can rerun CI on the same head.
    dispatched_at: str = ""
    sent_head_sha: str = ""
    ready_dispatch_errors: int = 0
    installation_id: int | None = None
    run_config: dict[str, Any] = Field(default_factory=dict)
    source_context: SourceContext = Field(default_factory=SourceContext)
    retry_count: int = 0
    queued: bool = False
    dequeue_id: str = ""
    dequeue_count: int = 0
    sent_failures: set[str] = Field(default_factory=set)
    delivery_ids: list[str] = Field(default_factory=list)
    alert_keys: list[str] = Field(default_factory=list)
    evaluation_errors: int = 0
    queue_unknown_reads: int = 0
    cron_id: str | None = None
    created_at: str = ""
    updated_at: str = ""


class BabySitWatch(BabySitState):
    key: str
    task_id: UUID | None = None
    # The thread the watch wakes: the starting thread until it joins a task,
    # then that task's coordinator.
    thread_id: str = ""
    owner: str = ""
    repo: str = ""
    pr_number: int = 0
    pr_url: str = ""

    def state(self) -> JsonObject:
        return self.model_dump(mode="json", include=set(BabySitState.model_fields))

    async def finish_at_fix_limit(self) -> str:
        return await _finish_watch(
            self,
            f"*Auto-fix stopped:* {self.pr_url} still needs fixes after "
            f"{MAX_CONSECUTIVE_FIX_PUSHES} consecutive auto-fix attempts.",
            reason=f"Reached {MAX_CONSECUTIVE_FIX_PUSHES} consecutive auto-fix attempts",
        )

    def summary(self) -> AutoFixSummary:
        return AutoFixSummary(
            active=self.active and self.auto_fix,
            address_comments=self.address_comments,
            stopped_reason=self.stopped_reason or None,
        )

    def handles_comments(self) -> bool:
        return self.active and self.auto_fix and self.address_comments

    async def join_task(self, *, title: str) -> None:
        """Join the starting thread's task, making it a new task's coordinator when it has none."""
        task = await Task.for_thread(self.thread_id, title=title)
        self.task_id = task.id
        self.thread_id = task.require_coordinator()

    async def belongs_to(self, thread_id: str) -> bool:
        """Whether ``thread_id`` is part of the task this watch works for."""
        if self.merge_ready is not None:
            return bool(self.merge_ready.thread_id) and thread_id == self.merge_ready.thread_id
        context = await TaskMembership.context_for_thread(thread_id)
        return context is not None and context.task.id == self.task_id

    def follow(self, head_sha: str, head_ref: str) -> None:
        """Track the pull request's head, starting the new commit's CI afresh when it moved."""
        if head_ref:
            self.head_ref = head_ref
        if head_sha == self.head_sha:
            self.head_moved_at = self.head_moved_at or now_iso()
            return
        self.head_sha = head_sha
        self.head_moved_at = now_iso()
        self.ready_head_sha = ""
        self.green_at = ""
        self.ready_dispatch_errors = 0
        self.retry_count = 0
        self.dequeue_count = 0
        self.conflicting = False
        self.comment_wakes = 0
        self.alert_keys = []

    async def stop(self, *, reason: str = "") -> None:
        canceled = True
        try:
            await queue.cancel_key(_watch_job_key(self.key))
        except Exception:
            canceled = False
            logger.warning(
                "Failed to delete baby-sit job", extra={"watch_key": self.key}, exc_info=True
            )
        if not canceled or (reason and self.auto_fix):
            self.active = False
            if reason and self.auto_fix:
                self.stopped_reason = reason[:240]
            await WATCHES.save(self)
            return
        await WATCHES.delete(self.key)

    def resting(self) -> bool:
        """Whether the cron can skip this watch: its CI was read recently enough.

        A push clears ``green_at``, so a green head rests only until the next commit.
        """
        if not self.active:
            return False
        now = datetime.now(UTC)
        green_at = parse_iso(self.green_at)
        if green_at is not None and now - green_at < READY_RECHECK:
            return True
        checked_at = parse_iso(self.checked_at)
        return checked_at is not None and now - checked_at < PENDING_RECHECK

    def idle(self) -> bool:
        """Whether nobody has pushed to the pull request, nor the watch rerun its CI, for
        ``IDLE_LIMIT``."""
        moved_at = parse_iso(self.head_moved_at)
        if moved_at is None:
            return False
        dispatched_at = parse_iso(self.dispatched_at)
        active_at = max(moved_at, dispatched_at) if dispatched_at else moved_at
        return datetime.now(UTC) - active_at >= IDLE_LIMIT

    def dispatch_config(self) -> dict[str, Any]:
        configurable = dict(self.run_config)
        configurable.update(
            {
                "source": configurable.get("source") or "github",
                "thread_id": self.thread_id,
                "repo": {"owner": self.owner, "name": self.repo},
                "pr_number": self.pr_number,
                "watch_key": self.key,
            }
        )
        return configurable

    async def dispatch(self, message: str, *, on_behalf_of: UUID | None = None) -> None:
        configurable = self.dispatch_config()
        await dispatch_agent_run(
            self.thread_id,
            message,
            configurable,
            source=str(configurable.get("source") or "github"),
            origin="github",
            on_behalf_of=on_behalf_of,
            thread_title=None,
            context=_WATCHER_CONTEXT,
            systems=[_WATCHER],
            metadata={},
            multitask_strategy="enqueue",
        )

    async def ensure_merge_ready_thread(self, intent: MergeReady, user: User) -> str:
        """Open the private recovery thread lazily, only when an agent run is needed."""
        if intent.thread_id:
            self.thread_id = intent.thread_id
            return intent.thread_id
        from openswe.threads.runs import create_dashboard_thread_record

        if not user.github_login:
            raise BabySitError("PR author has no linked GitHub login")
        title = f"Merge when ready: {self.key}"
        thread_id = str(uuid7())
        await create_dashboard_thread_record(
            thread_id,
            login=user.github_login,
            repo_config={"owner": self.owner, "name": self.repo},
            prompt=None,
            title=title,
            visibility="private",
            acts_as_person=True,
            extra_metadata={
                "admin_thread": False,
                "owner_user_id": str(user.id),
                "pr_url": self.pr_url,
                "pr_number": self.pr_number,
            },
        )
        intent.thread_id = thread_id
        self.thread_id = thread_id
        await self.join_task(title=title)
        await WATCHES.save(self)
        return thread_id

    async def notify_merge_ready(
        self, user: User | None, *, reason_key: str, title: str, body: str
    ) -> None:
        if user is None:
            return
        thread_id = self.merge_ready.thread_id if self.merge_ready is not None else ""
        url = (dashboard_thread_url(thread_id) if thread_id else "") or self.pr_url
        try:
            await AppNotification.send(
                user,
                key=f"merge-ready:{self.key}:{self.head_sha[:12]}:{reason_key}",
                title=title,
                body=body,
                url=url,
                fallback_text=f"{title}: {body} ({url})",
            )
        except Exception:
            logger.warning(
                "Failed to send merge-ready notification",
                extra={"watch_key": self.key, "reason": reason_key},
                exc_info=True,
            )

    async def finish_merge_ready(
        self, user: User | None, *, reason_key: str, title: str, body: str
    ) -> str:
        await self.stop()
        await self.notify_merge_ready(user, reason_key=reason_key, title=title, body=body)
        return "stopped"

    async def refresh_merge_ready_branch(
        self,
        intent: MergeReady,
        user: User,
        *,
        reason: str,
        mergeable: str | None,
    ) -> str:
        if not user.github_login:
            await self.stop()
            return "stopped"
        if mergeable == "UNKNOWN":
            self.checked_at = ""
            self.green_at = ""
            await WATCHES.save(self)
            return "pending"
        if intent.refreshes >= MAX_REFRESHES_PER_WATCH:
            return await self.finish_merge_ready(
                user,
                reason_key="refresh_limit",
                title=f"Merge when ready stopped for {self.key}",
                body=f"Branch update limit ({MAX_REFRESHES_PER_WATCH}) reached for {self.key}.",
            )
        prev_head = intent.refresh_head
        prev_reason = intent.refresh_reason
        prev_refreshes = intent.refreshes
        prev_dispatched = self.dispatched_at
        intent.refresh_head = self.head_sha
        intent.refresh_reason = reason
        intent.refreshes += 1
        self.dispatched_at = now_iso()
        self.green_at = ""
        await WATCHES.save(self)
        ref = GitHubPrRef(self.owner, self.repo, self.pr_number, self.pr_url)
        try:
            await intent.update_branch(user.github_login, ref, expected_head_sha=self.head_sha)
        except GitHubSignInRequired:
            await self.stop()
            return "stopped"
        except GitHubError as exc:
            status_code = exc.response.status_code
            if status_code == 422 and "expected head sha" in exc.message.lower():
                intent.refresh_head = prev_head
                intent.refresh_reason = prev_reason
                intent.refreshes = prev_refreshes
                self.dispatched_at = prev_dispatched
                self.checked_at = ""
                await WATCHES.save(self)
                return "pending"
            if 500 <= status_code < 600 or exc.rate_limited:
                intent.refresh_head = prev_head
                intent.refresh_reason = prev_reason
                intent.refreshes = prev_refreshes
                self.dispatched_at = prev_dispatched
                self.checked_at = ""
                return await _record_evaluation_error(
                    self, "branch update temporarily unavailable", retryable=True
                )
            logger.info(
                "GitHub refused merge-ready branch update",
                extra={"watch_key": self.key, "status_code": status_code},
            )
            detail = (
                f"GitHub denied permission to update {self.key}."
                if status_code in {401, 403, 404}
                else f"Could not cleanly update {self.key} from `{intent.base}`."
            )
            return await self.finish_merge_ready(
                user,
                reason_key="refresh_refused",
                title=f"Merge when ready stopped for {self.key}",
                body=detail,
            )
        except httpx2.TransportError:
            logger.warning(
                "Merge-ready branch update transport failed",
                extra={"watch_key": self.key},
                exc_info=True,
            )
            intent.refresh_head = prev_head
            intent.refresh_reason = prev_reason
            intent.refreshes = prev_refreshes
            self.dispatched_at = prev_dispatched
            self.checked_at = ""
            return await _record_evaluation_error(
                self, "branch update temporarily unavailable", retryable=True
            )
        return "updated"

    async def evaluate_merge_ready(
        self, intent: MergeReady, pull: PullRequestClient, ci: PullRequestCI, *, fresh: bool
    ) -> str:
        user = await intent.author(intent.user_id)
        if (
            not user
            or user.github_id != intent.author_id
            or not user.github_login
            or user.github_login != self.run_config.get("github_login")
        ):
            await self.stop()
            return "stopped"
        ref = GitHubPrRef(self.owner, self.repo, self.pr_number, self.pr_url)
        result = await intent.read_status(user.github_login, ref)
        status = result.value
        if status is None:
            if result.status in {"missing", "forbidden"}:
                await self.stop()
                return "stopped"
            return await _record_evaluation_error(
                self, "cannot verify Merge when ready", retryable=result.status == "transient"
            )
        if not status.allows(intent.author_id, pull.repo.full_name) or status.base != intent.base:
            if (
                (self.queued or self.queue_removal(ci) is not None)
                and not status.queued
                and status.enabler_id is None
                and status.state == "OPEN"
                and not status.draft
                and status.base == intent.base
            ):
                return await self.finish_merge_ready(
                    user,
                    reason_key="dequeued",
                    title=f"Merge when ready stopped for {self.key}",
                    body=f"{self.key} left the merge queue and needs your attention.",
                )
            await self.stop()
            return "stopped"
        if status.head != ci.head_sha or ci.base_ref != intent.base:
            self.checked_at = ""
            self.green_at = ""
            await WATCHES.save(self)
            return "pending"
        self.queued = status.queued
        if status.queued or ci.queued is True:
            self.evaluation_errors = 0
            await WATCHES.save(self)
            return "queued"
        if self.idle():
            return await self.finish_merge_ready(
                user,
                reason_key="idle",
                title=f"Merge when ready paused for {self.key}",
                body=(
                    f"No pushes, branch updates, or CI reruns happened on {self.key} "
                    f"for {IDLE_LIMIT.days} days."
                ),
            )
        checks = CommitChecks.of(ci.checks)
        self.evaluation_errors = 0
        self.forget_recovered(checks.failures)
        failures = self.failures_to_send(checks.failures, has_pending=checks.has_pending)
        if failures:
            self.green_at = ""
            if self.retry_count >= MAX_RETRIES_PER_HEAD:
                return await self.finish_merge_ready(
                    user,
                    reason_key="retry_limit",
                    title=f"Merge when ready stopped for {self.key}",
                    body=(
                        f"Flaky rerun limit ({MAX_RETRIES_PER_HEAD}) reached for {self.key} "
                        f"at {self.head_sha[:12]}."
                    ),
                )
            await self.ensure_merge_ready_thread(intent, user)
            prev_sent = set(self.sent_failures)
            prev_sent_head = self.sent_head_sha
            prev_dispatched = self.dispatched_at
            self.record_sent(failures)
            await WATCHES.save(self)
            try:
                await self.dispatch(
                    prompt(
                        "runs/merge-ready",
                        pr_url=self.pr_url,
                        head=self.head_sha,
                        author=intent.author_id,
                        retries=self.retry_count,
                        limit=MAX_RETRIES_PER_HEAD,
                    ),
                    on_behalf_of=intent.user_id,
                )
            except (Exception, asyncio.CancelledError) as exc:
                self.sent_failures = prev_sent
                self.sent_head_sha = prev_sent_head
                self.dispatched_at = prev_dispatched
                self.checked_at = ""
                if isinstance(exc, asyncio.CancelledError):
                    await asyncio.shield(WATCHES.save(self))
                    raise
                logger.warning(
                    "Failed to dispatch merge-ready failure recovery",
                    extra={"watch_key": self.key},
                    exc_info=True,
                )
                return await _record_evaluation_error(
                    self, "could not dispatch Merge when ready recovery"
                )
            return "dispatched"
        if checks.has_pending or checks.failures or self.awaiting_first_check(checks):
            self.green_at = ""
            await WATCHES.save(self)
            return "watching"
        if (
            checks.state == "blocked"
            or status.merge_state == "DIRTY"
            or status.mergeable == "CONFLICTING"
        ):
            return await self.finish_merge_ready(
                user,
                reason_key="blocked",
                title=f"Merge when ready stopped for {self.key}",
                body=f"Conflicts or blocked checks need your attention on {self.key}.",
            )
        refresh_reason = ""
        if status.merge_state == "BEHIND":
            refresh_reason = "GitHub requires a branch update"
        elif status.merge_state == "BLOCKED" and intent.refresh_head != self.head_sha:
            required = await RequiredCheck.for_branch(pull.repo, ci.base_ref, recent=True)
            if required is None:
                return await _record_evaluation_error(self, "required checks unavailable")
            checks = await checks.with_required_apps(pull.repo, ci.head_sha, required, fresh=fresh)
            if checks.has_pending:
                self.green_at = ""
                await WATCHES.save(self)
                return "watching"
            if checks.unreported(required):
                refresh_reason = "Required checks are missing"
        if refresh_reason and intent.refresh_head != self.head_sha:
            return await self.refresh_merge_ready_branch(
                intent, user, reason=refresh_reason, mergeable=status.mergeable
            )
        self.green_at = now_iso()
        await WATCHES.save(self)
        return "watching"

    def awaiting_first_check(self, checks: CommitChecks) -> bool:
        """Whether the head has no CI yet and may still be waiting for its first check."""
        moved_at = parse_iso(self.head_moved_at)
        return (
            not (checks.runs or checks.statuses)
            and moved_at is not None
            and datetime.now(UTC) - moved_at < FIRST_CHECK_GRACE
        )

    def queue_removal(self, ci: PullRequestCI) -> QueueRemoval | None:
        started = parse_iso(self.created_at)
        removal = ci.queue_removal
        if ci.queued is False and removal and started and removal.created_at >= started:
            return removal
        return None

    async def recover_dequeue(self, removal: QueueRemoval) -> str:
        if self.dequeue_count >= MAX_DEQUEUES_PER_HEAD:
            return await _finish_watch(
                self,
                f"*`/baby-sit` stopped:* {self.pr_url} keeps leaving the merge queue on the "
                f"same head after {MAX_DEQUEUES_PER_HEAD} recovery attempts. Check the latest "
                "queue removal before requeueing.",
            )
        try:
            await self.dispatch(
                prompt("runs/baby-sit-dequeued", pr_url=self.pr_url, removal_id=removal.id)
            )
        except Exception:
            logger.warning("Failed to dispatch baby-sit dequeue for %s", self.key, exc_info=True)
            self.checked_at = ""
            return await _record_evaluation_error(self, "could not resume after a queue removal")
        self.dequeue_id = removal.id
        self.dequeue_count += 1
        self.dispatched_at = now_iso()
        self.evaluation_errors = 0
        await WATCHES.save(self)
        return "dispatched"

    def forget_recovered(self, failures: list[CheckFailure]) -> None:
        if self.sent_head_sha != self.head_sha:
            self.sent_failures = set()
        # A status sent before its key held its post time is the same failure, not a new one.
        self.sent_failures |= {
            failure.occurrence
            for failure in failures
            if failure.run_id is None and failure.status_context in self.sent_failures
        }
        self.sent_failures &= {failure.occurrence for failure in failures}

    def failures_to_send(
        self, failures: list[CheckFailure], *, has_pending: bool
    ) -> list[CheckFailure]:
        failing = {failure.occurrence: failure for failure in failures}
        new = failing.keys() - self.sent_failures
        if not new or (self.sent_head_sha == self.head_sha and has_pending):
            return []
        return [failing[occurrence] for occurrence in sorted(new)]

    def record_sent(self, failures: list[CheckFailure]) -> None:
        self.sent_failures |= {failure.occurrence for failure in failures}
        self.sent_head_sha = self.head_sha
        self.dispatched_at = now_iso()

    def is_new_comment(self, comment: AutoFixComment) -> bool:
        if comment.action != "edited":
            incoming = parse_iso(comment.event_at)
            started = parse_iso(self.created_at)
            if incoming is not None and started is not None and incoming < started:
                return False
            if (
                comment.review_id is not None
                and f"review:{comment.review_id}" in self.seen_comments
            ):
                return False
        return self.seen_comments.get(comment.comment_id) != comment.revision

    def record_comment(self, comment: AutoFixComment, *, dispatched: bool = True) -> None:
        seen = dict(self.seen_comments)
        seen[comment.comment_id] = comment.revision
        if comment.review_id is not None and comment.action != "edited":
            seen[f"review:{comment.review_id}"] = comment.revision
        if len(seen) > MAX_SEEN_COMMENTS:
            seen = dict(list(seen.items())[-MAX_SEEN_COMMENTS:])
        self.seen_comments = seen
        if dispatched:
            self.comment_wakes += 1
            self.dispatched_at = now_iso()

    async def comment_prompt(self, comment: AutoFixComment) -> str:
        blocks = [comment.quoted]
        if comment.review_id is not None and comment.action != "edited":
            async with GitHubClient.as_app(
                self.owner, self.repo, installation_id=self.installation_id
            ) as github:
                inline = (
                    await github.repo(self.owner, self.repo)
                    .pull_request(self.pr_number)
                    .review_inline_comments(comment.review_id)
                )
            for item in inline:
                if item.get("in_reply_to_id") or (
                    comment.comment_id == f"review_comment:{item.get('id')}"
                ):
                    continue
                body = str(item.get("body") or "").strip()
                if not body or AutoFixComment.is_placeholder(body):
                    continue
                header = _prompt_scalar(item.get("html_url") or item.get("path") or "", 500)
                blocks.append(
                    "\n".join([f"> {header}", *(f"> {ln}" for ln in body[:4000].splitlines())])
                )
        return prompt(
            "runs/auto-fix-comment",
            pr_url=self.pr_url,
            author=_prompt_scalar(comment.author, 100),
            quoted=fence_github_comment_body("\n\n".join(blocks), registered=False),
        )

    def failure_prompt(
        self, failures: list[CheckFailure], *, expedited: bool, recovering_queue: bool
    ) -> str:
        lines = []
        for failure in failures:
            name = _prompt_scalar(failure.name, 200)
            conclusion = _prompt_scalar(failure.conclusion, 50)
            url = _prompt_scalar(failure.url, 500)
            lines.append(f"- {name} ({conclusion})" + (f" — {url}" if url else ""))
        return prompt(
            "runs/baby-sit-failure",
            auto_fix=self.auto_fix,
            pr_url=self.pr_url,
            head_sha=self.head_sha,
            retry_count=self.retry_count,
            max_retries=MAX_RETRIES_PER_HEAD,
            signals="\n".join(lines),
            expedited=expedited,
            recovering_queue=recovering_queue,
        )

    @classmethod
    async def arm_for_new_pr(
        cls,
        *,
        requester: str,
        author_token: str | None,
        thread_id: str,
        owner: str,
        repo: str,
        pr: Mapping[str, object],
        run_config: dict[str, Any],
        source_context: SourceContext,
    ) -> bool:
        """Arm Auto-Fix server-side when the PR owner enabled ``auto_fix_new_prs``."""
        author = pr.get("user")
        login = author.get("login") if isinstance(author, Mapping) else None
        number, url = pr.get("number"), pr.get("html_url")
        raw_head = pr.get("head")
        head: Mapping[str, object] = raw_head if isinstance(raw_head, Mapping) else {}
        head_sha, head_ref = str(head.get("sha") or ""), str(head.get("ref") or "")
        if (
            not author_token
            or not requester
            or not thread_id
            or not isinstance(login, str)
            or not login.strip()
            or not isinstance(number, int)
            or not isinstance(url, str)
            or not head_sha
            or not head_ref
        ):
            return False
        from openswe.dashboard.profiles import get_profile
        from openswe.dashboard.user_preferences import get_user_preferences
        from openswe.github.app import get_github_app_installation_id_for_repo

        try:
            if (await get_profile(login) or {}).get("experimental_auto_fix") is not True:
                return False
            if not (await get_user_preferences(login)).get("auto_fix_new_prs"):
                return False
            async with GitHubClient.connect(token=author_token) as github:
                repository = github.repo(owner, repo)
                if not await repository.can_write(login):
                    return False
                if requester.lower() != login.lower() and not await repository.can_write(requester):
                    return False
            installation_id = await get_github_app_installation_id_for_repo(owner, repo)
            if installation_id is None:
                return False
            await start_watch(
                pr_ref=GitHubPrRef(owner=owner, repo=repo, number=number, url=url),
                title=str(pr.get("title") or url),
                head_sha=head_sha,
                head_ref=head_ref,
                installation_id=installation_id,
                thread_id=thread_id,
                run_config=run_config,
                source_context=source_context,
                auto_fix=True,
            )
            return True
        except Exception:
            logger.warning(
                "Failed to auto-arm Auto-Fix for newly opened pull request",
                extra={"pr_repo_full_name": f"{owner}/{repo}", "pr_number": number},
                exc_info=True,
            )
            return False


class BabySitWatches:
    """Watches, each kept on its pull request beside the task it works for."""

    async def get(self, key: str) -> BabySitWatch | None:
        full_name, _, number = key.rpartition("#")
        async with postgres.session() as session:
            row = (
                await session.execute(
                    self._select().where(
                        Repository.key == full_name, PullRequest.number == int(number)
                    )
                )
            ).first()
        return None if row is None else self._watch(row)

    async def summaries_for(
        self, prs: Sequence[tuple[str, int]]
    ) -> dict[tuple[str, int], AutoFixSummary]:
        """Auto-Fix summaries keyed by lowercased ``(repo_full_name, number)``."""
        keys = list(
            dict.fromkeys((repo_full_name.lower(), number) for repo_full_name, number in prs)
        )
        if not keys:
            return {}
        async with postgres.session() as session:
            rows = (
                await session.execute(
                    self._select().where(tuple_(Repository.key, PullRequest.number).in_(keys))
                )
            ).all()
        return {
            (f"{watch.owner}/{watch.repo}", watch.pr_number): watch.summary()
            for row in rows
            for watch in (self._watch(row),)
            if watch.auto_fix
        }

    async def list_active(
        self, *, owner: str | None = None, repo: str | None = None, thread_id: str | None = None
    ) -> list[BabySitWatch]:
        query = self._select().where(
            PullRequest.task_state[_STATE_KEY]["active"].as_boolean().is_(True)
        )
        if owner and repo:
            query = query.where(Repository.key == f"{owner}/{repo}".strip().lower())
        if thread_id:
            query = query.where(Task.coordinator_thread_id == thread_id)
        async with postgres.session() as session:
            rows = (await session.execute(query.order_by(Repository.key, PullRequest.number))).all()
        return [self._watch(row) for row in rows]

    async def save(self, watch: BabySitWatch) -> BabySitWatch:
        watch.updated_at = now_iso()
        merged = func.coalesce(PullRequest.task_state, literal({}, JSONB)).op("||")(
            literal({_STATE_KEY: watch.state()}, JSONB)
        )
        values = {"task_state": merged}
        if watch.task_id is not None:
            values["task_id"] = watch.task_id
        if not await self._update(watch.key, values):
            await PullRequest(owner=watch.owner, repo=watch.repo, number=watch.pr_number).ensure()
            if not await self._update(watch.key, values):
                raise RuntimeError(f"pull request {watch.pr_url} vanished while saving its watch")
        return watch

    async def delete(self, key: str) -> None:
        remaining = PullRequest.task_state.op("-")(_STATE_KEY)
        await self._update(key, {"task_state": func.nullif(remaining, literal({}, JSONB))})

    @staticmethod
    def _select() -> Select[str, str, int, UUID | None, JsonObject | None, str | None]:
        return (
            select(
                PullRequest.owner,
                PullRequest.repo,
                PullRequest.number,
                PullRequest.task_id,
                PullRequest.task_state,
                Task.coordinator_thread_id,
            )
            .join(Repository, Repository.id == PullRequest.repository_id)
            .outerjoin(Task, Task.id == PullRequest.task_id)
            .where(PullRequest.task_state.has_key(_STATE_KEY))
        )

    @staticmethod
    def _watch(
        row: Row[str, str, int, UUID | None, JsonObject | None, str | None],
    ) -> BabySitWatch:
        owner, repo, number, task_id, task_state, coordinator = row.tuple()
        watch = BabySitWatch.model_validate(
            {
                **(task_state or {}).get(_STATE_KEY, {}),
                "key": watch_key(owner, repo, number),
                "task_id": task_id,
                "thread_id": coordinator or "",
                "owner": owner.lower(),
                "repo": repo.lower(),
                "pr_number": number,
                "pr_url": f"https://github.com/{owner}/{repo}/pull/{number}",
            }
        )
        if watch.merge_ready is not None:
            watch.thread_id = watch.merge_ready.thread_id
        return watch

    @staticmethod
    async def _update(key: str, values: Mapping[str, object]) -> bool:
        full_name, _, number = key.rpartition("#")
        repository_id = select(Repository.id).where(Repository.key == full_name).scalar_subquery()
        async with postgres.session() as session:
            updated = await session.scalar(
                update(PullRequest)
                .where(
                    PullRequest.repository_id == repository_id, PullRequest.number == int(number)
                )
                .values(**values)
                .returning(PullRequest.id)
            )
        return updated is not None


WATCHES = BabySitWatches()


def watch_key(owner: str, repo: str, pr_number: int) -> str:
    return f"{owner.strip().lower()}/{repo.strip().lower()}#{pr_number}"


def _watch_job_key(key: str) -> str:
    return f"{WATCH_JOB_KIND}:{key}"


async def _ensure_watch_job(key: str) -> str:
    job = await queue.schedule(
        WATCH_JOB_KIND,
        {"watch_key": key},
        cron=WATCH_SCHEDULE,
        key=_watch_job_key(key),
        metadata={"kind": WATCH_CRON_KIND, "watch_key": key},
    )
    return str(job.id)


async def adopt_agent_server_cron(key: str) -> bool:
    """Move an active watch's Agent Server cron onto a job; ``False`` once it has stopped."""
    async with _watch_lock(key, wait=WATCH_LOCK_WAIT):
        watch = await WATCHES.get(key)
        if watch is None or not watch.active:
            return False
        watch.cron_id = await _ensure_watch_job(key)
        await WATCHES.save(watch)
        return True


async def start_watch(
    *,
    pr_ref: GitHubPrRef,
    title: str,
    head_sha: str,
    head_ref: str,
    installation_id: int | None,
    thread_id: str,
    run_config: dict[str, Any],
    source_context: SourceContext,
    auto_fix: bool = False,
    address_comments: bool | None = None,
) -> BabySitWatch:
    key = watch_key(pr_ref.owner, pr_ref.repo, pr_ref.number)
    async with _watch_lock(key, wait=WATCH_LOCK_WAIT):
        existing = await WATCHES.get(key)
        if existing and existing.active:
            if existing.merge_ready is not None:
                if auto_fix:
                    raise BabySitError(
                        "Cannot enable Auto-Fix while Merge when ready is watching this pull request"
                    )
                if await existing.belongs_to(thread_id):
                    return existing
            elif not await existing.belongs_to(thread_id):
                raise WatchOwnedElsewhere

        now = now_iso()
        carried = (
            existing
            if existing is not None and existing.active and existing.head_sha == head_sha
            else None
        )
        watch = BabySitWatch(
            key=key,
            active=True,
            auto_fix=auto_fix or (existing.auto_fix if existing and existing.active else False),
            address_comments=(
                address_comments
                if address_comments is not None
                else (existing.address_comments if existing and existing.active else True)
            ),
            conflicting=carried.conflicting if carried else False,
            seen_comments=dict(carried.seen_comments) if carried else {},
            comment_wakes=0,
            fix_pushes=0,
            stopped_reason="",
            thread_id=thread_id,
            owner=pr_ref.owner.lower(),
            repo=pr_ref.repo.lower(),
            pr_number=pr_ref.number,
            pr_url=pr_ref.url,
            head_sha=head_sha,
            head_ref=head_ref,
            installation_id=installation_id,
            run_config=run_config,
            source_context=source_context,
            head_moved_at=carried.head_moved_at if carried else now,
            dispatched_at=carried.dispatched_at if carried else "",
            ready_head_sha=carried.ready_head_sha if carried else "",
            sent_head_sha=carried.sent_head_sha if carried else "",
            ready_dispatch_errors=carried.ready_dispatch_errors if carried else 0,
            retry_count=carried.retry_count if carried else 0,
            queued=existing.queued if existing else False,
            dequeue_id=existing.dequeue_id if existing else "",
            dequeue_count=carried.dequeue_count if carried else 0,
            sent_failures=set(carried.sent_failures) if carried else set(),
            delivery_ids=list(carried.delivery_ids) if carried else [],
            alert_keys=list(carried.alert_keys) if carried else [],
            evaluation_errors=0,
            cron_id=existing.cron_id if existing else None,
            created_at=existing.created_at if existing else now,
            updated_at=now,
        )
        await watch.join_task(title=title)
        watch = await WATCHES.save(watch)
        try:
            watch.cron_id = await _ensure_watch_job(key)
            return await WATCHES.save(watch)
        except Exception:
            if existing is None:
                try:
                    await queue.cancel_key(_watch_job_key(key))
                except Exception:
                    logger.warning(
                        "Failed to roll back baby-sit job", extra={"watch_key": key}, exc_info=True
                    )
                await WATCHES.delete(key)
            raise


async def stop_watch(
    key: str, *, thread_id: str | None = None, auto_fix_only: bool = False
) -> bool:
    async with _watch_lock(key, wait=WATCH_LOCK_WAIT):
        watch = await WATCHES.get(key)
        if not watch or (auto_fix_only and not watch.auto_fix):
            return False
        if thread_id is not None and not await watch.belongs_to(thread_id):
            raise WatchOwnedElsewhere
        await watch.stop()
        return True


async def _notify_watch(
    watch: BabySitWatch, message: str, *, notice: SlackNotice | None = None
) -> bool:
    """Post ``message`` where the watch was started, unless an expedited card owns that thread.

    An expedited review's thread only ever carries its card; returning ``False``
    hands terminal outcomes to the agent instead.
    """
    if watch.merge_ready:
        return False
    if await _review_card(watch) is not None:
        logger.info(
            "Suppressed baby-sit notice for an expedited review", extra={"watch_key": watch.key}
        )
        return False
    context = watch.source_context
    try:
        destination = context.slack_location
        if destination is not None:
            return await post_slack_thread_reply(
                destination[0], destination[1], message, notice=notice
            )
        issue_number = context.github_issue.number if context.github_issue else None
        if issue_number is None:
            configured_number = watch.run_config.get("pr_number")
            issue_number = configured_number if isinstance(configured_number, int) else None
        source_repo = watch.run_config.get("source_repo")
        repo = (
            source_repo
            if isinstance(source_repo, dict)
            else {
                "owner": watch.owner,
                "name": watch.repo,
            }
        )
        source_installation_id = watch.run_config.get("source_installation_id")
        token = await get_github_app_installation_token(
            installation_id=(
                source_installation_id
                if isinstance(source_installation_id, int)
                else watch.installation_id
            )
        )
        if issue_number is not None and token:
            return await post_github_comment(repo, issue_number, message, token=token)
    except Exception:
        logger.warning("Failed to notify source for %s", watch.key, exc_info=True)
        return False
    return False


async def _finish_watch(watch: BabySitWatch, message: str, *, reason: str = "") -> str:
    if watch.merge_ready is not None:
        user = await User.get(watch.merge_ready.user_id)
        return await watch.finish_merge_ready(
            user,
            reason_key="stopped",
            title=f"Merge when ready stopped for {watch.key}",
            body=message,
        )
    # The agent owning a Slack thread is the only thing that posts in it.
    notified = watch.source_context.slack_location is None and await _notify_watch(watch, message)
    if not notified:
        try:
            configurable = watch.dispatch_config()
            await dispatch_agent_run(
                watch.thread_id,
                f"/baby-sit --terminal {watch.pr_url}\n\n{message}",
                configurable,
                source=str(configurable.get("source") or "dashboard"),
                origin=str(configurable.get("origin") or "automation"),
                thread_title=None,
                context=_WATCHER_CONTEXT,
                systems=[_WATCHER],
                metadata={},
                multitask_strategy="enqueue",
            )
        except Exception:
            logger.warning("Failed to dispatch terminal baby-sit update for %s", watch.key)
    await watch.stop(reason=reason)
    return "stopped"


async def _review_card(watch: BabySitWatch) -> HumanReviewRequest | None:
    try:
        approval = await HumanReviewRequest.active_for(watch.owner, watch.repo, watch.pr_number)
    except Exception:
        logger.warning("Expedited review lookup failed for %s", watch.key, exc_info=True)
        return None
    return (
        approval
        if approval is not None
        and approval.kind == "expedited"
        and approval.thread_id in {"", watch.thread_id}
        else None
    )


async def _finish_ready(watch: BabySitWatch, *, removal: QueueRemoval | None = None) -> str:
    """Report each green head once while continuing to watch future commits."""
    watch.green_at = now_iso()
    if not watch.conflicting:
        watch.fix_pushes = 0
    watch.comment_wakes = 0
    approval = await _review_card(watch)
    if (approval is not None and approval.awaiting_ready) or watch.ready_head_sha == watch.head_sha:
        await WATCHES.save(watch)
        return "watching"
    if watch.auto_fix and approval is None and removal is None:
        watch.ready_head_sha = watch.head_sha
        await WATCHES.save(watch)
        return "watching"
    try:
        await watch.dispatch(
            prompt(
                "runs/baby-sit-ready",
                pr_url=watch.pr_url,
                head_sha=watch.head_sha,
                expedited=approval is not None,
                removal_id=removal.id if removal else None,
            )
        )
    except Exception:
        logger.warning("Failed to dispatch baby-sit ready wakeup for %s", watch.key, exc_info=True)
        watch.ready_dispatch_errors += 1
        # Retry on the next poll instead of resting through the hour.
        watch.green_at = ""
        watch.checked_at = ""
        await WATCHES.save(watch)
        if watch.ready_dispatch_errors >= MAX_EVALUATION_ERRORS:
            return await _finish_watch(
                watch,
                f"*`/baby-sit` stopped:* {watch.pr_url} finished CI without a failure, but "
                f"Robin could not resume its agent after {MAX_EVALUATION_ERRORS} attempts. "
                "Check the agent service and restart the CI watch; nothing was merged.",
            )
        return "error"
    watch.ready_dispatch_errors = 0
    watch.ready_head_sha = watch.head_sha
    await WATCHES.save(watch)
    return "watching"


def _prompt_scalar(value: Any, limit: int) -> str:
    return " ".join(str(value).split())[:limit]


async def _record_evaluation_error(
    watch: BabySitWatch, detail: str, *, retryable: bool = False
) -> str:
    if retryable:
        await WATCHES.save(watch)
        return "error"
    errors = watch.evaluation_errors + 1
    watch.evaluation_errors = errors
    await WATCHES.save(watch)
    if errors < MAX_EVALUATION_ERRORS:
        return "error"
    return await _finish_watch(
        watch,
        f"*`/baby-sit` stopped:* {watch.pr_url} could not be evaluated after "
        f"{MAX_EVALUATION_ERRORS} attempts ({detail}).",
        reason=detail[:240],
    )


async def stop_after_refusal(thread_id: str) -> list[str]:
    """Stop the watches that wake ``thread_id``, after its model provider blocked a run there.

    The blocked request is often the conversation summary, which every later run on the
    thread repeats, so each CI wakeup would fail the same way. Returns the stopped
    watches' pull request URLs.
    """
    stopped = []
    for found in await WATCHES.list_active(thread_id=thread_id):
        try:
            async with _watch_lock(found.key, wait=WATCH_LOCK_WAIT):
                watch = await WATCHES.get(found.key)
                if watch is None or not watch.active or watch.thread_id != thread_id:
                    continue
                await watch.stop()
        except WatchBusy:
            logger.warning(
                "Could not stop a baby-sit watch after a blocked run",
                extra={"watch_key": found.key},
            )
            continue
        # Another agent run can't carry the note: it would be blocked the same way.
        if watch.merge_ready is not None:
            user = await User.get(watch.merge_ready.user_id)
            await watch.notify_merge_ready(
                user,
                reason_key="refused",
                title=f"Merge when ready stopped for {watch.key}",
                body="The model provider blocked Robin's recovery run for this pull request.",
            )
        elif not await _notify_watch(
            watch,
            f"*`/baby-sit` stopped:* the model provider blocked Robin's last run here, so "
            f"waking it for {watch.pr_url}'s CI would fail the same way. Pick a different "
            "model or start a new thread, then run `/baby-sit` again.",
            notice=SlackNotice(kind="baby_sit_stopped", key=f"{watch.key}:{watch.created_at}"),
        ):
            logger.warning(
                "Stopped a baby-sit watch after a blocked run without telling anyone",
                extra={"watch_key": watch.key},
            )
        stopped.append(watch.pr_url)
    return stopped


async def evaluate_watch(key: str) -> str:
    """Poll a watch from its cron; CI webhooks wake a resting watch, so the cron rechecks it slowly."""
    try:
        async with _watch_lock(key):
            watch = await WATCHES.get(key)
            if watch is not None and watch.resting():
                return "resting"
            return await _evaluate_watch(watch)
    except WatchBusy:
        return "busy"


async def _evaluate_watch(watch: BabySitWatch | None, *, fresh: bool = False) -> str:
    if not watch:
        return "missing"
    if not watch.active:
        await watch.stop()
        return "stopped"
    if watch.installation_id is None:
        return await _record_evaluation_error(watch, "GitHub token unavailable")
    try:
        async with GitHubClient.as_app(installation_id=watch.installation_id) as github:
            return await _evaluate_pull(
                watch,
                github.repo(watch.owner, watch.repo).pull_request(watch.pr_number),
                fresh=fresh,
            )
    except GitHubAppUnavailable as exc:
        return await _record_evaluation_error(watch, str(exc), retryable=exc.retryable)


async def _evaluate_pull(watch: BabySitWatch, pull: PullRequestClient, *, fresh: bool) -> str:
    key = watch.key
    result = await read_result(pull.ci(fresh=fresh))
    ci = result.value
    if ci is None:
        detail = {
            "missing": "pull request not found or hidden from the GitHub App (404)",
            "forbidden": "GitHub denied access to the pull request or its checks (401/403)",
        }.get(result.status, f"pull request or CI status unavailable ({result.status})")
        return await _record_evaluation_error(watch, detail, retryable=result.status == "transient")
    if ci.state != "open":
        if watch.merge_ready is None and ci.merged and (watch.queued or watch.dequeue_id):
            return await _finish_watch(watch, f"*`/baby-sit`:* {watch.pr_url} merged.")
        await watch.stop()
        return "stopped"

    head_sha = ci.head_sha
    watch.follow(head_sha, ci.head_ref)
    watch.checked_at = now_iso()
    if watch.merge_ready:
        return await watch.evaluate_merge_ready(watch.merge_ready, pull, ci, fresh=fresh)
    if ci.queued is None and watch.queued:
        watch.evaluation_errors = 0
        if watch.queue_unknown_reads < MAX_EVALUATION_ERRORS:
            watch.queue_unknown_reads += 1
            if watch.queue_unknown_reads == MAX_EVALUATION_ERRORS:
                try:
                    await watch.dispatch(prompt("runs/baby-sit-queue-unknown", pr_url=watch.pr_url))
                except Exception:
                    watch.queue_unknown_reads -= 1
                    logger.warning(
                        "Failed to report lost queue visibility for %s", key, exc_info=True
                    )
        await WATCHES.save(watch)
        return "queue_unknown"
    if ci.queued is not None:
        watch.queued = ci.queued
        watch.queue_unknown_reads = 0
    if watch.queued:
        watch.evaluation_errors = 0
        await WATCHES.save(watch)
        return "queued"

    removal = watch.queue_removal(ci)
    if removal and removal.id != watch.dequeue_id:
        watch.green_at = ""
        if watch.ready_head_sha == head_sha:
            checks = CommitChecks.of(ci.checks)
            required = (
                await RequiredCheck.for_branch(pull.repo, ci.base_ref, recent=True)
                if checks.state == "success" and ci.base_ref
                else None
            )
            if required is not None:
                checks = await checks.with_required_apps(pull.repo, head_sha, required, fresh=fresh)
            if required is None or checks.state != "success" or checks.unreported(required):
                watch.ready_head_sha = ""
        return await watch.recover_dequeue(removal)
    if watch.idle():
        label = "Auto-fix" if watch.auto_fix else "`/baby-sit`"
        return await _finish_watch(
            watch,
            f"*{label} stopped:* nobody has pushed to {watch.pr_url} or rerun its CI for "
            f"{IDLE_LIMIT.days} days. Restart {label} after the next push.",
            reason=f"Inactive for {IDLE_LIMIT.days} days",
        )

    if watch.auto_fix:
        if ci.conflicting and not watch.conflicting:
            if watch.fix_pushes >= MAX_CONSECUTIVE_FIX_PUSHES:
                return await watch.finish_at_fix_limit()
            try:
                await watch.dispatch(
                    prompt(
                        "runs/auto-fix-conflict",
                        pr_url=watch.pr_url,
                        head_sha=watch.head_sha,
                        base_ref=_prompt_scalar(ci.base_ref, 200),
                    )
                )
            except Exception:
                await WATCHES.save(watch)
                logger.warning("Failed to dispatch auto-fix conflict for %s", key, exc_info=True)
                return "error"
            watch.conflicting = True
            watch.fix_pushes += 1
            watch.comment_wakes = 0
            watch.dispatched_at = now_iso()
            watch.evaluation_errors = 0
            await WATCHES.save(watch)
            return "dispatched"
        if not ci.conflicting:
            watch.conflicting = False

    checks = CommitChecks.of(ci.checks)
    watch.evaluation_errors = 0
    watch.green_at = ""
    state = checks.state
    watch.forget_recovered(checks.failures)
    if removal and state != "success":
        watch.ready_head_sha = ""
    if state == "pending":
        await WATCHES.save(watch)
        return state
    if state == "success":
        if not ci.base_ref:
            return await _record_evaluation_error(watch, "base branch unavailable")
        required = await RequiredCheck.for_branch(pull.repo, ci.base_ref, recent=True)
        if required is None:
            return await _record_evaluation_error(watch, "required checks unavailable")
        checks = await checks.with_required_apps(pull.repo, ci.head_sha, required, fresh=fresh)
        if checks.state != "success" or checks.unreported(required):
            if removal:
                watch.ready_head_sha = ""
            await WATCHES.save(watch)
            return "pending"
        if watch.ready_head_sha != watch.head_sha:
            # A head is reported ready once, so confirm against the branch's current rules:
            # a check required since the cache was filled would otherwise never be waited on.
            required = await RequiredCheck.for_branch(pull.repo, ci.base_ref)
            if required is None:
                return await _record_evaluation_error(watch, "required checks unavailable")
            checks = await checks.with_required_apps(pull.repo, ci.head_sha, required, fresh=fresh)
            if checks.state != "success" or checks.unreported(required):
                await WATCHES.save(watch)
                return "pending"
        return await _finish_ready(watch, removal=removal)
    if state == "blocked":
        return await _finish_watch(
            watch,
            f"*`/baby-sit` needs owner triage:* {watch.pr_url} has terminal checks that "
            "are neither successful nor rerunnable failures.",
        )

    to_send = watch.failures_to_send(checks.failures, has_pending=checks.has_pending)
    if not to_send:
        await WATCHES.save(watch)
        return "duplicate"
    if watch.retry_count >= MAX_RETRIES_PER_HEAD:
        return await _finish_watch(
            watch,
            f"*`/baby-sit` stopped:* {watch.pr_url} is still failing after "
            f"{MAX_RETRIES_PER_HEAD} flaky reruns for `{head_sha[:12]}`.",
            reason=f"Reached {MAX_RETRIES_PER_HEAD} flaky reruns on {head_sha[:7]}",
        )
    if watch.auto_fix and watch.fix_pushes >= MAX_CONSECUTIVE_FIX_PUSHES:
        return await watch.finish_at_fix_limit()
    try:
        await watch.dispatch(
            watch.failure_prompt(
                to_send,
                expedited=await _review_card(watch) is not None,
                recovering_queue=removal is not None,
            )
        )
    except Exception:
        await WATCHES.save(watch)
        logger.warning("Failed to dispatch baby-sit failure for %s", key, exc_info=True)
        return "error"
    if watch.auto_fix:
        watch.fix_pushes += 1
        watch.comment_wakes = 0
    watch.record_sent(to_send)
    await WATCHES.save(watch)
    return "dispatched"


async def handle_ci_webhook(
    payload: dict[str, Any], event_type: str, *, delivery_id: str | None = None
) -> dict[str, int]:
    if not is_completed_ci_payload(payload, event_type):
        return {"matched": 0, "dispatched": 0}
    repository = payload.get("repository")
    owner_node = repository.get("owner") if isinstance(repository, dict) else None
    owner = owner_node.get("login") if isinstance(owner_node, dict) else None
    repo = repository.get("name") if isinstance(repository, dict) else None
    head_sha = head_sha_from_check_payload(payload, event_type)
    if (
        not isinstance(owner, str)
        or not owner
        or not isinstance(repo, str)
        or not repo
        or not head_sha
    ):
        return {"matched": 0, "dispatched": 0}

    branch = branch_from_check_payload(payload, event_type)
    repo_watches = await WATCHES.list_active(owner=owner, repo=repo)
    watches = [
        watch
        for watch in repo_watches
        if watch.head_sha == head_sha or (branch and watch.head_ref == branch)
    ]
    if not watches:
        return {"matched": 0, "dispatched": 0}
    installation = payload.get("installation")
    installation_id = installation.get("id") if isinstance(installation, dict) else None
    dispatched = 0
    for watch in watches:
        try:
            async with _watch_lock(watch.key):
                current = await WATCHES.get(watch.key)
                if not current or not current.active:
                    continue
                if isinstance(installation_id, int) and installation_id != current.installation_id:
                    current.installation_id = installation_id
                if delivery_id:
                    delivery_ids = list(current.delivery_ids)
                    if delivery_id in delivery_ids:
                        continue
                    current.delivery_ids = [*delivery_ids, delivery_id][-MAX_DELIVERY_IDS:]
                if await _evaluate_watch(await WATCHES.save(current), fresh=True) == "dispatched":
                    dispatched += 1
        except WatchBusy:
            continue
        except Exception:
            logger.warning(
                "Failed to evaluate a baby-sit watch for a CI webhook",
                extra={"watch_key": watch.key},
                exc_info=True,
            )
    return {"matched": len(watches), "dispatched": dispatched}


async def handle_pull_request_webhook(payload: dict[str, Any]) -> str:
    """Make a watched pull request's next poll read GitHub after a lifecycle change.

    Deliveries can arrive out of order, so the poll, not the event, decides the head and state.
    """
    repository = payload.get("repository")
    pull = payload.get("pull_request")
    if payload.get("action") not in {
        "synchronize",
        "closed",
        "ready_for_review",
        "enqueued",
        "dequeued",
        "auto_merge_enabled",
        "auto_merge_disabled",
        "converted_to_draft",
    } or not isinstance(repository, dict):
        return "ignored"
    owner = (repository.get("owner") or {}).get("login")
    repo = repository.get("name")
    number = pull.get("number") if isinstance(pull, dict) else None
    if not isinstance(owner, str) or not isinstance(repo, str) or not isinstance(number, int):
        return "ignored"
    if payload.get("action") == "auto_merge_enabled" and isinstance(pull, dict):
        if not (await cached_settings()).baby_sit_on_auto_merge_enabled:
            return "ignored"
        sender = payload.get("sender") or {}
        author = sender.get("id")
        installation = (payload.get("installation") or {}).get("id")
        head = pull.get("head")
        head_repo = head.get("repo") if isinstance(head, dict) else None
        head_full_name = head_repo.get("full_name") if isinstance(head_repo, dict) else None
        if (
            repository.get("private") is not True
            or pull.get("draft") is True
            or (
                isinstance(head_full_name, str)
                and head_full_name.lower() != f"{owner}/{repo}".lower()
            )
            or sender.get("type") != "User"
            or not isinstance(author, int)
            or author != (pull.get("user") or {}).get("id")
            or not isinstance(installation, int)
        ):
            return "ignored"
        user = await User.for_identity("github", str(author))
        if not user or not user.typed_preferences.baby_sit_on_auto_merge:
            return "ignored"
        await queue.coalesce(
            "merge_ready_watch",
            {
                "owner": owner,
                "repo": repo,
                "number": number,
                "user_id": str(user.id),
                "installation": installation,
            },
            key=f"merge_ready_watch:{watch_key(owner, repo, number)}:{user.id}",
        )
        return "scheduled"
    return await wake_watch(owner, repo, number)


async def handle_comment_webhook(
    payload: Mapping[str, object], event_type: str, *, delivery_id: str | None = None
) -> str:
    """Wake an active Auto-Fix watch when a trusted reviewer leaves or edits a comment."""
    comment = AutoFixComment.parse(payload, event_type)
    if comment is None:
        return "ignored"
    existing = await WATCHES.get(comment.key)
    if existing is None or not existing.handles_comments():
        return "ignored"
    if not comment.trusted:
        return "untrusted"
    try:
        async with _watch_lock(comment.key, wait=WATCH_LOCK_WAIT):
            watch = await WATCHES.get(comment.key)
            if watch is None or not watch.handles_comments():
                return "ignored"
            if (delivery_id and delivery_id in watch.delivery_ids) or not watch.is_new_comment(
                comment
            ):
                return "duplicate"
            if delivery_id:
                watch.delivery_ids = [*watch.delivery_ids, delivery_id][-MAX_DELIVERY_IDS:]
            if watch.comment_wakes >= MAX_COMMENT_WAKES:
                watch.record_comment(comment, dispatched=False)
                await WATCHES.save(watch)
                return "capped"
            try:
                await watch.dispatch(await watch.comment_prompt(comment))
            except Exception:
                logger.warning(
                    "Failed to dispatch auto-fix comment for %s", watch.key, exc_info=True
                )
                return "error"
            watch.record_comment(comment)
            await WATCHES.save(watch)
            return "dispatched"
    except WatchBusy:
        return "busy"


async def wake_watch(owner: str, repo: str, number: int) -> str:
    """Make the pull request's watch read GitHub on its next poll instead of resting."""
    key = watch_key(owner, repo, number)
    try:
        async with _watch_lock(key, wait=WATCH_LOCK_WAIT):
            watch = await WATCHES.get(key)
            if watch is None or not watch.active:
                return "missing"
            watch.green_at = ""
            watch.checked_at = ""
            await WATCHES.save(watch)
            return "watching"
    except WatchBusy:
        logger.warning(
            "Baby-sit watch stayed busy past a pull request event", extra={"watch_key": key}
        )
        return "busy"


def _escape_slack(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("`", "'")


def _safe_check_link(value: str) -> str:
    return value if value.startswith("https://github.com/") else ""


async def record_retry(
    key: str,
    *,
    thread_id: str,
    head_sha: str,
    check_name: str,
    evidence: str,
    details_url: str = "",
) -> dict[str, bool | int]:
    async with _watch_lock(key, wait=WATCH_LOCK_WAIT):
        watch = await WATCHES.get(key)
        if not watch or not watch.active:
            raise BabySitError("No active baby-sit watch for this pull request")
        if not await watch.belongs_to(thread_id):
            raise WatchOwnedElsewhere
        if watch.head_sha != head_sha:
            raise BabySitError("Pull request head changed before the rerun was recorded")
        retries = watch.retry_count
        if retries >= MAX_RETRIES_PER_HEAD:
            raise BabySitError("Flaky rerun limit reached")

        retries += 1
        clean_name = check_name.strip()[:200] or "CI check"
        clean_evidence = " ".join(evidence.strip().split())[:500] or "transient failure evidence"
        safe_url = _safe_check_link(details_url.strip())
        alert_key = hashlib.sha256(f"{watch.head_sha}|{clean_name}|{safe_url}".encode()).hexdigest()
        alert_keys = list(watch.alert_keys)
        first_alert = alert_key not in alert_keys
        watch.retry_count = retries
        if first_alert:
            watch.alert_keys = [*alert_keys, alert_key][-MAX_ALERT_KEYS:]
        await WATCHES.save(watch)

        if first_alert:
            check_text = f"<{safe_url}|check details>" if safe_url else "check details unavailable"
            await _notify_watch(
                watch,
                f"*Flaky CI detected:* `{_escape_slack(clean_name)}`\n"
                f"• PR: <{watch.pr_url}|{watch.owner}/{watch.repo}#{watch.pr_number}>\n"
                f"• Evidence: {_escape_slack(clean_evidence)}\n"
                f"• Rerun: {retries}/{MAX_RETRIES_PER_HEAD}\n"
                f"• {check_text}",
                notice=SlackNotice(kind="baby_sit_flaky", key=alert_key),
            )
        return {"success": True, "retry_count": retries, "alerted": first_alert}
