"""Wake a scoped agent for failed advisory runs, without touching queue decisions."""

import logging
from collections.abc import Mapping
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Final, Self
from uuid import UUID, uuid5, uuid7

from pydantic import BaseModel, Field, JsonValue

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
REPOSITORY: Final = "langchain-ai/langchainplus"
PATH: Final = ".github/workflows/merge_queue_advisory.yml"

logger = logging.getLogger(__name__)


class AdvisoryCaseRef(BaseModel):
    routing_id: UUID
    run_id: int = Field(gt=0, strict=True)
    run_attempt: int = Field(gt=0, strict=True)

    @classmethod
    async def schedule(cls, payload: Mapping[str, object]) -> None:
        run, repo = payload.get("workflow_run"), payload.get("repository")
        if not (
            payload.get("action") == "completed"
            and isinstance(repo, Mapping)
            and repo.get("full_name") == REPOSITORY
            and isinstance(run, Mapping)
            and run.get("conclusion") == "failure"
            and run.get("event") == "workflow_dispatch"
            and run.get("path") == PATH
            and run.get("head_branch") == "main"
        ):
            return
        config = await QueueConfiguration.load()
        if config is None or not cls.enabled(config) or repo.get("id") != config.repository_id:
            return
        run_id, run_attempt = run.get("id"), run.get("run_attempt")
        if type(run_id) is not int or type(run_attempt) is not int or min(run_id, run_attempt) < 1:
            return
        wake = cls(routing_id=config.routing_id, run_id=run_id, run_attempt=run_attempt)
        await jobs.schedule(JOB, wake.model_dump(mode="json"), key=wake.key, replace=False)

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

    def verifies(self, run: ValidationRun, actor_id: int) -> bool:
        return (
            run.id == self.run_id
            and run.run_attempt == self.run_attempt
            and run.repository == run.head_repository == REPOSITORY
            and run.path == PATH
            and run.event == "workflow_dispatch"
            and run.head_branch == "main"
            and run.status == "completed"
            and run.conclusion == "failure"
            and run.actor_id == run.triggering_actor_id == actor_id
        )

    async def work(self, recovery: QueueRecovery, run: ValidationRun) -> NativeWork | None:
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
            or run.display_title
            != f"merge-queue advisory {batch_id} {attempt_id} {request.candidate_sha}"
            or not work.members
        ):
            return None
        return work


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

    @classmethod
    async def current(cls) -> Self:
        cfg = RunConfig.from_runtime()
        kind, _, key = (cfg.started_by_id or "").partition(":")
        if kind != JOB or cfg.origin != RunOrigin.AUTOMATION or cfg.slack_thread is not None:
            raise PermissionError("Advisory triage requires its system-bound run")
        routing, run_id, attempt, *_ = key.split(":")
        wake = AdvisoryCaseRef(
            routing_id=UUID(routing), run_id=int(run_id), run_attempt=int(attempt)
        )
        if cfg.thread_id != wake.thread_id:
            raise PermissionError("Advisory triage belongs to a different thread")
        case = await cls.load(wake, user_id=cfg.user_id or "")
        if case is None:
            raise PermissionError("Could not verify the failed advisory workflow attempt")
        return case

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

    async def failed_jobs(self) -> tuple[ValidationJob, ...]:
        async with QueueController(self.recovery.config).open_repo(self.recovery.queue) as repo:
            rows = await repo.validation_jobs(self.wake.run_id)
        return tuple(
            row
            for row in rows
            if row.run_id == self.wake.run_id
            and row.run_attempt == self.wake.run_attempt
            and row.status == "completed"
            and row.conclusion == "failure"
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
        status["failed_jobs"] = [job.model_dump(mode="json") for job in await self.failed_jobs()]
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
            or failed_run.ci_job_id not in {job.id for job in await self.failed_jobs()}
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

    async def notify(
        self, culprit_number: int | None, fix_number: int, reason: str
    ) -> dict[str, JsonValue]:
        settings = self.recovery.config.recovery
        assert settings is not None
        if self.work is None:
            raise PermissionError("Author notification requires verified batch evidence")
        member = next((row for row in self.work.members if row.number == culprit_number), None)
        if culprit_number is not None and (member is None or culprit_number == fix_number):
            raise ValueError("Notification must identify a culprit from the tested batch")
        thread = await THREADS.get(self.wake.thread_id)
        pulls = thread.metadata.get("pull_requests") if thread else None
        if not isinstance(pulls, list) or not any(
            isinstance(row, dict)
            and (row.get("repo_full_name"), row.get("number")) == (REPOSITORY, fix_number)
            for row in pulls
        ):
            raise ValueError("The fix PR is not linked to this advisory thread")
        target = culprit_number if culprit_number is not None else "main"
        url = f"https://github.com/{REPOSITORY}"
        async with QueueController(self.recovery.config).open_repo(self.recovery.queue) as repo:
            fix_pr = repo.pull_request(fix_number)
            fix = await fix_pr.pull()
            head = fix.get("head") or {}
            if (
                fix.get("state") != "open"
                or (fix.get("base") or {}).get("ref") != "main"
                or (head.get("repo") or {}).get("full_name") != REPOSITORY
                or head.get("ref") != f"robin/advisory-{self.wake.run_id}-{target}"
            ):
                raise ValueError("Could not verify the open advisory fix PR")
            if member is None:
                login = await self.latest_editor(
                    repo, await fix_pr.files(), fix.get("changed_files")
                )
                context = (
                    "found a pre-existing issue on main. You most recently edited an affected file."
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
                    f"found a regression from <{url}/pull/{member.number}|PR #{member.number}>."
                )
        user = await User.for_login("github", login)
        slack_id = user.slack_user_id if user else None
        if not slack_id or not await SlackChannel.has_member(settings.channel_id, slack_id):
            raise ValueError("No verified Slack recipient in the alerts channel")
        thread_ts = await self.announce()
        await self.recovery.require_slack_channel()
        ts = await self.recovery.post_once(
            None,
            f"{self.wake.key}:author:{target}",
            f"<@{slack_id}> <{self.wake.run_url}|Merge queue advisory tests> {context} "
            f"{escape(reason)}\nPlease review <{url}/pull/{fix_number}|the fix PR> and merge it once it is ready.",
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
