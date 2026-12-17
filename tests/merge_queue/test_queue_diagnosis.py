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
    ValidationCancellation,
    WatchdogEscalation,
)
from openswe.merge_queue.store import BatchHistory, MergeQueue
from openswe.run_config import RunConfig
from openswe.source_context import SlackThreadRef
from openswe.tools.merge_queue import merge_queue_recovery_status, merge_queue_repair_progress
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
                "blocks": kwargs.get("blocks"),
                **({"thread_ts": kwargs["thread_ts"]} if "thread_ts" in kwargs else {}),
            }
        )
        raise TimeoutError("Slack accepted the message but the response was lost")

    async def chat_update(self, *, ts: str, text: str, **kwargs: object) -> dict[str, JsonValue]:
        message = next(message for message in self.messages if message["ts"] == ts)
        message["text"] = text
        return {"ok": True, "ts": ts, "text": text}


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

    @pytest.mark.parametrize(
        ("culprit", "existing_fix"), [(42, False), (None, False), (None, True)]
    )
    @pytest.mark.parametrize("draft", [True, False])
    async def test_advisory_slack_delivery(self, monkeypatch, culprit, existing_fix, draft):
        from openswe.merge_queue import advisory

        service, state, slack = await self.setup(monkeypatch)
        channel = diagnosis.SlackChannel(
            id=state.settings.channel_id, payload={"is_member": True, "is_ext_shared": True}
        )
        lookup = AsyncMock(return_value=channel)
        monkeypatch.setattr(diagnosis.SlackChannel, "load", lookup)
        wake = advisory.AdvisoryCaseRef(routing_id=uuid7(), run_id=123, run_attempt=2)
        now = datetime.now(UTC)
        member = RecoveryMember(entry_id="entry-1", number=42, head_sha="a" * 40)
        batch = Mock(state="landed", created_at=now, deadline=now + timedelta(minutes=2))
        work = Mock(batch=batch, members=[member])
        workflow = Mock(created_at=now)
        case = advisory.AdvisoryTriage(service, wake, workflow, work)
        monkeypatch.setattr(advisory.AdvisoryTriage, "load", AsyncMock(return_value=case))
        launch, coalesce = AsyncMock(), AsyncMock()
        monkeypatch.setattr(case, "launch", launch)
        monkeypatch.setattr(diagnosis.jobs, "coalesce", coalesce)
        job = Mock(payload=wake.model_dump(mode="json"))
        await case.run(job)
        assert not slack.messages
        lookup.assert_awaited_once_with(channel.id, use_cache=False)
        launch.assert_awaited_once()

        channel.payload["is_ext_shared"] = False
        channel.payload["is_pending_ext_shared"] = False
        previous = advisory.AdvisoryTriage(
            service, wake.model_copy(update={"run_attempt": 1}), workflow, None
        )
        with pytest.raises(TimeoutError):
            await previous.announce()
        batch.state = "active"
        await case.run(job)
        assert slack.posts == 2 and "Not yet verified" in str(slack.messages[-1]["text"])
        coalesce.assert_awaited_once()
        await case.report("Runner setup failed <@U123>", "No quarantine or fix PR.")
        await case.run(job)
        _, root = slack.messages
        assert "&lt;@U123&gt;" in str(root["text"])

        repository = advisory.REPOSITORY
        url = f"https://github.com/{repository}/pull/43"
        thread = Mock(
            metadata={
                "visibility": "private",
                "owner_login": "operator",
                "merge_queue_advisory": True,
                "pull_requests": []
                if existing_fix
                else [{"number": 43, "repo_full_name": repository}],
            }
        )
        thread.as_langgraph.return_value = {"metadata": thread.metadata}
        monkeypatch.setattr(advisory.THREADS, "get", AsyncMock(return_value=thread))
        branch = {"ref": "main"}
        pulls = {
            42: {
                "merged": True,
                "head": {"sha": member.head_sha},
                "base": branch,
                "user": {"login": "author"},
            },
            43: {
                "number": 43,
                "html_url": url,
                "state": "open",
                "draft": draft,
                "base": {"ref": "main", "repo": {"full_name": repository}},
                "user": {"login": "fixer", "type": "User"},
                "head": {
                    "ref": "fix/test-failure" if existing_fix else wake.fix_branch(culprit),
                    "repo": {"full_name": repository},
                },
                "changed_files": 3,
            },
        }
        service.config.mode, service.config.check_app_id = "native", None
        connection = AsyncMock()
        connection.__aenter__.return_value.pull_request = lambda number: Mock(
            pull=AsyncMock(return_value=pulls[number]),
            files=AsyncMock(
                return_value=[
                    {"status": "modified", "filename": "affected.py"},
                    {"status": "modified", "filename": "older.py"},
                    {"status": "added", "filename": "test_regression.py"},
                ]
            ),
        )
        repo = connection.__aenter__.return_value
        repo.branch_sha.return_value = "b" * 40
        latest = {"commit": {"committer": {"date": "2026-12-11T22:00:32Z"}}, "author": None}
        older = {
            "commit": {"committer": {"date": "2026-12-10T19:22:19Z"}},
            "author": {"login": "author"},
        }
        repo.commits.side_effect = lambda *, path, **_: [
            {"affected.py": latest, "older.py": older}[path]
        ]
        monkeypatch.setattr(QueueController, "open_repo", lambda *_: connection)
        monkeypatch.setattr(
            advisory.User,
            "for_login",
            AsyncMock(
                side_effect=lambda _, login: Mock(
                    slack_user_id={"author": "UAUTHOR", "editor": "UEDITOR", "fixer": "UFIXER"}[
                        login
                    ]
                )
            ),
        )
        channel.payload.update(is_channel=True, is_private=False)
        has_member = AsyncMock(return_value=False)
        monkeypatch.setattr(advisory.SlackChannel, "has_member", has_member)
        if existing_fix:
            from importlib import import_module

            opr = import_module("openswe.tools.open_pull_request")
            config = {
                "configurable": {
                    "thread_id": wake.thread_id,
                    "source": "dashboard",
                    "origin": "dashboard",
                    "started_by_id": wake.key,
                    "github_login": "operator",
                    "user_id": str(state.settings.operator_id),
                }
            }
            monkeypatch.setattr("openswe.run_config.get_config", lambda: config)
            monkeypatch.setattr(opr, "get_config", lambda: config)
            oauth = AsyncMock(return_value=None)
            monkeypatch.setattr("openswe.dashboard.profiles.get_valid_access_token", oauth)
            monkeypatch.setattr(opr, "record_agent_pr_usage", AsyncMock())
            monkeypatch.setattr(opr, "_thread_pull_requests", AsyncMock(return_value=[]))
            monkeypatch.setattr(opr.PullRequest, "save", AsyncMock())
            monkeypatch.setattr(
                advisory.THREADS,
                "update",
                AsyncMock(side_effect=lambda _, metadata: thread.metadata.update(metadata)),
            )
            with pytest.raises(opr.GitHubUserAuthRequired):
                await opr.link_pull_request(url)
            oauth.reset_mock()
            config["configurable"]["origin"] = "automation"
            with pytest.raises(PermissionError, match="outside this advisory"):
                await opr.link_pull_request("https://github.com/other/langchainplus/pull/43")
            fix = pulls[43]
            for invalid in (
                {"state": "closed"},
                {"base": {**fix["base"], "ref": "staging"}},
                {"base": {"ref": "main"}},
            ):
                pulls[43] = fix | invalid
                with pytest.raises(ValueError, match="Could not verify the open advisory fix PR"):
                    await opr.link_pull_request(url)
            pulls[43] = fix
            with pytest.raises(ValueError, match="not linked"):
                await case.notify(None, 43, "Fix", existing_fix=True)
            assert (await opr.link_pull_request(url))["success"]
            oauth.assert_not_awaited()
            with pytest.raises(ValueError, match="Could not verify the open advisory fix PR"):
                await case.notify(None, 43, "Fix")
            pulls[43]["user"] = {"login": "robin-agent[bot]", "type": "Bot"}
            with pytest.raises(ValueError, match="No verified human author"):
                await case.notify(None, 43, "Fix", existing_fix=True)
            pulls[43]["user"] = {"login": "fixer", "type": "User"}
            assert slack.posts == 2
        elif culprit is None:
            case.work = None
            with pytest.raises(ValueError, match="No verified latest editor"):
                await case.notify(None, 43, "Fix")
            assert slack.posts == 2
            latest["author"] = {"login": "editor"}
        reason = "Unexpected value <@U123>"
        with pytest.raises(TimeoutError):
            await case.notify(culprit, 43, reason, existing_fix=existing_fix)
        receipt = await case.notify(culprit, 43, reason, existing_fix=existing_fix)
        _, _, reply = slack.messages
        assert (reply["thread_ts"], reply["ts"]) == (root["ts"], receipt["message_ts"])
        text = str(reply["text"])
        assert "Unexpected value &lt;@U123&gt;" in text
        assert f"<{url}|fix PR #43>" in text
        assert "review" not in text.lower() and "merge it" not in text.lower()
        assert text.count("<@") == 1
        if existing_fix:
            assert text.endswith("\ncc <@UFIXER>")
        elif culprit is None:
            assert text.endswith("\ncc <@UEDITOR>")
            assert "most recently edited" in text and "regression" not in text
            repo.commits.assert_any_await(path="affected.py", ref="b" * 40, limit=1)
            assert repo.commits.await_count == 6
        else:
            assert text.endswith("\ncc <@UAUTHOR>")
            assert f"regression from <https://github.com/{repository}/pull/42|PR #42>" in text

        channel.payload["is_private"] = True
        with pytest.raises(ValueError, match="No verified Slack recipient"):
            await case.notify(culprit, 43, reason, existing_fix=existing_fix)
        has_member.return_value = True
        assert await case.notify(culprit, 43, reason, existing_fix=existing_fix) == receipt

        channel.payload["is_ext_shared"] = True
        with pytest.raises(PermissionError, match="Recovery channel"):
            await case.report("New diagnosis", "Open a fix.")
        with pytest.raises(PermissionError, match="Recovery channel"):
            await case.notify(culprit, 43, "Fix", existing_fix=existing_fix)
        assert slack.posts == 3 and "No quarantine or fix PR." in str(root["text"])

    @pytest.mark.usefixtures("registry_db")
    @pytest.mark.parametrize("paused,queued", [(False, True), (True, True), (False, False)])
    async def test_watchdog_schedules_one_queue_job_without_a_batch(
        self, monkeypatch, paused, queued
    ):
        service, _, _ = await self.setup(monkeypatch)
        service.queue.id, service.queue.routing_id = uuid7(), uuid7()
        service.queue.paused = paused
        entry = {
            "id": "entry",
            "position": 1,
            "state": "QUEUED",
            "enqueued_at": datetime.now(UTC).isoformat(),
            "pull": {
                "number": 1,
                "head_sha": "b" * 40,
                "state": "OPEN",
                "review_decision": "APPROVED",
                "draft": False,
                "branch": "main",
                "repository": "langchain-ai/langchainplus",
            },
        }
        service.queue.native_snapshot = {
            "repository_id": 1,
            "repository": "langchain-ai/langchainplus",
            "branch": "main",
            "main_sha": "a" * 40,
            "queue": {
                "id": "queue",
                "entries": {
                    "nodes": [entry] if queued else [],
                    "total_count": int(queued),
                    "has_next": False,
                },
            },
        }
        service.queue.recovery_batches = AsyncMock(return_value=[])
        batch_key = f"{diagnosis.JOB}:{uuid7()}:followup"
        followup = await diagnosis.jobs.schedule(diagnosis.JOB, {}, key=batch_key)
        before = datetime.now(UTC)
        await service.reconcile(Mock(spec=Lease))
        after = datetime.now(UTC)
        key = f"{diagnosis.JOB}:{service.queue.id}:watchdog"
        job = await diagnosis.jobs.get(key)
        await service.reconcile(Mock(spec=Lease))
        updated = await diagnosis.jobs.get(key)
        assert (await diagnosis.jobs.get(batch_key)) == followup
        assert updated == job
        if paused or not queued:
            assert job is None
        else:
            assert job is not None
            assert before + timedelta(minutes=5) <= job.due_at <= after + timedelta(minutes=5)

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
        "outcome, reason, repository, override, repair_enabled, conflict_source",
        [
            (outcome, reason, "langchain-ai/langchainplus", None, True, None)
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
            ("confirmed", "unmergeable", "langchain-ai/langchainplus", False, False, None),
            ("confirmed", "unmergeable", "acme/widgets", None, False, None),
            ("confirmed", "unmergeable", "acme/widgets", True, True, None),
            ("confirmed", "unmergeable", "langchain-ai/langchainplus", None, True, "main"),
            ("confirmed", "conflict", "langchain-ai/langchainplus", None, True, "main"),
            ("confirmed", "unmergeable", "langchain-ai/langchainplus", None, True, "queue"),
            ("confirmed", "unmergeable", "langchain-ai/langchainplus", False, False, "queue"),
            ("stacked", "unmergeable", "langchain-ai/langchainplus", None, False, "queue"),
        ],
    )
    async def test_conflict_notice_deduplicates_across_ticks(
        self, monkeypatch, outcome, reason, repository, override, repair_enabled, conflict_source
    ):
        service, _, slack = await self.setup(monkeypatch)
        if override is not None:
            settings = service.config.recovery.model_copy(update={"repair_conflicts": override})
            service.config.recovery = RecoverySettings.model_validate(settings.model_dump())
        service.config.repository, service.config.repository_id = repository, 42
        service.config.routing_id = uuid7()
        service.config.policy = Mock(validation=Mock())
        repair_jobs = {}

        async def schedule(kind, payload, *, key, due_at, replace):
            assert kind == diagnosis.REPAIR_JOB
            assert not replace
            work = ConflictRepair.model_validate(payload)
            if work.report_only:
                assert due_at == work.deadline
            else:
                assert (
                    now + timedelta(seconds=60 if work.queue_predecessors else 15)
                    <= due_at
                    <= datetime.now(UTC) + timedelta(seconds=60 if work.queue_predecessors else 15)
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
            diagnosis.User,
            "for_login",
            AsyncMock(return_value=Mock(slack_user_id="UAUTHOR")),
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
            stack_removed=(5, 8) if outcome == "stacked" else (),
        )
        options = {
            "enqueue_event_id": "added",
            "conflict_source": conflict_source,
            "queue_predecessors": (5, 6) if conflict_source == "queue" else (),
        }
        with pytest.raises(TimeoutError):
            await service.notify_conflict(request, result, **options)
        later = request.model_copy(update={"expires_at": request.expires_at + timedelta(minutes=1)})
        await service.notify_conflict(later, result, **options)
        assert slack.posts == 1
        text = slack.messages[0]["text"]
        assert isinstance(text, str)
        assert "<@UAUTHOR>" in text
        assert ("will watch for the conflict to clear" in text) == (
            conflict_source == "queue" and repair_enabled
        )
        assert ("reply here asking Robin to stop recovery" in text) == (
            repair_enabled and outcome == "confirmed" and reason in {"conflict", "unmergeable"}
        )
        assert ("conflicts with an earlier queued PR" in text) == (conflict_source == "queue")
        assert ("due to a conflict with main" in text) == (
            conflict_source == "main" and reason == "unmergeable"
        )
        assert ("GitHub reported a conflict with main" in text) == (
            conflict_source == "main" and reason == "conflict"
        )
        assert ("will attempt to update the PR from main" in text) == (conflict_source == "main")
        assert {
            "confirmed": "Robin dequeued",
            "replacement": "changed during automatic removal",
            "uncertain": "could not confirm",
            "forbidden": "permissions",
            "stacked": "Robin dequeued",
        }[outcome] in text
        assert ("in the same stack" in text) == (outcome == "stacked")
        if outcome == "stacked":
            assert "pull/5|#5>, <https://github.com/langchain-ai/langchainplus/pull/8|#8>" in text
            assert not repair_jobs
            assert result.model_dump()["stack_removed"] == (5, 8)
        else:
            assert "stack_removed" not in result.model_dump()
        if outcome == "confirmed" and conflict_source is None:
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
            if conflict_source == "queue":
                assert repair.queue_predecessors == (5, 6)
            if conflict_source is None:
                assert "Suggested fix:" not in text
                assert "Robin will investigate automatically" in text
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
            if conflict_source == "queue":
                service.queue.paused = False
                service.config.policy.validation.dispatch_actor_id = 314
                service.operator.return_value.id = service.config.recovery.operator_id
                thread = Mock(
                    thread_id=repair.thread_id,
                    metadata={
                        "owner_user_id": str(service.config.recovery.operator_id),
                        "repo": {},
                    },
                )
                monkeypatch.setattr(QueueRecovery, "create_thread", AsyncMock(return_value=thread))
                runtime = Mock(latest_run=AsyncMock(return_value=None))
                monkeypatch.setattr(diagnosis.RUNTIMES, "runs_on", Mock(return_value=runtime))
                dispatch = AsyncMock(return_value={"run_id": "recovery"})
                monkeypatch.setattr(diagnosis, "dispatch_agent_run", dispatch)
                initial = Mock(payload=repair.model_dump(mode="json"))
                await service.run_conflict_repair(initial)
                dispatch.assert_not_awaited()
                repo.pull_request.return_value.dequeue_state.return_value = pull
                await service.run_conflict_repair(initial)
                dispatch.assert_awaited_once()
                operator = service.operator.return_value
                operator.github_login = "queue-operator"
                thread.metadata.update(
                    merge_queue_repair=report.event_key("outcome"), visibility="private"
                )
                current = RunConfig(
                    thread_id=repair.thread_id,
                    github_login=operator.github_login,
                    source="dashboard",
                    origin=RunOrigin.AUTOMATION,
                )
                monkeypatch.setattr(RunConfig, "from_runtime", lambda: current)
                monkeypatch.setattr(diagnosis.THREADS, "get", AsyncMock(return_value=thread))
                outcome_job = Mock(
                    kind=diagnosis.REPAIR_JOB, payload=report.model_dump(mode="json")
                )
                monkeypatch.setattr(diagnosis.jobs, "get", AsyncMock(return_value=outcome_job))
                run_now = AsyncMock()
                monkeypatch.setattr(diagnosis.jobs, "run_now", run_now)
                thread.metadata["merge_queue_repair"] = report.event_key("different-event")
                with pytest.raises(PermissionError, match="binding changed"):
                    await merge_queue_repair_progress("conflict_in_queue")
                thread.metadata["merge_queue_repair"] = report.event_key("outcome")
                current.origin = RunOrigin.DASHBOARD
                with pytest.raises(PermissionError, match="automated conflict repair"):
                    await merge_queue_repair_progress("conflict_in_queue")
                current.origin = RunOrigin.AUTOMATION
                with pytest.raises(TimeoutError):
                    await merge_queue_repair_progress("conflict_in_queue")
                await merge_queue_repair_progress("conflict_in_queue")
                assert slack.posts == 2
                assert "blocking prefix includes" in slack.messages[-1]["text"]
                with pytest.raises(ValueError, match="blocking prefix"):
                    await merge_queue_repair_progress("updating", predecessor=99)
                with pytest.raises(ValueError, match="not confirmed"):
                    await merge_queue_repair_progress("updating", predecessor=5)
                repo.pull_request.side_effect = lambda pr: Mock(
                    dequeue_state=AsyncMock(
                        return_value=pull.model_copy(update={"state": "MERGED"})
                        if pr == 5
                        else pull
                    )
                )
                with pytest.raises(TimeoutError):
                    await merge_queue_repair_progress("updating", predecessor=5)
                await merge_queue_repair_progress("updating", predecessor=5)
                assert slack.posts == 3
                assert "pull/5|#5>" in slack.messages[-1]["text"]
                assert "merged into main" in slack.messages[-1]["text"]
                assert "starting to update" in slack.messages[-1]["text"]
                await merge_queue_repair_progress("check_queue")
                run_now.assert_awaited_once_with(report.event_key("outcome"))
                repo.pull_request.side_effect = None
                repo.pull_request.return_value.dequeue_state.return_value = pull.model_copy(
                    update={"is_in_merge_queue": True}
                )
            previous_posts = slack.posts
            job = Mock(payload=report.model_dump(mode="json"), reschedule=AsyncMock())
            with pytest.raises(TimeoutError):
                await service.run_conflict_repair(job)
            await service.run_conflict_repair(job)
            assert slack.posts == previous_posts + 1
            assert "back in the merge queue" in slack.messages[-1]["text"]
            job.reschedule.assert_awaited_once()
            job.payload = job.reschedule.call_args.args[0]
            assert job.payload["requeue_seen"] is True
            job.reschedule.reset_mock()
            repo.pull_request.return_value.dequeue_state.return_value = pull.model_copy(
                update={"state": "MERGED", "is_in_merge_queue": False}
            )
            with pytest.raises(TimeoutError):
                await service.run_conflict_repair(job)
            await service.run_conflict_repair(job)
            assert slack.posts == previous_posts + 2
            assert "GitHub confirmed this PR merged" in slack.messages[-1]["text"]
            job.reschedule.assert_not_awaited()
            for message in slack.messages[1:]:
                assert message["channel"] == slack.messages[0]["channel"]
                assert message["thread_ts"] == slack.messages[0]["ts"]
                assert diagnosis.SlackNotice.block_ids(message)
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

    async def test_watchdog_requires_scheduled_queue_run_and_operator(self, monkeypatch):
        service, state, _ = await self.setup(monkeypatch)
        service.queue.id = uuid7()
        context = {"paused": False}
        service.watchdog_status = AsyncMock(return_value=context)
        service.operator = AsyncMock(return_value=Mock(id=state.settings.operator_id))
        cfg = RunConfig(
            thread_id=service.watchdog_thread_id(),
            origin=RunOrigin.AUTOMATION,
            started_by_id=f"{diagnosis.WATCHDOG}:queue",
            user_id=str(state.settings.operator_id),
        )
        monkeypatch.setattr(RunConfig, "from_runtime", lambda: cfg)
        assert await service.status() == context
        for changed in (
            {"thread_id": str(uuid7())},
            {"started_by_id": f"{diagnosis.WATCHDOG}:{uuid7()}"},
            {"origin": RunOrigin.DASHBOARD},
            {"user_id": str(uuid7())},
        ):
            monkeypatch.setattr(
                RunConfig, "from_runtime", lambda changed=changed: cfg.model_copy(update=changed)
            )
            with pytest.raises(PermissionError, match="scheduled watchdog"):
                await service.status()

    @pytest.mark.parametrize("watchdog,paused", [(True, False), (True, True), (False, False)])
    async def test_watchdog_dequeue_needs_no_batch_or_snapshot(self, monkeypatch, watchdog, paused):
        service, _, _ = await self.setup(monkeypatch)
        service.queue.id, service.queue.bound_routing_id = uuid7(), uuid7()
        service.queue.paused, service.queue.native_snapshot = paused, None
        service.config.repository_id = 42
        service.is_watchdog = AsyncMock(return_value=watchdog)
        schedule = AsyncMock()
        monkeypatch.setattr(diagnosis.jobs, "schedule", schedule)
        member = RecoveryMember(entry_id="tail", number=42, head_sha="a" * 40)
        evidence = "This entry blocks the queue's candidate construction."
        if not watchdog or paused:
            with pytest.raises(ValueError if paused else PermissionError):
                await service.dequeue_watchdog(member, evidence)
            schedule.assert_not_awaited()
            return
        assert await service.dequeue_watchdog(member, evidence) == {"scheduled": True}
        kind, payload = schedule.call_args.args
        assert kind == diagnosis.JOB_KIND
        job = diagnosis.QueueJob.model_validate(payload)
        assert job.queue_id == service.queue.id
        assert job.routing_id == service.queue.bound_routing_id
        assert job.conflict is not None
        assert job.conflict.reason == "operator"
        assert job.conflict.main_sha is None
        assert job.conflict.entry_id == member.entry_id
        assert job.conflict.number == member.number
        assert job.conflict.head_sha == member.head_sha
        assert job.conflict.evidence == evidence
        assert schedule.call_args.kwargs["replace"] is False

    @pytest.mark.parametrize("changed", ["none", "head", "entry", "paused", "channel"])
    async def test_watchdog_alert_only_posts_for_current_queue_target(self, monkeypatch, changed):
        service, state, slack = await self.setup(monkeypatch)
        service.queue.id, service.queue.routing_id = uuid7(), uuid7()
        service.queue.target_branch, service.queue.paused = "main", False
        service.config.repository, service.config.repository_id = "langchain-ai/langchainplus", 42
        service.config.mode, service.config.check_app_id = "native", None
        service.operator = AsyncMock(return_value=Mock(slack_user_id="UOPERATOR"))
        service.watchdog_needed = Mock(return_value=True)
        service.is_watchdog = AsyncMock(return_value=False)
        schedule = AsyncMock()
        monkeypatch.setattr(diagnosis.jobs, "schedule", schedule)
        request = WatchdogEscalation(
            member=RecoveryMember(entry_id="entry", number=42, head_sha="a" * 40),
            evidence="GitHub reports a persistent blocker; <!channel> is untrusted text",
            suggested_action="Consider removing this PR from the queue.",
        )
        with pytest.raises(PermissionError, match="scheduled queue watchdog"):
            await service.escalate_watchdog(request)
        assert not schedule.called

        service.is_watchdog.return_value = True
        assert await service.escalate_watchdog(request) == {"scheduled": True}
        job = Mock(payload=schedule.call_args.args[1], key=schedule.call_args.kwargs["key"])
        monkeypatch.setattr(QueueConfiguration, "load", AsyncMock(return_value=service.config))
        monkeypatch.setattr(QueueRecovery, "current", AsyncMock(return_value=service))
        entry = Mock(
            id="replacement" if changed == "entry" else "entry",
            enqueued_at=datetime.now(UTC) - timedelta(minutes=15),
            pull=Mock(number=42, head_sha=("b" if changed == "head" else "a") * 40, state="OPEN"),
        )
        snapshot = Mock(repository_id=42, queue=Mock(entries=Mock(nodes=[entry])))
        connection = AsyncMock()
        connection.__aenter__.return_value.native_queue = AsyncMock(return_value=snapshot)
        monkeypatch.setattr(QueueController, "open_repo", Mock(return_value=connection))
        service.queue.paused = changed == "paused"
        if changed == "channel":
            service.config.recovery = state.settings.model_copy(update={"channel_id": "C654321"})

        if changed == "none":
            with pytest.raises(TimeoutError, match="Slack accepted"):
                await QueueRecovery.run(job)
            await QueueRecovery.run(job)
            assert slack.posts == 1
            assert slack.messages[0]["channel"] == state.settings.channel_id
            text = str(slack.messages[0]["text"])
            assert "<@UOPERATOR>" in text
            assert "https://github.com/langchain-ai/langchainplus/pull/42" in text
            assert "&lt;!channel&gt;" in text
            assert request.suggested_action in text
        else:
            await QueueRecovery.run(job)
            assert slack.posts == 0

    async def test_queue_watchdog_cannot_cancel_a_replaced_batch(self, monkeypatch):
        service, _, _ = await self.setup(monkeypatch)
        service.is_watchdog = AsyncMock(return_value=True)
        service.leased = Mock(return_value=AsyncMock())
        service.queue.active_native_batch = AsyncMock(return_value=Mock(id=uuid7()))
        service.queue.history = AsyncMock()
        request = ValidationCancellation(
            batch_id=uuid7(), attempt_id=uuid7(), run_id=42, reason="Validation is blocked"
        )
        with pytest.raises(ValueError, match="no longer belongs"):
            await service.cancel_validation(request)
        service.queue.history.assert_not_awaited()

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
        elif monitoring:
            await QueueRecovery.run(job)
            dispatch.assert_not_awaited()
            service.watchdog_needed = Mock(return_value=not paused)
            job = Mock(
                key=f"{diagnosis.JOB}:{service.queue.id}:watchdog",
                payload={
                    "queue_id": str(service.queue.id),
                    "routing_id": str(service.queue.routing_id),
                    "watchdog": True,
                },
            )
            await QueueRecovery.run(job)
        elif outcome == "ok":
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
            assert dispatch.await_count == (0 if busy else 2)
            service.watchdog_needed.return_value = False
            await QueueRecovery.run(job)
            assert dispatch.await_count == (0 if busy else 2)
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


async def test_advisory_poll_only_enqueues_original_scheduled_failures(registry_db, monkeypatch):
    from openswe.github.queue import ValidationRun
    from openswe.jobs import queue as jobs
    from openswe.merge_queue.advisory import JOB, POLL_JOB, AdvisoryCaseRef

    repository = "langchain-ai/langchainplus"
    config = Mock(
        routing_id=uuid7(),
        repository=repository,
        mode="native",
        check_app_id=None,
        recovery=Mock(),
        policy=Mock(validation=Mock(dispatch_actor_id=123)),
    )
    run = ValidationRun(
        id=49407284014,
        actor_id=123,
        triggering_actor_id=123,
        repository=repository,
        head_repository=repository,
        head_branch="main",
        head_sha="b" * 40,
        path=".github/workflows/merge_queue_advisory.yml@refs/heads/main",
        display_title="Merge queue advisory tests",
        run_attempt=1,
        status="completed",
        conclusion="failure",
        event="schedule",
    )
    connection = AsyncMock()
    connection.__aenter__.return_value.validation_runs.return_value = [
        run,
        run.model_copy(update={"id": run.id + 1, "conclusion": "success"}),
        run.model_copy(update={"id": run.id + 2, "event": "workflow_dispatch"}),
        run.model_copy(update={"id": run.id + 3, "run_attempt": 2}),
        run.model_copy(update={"id": run.id + 4, "head_branch": "feature"}),
    ]
    monkeypatch.setattr(QueueController, "open_repo", lambda *_: connection)
    monkeypatch.setattr(QueueConfiguration, "load", AsyncMock(return_value=config))
    monkeypatch.setattr(QueueRecovery, "current", AsyncMock(return_value=Mock(queue=Mock())))
    await jobs.schedule(POLL_JOB, {"routing_id": str(config.routing_id)}, key=POLL_JOB)
    (claimed,) = await jobs.claim_due(1, kinds=[POLL_JOB])
    await AdvisoryCaseRef.poll(claimed)
    (case,) = [job for job in await jobs.find({}) if job.kind == JOB]
    assert case.payload["run_id"] == run.id
    await jobs.cancel(case.id)
    poll = await jobs.get(POLL_JOB)
    assert poll is not None and poll.payload["seen"] == [run.id]
    await AdvisoryCaseRef.poll(poll)
    assert all(job.kind != JOB for job in await jobs.find({}))


async def test_advisory_batch_is_optional_but_run_must_be_trusted(monkeypatch) -> None:
    from openswe.github.queue import ValidationJob, ValidationRun
    from openswe.merge_queue.advisory import AdvisoryCaseRef, AdvisoryTriage
    from openswe.merge_queue.store import QueueItemNotFound
    from openswe.merge_queue.validation_contract import SERVICE_JOBS, ValidationRequest

    repository, actor = "langchain-ai/langchainplus", 311158237
    batch_id, attempt_id = uuid7(), uuid7()
    base, candidate = "a" * 40, "b" * 40
    run = ValidationRun(
        id=48804083041,
        actor_id=actor,
        triggering_actor_id=actor,
        repository=repository,
        head_repository=repository,
        head_branch="main",
        head_sha=base,
        path=".github/workflows/merge_queue_advisory.yml",
        display_title=f"merge-queue advisory {batch_id} {attempt_id} {candidate}",
        run_attempt=1,
        status="completed",
        conclusion="failure",
        event="workflow_dispatch",
    )
    wake = AdvisoryCaseRef(routing_id=uuid7(), run_id=run.id, run_attempt=run.run_attempt)
    request = ValidationRequest(
        repository=repository,
        version=2,
        batch_id=batch_id,
        attempt_id=attempt_id,
        candidate_sha=candidate,
        base_sha=base,
        workflow_sha=base,
        expected_jobs=SERVICE_JOBS,
        dispatch_actor_id=actor,
    )
    member = RecoveryMember(entry_id="entry-1", number=123, head_sha="c" * 40)
    history = Mock(
        batch=Mock(id=batch_id, state="landed"),
        attempts=[Mock(id=attempt_id, state="succeeded")],
        evidence=[
            Mock(attempt_id=attempt_id, key=key, reference=reference)
            for key, reference in {
                "native-request": request.model_dump(),
                "native-members": {"members": [member.model_dump()]},
            }.items()
        ],
    )
    config = Mock(
        routing_id=wake.routing_id,
        repository=repository,
        mode="native",
        check_app_id=None,
        recovery=RecoverySettings(channel_id="C123456", operator_id=uuid7()),
        policy=Mock(validation=Mock(dispatch_actor_id=actor)),
    )
    lookup = AsyncMock(return_value=history)
    service = QueueRecovery(config, Mock(history=lookup))
    connection = AsyncMock()
    validation_run = connection.__aenter__.return_value.validation_run
    monkeypatch.setattr(QueueController, "open_repo", lambda *_: connection)
    monkeypatch.setattr(QueueConfiguration, "load", AsyncMock(return_value=config))
    monkeypatch.setattr(QueueRecovery, "current", AsyncMock(return_value=service))
    validation_run.return_value = run.model_copy(update={"path": f"{run.path}@refs/heads/main"})
    case = await AdvisoryTriage.load(wake)
    assert case and case.work and case.work.members == (member,) and case.work.request == request
    for mismatch in ({"head_sha": candidate}, {"display_title": run.display_title + " x"}):
        assert await wake.work(service, run.model_copy(update=mismatch)) is None
    lookup.side_effect = QueueItemNotFound()
    case = await AdvisoryTriage.load(wake)
    assert case and case.work is None
    connection.__aenter__.return_value.validation_jobs.return_value = []
    assert "candidate_sha" not in await case.status()
    with pytest.raises(PermissionError, match="verified tested commit"):
        await case.quarantine(Mock(), "failure", uuid7(), None)
    with pytest.raises(PermissionError, match="verified batch evidence"):
        await case.notify(123, 124, "fix")
    for mismatch in ({"triggering_actor_id": actor + 1}, {"run_attempt": 2}):
        validation_run.return_value = run.model_copy(update=mismatch)
        assert await AdvisoryTriage.load(wake) is None

    validation_run.return_value = run.model_copy(
        update={"event": "schedule", "head_sha": candidate}
    )
    case = await AdvisoryTriage.load(wake)
    assert case and case.work is None and "base_sha" not in await case.status()
    connection.__aenter__.return_value.validation_jobs.return_value = [
        ValidationJob(
            id=1,
            run_id=run.id,
            run_attempt=1,
            name=f"advisory-base {base}",
            status="completed",
            conclusion="success",
        )
    ]
    status = await case.status()
    assert (status["base_sha"], status["candidate_sha"], status["members"]) == (base, candidate, [])
    case.require_fix_pr_target(repository, wake.fix_branch(), "main")
    with pytest.raises(PermissionError, match="outside this advisory run"):
        case.require_fix_pr_target(repository, wake.fix_branch(member.number), "main")
    with pytest.raises(PermissionError, match="verified tested commit"):
        await case.quarantine(Mock(), "failure", uuid7(), None)
