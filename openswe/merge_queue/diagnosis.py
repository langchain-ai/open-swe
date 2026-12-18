"""Deliver queue recovery to its owning Robin thread through durable jobs."""

import asyncio
import hashlib
import json
import logging
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Final, Literal, Self
from uuid import NAMESPACE_URL, UUID, uuid5, uuid7

from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool
from pydantic import BaseModel, JsonValue, TypeAdapter, ValidationError
from runtime_api.slack import SlackNotice
from sqlalchemy import select
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_fixed

from openswe import event_claims
from openswe.config import ENV
from openswe.database import postgres
from openswe.dispatch import dispatch_agent_run
from openswe.github.http import GitHubClient
from openswe.github.pull_request_status import DequeuedPull
from openswe.github.queue import NativeQueueSnapshot
from openswe.github.repositories import Repository
from openswe.github.token_scope import GITHUB_TOKEN_REPOSITORIES_KEY
from openswe.jobs import queue as jobs
from openswe.jobs.queue import Job
from openswe.mcp.managed import BotTools
from openswe.mcp.runtime import load_mcp_tools
from openswe.merge_queue.configuration import QueueConfiguration
from openswe.merge_queue.dispatch import ConflictRemoval, ConflictRemovalResult
from openswe.merge_queue.models import Batch, Decision, Lease
from openswe.merge_queue.recovery import (
    RecoveryDecision,
    RecoveryMember,
    RecoveryProposal,
    RecoveryQuarantine,
    RecoverySettings,
    RecoveryThread,
    ValidationCancellation,
    WatchdogEscalation,
)
from openswe.merge_queue.runtime import JOB_KIND, ConflictSource, QueueJob
from openswe.merge_queue.store import (
    BatchHistory,
    LeaseLost,
    MergeQueue,
    NativeSelection,
    NativeWork,
    RecoveryMainAdvancePending,
)
from openswe.prompts import prompt
from openswe.run_config import RunConfig
from openswe.slack.blocks import escape, mrkdwn
from openswe.slack.channels import SlackChannel
from openswe.slack.http import SlackClient
from openswe.slack.records import bind_slack_thread_id, lookup_slack_thread_id
from openswe.slack.thread_owner import WakeWorkflow, wake_thread_owner
from openswe.threads.index import IndexedThread
from openswe.threads.runtimes import RUNTIMES
from openswe.threads.store import THREADS
from openswe.trace_metadata import RunOrigin
from openswe.users.models import User

JOB: Final = "merge_queue_recovery"
REPAIR_JOB: Final = "merge_queue_conflict_repair"
REPAIR_CI_FOLLOWUPS: Final = 10
REPAIR_PREDECESSOR_FOLLOWUPS: Final = 15
REPAIR_WAKEUP_LIMIT: Final = REPAIR_PREDECESSOR_FOLLOWUPS + REPAIR_CI_FOLLOWUPS
WATCHDOG: Final = "merge-queue-watchdog"
logger = logging.getLogger(__name__)


class SlackMessage(BaseModel):
    ts: str
    user: str | None = None
    metadata: dict[str, JsonValue] | None = None


RepairStage = Literal[
    "conflict_with_main", "conflict_in_queue", "unverified", "updating", "check_queue"
]


class ConflictRepair(BaseModel):
    queue_id: UUID
    routing_id: UUID
    operator_id: UUID
    request: ConflictRemoval
    enqueue_event_id: str | None
    channel_id: str
    recipient_id: str
    notice_ts: str
    report_only: bool = False
    requeue_seen: bool = False
    queue_predecessors: tuple[int, ...] = ()

    @property
    def deadline(self) -> datetime:
        return self.request.expires_at + timedelta(hours=2)

    @property
    def thread_id(self) -> str:
        return str(
            uuid5(self.queue_id, f"{REPAIR_JOB}:{self.request.number}:{self.request.head_sha}")
        )

    def event_key(self, stage: str) -> str:
        return f"{REPAIR_JOB}:{self.thread_id}:{self.request.entry_id}:{stage}"

    @classmethod
    async def bound_to(cls, cfg: RunConfig) -> Self | None:
        if not cfg.thread_id or cfg.origin != RunOrigin.AUTOMATION or cfg.source != "dashboard":
            return None
        thread = await THREADS.get(cfg.thread_id)
        if thread is None or thread.metadata.get("visibility") != "private":
            return None
        key = thread.metadata.get("merge_queue_repair")
        if not isinstance(key, str) or not key.startswith(f"{REPAIR_JOB}:{cfg.thread_id}:"):
            return None
        job = await jobs.get(key)
        if job is None or job.kind != REPAIR_JOB:
            return None
        work = cls.model_validate(job.payload)
        if (
            not work.report_only
            or key != work.event_key("outcome")
            or thread.metadata.get("owner_user_id") != str(work.operator_id)
        ):
            return None
        return work

    def removal_id(self, pull: DequeuedPull | None, repository: str, actor: int) -> str | None:
        if (
            pull is None
            or pull.state != "OPEN"
            or pull.is_draft
            or pull.head_ref_oid != self.request.head_sha
            or pull.base_ref_name != "main"
            or (pull.head_repository or "").lower() != repository.lower()
            or pull.is_in_merge_queue is not False
            or pull.is_merge_queue_enabled is not True
            or len(pull.events) != 2
        ):
            return None
        added, removed = pull.events
        if (
            added is None
            or removed is None
            or added.kind != "AddedToMergeQueueEvent"
            or removed.kind != "RemovedFromMergeQueueEvent"
            or removed.actor_id != actor
            or added.id != self.enqueue_event_id
            or not max(added.created_at, self.request.enqueued_at)
            <= removed.created_at
            <= self.request.expires_at + timedelta(seconds=30)
        ):
            return None
        return removed.id


class QueueBusy(ValueError):
    """Another queue operation or recovery wake still holds its bounded claim."""


class QueueRecovery:
    def __init__(self, config: QueueConfiguration, queue: MergeQueue):
        self.config, self.queue = config, queue

    @classmethod
    async def current(cls, config: QueueConfiguration | None = None) -> Self:
        if config is None:
            config = await QueueConfiguration.load()
        if config is None or config.mode != "native" or config.recovery is None:
            raise PermissionError("Automatic queue recovery is disabled")
        repository = await Repository.get(config.repository)
        if repository is None:
            raise PermissionError("Recovery repository is unavailable")
        async with postgres.session() as session:
            queue = await session.scalar(
                select(MergeQueue).where(
                    MergeQueue.routing_id == config.routing_id,
                    MergeQueue.repository_id == repository.id,
                    MergeQueue.target_branch == "main",
                    MergeQueue.mode == "native",
                )
            )
        if queue is None:
            raise PermissionError("Native queue is unavailable")
        return cls(config, queue)

    async def operator(self) -> User:
        user = await self.operator_identity()
        await self.require_slack_channel()
        return user

    async def operator_identity(self) -> User:
        settings = self.config.recovery
        assert settings is not None
        user = await User.get(settings.operator_id)
        if (
            user is None
            or not user.slack_user_id
            or not user.github_login
            or user.email.lower() not in self.config.operator_emails
        ):
            raise PermissionError("Recovery requires a linked, authorized queue operator")
        return user

    async def require_slack_channel(self) -> SlackChannel:
        settings = self.config.recovery
        assert settings is not None
        channel = await SlackChannel.load(settings.channel_id, use_cache=False)
        if channel is None or not channel.can_listen:
            raise PermissionError("Recovery channel is no longer verified and readable")
        return channel

    @retry(
        retry=retry_if_exception_type(QueueBusy),
        stop=stop_after_attempt(4),
        wait=wait_fixed(1),
        reraise=True,
    )
    async def claim(self) -> Lease:
        lease = await self.queue.claim(uuid7(), timedelta(seconds=60), config=self.config)
        if lease is None:
            raise QueueBusy("Queue reconciliation is busy; try this recovery tool again shortly")
        return lease

    @asynccontextmanager
    async def leased(self) -> AsyncIterator[Lease]:
        lease = await self.claim()
        try:
            async with asyncio.timeout(45):
                current = await MergeQueue.load(self.queue.id, self.queue.bound_routing_id)
                if current is None:
                    raise PermissionError("Queue no longer exists")
                self.queue = current
                yield lease
        finally:
            try:
                await self.queue.release(lease)
            except LeaseLost:
                logger.info("Recovery lease was replaced", extra={"queue_id": str(self.queue.id)})

    async def bound(self, *, read_only: bool = False) -> tuple[BatchHistory, RecoveryThread]:
        cfg = RunConfig.from_runtime()
        if not cfg.thread_id:
            raise PermissionError("Recovery requires an authenticated agent thread")
        history = await self.queue.recovery_for_thread(cfg.thread_id)
        state = RecoveryThread.model_validate(history.batch.policy.get("recovery"))
        if state.thread_id != cfg.thread_id or not state.settings.same_binding_as(
            self.config.recovery
        ):
            raise PermissionError("Recovery authorization changed")
        if (
            not state.thread_ts
            or await lookup_slack_thread_id(state.settings.channel_id, state.thread_ts)
            != cfg.thread_id
        ):
            raise PermissionError("Recovery conversation moved or lost its Slack binding")
        operator = await self.operator()
        if cfg.user_id != str(operator.id):
            if not read_only:
                raise PermissionError("This run is not acting for the configured recovery operator")
            if (
                not cfg.user_id
                or cfg.origin != RunOrigin.SLACK
                or cfg.slack_thread is None
                or not cfg.slack_thread.is_at(state.settings.channel_id, state.thread_ts)
            ):
                raise PermissionError("Recovery status requires the bound Slack conversation")
        return history, state

    def watchdog_thread_id(self) -> str:
        return str(uuid5(self.queue.id, f"{WATCHDOG}:queue"))

    async def is_watchdog(self) -> bool:
        cfg = RunConfig.from_runtime()
        kind, _, scope = (cfg.started_by_id or "").partition(":")
        if kind != WATCHDOG:
            return False
        if (
            scope != "queue"
            or cfg.origin != RunOrigin.AUTOMATION
            or cfg.slack_thread is not None
            or cfg.thread_id != self.watchdog_thread_id()
            or cfg.user_id != str((await self.operator()).id)
        ):
            raise PermissionError("Only the configured operator's scheduled watchdog may act")
        return True

    async def watchdog_status(self) -> dict[str, JsonValue]:
        async with postgres.session() as session:
            batch_id = await session.scalar(
                select(Batch.id).where(Batch.queue_id == self.queue.id, Batch.state == "active")
            )
        active = await self.context(await self.queue.history(batch_id)) if batch_id else None
        return {
            "repository": self.config.repository,
            "paused": self.queue.paused,
            "snapshot": self.queue.native_snapshot,
            "active_batch": active,
        }

    async def status(self) -> dict[str, JsonValue]:
        if await self.is_watchdog():
            return await self.watchdog_status()
        history, state = await self.bound(read_only=True)
        if RunConfig.from_runtime().user_id == str(state.settings.operator_id):
            return await self.context(history, state)
        selection = NativeSelection.model_validate(history.batch.candidate)
        return {
            "read_only": True,
            "repository": self.config.repository,
            "conversation": {"channel_id": state.settings.channel_id, "thread_ts": state.thread_ts},
            "batch_id": str(history.batch.id),
            "state": history.batch.state,
            "pull_requests": [entry.pull.number for entry in selection.entries],
            "deadline": history.batch.deadline.isoformat(),
            "remaining_attempts": max(0, history.batch.max_attempts - len(history.attempts)),
            "attempts": [
                {"state": a.state, "deadline": a.deadline.isoformat()} for a in history.attempts
            ],
            "paused": self.queue.paused,
        }

    async def fingerprint(self, history: BatchHistory) -> str:
        content = {
            "batch": history.batch.state,
            "attempts": [(str(a.id), a.state) for a in history.attempts],
            "decisions": [d.plan for d in history.decisions],
            "paused": self.queue.paused if history.batch.state == "active" else False,
            "owns_pause": self.queue.recovery_pause_id in {d.id for d in history.decisions},
            "resumed": history.batch.policy.get("recovery_resumes"),
        }
        if (
            history.batch.state == "active"
            and (main := history.batch.policy.get("recovery_main_sha"))
            and history.attempts
            and (latest := history.attempts[-1]).state in {"failed", "timed_out"}
            and latest.finished_at is not None
            and not any(
                isinstance(proposal := decision.plan.get("proposal"), dict)
                and proposal.get("attempt_id") == str(latest.id)
                and decision.created_at >= latest.finished_at
                for decision in history.decisions
            )
        ):
            content["recovery_main_sha"] = main
        return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()

    async def schedule(
        self,
        batch_id: UUID,
        *,
        minutes: int = 0,
        replace: bool = False,
        investigate: bool = False,
    ) -> None:
        payload: dict[str, JsonValue] = {
            "queue_id": str(self.queue.id),
            "routing_id": str(self.queue.routing_id),
            "batch_id": str(batch_id),
            "investigate": investigate,
        }
        # State-change delivery must not consume an explicitly requested investigation.
        key = f"{JOB}:{batch_id}" + (":followup" if investigate else "")
        due_at = datetime.now(UTC) + timedelta(minutes=minutes) if minutes else None
        if due_at is None:
            await jobs.coalesce(JOB, payload, key=key, due_at=due_at)
            return
        await jobs.schedule(JOB, payload, due_at=due_at, key=key, replace=replace)

    async def notify_conflict(
        self,
        request: ConflictRemoval,
        result: ConflictRemovalResult,
        *,
        enqueue_event_id: str | None = None,
        conflict_source: ConflictSource | None = None,
        queue_predecessors: tuple[int, ...] = (),
    ) -> None:
        if self.config.recovery is None:
            return
        removed = result.removed
        number = removed.number if removed is not None else request.number
        if request.repository_id != self.config.repository_id:
            raise PermissionError("Conflict notification belongs to another repository")
        expected = RecoveryMember(
            entry_id=request.entry_id, number=request.number, head_sha=request.head_sha
        )
        repair = (
            self.config.recovery.repairs_conflicts(self.config.repository)
            and request.reason in {"conflict", "unmergeable"}
            and not result.uncertain
            and not result.forbidden
            and removed == expected
            and not result.stack_removed
            and bool(enqueue_event_id)
            and self.config.policy.validation is not None
            and (conflict_source != "queue" or bool(queue_predecessors))
        )
        operator = await self.operator()
        owner, repo = self.config.repository.split("/", 1)
        async with GitHubClient.as_app(
            owner, repo, permissions={"metadata": "read", "pull_requests": "read"}
        ) as github:
            info = await github.repo(owner, repo).pull_request(number).pull()
        author = info.get("user")
        login = author.get("login") if isinstance(author, dict) else None
        user = await User.for_login("github", login) if isinstance(login, str) else None
        who = (
            f"<@{user.slack_user_id}>"
            if user and user.slack_user_id
            else f"{escape(str(login or 'PR author'))} (<@{operator.slack_user_id}> please route)"
        )
        link = f"<https://github.com/{self.config.repository}/pull/{number}|#{number}>"
        issue, fix = {
            "conflict": ("GitHub reported merge conflicts.", "Resolve the conflicts"),
            "unmergeable": (
                "GitHub marked this PR unmergeable in the merge queue. "
                "It may conflict with main or an earlier queued PR.",
                "Resolve conflicts with main or wait for the blocking PR to clear",
            ),
            "stale_head": (
                "GitHub built this merge queue entry from an older commit than the PR's current head.",
                "Confirm your latest commit is pushed",
            ),
            "unproven_squash": (
                "Robin could not prove GitHub's squash of this PR is its approved head merged "
                "into the queue. GitHub may have built it from an older commit, or the change "
                "is one Robin can't check (such as a rename of a file main also edited).",
                "Confirm your latest commit is pushed and update your branch",
            ),
            "review_required": (
                "GitHub requires an approving review.",
                "Get the required approval",
            ),
            "changes_requested": ("A review requests changes.", "Address the requested changes"),
            "unresolved_threads": (
                "A required review conversation is unresolved.",
                "Address and resolve the review conversation",
            ),
            "operator": (escape(request.evidence or ""), "Address the reported blocker"),
            "draft": (
                "This PR was converted to a draft while queued. Robin only batches ready PRs, "
                "so a draft blocks every PR queued behind it.",
                "Mark the PR ready for review",
            ),
        }[request.reason]
        if result.forbidden:
            text = (
                f"Merge queue update: {who}, GitHub denied Robin's attempt to dequeue {link}.\n"
                f"Suggested fix: <@{operator.slack_user_id}> fix the dispatch App's queue-removal permissions, then requeue the PR."
            )
        elif result.uncertain:
            text = (
                f"Merge queue update: {who}, Robin could not confirm automatic removal for {link}.\n"
                "Issue: The removal outcome is unknown; the PR may already be dequeued.\n"
                f"Suggested fix: <@{operator.slack_user_id}> check its queue status before requeueing."
            )
        elif removed == expected:
            text = f"Merge queue update: {who}, Robin dequeued {link}.\n"
            if result.stack_removed:
                others = ", ".join(
                    f"<https://github.com/{self.config.repository}/pull/{other}|#{other}>"
                    for other in result.stack_removed
                )
                text += (
                    f"GitHub also removed {others} from the queue because they're in the same "
                    "stack. Requeue them once this PR is fixed.\n"
                )
            if conflict_source == "main":
                if request.reason == "unmergeable":
                    text += (
                        "Issue: GitHub marked this PR unmergeable in the merge queue due to a "
                        "conflict with main.\n"
                    )
                else:
                    text += "Issue: GitHub reported a conflict with main.\n"
                if repair:
                    text += (
                        "Robin will attempt to update the PR from main and requeue it when "
                        "safe, and will send an update here."
                    )
                else:
                    text += "Resolve the conflict with main, pass checks, and requeue the PR."
            elif conflict_source == "queue":
                text += (
                    "Issue: GitHub marked this PR unmergeable in the merge queue. "
                    "It conflicts with an earlier queued PR.\n"
                )
                if repair:
                    text += (
                        "Robin will watch for the conflict to clear, update this PR from main "
                        "if needed, and requeue it when safe."
                    )
                else:
                    text += (
                        "Automatic recovery is unavailable for this removal. You can ask Robin "
                        "here to watch the PR and requeue it when safe."
                    )
            elif repair:
                text += (
                    f"Issue: {issue}\n"
                    "Robin will investigate automatically. If it verifies a queue blocker, "
                    "it will wait for it to clear and requeue this PR when safe."
                )
            else:
                text += f"Issue: {issue}\nSuggested fix: {fix}, pass checks, and requeue the PR."
            if repair:
                text += (
                    " To opt out, reply here asking Robin to stop recovery. "
                    "Robin checks replies before making changes."
                )
        else:
            assert removed is not None
            text = (
                f"Merge queue update: {who}, {link} changed during automatic removal.\n"
                f"GitHub removed the updated entry at `{removed.head_sha[:12]}`. "
                f"<@{operator.slack_user_id}> please review and help requeue it."
            )
        outcome = hashlib.sha256(result.model_dump_json().encode()).hexdigest()
        notice_ts = await self.post_once(
            None,
            f"{request.reason}:{self.queue.id}:{request.entry_id}:{request.head_sha}:{outcome}",
            text,
            oldest=request.enqueued_at,
        )
        if repair:
            work = ConflictRepair(
                queue_id=self.queue.id,
                routing_id=self.config.routing_id,
                operator_id=self.config.recovery.operator_id,
                request=request,
                enqueue_event_id=enqueue_event_id,
                channel_id=self.config.recovery.channel_id,
                recipient_id=(user.slack_user_id if user else None) or operator.slack_user_id,
                notice_ts=notice_ts,
                queue_predecessors=queue_predecessors if conflict_source == "queue" else (),
            )
            for report in (True, False):
                await jobs.schedule(
                    REPAIR_JOB,
                    work.model_copy(update={"report_only": report}).model_dump(mode="json"),
                    key=work.event_key("outcome") if report else f"{REPAIR_JOB}:{work.thread_id}",
                    due_at=work.deadline
                    if report
                    else datetime.now(UTC)
                    + timedelta(seconds=60 if work.queue_predecessors else 15),
                    replace=False,
                )

    async def reconcile(self, lease: Lease) -> None:
        if self.watchdog_needed():
            await self.schedule_watchdog()
        for batch_id in await self.queue.recovery_batches(lease):
            history = await self.queue.history(batch_id)
            saved = history.batch.policy.get("recovery")
            if history.running_validation_id() is not None:
                continue
            if saved is None:
                await self.schedule(batch_id)
                continue
            state = RecoveryThread.model_validate(saved)
            if not state.settings.same_binding_as(self.config.recovery):
                continue
            if state.delivered != await self.fingerprint(history):
                await self.schedule(batch_id)
            elif (
                await self.pending_keys(history, state)
                or (history.batch.state != "active" and not state.settled)
                or self.queue.recovery_pause_id in {d.id for d in history.decisions}
                or (
                    history.batch.state == "active"
                    and any(a.state in {"failed", "timed_out"} for a in history.attempts[-1:])
                )
            ):
                await self.schedule(batch_id, minutes=state.followup_minutes)

    async def pending_keys(self, history: BatchHistory, state: RecoveryThread) -> set[str]:
        keys = {
            f"decision:{d.id}:{d.plan.get('status')}"
            for d in history.decisions
            if d.plan.get("kind") == "native-recovery"
            and (saved := RecoveryDecision.model_validate(d.plan)).status
            in {"applied", "escalated", "superseded"}
            and (
                saved.proposal.action != "except_tests"
                or history.batch.state != "active"
                or any(
                    e.attempt_id == saved.proposal.attempt_id
                    and e.key == "test-exception-published"
                    for e in history.evidence
                )
            )
        }
        resumed = history.batch.policy.get("recovery_resumes", {})
        if isinstance(resumed, dict):
            keys.update(f"resume:{pause_id}" for pause_id in resumed)
        if history.batch.state != "active":
            keys.add(history.batch.state)
        return keys - state.notices.keys()

    async def post_once(
        self,
        state: RecoveryThread | None,
        event_id: str,
        text: str,
        *,
        oldest: datetime | None = None,
        thread_ts: str | None = None,
        notice_kind: str | None = None,
    ) -> str:
        # Reconcile an uncertain send before posting again. The stable client id is a
        # second deduplication layer when Slack has not made its history visible yet.
        settings = state.settings if state is not None else self.config.recovery
        assert settings is not None
        thread_ts = thread_ts or (state.thread_ts if state is not None else None)
        root = oldest is not None
        assert root or thread_ts is not None
        async with SlackClient.bot() as slack:
            assert slack is not None
            cursor = ""
            while True:
                if root:
                    assert oldest is not None
                    page = await slack.conversations_history(
                        channel=settings.channel_id,
                        cursor=cursor,
                        limit=200,
                        oldest=str(oldest.timestamp()),
                        include_all_metadata=True,
                    )
                else:
                    assert thread_ts is not None
                    page = await slack.conversations_replies(
                        channel=settings.channel_id,
                        ts=thread_ts,
                        cursor=cursor,
                        limit=200,
                        include_all_metadata=True,
                    )
                for raw in page.get("messages", []):
                    message = SlackMessage.model_validate(raw)
                    payload = (message.metadata or {}).get("event_payload")
                    if (
                        message.user == ENV.SLACK_BOT_USER_ID.get()
                        and isinstance(payload, dict)
                        and payload.get("recovery_event") == event_id
                    ):
                        return message.ts
                cursor = str(page.get("response_metadata", {}).get("next_cursor") or "")
                if not cursor:
                    if page.get("has_more"):
                        raise RuntimeError("Slack history is incomplete; notification not resent")
                    break

            posted = await slack.chat_postMessage(
                blocks=(
                    None
                    if notice_kind is None
                    else [
                        {
                            "type": "section",
                            "block_id": SlackNotice(kind=notice_kind, key=event_id).block_id,
                            "text": mrkdwn(text),
                        }
                    ]
                ),
                channel=settings.channel_id,
                text=text,
                thread_ts=None if root else thread_ts,
                client_msg_id=str(uuid5(NAMESPACE_URL, event_id)),
                metadata={
                    "event_type": "merge_queue_recovery",
                    "event_payload": {
                        "recovery_event": event_id,
                    },
                },
                unfurl_links=False,
                unfurl_media=False,
            )
            ts = posted.get("ts")
            if not isinstance(ts, str) or not ts:
                raise RuntimeError("Slack did not confirm recovery notification delivery")
            return ts

    async def context(
        self, history: BatchHistory, state: RecoveryThread | None = None
    ) -> dict[str, JsonValue]:
        selection = NativeSelection.model_validate(history.batch.candidate)
        return {
            "repository": self.config.repository,
            "allow_test_exceptions": self.config.allow_test_exceptions,
            "conversation": {"channel_id": state.settings.channel_id, "thread_ts": state.thread_ts}
            if state is not None
            else None,
            "batch_id": str(history.batch.id),
            "state": history.batch.state,
            "terminal_reason": history.batch.candidate_error,
            "running_validation_id": history.running_validation_id(),
            "base_sha": history.batch.base_sha,
            "candidate": history.batch.candidate,
            "created_at": history.batch.created_at.isoformat(),
            "deadline": history.batch.deadline.isoformat(),
            "remaining_attempts": max(0, history.batch.max_attempts - len(history.attempts)),
            "remaining_decisions": max(
                0, history.batch.max_plans - await Decision.budget_used(history.decisions)
            ),
            "members": [entry.model_dump(mode="json") for entry in selection.entries],
            "attempts": [
                {
                    "id": str(a.id),
                    "state": a.state,
                    "created_at": a.created_at.isoformat(),
                    "finished_at": a.finished_at.isoformat() if a.finished_at else None,
                    "deadline": a.deadline.isoformat(),
                }
                for a in history.attempts
            ],
            "evidence": [
                {"attempt_id": str(e.attempt_id), "key": e.key, "reference": e.reference}
                for e in history.evidence
            ],
            "decisions": [d.plan for d in history.decisions],
            "paused": self.queue.paused,
            "pause_id": str(self.queue.recovery_pause_id) if self.queue.recovery_pause_id else None,
            "notifications": {**await self.notices(history, state)} if state else {},
        }

    async def notices(self, history: BatchHistory, state: RecoveryThread) -> dict[str, str]:
        operator = await self.operator()
        keys = await self.pending_keys(history, state)
        pending: dict[str, str] = {}
        for row in history.decisions:
            if row.plan.get("kind") != "native-recovery":
                continue
            decision = RecoveryDecision.model_validate(row.plan)
            if decision.status not in {"applied", "escalated", "superseded"}:
                continue
            proposal = decision.proposal
            key = f"decision:{row.id}:{decision.status}"
            if key not in keys:
                continue
            reason = escape(proposal.reason)
            fix = escape(proposal.suggested_fix)
            prefix = "Merge queue batch update: "
            if decision.status == "superseded":
                numbers = ", ".join(f"#{member.number}" for member in await proposal.targets())
                text = (
                    f"{prefix}cancelled planned removals of {numbers} because main advanced. "
                    "Robin did not dequeue them; replacement validation is required."
                )
            elif decision.status == "escalated" or proposal.action == "escalate":
                next_step = (
                    "Inspect the current GitHub queue membership and resolve the controller error "
                    "before resuming. Removal is unconfirmed."
                    if proposal.action == "defer"
                    else fix
                )
                text = (
                    f"{prefix}<@{operator.slack_user_id}> human action required.\n"
                    f"{reason}\n{escape(decision.detail)}\nNext step: {next_step or reason}"
                )
            elif proposal.action == "retry":
                text = f"{prefix}Robin approved a validation retry.\nIssue: {reason}"
            elif proposal.action == "except_tests":
                published = any(
                    e.attempt_id == proposal.attempt_id and e.key == "test-exception-published"
                    for e in history.evidence
                )
                user = (
                    await User.for_login("github", proposal.responsible_login)
                    if proposal.responsible_login
                    else None
                )
                who = (
                    f"<@{user.slack_user_id}>"
                    if user and user.slack_user_id
                    else f"{escape(proposal.responsible_login or 'Failure owner unknown')} (<@{operator.slack_user_id}> please route this notice)"
                )
                outcome = (
                    "allowed the batch to merge despite workflow failures. The original workflow remains red"
                    if published
                    else "workflow exception was not confirmed before the batch ended"
                )
                text = (
                    f"{prefix}{outcome}.\n{who}\nFailures: {escape(', '.join(proposal.tests))}\n"
                    f"Issue: {reason}\nEvidence: {escape(proposal.evidence)}\nSuggested fix: {fix}"
                )
            elif proposal.action == "pause":
                impact = (
                    "Robin will keep checking and resume its pause when recovery is verified."
                    if self.queue.recovery_pause_id == row.id
                    else "This pause has since been cleared or superseded."
                )
                text = f"{prefix}paused for a shared outage.\n{reason}\n{impact}"
            else:
                owners = []
                owner, repo_name = self.config.repository.split("/", 1)
                async with GitHubClient.as_app(
                    owner,
                    repo_name,
                    permissions={"metadata": "read", "pull_requests": "read"},
                ) as github:
                    for member in await proposal.targets():
                        info = (
                            await github.repo(owner, repo_name).pull_request(member.number).pull()
                        )
                        author = info.get("user")
                        login = author.get("login") if isinstance(author, dict) else None
                        user = (
                            await User.for_login("github", login)
                            if isinstance(login, str)
                            else None
                        )
                        who = (
                            f"<@{user.slack_user_id}>"
                            if user and user.slack_user_id
                            else f"{escape(str(login or 'PR author'))} (<@{operator.slack_user_id}> please route)"
                        )
                        owners.append(
                            f"{who} dequeued <https://github.com/{self.config.repository}/pull/"
                            f"{member.number}|#{member.number}>"
                        )
                text = f"{prefix}{'; '.join(owners)}.\nIssue: {reason}"
            run_id = next(
                (
                    e.reference.get("run_id")
                    for e in history.evidence
                    if e.attempt_id == proposal.attempt_id and e.key == "validation-run"
                ),
                None,
            )
            if type(run_id) is int:
                text += f"\nEvidence: <https://github.com/{self.config.repository}/actions/runs/{run_id}|Run>"
                if proposal.evidence:
                    text += f" - {escape(proposal.evidence)}"
            elif proposal.evidence:
                text += f"\nEvidence: {escape(proposal.evidence)}"
            if proposal.action == "defer" and decision.status == "applied":
                text += f"\nSuggested fix: {fix}"
            pending[key] = text
        resumed = history.batch.policy.get("recovery_resumes", {})
        if isinstance(resumed, dict):
            for pause_id, reason in resumed.items():
                key = f"resume:{pause_id}"
                if key in keys:
                    pending[key] = (
                        f"Merge queue batch update: Robin cleared its outage pause; "
                        f"the queue is {'paused' if self.queue.paused else 'enabled'}.\n"
                        f"{escape(str(reason))}"
                    )
        if history.batch.state in keys:
            pending[history.batch.state] = (
                f"Merge queue batch update: {history.batch.state}. "
                f"{escape(history.batch.candidate_error or '')}"
            )
        return pending

    @classmethod
    async def run(cls, job: Job) -> None:
        config = await QueueConfiguration.load()
        if config is None or config.recovery is None:
            return
        service = await cls.current()
        if str(service.queue.id) != job.payload.get("queue_id") or str(
            service.queue.routing_id
        ) != job.payload.get("routing_id"):
            return
        escalation = job.payload.get("watchdog_escalation")
        if escalation is not None:
            assert job.key is not None
            await service.deliver_watchdog_escalation(
                job.key,
                WatchdogEscalation.model_validate(escalation),
                RecoverySettings.model_validate(job.payload.get("settings")),
                TypeAdapter(datetime).validate_python(job.payload.get("expires_at")),
            )
            return
        watchdog = job.payload.get("watchdog") is True
        batch_id = None if watchdog else UUID(str(job.payload["batch_id"]))
        scope = f"{JOB}:wake"
        key = f"{service.queue.routing_id}:{service.queue.id}:{batch_id or 'watchdog'}"
        if not await event_claims.claim(scope, key, ttl=timedelta(minutes=2)):
            raise QueueBusy("A recovery wake is already in progress; the job will retry")
        try:
            # Both delivery job keys share this claim, while agent tools use only the queue lease.
            # End delivery before the claim expires so another worker cannot overlap this wake.
            async with asyncio.timeout(90):
                if batch_id is None:
                    if service.watchdog_needed():
                        await service.monitor_queue()
                else:
                    await service.deliver(job, batch_id)
        finally:
            await event_claims.release(scope, key)

    async def create_thread(
        self,
        thread_id: str,
        operator: User,
        *,
        kind: Literal["recovery", "watchdog", "repair", "advisory"] = "recovery",
        repair_key: str | None = None,
    ) -> IndexedThread:
        owner, name = self.config.repository.split("/", 1)
        private = kind != "recovery"
        title = {
            "repair": "Merge queue conflict repair",
            "watchdog": "Merge queue watchdog",
            "recovery": "Merge queue recovery",
            "advisory": "Merge queue advisory triage",
        }[kind]
        return await THREADS.create(
            thread_id,
            title=title,
            metadata={
                "source": "dashboard" if private else "slack",
                f"merge_queue_{kind}": repair_key if kind == "repair" else True,
                "visibility": "private" if private else "public",
                "owner_type": "user",
                "owner_user_id": str(operator.id),
                "owner_login": operator.github_login,
                "repo": {"owner": owner, "name": name},
                GITHUB_TOKEN_REPOSITORIES_KEY: [self.config.repository],
            },
        )

    @classmethod
    async def run_conflict_repair(cls, job: Job) -> None:
        work = ConflictRepair.model_validate(job.payload)
        request = work.request
        config = await QueueConfiguration.load(work.routing_id)
        if (
            config is None
            or config.repository_id != request.repository_id
            or config.recovery is None
            or config.recovery.channel_id != work.channel_id
            or config.recovery.operator_id != work.operator_id
        ):
            return
        queue = await MergeQueue.load(work.queue_id, work.routing_id)
        if queue is None or queue.mode != "native":
            return
        service = cls(config, queue)
        if not work.report_only and (
            datetime.now(UTC) > request.expires_at + timedelta(minutes=15)
            or not config.recovery.repairs_conflicts(config.repository)
            or not work.enqueue_event_id
            or config.policy.validation is None
            or queue.paused
        ):
            return
        async with asyncio.timeout(90):
            if work.report_only:
                await service.report_conflict_outcome(job, work)
            else:
                await service.handle_conflict_repair(work)

    async def post_repair_update(self, work: ConflictRepair, stage: str, text: str) -> None:
        await self.post_once(
            None,
            work.event_key(stage),
            f"<@{work.recipient_id}> PR #{work.request.number}: {text}",
            thread_ts=work.notice_ts,
            notice_kind=REPAIR_JOB,
        )

    async def repair_progress(
        self, cfg: RunConfig, work: ConflictRepair, stage: RepairStage, predecessor: int | None
    ) -> None:
        from openswe.merge_queue.controller import QueueController

        settings = self.config.recovery
        validation = self.config.policy.validation
        if (
            cfg.origin != RunOrigin.AUTOMATION
            or cfg.source != "dashboard"
            or cfg.thread_id != work.thread_id
            or not work.report_only
            or datetime.now(UTC) >= work.deadline
            or settings is None
            or settings.channel_id != work.channel_id
            or settings.operator_id != work.operator_id
            or self.config.repository_id != work.request.repository_id
            or not settings.repairs_conflicts(self.config.repository)
            or validation is None
        ):
            raise PermissionError("No active conflict recovery is bound to this run")
        operator = await self.operator()
        if (
            not cfg.github_login
            or cfg.github_login.casefold() != operator.github_login.casefold()
            or cfg.user_id not in (None, str(operator.id))
        ):
            raise PermissionError("Only the configured recovery operator may report progress")
        if stage == "check_queue":
            await jobs.run_now(work.event_key("outcome"))
            return
        if predecessor is not None and (
            stage != "updating" or predecessor not in work.queue_predecessors
        ):
            raise ValueError("A named predecessor must belong to the recorded blocking prefix")

        async with QueueController(self.config).open_repo(self.queue) as repo:
            pull = await repo.pull_request(work.request.number).dequeue_state()
            if not work.removal_id(pull, self.config.repository, validation.dispatch_actor_id):
                raise ValueError("The original dequeued PR state changed")
            if predecessor is not None:
                blocker = await repo.pull_request(predecessor).dequeue_state()
                if blocker is None or blocker.state != "MERGED" or blocker.base_ref_name != "main":
                    raise ValueError("GitHub has not confirmed this predecessor merged into main")

        if stage == "updating":
            landed = (
                f"<https://github.com/{self.config.repository}/pull/{predecessor}|#{predecessor}>, "
                "part of the blocking queue prefix, merged into main. "
                if predecessor is not None
                else ""
            )
            await self.post_repair_update(
                work, stage, f"{landed}Robin is starting to update this PR from main."
            )
            return
        links = ", ".join(
            f"<https://github.com/{self.config.repository}/pull/{number}|#{number}>"
            for number in work.queue_predecessors[:10]
        )
        prefix = f" The blocking prefix includes {links}." if links else ""
        text = {
            "conflict_with_main": (
                "Robin verified a conflict with main. It will attempt a mechanical fix and "
                "requeue only after checks pass."
            ),
            "conflict_in_queue": (
                f"Robin verified a conflict with an earlier queue group.{prefix} "
                "It will wait for the group to clear, then check against main before requeueing."
            ),
            "unverified": (
                "Robin could not verify a conflict with main or a blocking queue group. "
                "It will leave the branch and queue unchanged."
            ),
        }[stage]
        await self.post_repair_update(work, "diagnosis", text)

    async def report_conflict_outcome(self, job: Job, work: ConflictRepair) -> None:
        from openswe.merge_queue.controller import QueueController

        await self.operator()
        try:
            async with QueueController(self.config).open_repo(self.queue) as repo:
                pull = await repo.pull_request(work.request.number).dequeue_state()
        except Exception:
            logger.warning("Could not verify the conflict repair outcome", exc_info=True)
            pull = None

        now = datetime.now(UTC)
        watch_until = work.deadline + timedelta(hours=24)
        if pull is not None and pull.state == "MERGED":
            if not work.requeue_seen and any(
                event is not None
                and event.kind == "AddedToMergeQueueEvent"
                and event.id != work.enqueue_event_id
                and event.created_at >= work.request.enqueued_at
                for event in pull.events
            ):
                await self.post_repair_update(
                    work, "requeued", "GitHub put this PR back in the merge queue."
                )
            status = "GitHub confirmed this PR merged."
        elif pull is not None and pull.state == "CLOSED":
            status = "GitHub closed this PR without merging it."
        elif pull is not None and pull.is_in_merge_queue is True:
            if not work.requeue_seen:
                await self.post_repair_update(
                    work, "requeued", "GitHub put this PR back in the merge queue."
                )
            if now < watch_until:
                await job.reschedule(
                    work.model_copy(update={"requeue_seen": True}).model_dump(mode="json"),
                    due_at=min(now + timedelta(minutes=2), watch_until),
                )
                return
            status = "This PR is still in the merge queue. Robin stopped watching after 24 hours."
        elif pull is not None and pull.is_in_merge_queue is False:
            if not work.requeue_seen and now < work.deadline:
                await job.reschedule(job.payload, due_at=work.deadline)
                return
            status = (
                "This PR is no longer in the merge queue."
                if work.requeue_seen
                else "This PR is still out of the merge queue."
            )
        else:
            retry_until = watch_until if work.requeue_seen else work.deadline
            if now < retry_until:
                await job.reschedule(
                    job.payload, due_at=min(now + timedelta(minutes=2), retry_until)
                )
                return
            status = "GitHub queue status could not be verified."
        await self.post_repair_update(work, "outcome", status)

    async def handle_conflict_repair(self, work: ConflictRepair) -> None:
        from openswe.merge_queue.controller import QueueController

        operator = await self.operator()
        number = work.request.number
        async with QueueController(self.config).open_repo(self.queue) as repo:
            pull = await repo.pull_request(number).dequeue_state()
        validation = self.config.policy.validation
        assert validation is not None
        removal_id = work.removal_id(pull, self.config.repository, validation.dispatch_actor_id)
        if removal_id is None:
            return
        thread = await self.create_thread(
            work.thread_id, operator, kind="repair", repair_key=work.event_key("outcome")
        )
        if thread.metadata.get("owner_user_id") != str(operator.id):
            return
        if await RUNTIMES.runs_on(thread.runtime, thread.metadata).latest_run(thread.thread_id):
            return
        sender = "system:merge-queue-conflict-repair"
        await dispatch_agent_run(
            thread.thread_id,
            prompt(
                "merge-queue/conflict-repair",
                pr_url=f"https://github.com/{self.config.repository}/pull/{number}",
                head_sha=work.request.head_sha,
                observed_main_sha=work.request.main_sha,
                reason=work.request.reason,
                removal_id=removal_id,
                deadline=work.deadline.isoformat(),
                ci_followups=REPAIR_CI_FOLLOWUPS,
                queue_wait_until=(work.deadline - timedelta(minutes=5 * REPAIR_CI_FOLLOWUPS))
                .replace(second=0, microsecond=0)
                .isoformat(),
                queue_predecessors=work.queue_predecessors,
                notice_channel=work.channel_id,
                notice_ts=work.notice_ts,
                recipient_slack_id=work.recipient_id,
                operator_slack_id=operator.slack_user_id,
            ),
            {
                "thread_id": thread.thread_id,
                "source": "dashboard",
                "user_id": str(operator.id),
                "github_login": operator.github_login,
                "repo": thread.metadata["repo"],
            },
            source="dashboard",
            thread_title=None,
            origin=RunOrigin.AUTOMATION,
            context={"sender_id": sender, "surface": "automation", "kind": "system"},
            systems=[
                {
                    "id": sender,
                    "display_name": "Merge queue conflict recovery",
                    "platform": "open-swe",
                }
            ],
            multitask_strategy="reject",
            system_billing=True,
        )

    def watchdog_needed(self) -> bool:
        if self.queue.paused or self.queue.native_snapshot is None:
            return False
        snapshot = NativeQueueSnapshot.model_validate(self.queue.native_snapshot)
        return snapshot.queue is not None and bool(snapshot.queue.entries.nodes)

    async def schedule_watchdog(self) -> None:
        await jobs.coalesce(
            JOB,
            {
                "queue_id": str(self.queue.id),
                "routing_id": str(self.queue.routing_id),
                "watchdog": True,
            },
            key=f"{JOB}:{self.queue.id}:watchdog",
            due_at=datetime.now(UTC) + timedelta(minutes=5),
        )

    async def dequeue_watchdog(self, member: RecoveryMember, evidence: str) -> dict[str, JsonValue]:
        if not await self.is_watchdog():
            raise PermissionError("Only the scheduled queue watchdog may dequeue a blocker")
        if self.queue.paused:
            raise ValueError("The queue is paused")
        assert self.config.repository_id is not None
        now = datetime.now(UTC)
        request = ConflictRemoval(
            **member.model_dump(),
            repository_id=self.config.repository_id,
            enqueued_at=now,
            expires_at=now + timedelta(minutes=5),
            reason="operator",
            evidence=evidence.strip(),
        )
        await jobs.schedule(
            JOB_KIND,
            QueueJob(
                queue_id=self.queue.id, routing_id=self.queue.bound_routing_id, conflict=request
            ).model_dump(mode="json"),
            key=f"merge-queue-operator:{self.queue.id}:{member.entry_id}:{member.head_sha}",
            replace=False,
        )
        return {"scheduled": True}

    async def escalate_watchdog(self, request: WatchdogEscalation) -> dict[str, JsonValue]:
        if not await self.is_watchdog():
            raise PermissionError("Only the scheduled queue watchdog may escalate a queue blocker")
        if not self.watchdog_needed():
            raise ValueError("The queue is paused or empty")
        settings = self.config.recovery
        assert settings is not None
        await jobs.schedule(
            JOB,
            {
                "queue_id": str(self.queue.id),
                "routing_id": str(self.queue.routing_id),
                "watchdog_escalation": request.model_dump(mode="json"),
                "settings": settings.model_dump(mode="json"),
                "expires_at": (datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
            },
            key=(
                f"{self.queue.id}:{settings.channel_id}:watchdog-alert:"
                f"{request.member.entry_id}:{request.member.head_sha}"
            ),
            replace=False,
        )
        return {"scheduled": True}

    async def deliver_watchdog_escalation(
        self,
        event_id: str,
        request: WatchdogEscalation,
        settings: RecoverySettings,
        expires_at: datetime,
    ) -> None:
        from openswe.merge_queue.controller import QueueController

        if settings != self.config.recovery or self.queue.paused or expires_at <= datetime.now(UTC):
            return
        operator = await self.operator()
        async with asyncio.timeout(10), QueueController(self.config).open_repo(self.queue) as repo:
            snapshot = await repo.native_queue(self.queue.target_branch, prove_squashes=False)
        if (
            snapshot.repository_id != self.config.repository_id
            or snapshot.queue is None
            or expires_at <= datetime.now(UTC)
        ):
            return
        for entry in snapshot.queue.entries.nodes:
            if entry.pull.state == "OPEN" and await request.member.matches(entry):
                pull = f"https://github.com/{self.config.repository}/pull/{entry.pull.number}"
                await self.post_once(
                    None,
                    event_id,
                    f"<@{operator.slack_user_id}> Merge queue watchdog: please review "
                    f"<{pull}|PR #{entry.pull.number}> in the queue.\n"
                    f"Evidence: {escape(request.evidence)}\n"
                    f"Suggested next step: {escape(request.suggested_action)}",
                    oldest=entry.enqueued_at,
                )
                return

    async def monitor_queue(self) -> None:
        await self.schedule_watchdog()
        operator = await self.operator()
        thread_id = self.watchdog_thread_id()
        thread = await self.create_thread(thread_id, operator, kind="watchdog")
        latest = await RUNTIMES.runs_on(thread.runtime, thread.metadata).latest_run(thread_id)
        if latest and latest.active:
            return
        sender = f"system:{WATCHDOG}"
        await dispatch_agent_run(
            thread_id,
            prompt("merge-queue/watchdog"),
            {
                "thread_id": thread_id,
                "source": "dashboard",
                "user_id": str(operator.id),
                "github_login": operator.github_login,
                "repo": thread.metadata["repo"],
                "started_by_id": f"{WATCHDOG}:queue",
            },
            source="dashboard",
            origin=RunOrigin.AUTOMATION,
            thread_title=None,
            context={"sender_id": sender, "surface": "automation", "kind": "system"},
            systems=[
                {"id": sender, "display_name": "Merge queue watchdog", "platform": "open-swe"}
            ],
            multitask_strategy="reject",
            system_billing=True,
        )

    async def deliver(self, job: Job, batch_id: UUID) -> None:
        settings = self.config.recovery
        assert settings is not None
        requested = job.payload.get("investigate") is True
        history = await self.queue.history(batch_id)
        if history.running_validation_id() is not None and not requested:
            return
        async with self.leased() as lease:
            history = await self.queue.history(batch_id)
            saved = history.batch.policy.get("recovery")
            if not saved and (
                history.batch.state != "active"
                or history.running_validation_id() is not None
                or not any(a.state in {"failed", "timed_out"} for a in history.attempts)
            ):
                return
            operator = await self.operator()
            state = await self.queue.ensure_recovery_thread(batch_id, settings, lease)
            if state.thread_ts is None:
                ts = await self.post_once(
                    state,
                    f"recovery:{batch_id}",
                    f"Robin is investigating merge queue batch `{batch_id}` "
                    f"in `{self.config.repository}`.",
                    oldest=history.batch.created_at,
                )
                state = state.model_copy(update={"thread_ts": ts})
                await self.queue.update_recovery_thread(batch_id, state, lease)
            assert state.thread_ts is not None
            await bind_slack_thread_id(settings.channel_id, state.thread_ts, state.thread_id)
            await self.create_thread(state.thread_id, operator)
            fingerprint = await self.fingerprint(history)
            pending = await self.pending_keys(history, state)
            paused = self.queue.paused and self.queue.recovery_pause_id in {
                d.id for d in history.decisions
            }
            if history.batch.state != "active" and not paused and not pending:
                await self.queue.update_recovery_thread(
                    batch_id, state.model_copy(update={"settled": True}), lease
                )
                return
            failed = history.batch.state == "active" and any(
                a.state in {"failed", "timed_out"} for a in history.attempts[-1:]
            )
            changed = state.delivered != fingerprint
            if not (changed or paused or failed or pending or requested):
                return
            if not changed and not requested and await jobs.get(f"{JOB}:{batch_id}:followup"):
                # Honor the owner's chosen backoff instead of an earlier automatic timer.
                return
            # Keep a durable follow-up before handing work to the model, including
            # when a previous run is active or a wake response is lost.
            assert job.key is not None
            await jobs.coalesce(
                JOB,
                job.payload,
                key=job.key,
                due_at=datetime.now(UTC) + timedelta(minutes=state.followup_minutes),
            )
            thread = await THREADS.get(state.thread_id)
            latest = (
                await RUNTIMES.runs_on(thread.runtime, thread.metadata).latest_run(state.thread_id)
                if thread
                else None
            )
            if latest is not None and latest.active:
                return

        # The agent can immediately call tools that need this queue's lease.
        await wake_thread_owner(
            settings.channel_id,
            state.thread_ts,
            operator.slack_user_id,
            prompt("merge-queue/recovery", batch_id=str(batch_id)),
            workflow=WakeWorkflow.MERGE_QUEUE_RECOVERY,
            wait_for_completion=False,
        )
        async with self.leased() as lease:
            current = await self.queue.ensure_recovery_thread(batch_id, settings, lease)
            if current.thread_id == state.thread_id and current.delivered == state.delivered:
                await self.queue.update_recovery_thread(
                    batch_id, current.model_copy(update={"delivered": fingerprint}), lease
                )

    async def cancel_validation(self, request: ValidationCancellation) -> dict[str, JsonValue]:
        from openswe.merge_queue.controller import QueueController
        from openswe.merge_queue.native import NativeQueueRuntime

        async with self.leased() as lease:
            if await self.is_watchdog():
                batch = await self.queue.active_native_batch(lease)
                if batch is None or batch.id != request.batch_id:
                    raise ValueError("Validation no longer belongs to the running queue attempt")
                history = await self.queue.history(batch.id)
            else:
                history, _ = await self.bound()
            if (
                request.batch_id != history.batch.id
                or self.queue.paused
                or history.batch.policy.get("trust") != self.config.native_trust
                or history.running_validation_id() != request.run_id
                or history.attempts[-1].id != request.attempt_id
            ):
                raise ValueError("Validation no longer belongs to the running queue attempt")
            references = {
                row.key: row.reference
                for row in history.evidence
                if row.attempt_id == request.attempt_id
            }
            if "validation-cancel-requested" in references:
                return {"cancellation_requested": True, "run_id": request.run_id}
            work = await NativeWork.restore(history.batch, history.attempts[-1], references)
            controller = QueueController(self.config)
            runtime = NativeQueueRuntime(
                self.queue.id,
                self.config.repository_id,
                controller.open_repo,
                config=self.config,
                dispatcher=controller.dispatcher,
            )
            await runtime.cancel_validation(self.queue, work, request.run_id, lease)
            await self.queue.record_evidence(
                request.attempt_id,
                "validation-cancel-requested",
                {"run_id": request.run_id, "reason": request.reason},
                lease,
            )
        return {"cancellation_requested": True, "run_id": request.run_id}

    @asynccontextmanager
    async def awaiting_main_advance(self) -> AsyncIterator[None]:
        """Reconcile soon when an action waits on the controller to verify a main advance."""
        try:
            yield
        except RecoveryMainAdvancePending:
            await QueueJob(
                queue_id=self.queue.id, routing_id=self.queue.bound_routing_id
            ).retry_soon()
            raise

    async def quarantine(self, request: RecoveryQuarantine) -> dict[str, JsonValue]:
        return await self.quarantine_identity(request, self.quarantine_retry(request))

    @asynccontextmanager
    async def quarantine_retry(
        self, request: RecoveryQuarantine
    ) -> AsyncGenerator[tuple[BaseTool, UUID]]:
        from openswe.merge_queue.controller import QueueController

        if self.config.repository != "langchain-ai/langchainplus":
            raise PermissionError("Test quarantine is not configured for this queue")
        async with (
            self.awaiting_main_advance(),
            self.leased() as lease,
            QueueController(self.config).open_repo(self.queue) as repo,
        ):
            history, state = await self.bound()
            if request.batch_id != history.batch.id:
                raise PermissionError("Quarantine belongs to another recovery sequence")
            tool = await self.quarantine_tool()
            snapshot = await repo.native_queue(self.queue.target_branch)
            if snapshot.repository_id != self.config.repository_id:
                raise PermissionError("Queue repository identity changed")
            proposal = RecoveryProposal(
                request_key=uuid7(),
                batch_id=request.batch_id,
                attempt_id=request.attempt_id,
                candidate_sha=request.candidate_sha,
                action="retry",
                reason=request.reason,
            )
            await self.queue.check_native_retry(
                proposal, state.thread_id, snapshot, lease, trust=self.config.native_trust
            )
            yield tool, proposal.request_key

    @staticmethod
    async def quarantine_tool() -> BaseTool:
        tools = await load_mcp_tools(BotTools().source(), connection_name="lmt")
        name = "homebase_prod_bot_flaky_tests_quarantine"
        matches = [tool for tool in tools if (tool.metadata or {}).get("mcp_tool_name") == name]
        if len(matches) != 1:
            raise ValueError(
                "Production Homebase quarantine tool is unavailable in Robin's bot kit"
            )
        return matches[0]

    @staticmethod
    async def quarantine_identity(
        request: RecoveryQuarantine, invocation: AbstractAsyncContextManager[tuple[BaseTool, UUID]]
    ) -> dict[str, JsonValue]:
        async with invocation as (tool, request_key):
            arguments: dict[str, JsonValue] = {"reason": request.reason}
            if request.test_identity_id is not None:
                arguments["test_identity_ids"] = [str(request.test_identity_id)]
            elif request.test is not None:
                arguments["tests"] = [request.test.model_dump(mode="json", exclude_none=True)]
            if request.failed_run is not None:
                arguments["failed_run"] = request.failed_run.model_dump(
                    mode="json", exclude_none=True
                )
            response = await tool.ainvoke(
                {
                    "type": "tool_call",
                    "id": str(request_key),
                    "name": tool.name,
                    "args": arguments,
                }
            )
            uncertain = "Production Homebase quarantine was not confirmed; check the exact test state before retrying"
            if not isinstance(response, ToolMessage) or response.status != "success":
                raise ValueError(uncertain)
            artifact = response.artifact
            result = artifact.get("structured_content") if isinstance(artifact, dict) else None
            if not isinstance(result, dict) or not isinstance(
                result.get("quarantined_test_identity_ids"), list
            ):
                raise ValueError(uncertain)
            try:
                ids = TypeAdapter(list[UUID]).validate_python(
                    result["quarantined_test_identity_ids"]
                )
            except ValidationError:
                raise ValueError(uncertain) from None
            if len(ids) > 1 or (
                ids and request.test_identity_id is not None and ids != [request.test_identity_id]
            ):
                raise ValueError(uncertain)
            return {"quarantined_test_identity_ids": [str(identity) for identity in ids]}

    async def act(self, proposal: RecoveryProposal) -> dict[str, JsonValue]:
        from openswe.merge_queue.controller import QueueController

        async with (
            self.awaiting_main_advance(),
            self.leased() as lease,
            QueueController(self.config).open_repo(self.queue) as repo,
        ):
            history, state = await self.bound()
            if proposal.batch_id != history.batch.id:
                raise PermissionError("Proposal belongs to another recovery sequence")
            if not proposal.reason.strip() or (
                proposal.action in {"defer", "escalate", "except_tests"}
                and not proposal.suggested_fix.strip()
            ):
                raise ValueError(
                    "Give evidence and, for deferral, escalation or workflow exceptions, a concrete fix"
                )
            snapshot = await repo.native_queue(self.queue.target_branch)
            if snapshot.repository_id != self.config.repository_id:
                raise PermissionError("Queue repository identity changed")
            decision = await self.queue.decide_native_recovery(
                proposal,
                state.thread_id,
                snapshot,
                lease,
                trust=self.config.native_trust,
                allow_test_exceptions=self.config.allow_test_exceptions,
            )
        await self.schedule(history.batch.id)
        return decision.model_dump(mode="json")

    async def resume(self, pause_id: UUID, reason: str) -> dict[str, JsonValue]:
        if not reason.strip() or len(reason) > 4000:
            raise ValueError("Give a recovery observation in 1–4000 characters")
        async with self.leased() as lease:
            history, state = await self.bound()
            await self.queue.resume_native_recovery(
                history.batch.id,
                state.thread_id,
                pause_id,
                reason,
                lease,
                trust=self.config.native_trust,
            )
        await self.schedule(history.batch.id)
        return {"resumed_pause_id": str(pause_id)}

    async def follow_up(self, minutes: int) -> dict[str, JsonValue]:
        async with self.leased() as lease:
            history, state = await self.bound()
            owns_pause = self.queue.recovery_pause_id in {d.id for d in history.decisions}
            if not (
                owns_pause
                or history.batch.state == "active"
                or await self.pending_keys(history, state)
            ):
                raise ValueError("This recovery sequence has finished")
            state = RecoveryThread.model_validate(
                {**state.model_dump(), "followup_minutes": minutes}
            )
            await self.queue.update_recovery_thread(history.batch.id, state, lease)
            await self.schedule(
                history.batch.id, minutes=state.followup_minutes, replace=True, investigate=True
            )
        return {"followup_minutes": minutes}

    async def notify(self, event_id: str) -> dict[str, JsonValue]:
        async with self.leased() as lease:
            history, state = await self.bound()
            if ts := state.notices.get(event_id):
                return {"channel_id": state.settings.channel_id, "ts": ts}
            notices = await self.notices(history, state)
            if event_id not in notices:
                raise ValueError("Notification is not pending or its outcome is unconfirmed")
            ts = await self.post_once(state, f"{history.batch.id}:{event_id}", notices[event_id])
            await self.queue.update_recovery_thread(
                history.batch.id,
                state.model_copy(update={"notices": {**state.notices, event_id: ts}}),
                lease,
            )
            return {"channel_id": state.settings.channel_id, "ts": ts}
