"""Recovery delivery reconciles uncertain sends and rejects unbound callers."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import uuid7

import pytest
from langchain_core.messages import ToolMessage
from pydantic import JsonValue
from tenacity import wait_none

from openswe.github.pull_request_status import DequeuedPull
from openswe.merge_queue import diagnosis
from openswe.merge_queue.configuration import QueueConfiguration
from openswe.merge_queue.controller import QueueController
from openswe.merge_queue.diagnosis import ConflictRepair, QueueBusy, QueueRecovery
from openswe.merge_queue.dispatch import ConflictRemoval, ConflictRemovalResult
from openswe.merge_queue.models import Lease
from openswe.merge_queue.recovery import (
    RecoveryDecision,
    RecoveryMember,
    RecoveryProposal,
    RecoveryQuarantine,
    RecoverySettings,
    RecoveryThread,
)
from openswe.merge_queue.store import BatchHistory, MergeQueue
from openswe.run_config import RunConfig
from openswe.source_context import SlackThreadRef
from openswe.tools.merge_queue import merge_queue_recovery_status
from openswe.trace_metadata import RunOrigin


class SlackDelivery:
    def __init__(self):
        self.messages: list[dict[str, JsonValue]] = []
        self.posts = 0
        self.incomplete = False

    async def conversations_history(self, **kwargs: object) -> dict[str, JsonValue]:
        return {
            "messages": [
                message
                for message in self.messages
                if float(str(message["ts"])) >= float(str(kwargs.get("oldest", 0)))
            ],
            "has_more": self.incomplete,
        }

    async def conversations_replies(self, **kwargs: object) -> dict[str, JsonValue]:
        return await self.conversations_history(**kwargs)

    async def chat_postMessage(self, **kwargs: JsonValue) -> dict[str, JsonValue]:
        self.posts += 1
        self.messages.append(
            {
                "ts": str(datetime.now(UTC).timestamp()),
                "user": "UROBIN",
                "metadata": kwargs["metadata"],
                "text": kwargs["text"],
                "channel": kwargs["channel"],
                **({"thread_ts": kwargs["thread_ts"]} if "thread_ts" in kwargs else {}),
            }
        )
        raise TimeoutError("Slack accepted the message but the response was lost")


class RecoveryTurn:
    def __init__(self, service, state, history, outcome):
        self.service, self.state, self.history = service, state, history
        self.outcome = outcome
        self.held = False
        self.active = False
        self.wakes = 0
        self.wake_claims: set[tuple[str, str]] = set()
        self.dispatch_started = asyncio.Event()
        self.allow_dispatch = asyncio.Event()

    async def claim_wake(self, scope: str, key: str, *, ttl: timedelta) -> bool:
        if (scope, key) in self.wake_claims:
            return False
        self.wake_claims.add((scope, key))
        return True

    async def release_wake(self, scope: str, key: str) -> None:
        self.wake_claims.remove((scope, key))

    async def latest(self, thread_id: str) -> Mock:
        return Mock(active=self.active)

    async def claim(self, owner, ttl, *, config):
        if self.held:
            return None
        self.held = True
        return Lease(owner=owner, fence=1)

    async def release(self, lease):
        self.held = False

    async def ensure(self, *args):
        return self.state

    async def save(self, batch_id, state, lease):
        assert self.held
        self.state = state

    async def bound(self):
        return self.history, self.state

    async def wake(self, *args, **kwargs):
        self.wakes += 1
        if self.outcome == "overlap":
            self.dispatch_started.set()
            await self.allow_dispatch.wait()
        if self.outcome == "failed":
            raise TimeoutError("Dispatch did not start")
        self.active = True
        await self.service.notify("notice")
        await self.service.follow_up(30)
        if self.outcome == "lost_response":
            raise TimeoutError("Dispatch accepted but response lost")
        return self.state.thread_id


class TestRecoveryQuarantine:
    @pytest.mark.parametrize(
        "outcome", ["confirmed", "already", "wrong-id", "no-prod", "no-budget"]
    )
    async def test_only_bound_retry_uses_dev_homebase(self, monkeypatch, outcome):
        failed_run = {
            "ci_run_id": "47243956758-1",
            "ci_run_attempt": 2,
            "commit_sha": "a" * 40,
            "failure_message": "Expected OK",
        }
        request = RecoveryQuarantine.model_validate(
            {
                "batch_id": uuid7(),
                "attempt_id": uuid7(),
                "candidate_sha": "a" * 40,
                "reason": "Same intermittent failure on main",
                "test_identity_id": uuid7(),
                "failed_run": failed_run,
            }
        )
        config = QueueConfiguration(
            routing_id=uuid7(),
            repository="langchain-ai/langchainplus",
            repository_id=1,
            mode="native",
            operator_emails={"operator@example.com"},
        )
        queue = Mock(spec=MergeQueue, target_branch="main")
        queue.check_native_retry = AsyncMock(
            side_effect=ValueError("Recovery decision budget exhausted")
            if outcome == "no-budget"
            else None
        )
        service = QueueRecovery(config, queue)
        lease = AsyncMock()
        lease.__aenter__.return_value = Lease(owner=uuid7(), fence=1)
        monkeypatch.setattr(service, "leased", lambda: lease)
        monkeypatch.setattr(
            service,
            "bound",
            AsyncMock(
                return_value=(Mock(batch=Mock(id=request.batch_id)), Mock(thread_id="bound"))
            ),
        )
        repo = AsyncMock()
        repo.__aenter__.return_value.native_queue.return_value.repository_id = config.repository_id
        monkeypatch.setattr(QueueController, "open_repo", lambda *_: repo)
        ids = (
            []
            if outcome == "already"
            else [str(uuid7() if outcome == "wrong-id" else request.test_identity_id)]
        )
        result = {"quarantined_test_identity_ids": ids}
        prod = Mock()
        prod.name = "mcp_lmt_homebase_prod_bot_flaky_tests_quarantine"
        prod.metadata = {"mcp_tool_name": "homebase_prod_bot_flaky_tests_quarantine"}
        prod.ainvoke = AsyncMock(
            return_value=ToolMessage(
                content=json.dumps(result),
                tool_call_id="quarantine",
                artifact={"structured_content": result},
            )
        )
        dev = Mock()
        dev.name = "mcp_lmt_homebase_dev_bot_flaky_tests_quarantine"
        dev.metadata = {"mcp_tool_name": "homebase_dev_bot_flaky_tests_quarantine"}
        dev.ainvoke = AsyncMock()
        monkeypatch.setattr(
            diagnosis,
            "load_mcp_tools",
            AsyncMock(return_value=[dev] if outcome == "no-prod" else [dev, prod]),
        )

        if outcome in {"confirmed", "already"}:
            assert await service.quarantine(request) == result
            assert prod.ainvoke.call_args.args[0]["args"] == {
                "test_identity_ids": [str(request.test_identity_id)],
                "reason": request.reason,
                "failed_run": failed_run,
            }
        else:
            error = {
                "no-budget": "Recovery decision budget exhausted",
                "wrong-id": "quarantine was not confirmed",
                "no-prod": "Production Homebase quarantine tool is unavailable",
            }[outcome]
            with pytest.raises(ValueError, match=error):
                await service.quarantine(request)
            if outcome != "wrong-id":
                prod.ainvoke.assert_not_awaited()
        dev.ainvoke.assert_not_awaited()


class TestRecoveryDelivery:
    @staticmethod
    async def setup(monkeypatch):
        settings = RecoverySettings(channel_id="C123456", operator_id=uuid7())
        config = Mock(spec=QueueConfiguration, recovery=settings, allow_test_exceptions=False)
        service = QueueRecovery(config, Mock(spec=MergeQueue))
        state = RecoveryThread(settings=settings, thread_id="bound-thread", thread_ts="123.000")
        slack = SlackDelivery()
        connection = AsyncMock()
        connection.__aenter__.return_value = slack
        monkeypatch.setattr(diagnosis.SlackClient, "bot", lambda: connection)
        monkeypatch.setenv("SLACK_BOT_USER_ID", "UROBIN")
        return service, state, slack

    @pytest.mark.usefixtures("registry_db")
    @pytest.mark.parametrize("minutes", [3, 15])
    async def test_bound_retry_advances_only_a_later_automatic_timer(self, monkeypatch, minutes):
        service, _, _ = await self.setup(monkeypatch)
        service.queue.id, service.queue.routing_id = uuid7(), uuid7()
        service.queue.paused = False
        batch_id = uuid7()
        service.queue.recovery_batches = AsyncMock(return_value=[batch_id])
        service.queue.history = AsyncMock(
            return_value=Mock(batch=Mock(policy={}), running_validation_id=Mock(return_value=42))
        )
        await service.schedule(batch_id, minutes=minutes)
        await service.schedule(batch_id, minutes=15, investigate=True)
        key = f"{diagnosis.JOB}:{batch_id}"
        automatic = await diagnosis.jobs.get(key)
        followup = await diagnosis.jobs.get(f"{key}:followup")
        assert automatic is not None and followup is not None

        before = datetime.now(UTC)
        await service.reconcile(Mock(spec=Lease))
        after = datetime.now(UTC)

        updated = await diagnosis.jobs.get(key)
        assert updated is not None and updated.id == automatic.id
        if minutes == 15:
            assert before + timedelta(minutes=5) <= updated.due_at <= after + timedelta(minutes=5)
        else:
            assert updated.due_at == automatic.due_at
        kept = await diagnosis.jobs.get(f"{key}:followup")
        assert kept is not None and kept.due_at == followup.due_at

    @pytest.mark.parametrize("root", [False, True])
    async def test_lost_slack_response_is_reconciled_without_another_send(self, monkeypatch, root):
        service, state, slack = await self.setup(monkeypatch)
        oldest = datetime(2026, 1, 1, tzinfo=UTC) if root else None
        with pytest.raises(TimeoutError):
            await service.post_once(state, "event-1", "Confirmed outcome", oldest=oldest)
        assert (
            await service.post_once(state, "event-1", "Confirmed outcome", oldest=oldest)
            == slack.messages[0]["ts"]
        )
        assert slack.posts == 1

    @pytest.mark.parametrize(
        "outcome, reason, repository, override, repair_enabled",
        [
            (outcome, reason, "langchain-ai/langchainplus", None, True)
            for outcome in ("confirmed", "replacement", "uncertain", "forbidden")
            for reason in (
                "conflict",
                "unmergeable",
                "stale_head",
                "unproven_squash",
                "unresolved_threads",
            )
        ]
        + [
            ("confirmed", "unmergeable", "langchain-ai/langchainplus", False, False),
            ("confirmed", "unmergeable", "acme/widgets", None, False),
            ("confirmed", "unmergeable", "acme/widgets", True, True),
        ],
    )
    async def test_conflict_notice_deduplicates_across_ticks(
        self, monkeypatch, outcome, reason, repository, override, repair_enabled
    ):
        service, _, slack = await self.setup(monkeypatch)
        if override is not None:
            settings = service.config.recovery.model_copy(update={"repair_conflicts": override})
            service.config.recovery = RecoverySettings.model_validate(settings.model_dump())
        service.config.repository, service.config.repository_id = repository, 42
        service.config.routing_id = uuid7()
        repair_jobs = {}

        async def schedule(kind, payload, *, key, due_at, replace):
            assert kind == diagnosis.REPAIR_JOB
            assert not replace
            work = ConflictRepair.model_validate(payload)
            if work.report_only:
                assert due_at == work.deadline
            else:
                assert (
                    now + timedelta(seconds=15)
                    <= due_at
                    <= datetime.now(UTC) + timedelta(seconds=15)
                )
            repair_jobs.setdefault(key, work)

        monkeypatch.setattr(diagnosis.jobs, "schedule", schedule)
        service.queue.id = uuid7()
        monkeypatch.setattr(
            QueueRecovery, "operator", AsyncMock(return_value=Mock(slack_user_id="UOPERATOR"))
        )
        connection = AsyncMock()
        connection.__aenter__.return_value.repo = Mock(
            return_value=Mock(
                pull_request=Mock(
                    return_value=Mock(pull=AsyncMock(return_value={"user": {"login": "author"}}))
                )
            )
        )
        monkeypatch.setattr(diagnosis.GitHubClient, "as_app", lambda *args, **kwargs: connection)
        monkeypatch.setattr(
            diagnosis.User, "for_login", AsyncMock(return_value=Mock(slack_user_id="UAUTHOR"))
        )
        now = datetime.now(UTC)
        request = ConflictRemoval(
            reason=reason,
            candidate_sha="d" * 40 if reason == "unproven_squash" else None,
            repository_id=42,
            entry_id="entry-7",
            number=7,
            head_sha="b" * 40,
            main_sha="a" * 40,
            enqueued_at=datetime.now(UTC) - timedelta(minutes=10),
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
        removed = RecoveryMember(
            entry_id="entry-7",
            number=7,
            head_sha="c" * 40 if outcome == "replacement" else "b" * 40,
        )
        result = ConflictRemovalResult(
            removed=None if outcome in {"uncertain", "forbidden"} else removed,
            uncertain=outcome == "uncertain",
            forbidden=outcome == "forbidden",
        )
        with pytest.raises(TimeoutError):
            await service.notify_conflict(request, result, enqueue_event_id="added")
        later = request.model_copy(update={"expires_at": request.expires_at + timedelta(minutes=1)})
        await service.notify_conflict(later, result, enqueue_event_id="added")
        assert slack.posts == 1
        text = slack.messages[0]["text"]
        assert isinstance(text, str)
        assert "<@UAUTHOR>" in text
        assert ("can tag Robin here" in text) == (
            repair_enabled and outcome == "confirmed" and reason == "unmergeable"
        )
        assert {
            "confirmed": "Robin dequeued",
            "replacement": "changed during automatic removal",
            "uncertain": "could not confirm",
            "forbidden": "permissions",
        }[outcome] in text
        if outcome == "confirmed":
            assert {
                "conflict": "merge conflicts",
                "unmergeable": "unmergeable",
                "stale_head": "older commit",
                "unproven_squash": "could not prove",
                "unresolved_threads": "review conversation",
            }[reason] in text
        if repair_enabled and outcome == "confirmed" and reason in {"conflict", "unmergeable"}:
            repair, report = sorted(repair_jobs.values(), key=lambda work: work.report_only)
            assert repair.request == later
            assert repair.enqueue_event_id == "added"
            assert report.report_only and report.notice_ts == repair.notice_ts
            assert report.recipient_id == "UAUTHOR"
            assert "may attempt an automatic repair" in text
            pull = DequeuedPull.model_validate(
                {
                    "state": "OPEN",
                    "isDraft": False,
                    "headRefOid": request.head_sha,
                    "baseRefName": "main",
                    "headRepository": {"nameWithOwner": repository},
                    "isInMergeQueue": False,
                    "isMergeQueueEnabled": True,
                    "timelineItems": {
                        "nodes": [
                            {
                                "__typename": "AddedToMergeQueueEvent",
                                "id": "added",
                                "createdAt": now,
                            },
                            {
                                "__typename": "RemovedFromMergeQueueEvent",
                                "id": "removed",
                                "createdAt": now,
                                "actor": {"databaseId": 314},
                            },
                        ]
                    },
                }
            )
            assert repair.removal_id(pull, repository, 314) == "removed"
            assert repair.removal_id(pull, repository, 315) is None
            assert (
                repair.model_copy(update={"enqueue_event_id": "previous-add"}).removal_id(
                    pull, repository, 314
                )
                is None
            )
            service.queue.mode = "native"
            monkeypatch.setattr(MergeQueue, "load", AsyncMock(return_value=service.queue))
            monkeypatch.setattr(QueueConfiguration, "load", AsyncMock(return_value=service.config))
            repo = connection.__aenter__.return_value.repo.return_value
            repo.pull_request.return_value.dequeue_state = AsyncMock(
                return_value=pull.model_copy(update={"is_in_merge_queue": True})
            )
            monkeypatch.setattr(QueueController, "open_repo", Mock(return_value=connection))
            connection.__aenter__.return_value = repo
            service.config.check_app_id = None
            service.config.mode = "native"
            job = Mock(payload=report.model_dump(mode="json"))
            with pytest.raises(TimeoutError):
                await service.run_conflict_repair(job)
            await service.run_conflict_repair(job)
            assert slack.posts == 2
            assert slack.messages[-1]["thread_ts"] == slack.messages[0]["ts"]
            assert "back in the merge queue" in slack.messages[-1]["text"]
        else:
            assert not repair_jobs
        if outcome == "uncertain":
            with pytest.raises(TimeoutError):
                await service.notify_conflict(later, ConflictRemovalResult(removed=removed))
            assert slack.posts == 2

    async def test_incomplete_history_does_not_resend(self, monkeypatch):
        service, state, slack = await self.setup(monkeypatch)
        slack.incomplete = True
        with pytest.raises(RuntimeError, match="incomplete"):
            await service.post_once(state, "event-1", "Confirmed outcome")
        assert slack.posts == 0

    @pytest.mark.parametrize("read_only", [False, True])
    async def test_bound_thread_requires_current_operator_and_slack_binding(
        self, monkeypatch, read_only
    ):
        service, state, _ = await self.setup(monkeypatch)
        history = Mock(batch=Mock(policy={"recovery": state.model_dump(mode="json")}))
        service.queue.recovery_for_thread = AsyncMock(return_value=history)
        service.operator = AsyncMock(return_value=Mock(id=state.settings.operator_id))
        monkeypatch.setattr(
            diagnosis, "lookup_slack_thread_id", AsyncMock(return_value=state.thread_id)
        )
        cfg = RunConfig(thread_id=state.thread_id, user_id=str(uuid7()))
        monkeypatch.setattr(RunConfig, "from_runtime", lambda: cfg)
        with pytest.raises(
            PermissionError,
            match="bound Slack conversation" if read_only else "configured recovery operator",
        ):
            await service.bound(read_only=read_only)
        cfg.user_id = str(state.settings.operator_id)
        assert await service.bound(read_only=read_only) == (history, state)
        monkeypatch.setattr(
            diagnosis, "lookup_slack_thread_id", AsyncMock(return_value="other-thread")
        )
        with pytest.raises(PermissionError, match="Slack binding"):
            await service.bound(read_only=read_only)
        monkeypatch.setattr(
            diagnosis, "lookup_slack_thread_id", AsyncMock(return_value=state.thread_id)
        )
        service.config.recovery = state.settings.model_copy(update={"channel_id": "C654321"})
        with pytest.raises(PermissionError, match="authorization changed"):
            await service.bound(read_only=read_only)

    async def test_watchdog_requires_scheduled_run_for_exact_batch_and_operator(self, monkeypatch):
        service, state, _ = await self.setup(monkeypatch)
        service.queue.id = uuid7()
        batch_id = uuid7()
        history = Mock()
        service.queue.history = AsyncMock(return_value=history)
        service.operator = AsyncMock(return_value=Mock(id=state.settings.operator_id))
        cfg = RunConfig(
            thread_id=service.watchdog_thread_id(batch_id),
            origin=RunOrigin.AUTOMATION,
            started_by_id=f"{diagnosis.WATCHDOG}:{batch_id}",
            user_id=str(state.settings.operator_id),
        )
        monkeypatch.setattr(RunConfig, "from_runtime", lambda: cfg)
        assert await service.watchdog_history() == history
        for changed in (
            {"thread_id": service.watchdog_thread_id(uuid7())},
            {"origin": RunOrigin.DASHBOARD},
            {"user_id": str(uuid7())},
        ):
            monkeypatch.setattr(
                RunConfig, "from_runtime", lambda changed=changed: cfg.model_copy(update=changed)
            )
            with pytest.raises(PermissionError, match="scheduled watchdog"):
                await service.watchdog_history()

    @pytest.mark.parametrize(
        "caller",
        [
            "operator",
            "slack",
            "dashboard",
            "other-channel",
            "other-conversation",
            "no-slack",
            "no-user",
            "no-origin",
        ],
    )
    async def test_status_limits_slack_followups_to_read_only_summary(self, monkeypatch, caller):
        service, state, _ = await self.setup(monkeypatch)
        assert state.thread_ts is not None
        service.config.repository = "acme/widgets"
        service.config.mode, service.config.check_app_id = "native", None
        service.queue.paused, service.queue.recovery_pause_id = False, None
        deadline = datetime.now(UTC) + timedelta(minutes=10)
        history = BatchHistory(
            members=[],
            batch=Mock(
                id=uuid7(),
                state="active",
                policy={"recovery": state.model_dump(mode="json")},
                candidate={
                    "entries": [
                        {
                            "id": "entry-7",
                            "position": 1,
                            "state": "QUEUED",
                            "enqueuedAt": deadline.isoformat(),
                            "pullRequest": {
                                "number": 7,
                                "headRefOid": "b" * 40,
                                "state": "OPEN",
                                "reviewDecision": "APPROVED",
                                "isDraft": False,
                                "baseRefName": "main",
                                "headRepository": {"nameWithOwner": "acme/widgets"},
                            },
                        }
                    ]
                },
                deadline=deadline,
                max_attempts=3,
                max_plans=2,
                candidate_error="operator-only diagnostic",
                base_sha="a" * 40,
            ),
            attempts=[
                Mock(id=uuid7(), state="failed", deadline=deadline),
                Mock(id=uuid7(), state="running", deadline=deadline),
            ],
            decisions=[],
            evidence=[Mock(attempt_id=uuid7(), key="logs", reference={"details": "operator-only"})],
        )
        service.queue.recovery_for_thread = AsyncMock(return_value=history)
        service.operator = AsyncMock(return_value=Mock(id=state.settings.operator_id))
        service.notices = AsyncMock(return_value={"pending": "operator-only notification"})
        monkeypatch.setattr(
            diagnosis, "lookup_slack_thread_id", AsyncMock(return_value=state.thread_id)
        )
        monkeypatch.setattr(QueueRecovery, "current", AsyncMock(return_value=service))
        cfg = RunConfig(
            thread_id=state.thread_id,
            user_id=str(state.settings.operator_id if caller == "operator" else uuid7()),
            origin=RunOrigin.SLACK,
            slack_thread=SlackThreadRef(
                channel_id=state.settings.channel_id, thread_ts=state.thread_ts
            ),
        )
        if caller in {"operator", "dashboard"}:
            cfg.origin = RunOrigin.DASHBOARD
        elif caller == "other-channel":
            cfg.slack_thread = SlackThreadRef(channel_id="C654321", thread_ts=state.thread_ts)
        elif caller == "other-conversation":
            cfg.slack_thread = SlackThreadRef(
                channel_id=state.settings.channel_id, thread_ts="456.000"
            )
        elif caller == "no-slack":
            cfg.slack_thread = None
        elif caller == "no-user":
            cfg.user_id = None
        elif caller == "no-origin":
            cfg.origin = None
        monkeypatch.setattr(RunConfig, "from_runtime", lambda: cfg)
        if caller not in {"operator", "slack"}:
            with pytest.raises(PermissionError, match="bound Slack conversation"):
                await merge_queue_recovery_status()
            return
        status = await merge_queue_recovery_status()
        if caller == "operator":
            assert status["terminal_reason"] == "operator-only diagnostic"
            assert status["evidence"] == [
                {
                    "attempt_id": str(history.evidence[0].attempt_id),
                    "key": "logs",
                    "reference": {"details": "operator-only"},
                }
            ]
            assert status["notifications"] == {"pending": "operator-only notification"}
            return
        assert status == {
            "read_only": True,
            "repository": "acme/widgets",
            "conversation": {"channel_id": state.settings.channel_id, "thread_ts": state.thread_ts},
            "batch_id": str(history.batch.id),
            "state": "active",
            "pull_requests": [7],
            "deadline": deadline.isoformat(),
            "remaining_attempts": 1,
            "attempts": [
                {"state": "failed", "deadline": deadline.isoformat()},
                {"state": "running", "deadline": deadline.isoformat()},
            ],
            "paused": False,
        }
        lease = Lease(owner=uuid7(), fence=1)
        service.queue.claim, service.queue.release = AsyncMock(return_value=lease), AsyncMock()
        monkeypatch.setattr(MergeQueue, "load", AsyncMock(return_value=service.queue))
        connection = AsyncMock()
        repo = connection.__aenter__.return_value
        monkeypatch.setattr(QueueController, "open_repo", lambda *args: connection)
        proposal = RecoveryProposal(
            request_key=uuid7(),
            batch_id=history.batch.id,
            attempt_id=history.attempts[-1].id,
            candidate_sha="a" * 40,
            action="retry",
            reason="Try validation again",
        )
        with pytest.raises(PermissionError, match="configured recovery operator"):
            await service.act(proposal)
        repo.native_queue.assert_not_awaited()
        service.queue.decide_native_recovery.assert_not_awaited()

    @pytest.mark.parametrize(
        "mapped_author,status,action",
        [
            (False, "applied", "defer"),
            (True, "applied", "defer"),
            (False, "superseded", "defer"),
            (False, "applied", "retry"),
        ],
    )
    async def test_notice_waits_for_decision_and_uses_verified_identity(
        self, monkeypatch, mapped_author, status, action
    ):
        service, state, _ = await self.setup(monkeypatch)
        service.config.repository = "acme/widgets"
        service.operator = AsyncMock(return_value=Mock(slack_user_id="UOPERATOR"))
        proposal = RecoveryProposal(
            request_key=uuid7(),
            batch_id=uuid7(),
            attempt_id=uuid7(),
            candidate_sha="a" * 40,
            action=action,
            reason="Assertion introduced by this PR. <@UNTRUSTED>",
            suggested_fix="Restore the prior expected behavior.",
            evidence="test_total failed: 1500 != 1549.",
            member=RecoveryMember(entry_id="entry-7", number=7, head_sha="b" * 40)
            if action == "defer"
            else None,
            additional_members=(RecoveryMember(entry_id="entry-8", number=8, head_sha="c" * 40),)
            if action == "defer"
            else (),
        )
        decision = RecoveryDecision(
            proposal=proposal,
            thread_id=state.thread_id,
            members=await proposal.targets(),
            generation=None,
            status="pending",
        )
        row = Mock(id=uuid7(), plan=decision.model_dump(mode="json"))
        history = Mock(
            decisions=[row],
            evidence=[
                Mock(attempt_id=proposal.attempt_id, key="validation-run", reference={"run_id": 42})
            ],
            attempts=[],
            batch=Mock(
                id=proposal.batch_id,
                state="active",
                policy={},
                candidate={"entries": []},
                deadline=datetime.now(UTC),
                max_plans=1,
                max_attempts=3,
            ),
        )
        assert await service.notices(history, state) == {}
        assert (await service.context(history, state))["remaining_decisions"] == 0
        row.plan = decision.model_copy(update={"status": status}).model_dump(mode="json")
        if action == "retry":
            key = f"decision:{row.id}:applied"
            message = (await service.notices(history, state))[key]
            assert "approved a validation retry" in message and proposal.evidence in message
            assert "<@UNTRUSTED>" not in message
            state = state.model_copy(update={"notices": {key: "123.456"}})
            assert await service.notices(history, state) == {}
            return
        if status == "superseded":
            context = await service.context(history, state)
            assert context["remaining_decisions"] == 1
            key = f"decision:{row.id}:superseded"
            assert "did not dequeue" in (await service.notices(history, state))[key]
            state = state.model_copy(update={"notices": {key: "123.456"}})
            assert await service.notices(history, state) == {}
            return
        connection = AsyncMock()
        github = connection.__aenter__.return_value
        github.repo = Mock(
            return_value=Mock(
                pull_request=Mock(
                    return_value=Mock(
                        pull=AsyncMock(return_value={"user": {"login": "developer"}}),
                    )
                )
            )
        )
        monkeypatch.setattr(diagnosis.GitHubClient, "as_app", lambda *args, **kwargs: connection)
        monkeypatch.setattr(
            diagnosis.User,
            "for_login",
            AsyncMock(
                return_value=Mock(slack_user_id="UAUTHOR") if mapped_author else None,
            ),
        )
        notices = await service.notices(history, state)
        message = notices[f"decision:{row.id}:applied"]
        assert ("<@UAUTHOR>" if mapped_author else "<@UOPERATOR>") in message
        assert "<@UNTRUSTED>" not in message
        assert "github.com/acme/widgets/pull/7" in message
        assert "github.com/acme/widgets/pull/8" in message
        assert message.splitlines()[0].startswith("Merge queue batch update:")
        assert [line.split(":", 1)[0] for line in message.splitlines()[1:]] == [
            "Issue",
            "Evidence",
            "Suggested fix",
        ]
        assert proposal.evidence in message and proposal.suggested_fix in message
        assert message.count("actions/runs/42") == 1

    async def test_exception_notice_waits_for_publication_and_tags_owner(self, monkeypatch):
        service, state, _ = await self.setup(monkeypatch)
        service.operator = AsyncMock(return_value=Mock(slack_user_id="UOPERATOR"))
        monkeypatch.setattr(
            diagnosis.User, "for_login", AsyncMock(return_value=Mock(slack_user_id="UAUTHOR"))
        )
        proposal = RecoveryProposal(
            request_key=uuid7(),
            batch_id=uuid7(),
            attempt_id=uuid7(),
            candidate_sha="a" * 40,
            action="except_tests",
            tests=("candidate-services / Pull database image",),
            reason="Registry outage is independent of the queued changes; accept missing coverage.",
            evidence="The same unchanged image fails to pull on main with HTTP 503.",
            suggested_fix="Restore registry availability.",
            responsible_login="developer",
        )
        decision = RecoveryDecision(
            proposal=proposal,
            thread_id=state.thread_id,
            members=(),
            generation=None,
            status="applied",
        )
        row = Mock(id=uuid7(), plan=decision.model_dump(mode="json"))
        history = Mock(
            decisions=[row],
            evidence=[],
            batch=Mock(id=proposal.batch_id, state="active", policy={}),
        )
        assert await service.notices(history, state) == {}
        history.evidence = [Mock(attempt_id=proposal.attempt_id, key="test-exception-published")]
        key = f"decision:{row.id}:applied"
        message = (await service.notices(history, state))[key]
        assert "<@UAUTHOR>" in message and "allowed the batch to merge" in message
        assert proposal.tests[0] in message and proposal.suggested_fix in message
        assert proposal.reason in message and "workflow remains red" in message
        assert proposal.evidence in message
        state = state.model_copy(update={"notices": {key: "123.456"}})
        assert await service.notices(history, state) == {}

    @pytest.mark.parametrize(
        "requested,busy,paused,outcome",
        [
            (False, False, False, "ok"),
            (True, False, False, "ok"),
            (True, True, False, "ok"),
            (False, False, True, "ok"),
            (True, False, False, "failed"),
            (True, False, False, "lost_response"),
            (False, False, False, "overlap"),
            (False, False, False, "monitoring"),
            (False, True, False, "monitoring"),
            (False, False, True, "monitoring"),
        ],
    )
    async def test_followup_during_unchanged_replacement_validation(
        self, monkeypatch, requested, busy, paused, outcome
    ):
        service, state, _ = await self.setup(monkeypatch)
        service.config.repository = "acme/widgets"
        service.queue.id, service.queue.routing_id = uuid7(), uuid7()
        pause_id = uuid7()
        service.queue.paused = paused
        service.queue.recovery_pause_id = pause_id if paused else None
        history = BatchHistory(
            members=[],
            evidence=[],
            batch=Mock(id=uuid7(), state="active", policy={}),
            attempts=[Mock(id=uuid7(), state="failed"), Mock(id=uuid7(), state="running")],
            decisions=[Mock(id=pause_id, plan={})] if paused else [],
        )
        monitoring = outcome == "monitoring"
        if monitoring:
            state = state.model_copy(update={"thread_ts": None})
            history.evidence.append(
                Mock(
                    attempt_id=history.attempts[-1].id,
                    key="validation-run",
                    reference={"run_id": 42},
                )
            )
        state = state.model_copy(
            update={
                "delivered": "previous"
                if (requested and not busy) or outcome == "overlap"
                else await service.fingerprint(history)
            }
        )
        turn = RecoveryTurn(service, state, history, outcome)
        turn.active = busy
        monkeypatch.setattr(diagnosis.event_claims, "claim", turn.claim_wake)
        monkeypatch.setattr(diagnosis.event_claims, "release", turn.release_wake)
        service.queue.ensure_recovery_thread = turn.ensure
        service.queue.history = AsyncMock(return_value=history)
        service.queue.update_recovery_thread = turn.save
        service.queue.claim, service.queue.release = turn.claim, turn.release
        service.bound = turn.bound
        service.notices = AsyncMock(return_value={"notice": "Confirmed result"})
        service.post_once = AsyncMock(return_value="123.789")
        monkeypatch.setattr(QueueRecovery.claim.retry, "wait", wait_none())
        monkeypatch.setattr(MergeQueue, "load", AsyncMock(return_value=service.queue))
        coalesce = AsyncMock()
        monkeypatch.setattr(diagnosis.jobs, "coalesce", coalesce)
        service.operator = AsyncMock(
            return_value=Mock(id=state.settings.operator_id, slack_user_id="UOPERATOR")
        )
        service.schedule = AsyncMock()
        monkeypatch.setattr(
            diagnosis.jobs, "get", AsyncMock(return_value=Mock() if paused else None)
        )
        monkeypatch.setattr(QueueConfiguration, "load", AsyncMock(return_value=service.config))
        monkeypatch.setattr(QueueRecovery, "current", AsyncMock(return_value=service))
        monkeypatch.setattr(diagnosis, "bind_slack_thread_id", AsyncMock())
        threads = Mock(
            create=AsyncMock(return_value=Mock(metadata={"repo": {}})),
            get=AsyncMock(return_value=Mock()),
        )
        dispatch = AsyncMock()
        monkeypatch.setattr(diagnosis, "dispatch_agent_run", dispatch)
        monkeypatch.setattr(diagnosis, "THREADS", threads)
        monkeypatch.setattr(
            diagnosis,
            "RUNTIMES",
            Mock(runs_on=Mock(return_value=Mock(latest_run=turn.latest))),
        )
        monkeypatch.setattr(diagnosis, "wake_thread_owner", turn.wake)
        job = Mock(
            key=f"{diagnosis.JOB}:{history.batch.id}" + (":followup" if requested else ""),
            payload={
                "queue_id": str(service.queue.id),
                "routing_id": str(service.queue.routing_id),
                "batch_id": str(history.batch.id),
                "investigate": requested,
            },
        )
        if outcome == "overlap":
            first = asyncio.create_task(QueueRecovery.run(job))
            followup = Mock(
                key=f"{diagnosis.JOB}:{history.batch.id}:followup",
                payload={**job.payload, "investigate": True},
            )
            try:
                async with asyncio.timeout(2):
                    await turn.dispatch_started.wait()
                    assert not turn.held
                    with pytest.raises(QueueBusy, match="wake is already in progress"):
                        await QueueRecovery.run(followup)
                    assert turn.wakes == 1
                    turn.allow_dispatch.set()
                    await first
                    await QueueRecovery.run(followup)
                    assert turn.wakes == 1
            finally:
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)
        elif outcome == "ok" or monitoring:
            await QueueRecovery.run(job)
        else:
            with pytest.raises(TimeoutError):
                await QueueRecovery.run(job)
        assert not turn.held
        assert not turn.wake_claims
        if monitoring:
            service.post_once.assert_not_awaited()
            diagnosis.bind_slack_thread_id.assert_not_awaited()
            assert turn.wakes == 0
            if paused:
                threads.create.assert_not_awaited()
                dispatch.assert_not_awaited()
                coalesce.assert_not_awaited()
                return
            assert threads.create.call_args.kwargs["metadata"]["visibility"] == "private"
            assert coalesce.call_args.kwargs["due_at"] - datetime.now(UTC) > timedelta(seconds=299)
            assert dispatch.await_count == (0 if busy else 1)
            if not busy:
                assert dispatch.call_args.kwargs["system_billing"] is True
            history.batch.state = "landed"
            await QueueRecovery.run(job)
            assert dispatch.await_count == (0 if busy else 1)
            service.post_once.assert_not_awaited()
            return
        assert threads.create.call_args.kwargs["metadata"]["visibility"] == "public"
        if (requested and not busy) or outcome == "overlap":
            assert turn.wakes == 1
            if outcome != "failed":
                assert turn.active
                assert turn.state.notices == {"notice": "123.789"}
                assert turn.state.followup_minutes == 30
            if outcome in {"ok", "overlap"}:
                assert turn.state.delivered == await service.fingerprint(history)
            else:
                assert turn.state.delivered == state.delivered
        else:
            assert turn.wakes == 0
        if outcome == "overlap":
            assert coalesce.await_count == 2
            assert {call.kwargs["key"] for call in coalesce.await_args_list} == {
                job.key,
                followup.key,
            }
        elif requested:
            coalesce.assert_awaited_once()
            assert coalesce.call_args.kwargs["key"] == job.key
            assert coalesce.call_args.args[1] == job.payload
        else:
            coalesce.assert_not_awaited()
        if outcome == "lost_response":
            await QueueRecovery.run(job)
            assert turn.wakes == 1
            service.post_once.assert_awaited_once()
        elif outcome == "failed":
            turn.outcome = "ok"
            await QueueRecovery.run(job)
            assert turn.wakes == 2
            assert turn.state.notices == {"notice": "123.789"}

    async def test_brief_contention_retries_before_running_a_tool(self, monkeypatch):
        service, _, _ = await self.setup(monkeypatch)
        lease = Lease(owner=uuid7(), fence=1)
        service.queue.claim = AsyncMock(side_effect=[None, lease])
        service.queue.release = AsyncMock()
        monkeypatch.setattr(QueueRecovery.claim.retry, "wait", wait_none())
        monkeypatch.setattr(MergeQueue, "load", AsyncMock(return_value=service.queue))
        async with service.leased() as claimed:
            assert claimed == lease
        service.queue.release.assert_awaited_once_with(lease)
