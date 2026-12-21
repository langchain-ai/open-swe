"""Every kind of job, and the handler that runs it.

Importing this module registers the handlers on ``WORKER``; the webapp does so
before it starts the worker.
"""

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import UUID

from pydantic import JsonValue

from openswe import event_claims, memory_maintenance
from openswe.agent_api.report_receipts import PURGE_JOB as REPORT_RECEIPT_PURGE
from openswe.agent_api.report_receipts import PURGE_SCHEDULE as REPORT_RECEIPT_SCHEDULE
from openswe.agent_api.report_receipts import purge_report_receipts
from openswe.agent_api.tool_sets import PURGE_JOB as TOOL_SETS_PURGE
from openswe.agent_api.tool_sets import PURGE_SCHEDULE as TOOL_SETS_SCHEDULE
from openswe.agent_api.tool_sets import purge_tool_sets
from openswe.agent_cost import LIVE_RUN_COST_JOB, LiveRunCost, run_agent_cost_refresh
from openswe.analytics.segment import SEGMENT_JOB, SegmentDelivery
from openswe.analytics.shared_spend import SAMPLE_JOB as GATEWAY_SPEND_SAMPLE
from openswe.analytics.shared_spend import SAMPLE_SCHEDULE as GATEWAY_SPEND_SCHEDULE
from openswe.analytics.shared_spend import SharedKeySpend
from openswe.announcements.delivery import ANNOUNCEMENT_TASK, deliver_announcement
from openswe.baby_sit import WATCH_JOB_KIND, MergeReady, evaluate_watch
from openswe.background_tasks import CRON_KIND as BACKGROUND_TASKS
from openswe.background_tasks import monitor_background_tasks
from openswe.completion import complete_unannounced_runs
from openswe.event_claims import PURGE_JOB as EVENT_CLAIM_PURGE
from openswe.event_claims import PURGE_SCHEDULE as EVENT_CLAIM_SCHEDULE
from openswe.github.app import get_github_app_installation_token
from openswe.github.approval_policy import EVALUATE_JOB as APPROVAL_EVALUATE
from openswe.github.approval_policy import PullRequestApproval
from openswe.github.branch_config import REFRESH_JOB as REQUIRED_CHECK_REFRESH
from openswe.github.branch_config import refresh_required_checks
from openswe.github.checks import REVIEW_CHECK_TIMEOUT_JOB
from openswe.github.quota import SAMPLE_JOB as GITHUB_QUOTA_SAMPLE
from openswe.github.quota import SAMPLE_SCHEDULE as GITHUB_QUOTA_SCHEDULE
from openswe.github.quota import InstallationQuota
from openswe.github.sandbox_budget import PURGE_JOB as SANDBOX_GITHUB_CALL_PURGE
from openswe.github.sandbox_budget import PURGE_SCHEDULE as SANDBOX_GITHUB_CALL_SCHEDULE
from openswe.github.sandbox_budget import SandboxGitHubCalls
from openswe.github.webhook import PreviewReady
from openswe.human_review import closed_sweep
from openswe.human_review.deadlines import SCHEDULER_TASK as HUMAN_REVIEW_DEADLINE
from openswe.human_review.lifecycle import POST_REACTION_JOB, ReviewCard, close_for_pull_request
from openswe.human_review.settling import CLOSE_JOB as HUMAN_REVIEW_CLOSE
from openswe.human_review.settling import SETTLE_JOB as HUMAN_REVIEW_SETTLE
from openswe.human_review.settling import CloseTarget, SettleTarget
from openswe.human_review.standard import run_deadline, settle_pull_request, settle_repository
from openswe.jobs import WAKE_THREAD_JOB, queue
from openswe.jobs.cron_import import import_agent_server_crons
from openswe.jobs.queue import Job
from openswe.jobs.worker import WORKER, JobWorker
from openswe.mcp.cards import CONSENT_JOB as MANAGED_TOOLS_CONSENT
from openswe.mcp.cards import RESUME_JOB as MANAGED_TOOLS_CARD_RESUME
from openswe.mcp.cards import ConnectCard, ConsentWait
from openswe.merge_queue.advisory import JOB as MERGE_QUEUE_ADVISORY
from openswe.merge_queue.advisory import POLL_JOB as MERGE_QUEUE_ADVISORY_POLL
from openswe.merge_queue.advisory import WATCH_JOB as MERGE_QUEUE_ADVISORY_WATCH
from openswe.merge_queue.advisory import AdvisoryCaseRef, AdvisoryTriage, AdvisoryWatch
from openswe.merge_queue.controller import start_queue
from openswe.merge_queue.diagnosis import JOB as MERGE_QUEUE_RECOVERY
from openswe.merge_queue.diagnosis import REPAIR_JOB as MERGE_QUEUE_CONFLICT_REPAIR
from openswe.merge_queue.diagnosis import QueueRecovery
from openswe.merge_queue.runtime import JOB_KIND as MERGE_QUEUE_RECONCILE
from openswe.merge_queue.runtime import reconcile_queue
from openswe.monitors.delivery import POLL_JOB_KIND as MONITOR_POLL
from openswe.monitors.delivery import poll_monitors
from openswe.notifications.service import JOB_KIND as NOTIFICATION_FALLBACK
from openswe.notifications.service import AppNotification
from openswe.plugins.records import (
    ATTACHMENT_SWEEP_JOB,
    ATTACHMENT_SWEEP_SCHEDULE,
    AttachmentObjects,
)
from openswe.proactivity.heartbeat import ProactiveHeartbeat
from openswe.review.approval_withdrawal import ApprovalWithdrawal
from openswe.review.sandboxes import ReviewSandboxes
from openswe.review.team_publication import TeamPublication
from openswe.review_apps.cleanup import (
    SWEEP_JOB as REVIEW_APP_CLOSED_SWEEP,
)
from openswe.review_apps.cleanup import (
    SWEEP_SCHEDULE as REVIEW_APP_CLOSED_SWEEP_SCHEDULE,
)
from openswe.review_apps.cleanup import ReviewAppData
from openswe.routing.channel_rules import JOIN_JOB as CHANNEL_RULE_JOIN
from openswe.routing.channel_rules import KICKOFF_JOB as CHANNEL_RULE_KICKOFF
from openswe.routing.channel_rules import RuleChannel
from openswe.sandboxes.thread_sandbox import ThreadSandbox
from openswe.slack.client import GitHubPrRef

__all__ = ["WORKER"]
from openswe.execution_images import EXECUTION_IMAGES
from openswe.reconcile import reconcile_stale_runs
from openswe.review.findings import get_thread_metadata
from openswe.review.model_access import BlockedReview
from openswe.review.publish import (
    ReviewCheckResult,
    TrackedReviewCheck,
    settle_review_check_run,
)
from openswe.review_scout.launch import ReviewScoutTarget
from openswe.sandboxes.retry import (
    SANDBOX_ATTACH_MAX_ELAPSED,
    is_transient_sandbox_error,
    retry_transient_sandbox_errors,
)
from openswe.schedules.store import AGENT_SCHEDULE_JOB_KIND, launch_scheduled_agent_run
from openswe.session_cost import run_session_cost_refresh
from openswe.slack.channel_options import DIRECTORY_JOB as SLACK_CHANNEL_DIRECTORY
from openswe.slack.channel_options import ensure_directory_sync, sync_directory
from openswe.slack.tools.search import PURGE_JOB as SLACK_SEARCH_GRANT_PURGE
from openswe.slack.tools.search import PURGE_SCHEDULE as SLACK_SEARCH_GRANT_SCHEDULE
from openswe.slack.tools.search import SlackSearchGrant
from openswe.tasks.messages import RETRY_JOB_KIND as TASK_MESSAGE_DELIVERY
from openswe.tasks.messages import TaskMessage
from openswe.threads import index as thread_index
from openswe.threads.index_import import import_agent_server_threads
from openswe.threads.stalls import fail_stalled_runs
from openswe.threads.status import RECONCILE_JOB as THREAD_STATUS_RECONCILE
from openswe.threads.status import RECONCILE_SCHEDULE, reconcile_busy_threads
from openswe.threads.workflow_approval import WORKER_RETRY_JOB, deliver_worker_retry
from openswe.tools.schedule_thread_wakeup import run_thread_wakeup
from openswe.webhooks.event_subscriptions import EventSubscription

logger = logging.getLogger(__name__)

AGENT_COST: Final = "agent_cost"
SESSION_COST: Final = "session_cost"
RECONCILE: Final = "reconcile"
_FIRE_CLAIM_TTL: Final = timedelta(days=2)

SEGMENT_WORKER: Final = JobWorker(max_in_flight=2)
SEGMENT_WORKER.register(SEGMENT_JOB)(SegmentDelivery.deliver)
WORKER.register(MERGE_QUEUE_RECONCILE)(reconcile_queue)
WORKER.register(MERGE_QUEUE_RECOVERY)(QueueRecovery.run)
WORKER.register(MERGE_QUEUE_CONFLICT_REPAIR)(QueueRecovery.run_conflict_repair)
WORKER.register(MERGE_QUEUE_ADVISORY)(AdvisoryTriage.run)
WORKER.register(MERGE_QUEUE_ADVISORY_POLL)(AdvisoryCaseRef.poll)
WORKER.register(MERGE_QUEUE_ADVISORY_WATCH)(AdvisoryWatch.run)
WORKER.register(REQUIRED_CHECK_REFRESH)(refresh_required_checks)
WORKER.register(GITHUB_QUOTA_SAMPLE)(InstallationQuota.sample)
WORKER.register(GATEWAY_SPEND_SAMPLE)(SharedKeySpend.sample)
WORKER.register(SANDBOX_GITHUB_CALL_PURGE)(SandboxGitHubCalls.purge)
WORKER.register("event_subscription_timeout")(EventSubscription.wake_on_timeout)
WORKER.register(ApprovalWithdrawal.JOB)(ApprovalWithdrawal.retry)
WORKER.register(TeamPublication.JOB)(TeamPublication.retry)
WORKER.register(ThreadSandbox.DELETE_JOB)(ThreadSandbox.delete_job)
WORKER.register(ReviewSandboxes.JOB)(ReviewSandboxes.run)
WORKER.register(closed_sweep.JOB)(closed_sweep.sweep)
WORKER.register(POST_REACTION_JOB)(ReviewCard.retry_post_reactions)
WORKER.register(ReviewScoutTarget.RETRY_JOB)(ReviewScoutTarget.retry)
WORKER.register(BlockedReview.JOB)(BlockedReview.retry)
WORKER.register(WORKER_RETRY_JOB)(deliver_worker_retry)
WORKER.register(TASK_MESSAGE_DELIVERY)(TaskMessage.retry)
WORKER.register(ProactiveHeartbeat.JOB)(ProactiveHeartbeat.run)
WORKER.register(ProactiveHeartbeat.PERSON_JOB)(ProactiveHeartbeat.run_scheduled)
WORKER.register(ProactiveHeartbeat.MANUAL_JOB)(ProactiveHeartbeat.run_for)
WORKER.register(CHANNEL_RULE_JOIN)(RuleChannel.join)
WORKER.register(CHANNEL_RULE_KICKOFF)(RuleChannel.kickoff)
WORKER.register(MANAGED_TOOLS_CONSENT)(ConsentWait.run)
WORKER.register(MANAGED_TOOLS_CARD_RESUME)(ConnectCard.resume_job)


def _text(job: Job, key: str) -> str | None:
    value = job.payload.get(key)
    return value if isinstance(value, str) and value else None


def _sandbox_work(
    kind: str,
) -> Callable[[Callable[[Job], Awaitable[object]]], Callable[[Job], Awaitable[object]]]:
    """Register a handler whose sandbox attaches ride out transient failures."""

    def decorate(run: Callable[[Job], Awaitable[object]]) -> Callable[[Job], Awaitable[object]]:
        @WORKER.register(kind)
        async def handle(job: Job) -> None:
            try:
                result = await retry_transient_sandbox_errors(
                    lambda: run(job),
                    description="Scheduled sandbox work",
                    max_elapsed=SANDBOX_ATTACH_MAX_ELAPSED,
                )
            except Exception as exc:
                if not is_transient_sandbox_error(exc):
                    raise
                logger.exception(
                    "Scheduled sandbox work exhausted transient retries",
                    extra={"job_kind": kind, "job_id": str(job.id)},
                )
                return
            logger.info(
                "Job ran", extra={"job_kind": kind, "job_id": str(job.id), "job_result": result}
            )

        return run

    return decorate


@_sandbox_work(BACKGROUND_TASKS)
async def _background_tasks(job: Job) -> dict[str, JsonValue] | None:
    thread_id = _text(job, "thread_id")
    return None if thread_id is None else await monitor_background_tasks(thread_id)


@_sandbox_work(MONITOR_POLL)
async def _monitors(job: Job) -> bool:
    thread_id = _text(job, "thread_id")
    polling = thread_id is not None and await poll_monitors(thread_id)
    if not polling:
        await job.stop()
    return polling


@_sandbox_work("merge_ready_watch")
async def _merge_ready(job: Job) -> str:
    owner, repo = _text(job, "owner"), _text(job, "repo")
    number, user_id, installation = (
        job.payload["number"],
        _text(job, "user_id"),
        job.payload["installation"],
    )
    if (
        not owner
        or not repo
        or not isinstance(number, int)
        or not user_id
        or not isinstance(installation, int)
    ):
        return "ignored"
    return await MergeReady.start(
        GitHubPrRef(owner, repo, number, f"https://github.com/{owner}/{repo}/pull/{number}"),
        UUID(user_id),
        installation,
    )


@_sandbox_work(WATCH_JOB_KIND)
async def _baby_sit(job: Job) -> str | None:
    key = _text(job, "watch_key")
    return None if key is None else await evaluate_watch(key)


@_sandbox_work(EXECUTION_IMAGES.JOB)
async def _execution_image_refresh(job: Job) -> object:
    return await EXECUTION_IMAGES.refresh(job)


@WORKER.register(AGENT_SCHEDULE_JOB_KIND)
async def _agent_schedule(job: Job) -> None:
    schedule_id = _text(job, "schedule_id")
    if schedule_id is None:
        return
    # Once per fire: a job claimed again after a deploy or crash may have launched it already.
    fire = f"{job.id}:{job.due_at.isoformat()}"
    if not await event_claims.claim(AGENT_SCHEDULE_JOB_KIND, fire, ttl=_FIRE_CLAIM_TTL):
        logger.info("Automation fire already launched", extra={"job_id": str(job.id)})
        return
    result = await launch_scheduled_agent_run(schedule_id, _text(job, "trigger_id"))
    logger.info(
        "Job ran", extra={"job_kind": job.kind, "job_id": str(job.id), "job_result": result}
    )


@_sandbox_work(SESSION_COST)
async def _session_cost(job: Job) -> object:
    return await run_session_cost_refresh(job.payload)


@_sandbox_work(AGENT_COST)
async def _agent_cost(job: Job) -> object:
    return await run_agent_cost_refresh(job.payload)


@_sandbox_work(LIVE_RUN_COST_JOB)
async def _agent_cost_live(job: Job) -> object:
    return await LiveRunCost.poll(job.payload)


@_sandbox_work(ANNOUNCEMENT_TASK)
async def _announcement(job: Job) -> object:
    announcement_id = _text(job, "announcement_id")
    return None if announcement_id is None else await deliver_announcement(announcement_id)


@_sandbox_work(HUMAN_REVIEW_DEADLINE)
async def _human_review_deadline(job: Job) -> object:
    request_id, step = _text(job, "request_id"), _text(job, "step")
    if request_id is None or step is None:
        return None
    return await run_deadline(request_id, step, due_at=job.due_at)


@WORKER.register(APPROVAL_EVALUATE)
async def _approval_evaluate(job: Job) -> None:
    await PullRequestApproval.evaluate_job(job)


@WORKER.register(PreviewReady.RECOVER)
async def _recover_review_apps(job: Job) -> None:
    await PreviewReady.recover(job)


@WORKER.register(PreviewReady.RECONCILE)
async def _review_apps_preview_reconcile(job: Job) -> None:
    await PreviewReady.reconcile(job)


@WORKER.register(PreviewReady.JOB)
async def _review_apps_on_preview(job: Job) -> None:
    try:
        await PreviewReady.start_job(job)
    except Exception:
        await PreviewReady.request_status(
            job,
            "failed",
            "Capture work could not start. Retry capture if the automatic retry does not recover.",
        )
        raise


@WORKER.register(HUMAN_REVIEW_SETTLE)
async def _human_review_settle(job: Job) -> None:
    target = SettleTarget.from_job(job)
    if target is None:
        return
    if target.number is None:
        await settle_repository(target.owner, target.repo)
    else:
        await settle_pull_request(target.owner, target.repo, target.number, retries=target.retries)


@WORKER.register(HUMAN_REVIEW_CLOSE)
async def _human_review_close(job: Job) -> None:
    target = CloseTarget.from_job(job)
    if target is not None:
        await close_for_pull_request(
            target.owner, target.repo, target.number, retries=target.retries
        )


@_sandbox_work(RECONCILE)
async def _reconcile(_job: Job) -> object:
    return await reconcile_stale_runs()


@_sandbox_work(THREAD_STATUS_RECONCILE)
async def _thread_status_reconcile(_job: Job) -> object:
    # Read first: a run that ends while the reconcile marks its thread idle is completed.
    busy = await thread_index.busy_since(datetime.now(UTC))
    settled = await reconcile_busy_threads()
    failed = await fail_stalled_runs()
    return {
        "threads_settled": settled,
        "stalled_runs_failed": failed,
        "unannounced_runs_completed": await complete_unannounced_runs(busy),
    }


@WORKER.register(REVIEW_CHECK_TIMEOUT_JOB)
async def _review_check_timeout(job: Job) -> None:
    thread_id, owner, repo = _text(job, "thread_id"), _text(job, "owner"), _text(job, "repo")
    check_run_id = job.payload.get("check_run_id")
    if thread_id is None or owner is None or repo is None:
        return
    tracked = TrackedReviewCheck.model_validate(await get_thread_metadata(thread_id))
    if tracked.review_check_run_id != check_run_id:
        return
    token = await get_github_app_installation_token()
    if not token:
        raise RuntimeError("No GitHub token to time out the review check")
    # Neutral: a hung reviewer is an Open SWE problem, not the PR's.
    result = tracked.review_check_pending_result or ReviewCheckResult(
        conclusion="neutral",
        title="Review timed out",
        summary="Robin did not finish reviewing within an hour. "
        "Push a commit or re-request a review from Robin to run it again.",
    )
    await settle_review_check_run(
        thread_id=thread_id, owner=owner, repo=repo, token=token, **result.model_dump()
    )
    if (await get_thread_metadata(thread_id)).get("review_check_run_id") == check_run_id:
        raise RuntimeError("Could not settle the timed-out review check")


@WORKER.register(SLACK_CHANNEL_DIRECTORY)
async def _slack_channel_directory(_job: Job) -> None:
    await sync_directory()


WORKER.register(memory_maintenance.JOB)(memory_maintenance.run)


@WORKER.register(REPORT_RECEIPT_PURGE)
async def _report_receipt_purge(_job: Job) -> None:
    logger.info("Report receipts purged", extra={"purged": await purge_report_receipts()})


@WORKER.register(TOOL_SETS_PURGE)
async def _tool_sets_purge(_job: Job) -> None:
    logger.info("Tool sets purged", extra={"purged": await purge_tool_sets()})


WORKER.register(EVENT_CLAIM_PURGE)(event_claims.purge_lapsed)


@WORKER.register(SLACK_SEARCH_GRANT_PURGE)
async def _slack_search_grant_purge(_job: Job) -> None:
    logger.info("Slack search grants purged", extra={"purged": await SlackSearchGrant.purge()})


@WORKER.register(ATTACHMENT_SWEEP_JOB)
async def _plugin_attachment_sweep(_job: Job) -> None:
    await AttachmentObjects.sweep_configured()


@WORKER.register(REVIEW_APP_CLOSED_SWEEP)
async def _review_app_closed_sweep(_job: Job) -> None:
    await ReviewAppData.sweep_closed()


@WORKER.register(WAKE_THREAD_JOB)
async def _wake_thread(job: Job) -> None:
    if job.lapsed_lease is not None:
        logger.warning(
            "Reclaimed thread wakeup skipped because its run may have started",
            extra={"job_id": str(job.id), "lapsed_lease": job.lapsed_lease.isoformat()},
        )
        return
    # Never retried: a run the server started before the client saw an error would start twice.
    try:
        run_id = await run_thread_wakeup(job.payload, job_id=str(job.id), due_at=job.due_at)
    except Exception:
        logger.exception("Thread wakeup failed", extra={"job_id": str(job.id)})
        return
    logger.info("Thread woken", extra={"job_id": str(job.id), "run_id": run_id})


@WORKER.register(NOTIFICATION_FALLBACK)
async def notification_fallback(job: Job) -> None:
    await AppNotification.deliver_fallback(
        UUID(str(job.payload["recipient_id"])), str(job.payload["key"])
    )


async def start_jobs() -> None:
    """Startup work: move old scheduler crons over, and keep the standing jobs in place."""
    steps: list[Callable[[], Awaitable[object]]] = [
        import_agent_server_crons,
        import_agent_server_threads,
        start_queue,
        lambda: queue.schedule(PreviewReady.RECOVER, cron="17 * * * *", key=PreviewReady.RECOVER),
        lambda: queue.schedule(
            memory_maintenance.JOB, cron=memory_maintenance.SCHEDULE, key=memory_maintenance.JOB
        ),
        ensure_directory_sync,
        lambda: queue.schedule(
            THREAD_STATUS_RECONCILE, cron=RECONCILE_SCHEDULE, key=THREAD_STATUS_RECONCILE
        ),
        lambda: queue.schedule(
            REPORT_RECEIPT_PURGE, cron=REPORT_RECEIPT_SCHEDULE, key=REPORT_RECEIPT_PURGE
        ),
        lambda: queue.schedule(TOOL_SETS_PURGE, cron=TOOL_SETS_SCHEDULE, key=TOOL_SETS_PURGE),
        lambda: queue.schedule(EVENT_CLAIM_PURGE, cron=EVENT_CLAIM_SCHEDULE, key=EVENT_CLAIM_PURGE),
        lambda: queue.schedule(
            SLACK_SEARCH_GRANT_PURGE,
            cron=SLACK_SEARCH_GRANT_SCHEDULE,
            key=SLACK_SEARCH_GRANT_PURGE,
        ),
        lambda: queue.schedule(
            GITHUB_QUOTA_SAMPLE, cron=GITHUB_QUOTA_SCHEDULE, key=GITHUB_QUOTA_SAMPLE
        ),
        lambda: queue.schedule(
            GATEWAY_SPEND_SAMPLE, cron=GATEWAY_SPEND_SCHEDULE, key=GATEWAY_SPEND_SAMPLE
        ),
        lambda: queue.schedule(
            SANDBOX_GITHUB_CALL_PURGE,
            cron=SANDBOX_GITHUB_CALL_SCHEDULE,
            key=SANDBOX_GITHUB_CALL_PURGE,
        ),
        lambda: queue.schedule(
            ATTACHMENT_SWEEP_JOB, cron=ATTACHMENT_SWEEP_SCHEDULE, key=ATTACHMENT_SWEEP_JOB
        ),
        lambda: queue.schedule(
            ProactiveHeartbeat.JOB, cron=ProactiveHeartbeat.SCHEDULE, key=ProactiveHeartbeat.JOB
        ),
        lambda: queue.schedule(closed_sweep.JOB, cron=closed_sweep.SCHEDULE, key=closed_sweep.JOB),
        lambda: queue.schedule(
            REVIEW_APP_CLOSED_SWEEP,
            cron=REVIEW_APP_CLOSED_SWEEP_SCHEDULE,
            key=REVIEW_APP_CLOSED_SWEEP,
        ),
    ]
    for step in steps:
        try:
            await step()
        except Exception:
            logger.exception("Job startup step failed")
