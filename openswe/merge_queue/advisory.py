"""Wake a scoped agent for failed advisory runs, without touching queue decisions."""

import logging
import re
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Final, Self
from uuid import UUID, uuid5, uuid7

from pydantic import AwareDatetime, BaseModel, Field, JsonValue, TypeAdapter

from openswe.dispatch import dispatch_agent_run
from openswe.github.changed_files import FileList
from openswe.github.http import RepoClient
from openswe.github.queue import ValidationJob, ValidationRun
from openswe.jobs import queue as jobs
from openswe.jobs.queue import Job
from openswe.merge_queue.configuration import QueueConfiguration
from openswe.merge_queue.controller import QueueController
from openswe.merge_queue.diagnosis import QueueRecovery
from openswe.merge_queue.recovery import (
    QuarantineFailedRun,
    QuarantineTestIdentity,
    RecoveryQuarantine,
)
from openswe.merge_queue.store import NativeWork, QueueItemNotFound
from openswe.merge_queue.validation_contract import ValidationRequest
from openswe.prompts import prompt
from openswe.run_config import RunConfig
from openswe.slack.blocks import escape
from openswe.slack.channels import SlackChannel
from openswe.slack.client import update_slack_message
from openswe.threads.runtimes import RUNTIMES
from openswe.threads.store import THREADS
from openswe.trace_metadata import RunOrigin
from openswe.users.models import User

JOB: Final = "merge_queue_advisory"
POLL_JOB: Final = "merge_queue_advisory_poll"
WATCH_JOB: Final = "merge_queue_advisory_watch"
REPOSITORY: Final = "langchain-ai/langchainplus"
WORKFLOW: Final = "merge_queue_advisory.yml"
PATH: Final = f".github/workflows/{WORKFLOW}"
_POLL_INTERVAL = timedelta(minutes=2)
_DISCOVERY_WINDOW = timedelta(minutes=10)
_COMPLETION_WINDOW = timedelta(hours=2)

logger = logging.getLogger(__name__)


class AdvisoryCaseRef(BaseModel):
    routing_id: UUID
    run_id: int = Field(gt=0, strict=True)
    run_attempt: int = Field(gt=0, strict=True)

    @staticmethod
    def enabled(config: QueueConfiguration) -> bool:
        return (
            config.repository == REPOSITORY
            and config.mode == "native"
            and config.policy.validation is not None
            and config.recovery is not None
        )

    @property
    def key(self) -> str:
        return f"{JOB}:{self.routing_id}:{self.run_id}:{self.run_attempt}"

    @property
    def thread_id(self) -> str:
        return str(uuid5(self.routing_id, self.key))

    @property
    def run_url(self) -> str:
        return f"https://github.com/{REPOSITORY}/actions/runs/{self.run_id}/attempts/{self.run_attempt}"

    def fix_branch(self, culprit_number: int | None = None) -> str:
        return f"robin/advisory-{self.run_id}-{culprit_number or 'main'}"

    @staticmethod
    def matches(run: ValidationRun, actor_id: int | None) -> bool:
        return (
            run.repository == run.head_repository == REPOSITORY
            and run.path.split("@", 1)[0] == PATH
            and run.head_branch == "main"
            and (
                (run.event == "schedule" and run.run_attempt == 1)
                or (
                    run.event == "workflow_dispatch"
                    and run.actor_id == run.triggering_actor_id == actor_id
                )
            )
        )

    def verifies(self, run: ValidationRun, actor_id: int | None) -> bool:
        return (
            run.id == self.run_id
            and run.run_attempt == self.run_attempt
            and run.status == "completed"
            and run.conclusion == "failure"
            and self.matches(run, actor_id)
        )

    @classmethod
    async def poll(cls, job: Job) -> None:
        config = await QueueConfiguration.load(UUID(str(job.payload["routing_id"])))
        if config is None or not cls.enabled(config):
            return
        recovery = await QueueRecovery.current(config)
        async with QueueController(config).open_repo(recovery.queue) as repo:
            runs = await repo.validation_runs(
                WORKFLOW, datetime.now(UTC) - timedelta(days=1), event="schedule"
            )
        seen = set(TypeAdapter(list[int]).validate_python(job.payload.get("seen", [])))
        processed: list[JsonValue] = []
        for run in runs:
            wake = cls(routing_id=config.routing_id, run_id=run.id, run_attempt=1)
            if run.event == "schedule" and wake.verifies(run, None):
                if run.id not in seen:
                    await jobs.schedule(
                        JOB, wake.model_dump(mode="json"), key=wake.key, replace=False
                    )
                processed.append(run.id)
        await job.reschedule({**job.payload, "seen": processed}, due_at=job.due_at)

    async def work(self, recovery: QueueRecovery, run: ValidationRun) -> NativeWork | None:
        if run.event != "workflow_dispatch":
            return None
        try:
            batch_id, attempt_id = map(UUID, run.display_title.split()[2:4])
            history = await recovery.queue.history(batch_id)
        except ValueError, QueueItemNotFound:
            return None
        attempt = next((item for item in history.attempts if item.id == attempt_id), None)
        references = {
            row.key: row.reference for row in history.evidence if row.attempt_id == attempt_id
        }
        if attempt is None or "native-request" not in references:
            return None
        work = await NativeWork.restore(history.batch, attempt, references)
        request = work.request
        if (
            (request.version, request.repository) != (2, REPOSITORY)
            or (request.batch_id, request.attempt_id) != (batch_id, attempt_id)
            or request.workflow_sha != run.head_sha
            or request.dispatch_actor_id != run.actor_id
            or run.display_title != request.advisory_title
            or not work.members
        ):
            return None
        return work


class AdvisoryWatch(BaseModel):
    routing_id: UUID
    request: ValidationRequest
    started_at: AwareDatetime
    run_id: int | None = None

    @property
    def key(self) -> str:
        return f"{WATCH_JOB}:{self.routing_id}:{self.request.attempt_id}"

    @classmethod
    async def run(cls, job: Job) -> None:
        watch = cls.model_validate(job.payload)
        config = await QueueConfiguration.load(watch.routing_id)
        if config is None or not AdvisoryCaseRef.enabled(config):
            return
        validation = config.policy.validation
        assert validation is not None
        if watch.request.dispatch_actor_id != validation.dispatch_actor_id:
            return
        now = datetime.now(UTC)
        if now >= watch.started_at + _COMPLETION_WINDOW:
            logger.warning("Advisory workflow watch expired", extra={"advisory_watch": watch.key})
            return
        recovery = await QueueRecovery.current(config)
        async with QueueController(config).open_repo(recovery.queue) as repo:
            run = await watch.find_run(repo)
        if run is not None and run.status == "completed":
            wake = AdvisoryCaseRef(routing_id=watch.routing_id, run_id=run.id, run_attempt=1)
            if wake.verifies(run, validation.dispatch_actor_id):
                await jobs.schedule(JOB, wake.model_dump(mode="json"), key=wake.key, replace=False)
            return
        if run is None and now >= watch.started_at + _DISCOVERY_WINDOW:
            return
        if run is not None:
            watch.run_id = run.id
        await job.reschedule(watch.model_dump(mode="json"), due_at=now + _POLL_INTERVAL)

    async def find_run(self, repo: RepoClient) -> ValidationRun | None:
        runs = (
            (await repo.validation_run(self.run_id),)
            if self.run_id is not None
            else await repo.validation_runs(WORKFLOW, self.started_at - timedelta(minutes=1))
        )
        matches = [
            run
            for run in runs
            if (self.run_id is None or run.id == self.run_id)
            and run.display_title == self.request.advisory_title
            and AdvisoryCaseRef.matches(run, self.request.dispatch_actor_id)
        ]
        if len(matches) > 1 or (self.run_id is not None and not matches):
            logger.warning(
                "Advisory workflow identity is ambiguous or changed",
                extra={"advisory_watch": self.key},
            )
            return None
        return matches[0] if matches else None


class AdvisoryTriage:
    def __init__(
        self,
        recovery: QueueRecovery,
        wake: AdvisoryCaseRef,
        workflow: ValidationRun,
        work: NativeWork | None,
    ):
        self.recovery, self.wake, self.workflow, self.work = recovery, wake, workflow, work

    @classmethod
    async def run(cls, job: Job) -> None:
        wake = AdvisoryCaseRef.model_validate(job.payload)
        case = await cls.load(wake)
        if case is None:
            return
        try:
            await case.announce()
        except Exception as exc:
            logger.warning(
                "Advisory Slack alert was not confirmed",
                extra={"run_id": wake.run_id, "error_type": type(exc).__name__},
            )
        now = datetime.now(UTC)
        if case.work and case.work.batch.state == "active" and now < case.work.batch.deadline:
            await jobs.coalesce(JOB, job.payload, key=wake.key, due_at=now + timedelta(minutes=1))
        else:
            await case.launch()

    async def launch(self) -> None:
        operator = await self.recovery.operator_identity()
        thread = await self.recovery.create_thread(self.wake.thread_id, operator, kind="advisory")
        if thread.metadata.get("owner_user_id") != str(operator.id) or await RUNTIMES.runs_on(
            thread.runtime, thread.metadata
        ).latest_run(thread.thread_id):
            return
        sender = "system:merge-queue-advisory"
        await dispatch_agent_run(
            thread.thread_id,
            prompt("merge-queue/advisory"),
            {
                "thread_id": thread.thread_id,
                "source": "dashboard",
                "user_id": str(operator.id),
                "github_login": operator.github_login,
                "repo": thread.metadata["repo"],
                "started_by_id": self.wake.key,
            },
            source="dashboard",
            thread_title=None,
            origin=RunOrigin.AUTOMATION,
            context={"sender_id": sender, "surface": "automation", "kind": "system"},
            systems=[
                {"id": sender, "display_name": "Merge queue advisory", "platform": "open-swe"}
            ],
            multitask_strategy="reject",
            system_billing=True,
        )

    @classmethod
    async def load(cls, wake: AdvisoryCaseRef, *, user_id: str | None = None) -> Self | None:
        config = await QueueConfiguration.load()
        if config is None or config.routing_id != wake.routing_id or not wake.enabled(config):
            return None
        recovery = await QueueRecovery.current(config)
        if user_id is not None and user_id != str((await recovery.operator_identity()).id):
            raise PermissionError("Advisory triage authorization changed")
        validation = config.policy.validation
        assert validation is not None
        async with QueueController(config).open_repo(recovery.queue) as repo:
            workflow = await repo.validation_run(wake.run_id)
        if not wake.verifies(workflow, validation.dispatch_actor_id):
            return None
        return cls(recovery, wake, workflow, await wake.work(recovery, workflow))

    @staticmethod
    def is_advisory_automation(cfg: RunConfig) -> bool:
        return (
            cfg.origin == RunOrigin.AUTOMATION
            and cfg.slack_thread is None
            and (cfg.started_by_id or "").startswith(f"{JOB}:")
        )

    @classmethod
    async def for_fix_pr(cls, cfg: RunConfig) -> Self | None:
        if not cls.is_advisory_automation(cfg) or not cfg.thread_id:
            return None
        thread = await THREADS.get(cfg.thread_id)
        if thread is None or thread.metadata.get("merge_queue_advisory") is not True:
            return None
        return await cls.current()

    @classmethod
    async def current(cls) -> Self:
        cfg = RunConfig.from_runtime()
        if not cls.is_advisory_automation(cfg):
            raise PermissionError("Advisory triage requires its system-bound run")
        _, routing, run_id, attempt, *_ = (cfg.started_by_id or "").split(":")
        wake = AdvisoryCaseRef(
            routing_id=UUID(routing), run_id=int(run_id), run_attempt=int(attempt)
        )
        if cfg.thread_id != wake.thread_id:
            raise PermissionError("Advisory triage belongs to a different thread")
        case = await cls.load(wake, user_id=cfg.user_id or "")
        if case is None:
            raise PermissionError("Could not verify the failed advisory workflow attempt")
        return case

    def require_fix_pr_target(self, repository: str, head: str, base: str) -> None:
        members = self.work.members if self.work is not None else ()
        branches = {
            self.wake.fix_branch(),
            *(self.wake.fix_branch(member.number) for member in members),
        }
        if repository != REPOSITORY or base != "main" or head not in branches:
            raise PermissionError("PR target is outside this advisory run's fix branches")

    def alert_text(self, cause: str, next_step: str) -> str:
        return (
            f"<{self.wake.run_url}|Merge queue advisory failed> (non-blocking).\n"
            f"*Cause:* {escape(' '.join(cause.split()))}\n"
            f"*Next:* {escape(' '.join(next_step.split()))}"
        )

    async def announce(self) -> str:
        await self.recovery.require_slack_channel()
        oldest = self.workflow.created_at or (self.work.batch.created_at if self.work else None)
        if oldest is None:
            raise ValueError("Advisory run creation time is unavailable")
        return await self.recovery.post_once(
            None,
            self.wake.key,
            self.alert_text("Not yet verified.", "Robin will investigate; the queue keeps moving."),
            oldest=oldest,
        )

    async def report(self, cause: str, next_step: str) -> dict[str, JsonValue]:
        settings = self.recovery.config.recovery
        assert settings is not None
        ts = await self.announce()
        await self.recovery.require_slack_channel()
        await update_slack_message(
            settings.channel_id,
            ts,
            self.alert_text(cause, next_step),
            unfurl_links=False,
            unfurl_media=False,
        )
        return {"reported": True, "message_ts": ts}

    async def completed_jobs(self, conclusion: str | None = None) -> tuple[ValidationJob, ...]:
        async with QueueController(self.recovery.config).open_repo(self.recovery.queue) as repo:
            rows = await repo.validation_jobs(self.wake.run_id)
        return tuple(
            row
            for row in rows
            if row.run_id == self.wake.run_id
            and row.run_attempt == self.wake.run_attempt
            and row.status == "completed"
            and (conclusion is None or row.conclusion == conclusion)
        )

    async def status(self) -> dict[str, JsonValue]:
        status: dict[str, JsonValue] = self.workflow.model_dump(
            mode="json", include={"run_attempt", "repository", "created_at"}
        )
        status.update(run_id=self.wake.run_id, workflow_sha=self.workflow.head_sha, members=[])
        if self.work:
            status.update(
                self.work.request.model_dump(
                    mode="json", include={"base_sha", "candidate_sha", "batch_id", "attempt_id"}
                )
            )
            status["members"] = [member.model_dump(mode="json") for member in self.work.members]
        rows = await self.completed_jobs()
        if self.workflow.event == "schedule":
            bases = [
                match[1]
                for row in rows
                if row.conclusion == "success"
                and (match := re.fullmatch(r"advisory-base ([0-9a-f]{40})", row.name))
            ]
            if len(bases) == 1 and bases[0] != self.workflow.head_sha:
                status.update(base_sha=bases[0], candidate_sha=self.workflow.head_sha)
        status["failed_jobs"] = [
            row.model_dump(mode="json") for row in rows if row.conclusion == "failure"
        ]
        return status

    async def quarantine(
        self,
        failed_run: QuarantineFailedRun,
        reason: str,
        test_identity_id: UUID | None,
        test: QuarantineTestIdentity | None,
    ) -> dict[str, JsonValue]:
        if self.work is None:
            raise PermissionError("Quarantine requires a verified tested commit")
        request = self.work.request
        if (
            failed_run.ci_run_id.partition("-")[0] != str(self.wake.run_id)
            or failed_run.ci_run_attempt != self.wake.run_attempt
            or failed_run.commit_sha != request.candidate_sha
            or failed_run.ci_job_id not in {job.id for job in await self.completed_jobs("failure")}
        ):
            raise ValueError(
                "Quarantine evidence must identify a failed job from this advisory run"
            )
        await self.recovery.require_slack_channel()
        return await self.recovery.quarantine_identity(
            RecoveryQuarantine(
                batch_id=request.batch_id,
                attempt_id=request.attempt_id,
                candidate_sha=request.candidate_sha,
                reason=reason,
                test_identity_id=test_identity_id,
                test=test,
                failed_run=failed_run,
            ),
            nullcontext((await self.recovery.quarantine_tool(), uuid7())),
        )

    async def existing_fix(self, repository: str, number: int) -> dict[str, JsonValue]:
        if repository != REPOSITORY:
            raise PermissionError("PR target is outside this advisory repository")
        async with QueueController(self.recovery.config).open_repo(self.recovery.queue) as repo:
            fix = await repo.pull_request(number).pull()
        self.require_open_fix(fix, number)
        return fix

    @staticmethod
    def require_open_fix(fix: dict[str, JsonValue], number: int) -> None:
        base = fix.get("base")
        if (
            fix.get("number") != number
            or fix.get("state") != "open"
            or not isinstance(base, dict)
            or base.get("ref") != "main"
            or not isinstance(repository := base.get("repo"), dict)
            or repository.get("full_name") != REPOSITORY
        ):
            raise ValueError("Could not verify the open advisory fix PR")

    async def require_linked_fix(self, fix_number: int) -> None:
        thread = await THREADS.get(self.wake.thread_id)
        pulls = thread.metadata.get("pull_requests") if thread else None
        if not isinstance(pulls, list) or not any(
            isinstance(row, dict)
            and (row.get("repo_full_name"), row.get("number")) == (REPOSITORY, fix_number)
            for row in pulls
        ):
            raise ValueError("The fix PR is not linked to this advisory thread")

    async def notify(
        self,
        culprit_number: int | None,
        fix_number: int,
        reason: str,
        *,
        existing_fix: bool = False,
    ) -> dict[str, JsonValue]:
        if existing_fix and culprit_number is not None:
            raise ValueError("Omit the culprit PR when notifying the existing fix author")
        if culprit_number is not None and self.work is None:
            raise PermissionError("Culprit notification requires verified batch evidence")
        members = self.work.members if self.work is not None else ()
        member = next((row for row in members if row.number == culprit_number), None)
        if culprit_number is not None and (member is None or culprit_number == fix_number):
            raise ValueError("Notification must identify a culprit from the tested batch")
        await self.require_linked_fix(fix_number)
        target = f"existing:{fix_number}" if existing_fix else culprit_number or "main"
        url = f"https://github.com/{REPOSITORY}"
        fix_link = f"<{url}/pull/{fix_number}|fix PR #{fix_number}>"
        async with QueueController(self.recovery.config).open_repo(self.recovery.queue) as repo:
            fix_pr = repo.pull_request(fix_number)
            fix = await fix_pr.pull()
            self.require_open_fix(fix, fix_number)
            head = fix.get("head") or {}
            if not existing_fix and (
                (head.get("repo") or {}).get("full_name") != REPOSITORY
                or head.get("ref") != self.wake.fix_branch(culprit_number)
            ):
                raise ValueError("Could not verify the open advisory fix PR")
            if existing_fix:
                author = fix.get("user") or {}
                login = author.get("login")
                if author.get("type") != "User" or not isinstance(login, str) or not login:
                    raise ValueError("No verified human author for the existing fix PR")
                context = f"Your {fix_link} addresses this failure."
            elif member is None:
                login = await self.latest_editor(
                    repo, await fix_pr.files(), fix.get("changed_files")
                )
                context = (
                    f"I opened {fix_link} for an issue on main. "
                    "You most recently edited an affected file."
                )
            else:
                culprit = await repo.pull_request(member.number).pull()
                login = (culprit.get("user") or {}).get("login")
                if (
                    culprit.get("merged") is not True
                    or (culprit.get("head") or {}).get("sha") != member.head_sha
                    or (culprit.get("base") or {}).get("ref") != "main"
                    or not isinstance(login, str)
                ):
                    raise ValueError("Could not verify the landed culprit")
                context = (
                    f"I opened {fix_link} for a regression from "
                    f"<{url}/pull/{member.number}|PR #{member.number}>."
                )
        user = await User.for_login("github", login)
        slack_id = user.slack_user_id if user else None
        if not slack_id:
            raise ValueError("No linked Slack account for the advisory recipient")
        thread_ts = await self.announce()
        channel = await self.recovery.require_slack_channel()
        if not channel.public and not await SlackChannel.has_member(channel.id, slack_id):
            raise ValueError("No verified Slack recipient in the alerts channel")
        ts = await self.recovery.post_once(
            None,
            f"{self.wake.key}:author:{target}",
            f"<{self.wake.run_url}|Merge queue advisory tests>: {escape(reason)}\n"
            f"{context}\ncc <@{slack_id}>",
            thread_ts=thread_ts,
        )
        return {"notified": True, "message_ts": ts}

    @staticmethod
    async def latest_editor(repo: RepoClient, files: FileList, count: object) -> str:
        paths = {
            path
            for file in files
            if file.get("status") != "added"
            and isinstance(path := file.get("previous_filename", file.get("filename")), str)
        }
        if len(files) != count or not 1 <= len(paths) <= 10:
            raise ValueError("Expected a complete fix diff with one to ten affected files")
        main = await repo.branch_sha("main")
        edits: dict[str, set[str | None]] = {}
        for path in paths:
            history = await repo.commits(path=path, ref=main, limit=1)
            if (
                not isinstance(history, list)
                or len(history) != 1
                or not isinstance(edit := history[0], dict)
            ):
                raise ValueError("Could not verify the affected files' history")
            date = ((edit.get("commit") or {}).get("committer") or {}).get("date")
            author = (edit.get("author") or {}).get("login")
            if not isinstance(date, str):
                raise ValueError("Could not verify the file edit date")
            edits.setdefault(date, set()).add(author.lower() if isinstance(author, str) else None)
        editors = edits[max(edits)]
        login = editors.pop() if len(editors) == 1 else None
        if not login or login.endswith("[bot]"):
            raise ValueError("No verified latest editor for the affected files")
        return login
