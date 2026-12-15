"""Run-completion webhook handler — guarantees every run ends with a signal.

The platform POSTs a run-completion payload to ``/webhooks/run-complete`` (wired
as the ``webhook`` on every dispatched run, see ``openswe.dispatch``). Successful
Slack runs enqueue deferred session-cost enrichment. Failures (``error`` /
``timeout``) post a short reply so a run that died never leaves the user silent.

This decouples "the user gets an answer" from "the agent remembered to reply."
The reply is idempotent per run when the webhook includes a run id. Older or
manual payloads without a run id fall back to legacy thread-level idempotence so
missing ids degrade dedupe instead of silencing failure replies.

Runs an MDA channel starts (run metadata ``channel``) carry the same webhook, which
the backend hands the channel with the run. A channel that answers failures in its
own conversation gets no failure reply from here. Task messages and event wakes
that arrived during it are delivered as after any run: the backend starts those runs
on the channel's thread through MDA's trusted ingress.
"""

import hmac
import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from langchain_core.messages import convert_to_messages
from runtime_api.model_errors import LAST_MODEL_ERROR_KEY, code_for_error_type

from openswe import event_claims
from openswe.agent_cost import finalize_agent_invocation_usage
from openswe.baby_sit import stop_after_refusal
from openswe.config import ENV
from openswe.dashboard.langsmith_oauth import LangSmithModelAccess
from openswe.dashboard.ttft import DashboardRunTimeline
from openswe.dispatch import RunMetadata, channel_of
from openswe.github.app import get_github_app_installation_token
from openswe.github.comments import post_github_comment
from openswe.invocation import resolve_invocation_id
from openswe.review.findings import REVIEWER_SHADOW_THREAD_KIND, REVIEWER_THREAD_KIND
from openswe.review.model_access import BlockedReview
from openswe.review.run_failure import ReviewRunFailure
from openswe.review_apps.outcomes import ReviewOutcomes
from openswe.slack.client import (
    SANDBOX_UNREACHABLE_NOTICE,
    SlackNotice,
    post_slack_thread_reply,
    remove_slack_reaction,
)
from openswe.slack.routed_work import RoutedWork
from openswe.slack.run_timing import SlackRunTimeline
from openswe.slack.thinking import refresh_slack_background_status
from openswe.source_context import SourceContext
from openswe.tasks.messages import TASK_MESSAGE_KIND, TaskMessage
from openswe.threads import final_message
from openswe.threads.index import IndexedThread
from openswe.threads.runtimes import RUNTIMES
from openswe.threads.status import refresh_thread_status
from openswe.trace_metadata import TRACE_PROJECT_KEY
from openswe.ui_invalidations import Topic
from openswe.utils.langsmith import LangSmithErrorLink, get_langsmith_error_url
from openswe.utils.thread_ops import langgraph_client
from openswe.utils.user_messages import warning
from openswe.webhooks.event_matches import EVENT_MATCH_KIND
from openswe.webhooks.event_subscriptions import EventSubscription

logger = logging.getLogger(__name__)

# Run statuses that mean the user will otherwise get nothing back. "interrupted"
# is intentionally excluded: with multitask_strategy="interrupt", a normal
# follow-up halts the prior run (status "interrupted") while its replacement
# carries on — that's healthy, not a failure worth a "couldn't finish" reply.
_TERMINAL_FAILURE_STATUSES = frozenset({"error", "timeout"})
_TERMINAL_RUN_STATUSES = frozenset({"success", "error", "timeout", "interrupted"})
_FAILURE_REPLY_FLAG = "failure_reply_posted"
_FAILURE_REPLY_RUN_ID = "failure_reply_posted_run_id"
_FAILURE_REPLY_RUN_IDS = "failure_reply_posted_run_ids"
_MAX_FAILURE_REPLY_RUN_IDS = 20
_CONSECUTIVE_FAILURES = "consecutive_failed_runs"
_RUN_FAILED_NOTICE = "run_failed"
# A thread that keeps failing would otherwise post one notice per run, forever.
_MAX_CONSECUTIVE_FAILURE_REPLIES = 3
# One failure reply per run, however many of its webhook and the stalled-run sweep race.
_FAILURE_REPLY_CLAIM = "run_failure_reply"
_FAILURE_REPLY_CLAIM_TTL = timedelta(days=2)
_MESSAGE_CONVERSION_ERRORS = (NotImplementedError, TypeError, ValueError)
# A sandbox deployment (poorwill) sends no completion webhook, so the thread status job
# completes its runs instead: each once, if it ended within the lookback.
_UNANNOUNCED_RUN_CLAIM = "run_completion_unannounced"
_UNANNOUNCED_RUN_LOOKBACK = timedelta(hours=1)
_UNANNOUNCED_RUN_CLAIM_TTL = timedelta(days=2)

# Shared-secret bearer token proving a /webhooks/run-complete call came from our
# own dispatch (which appends ?token= when this is set) rather than from an
# attacker hitting the public route. Fail closed when unset: the route rejects
# every call, so completion replies stay off until the secret is configured.
RUN_COMPLETE_WEBHOOK_SECRET = ENV.RUN_COMPLETE_WEBHOOK_SECRET.optional()
if not RUN_COMPLETE_WEBHOOK_SECRET:
    logger.warning(
        "RUN_COMPLETE_WEBHOOK_SECRET is not set; /webhooks/run-complete is fail-closed "
        "(all calls rejected) and run-failure replies are disabled. Set it to enable them."
    )


def verify_run_complete_token(token: str | None) -> bool:
    """Return whether a run-completion webhook token is acceptable.

    Fail closed: with no secret configured, reject every call rather than accept
    unauthenticated requests on a publicly reachable route.
    """
    secret = RUN_COMPLETE_WEBHOOK_SECRET
    if not secret:
        return False
    return token is not None and hmac.compare_digest(token, secret)


_REASON_TEXT = {
    "provider_overloaded": "the model provider was overloaded and never recovered",
    "provider_rate_limited": "the model provider rate-limited it",
    "provider_unavailable": "the model provider kept returning errors",
    "provider_timeout": "a model call timed out",
    "context_too_long": "the conversation outgrew the model's context window",
    "model_unavailable": "the selected model isn't available to this workspace",
    "model_refused": "the model provider blocked the model's reply",
    "model_bad_tool_call": "the model provider twice failed to read a tool call the model wrote",
    "sandbox_unreachable": "the run lost its sandbox",
    "backend_interrupted": "the connection to the Robin backend was interrupted",
    "step_limit": "the run hit its step limit",
    "run_stalled": "the run stopped responding",
}
_DEFAULT_FOLLOW_UP = "Send another message and it will pick this back up."
_REASON_FOLLOW_UP = {
    "context_too_long": "Start a new thread to continue.",
    "model_unavailable": "Pick a different model in Robin Web, then retry.",
    "model_refused": "Rephrase the request or pick a different model, then retry.",
    "model_bad_tool_call": "Send your message again, or pick a different model for this turn.",
    "backend_interrupted": "Re-trigger the run to try again.",
    "run_stalled": "Send your message again to retry.",
}


def _failure_reason(status: str, reason_code: str | None) -> str:
    reason = _REASON_TEXT.get(reason_code or "")
    if reason is not None:
        return reason
    if status == "timeout":
        return "the run timed out"
    if status == "interrupted":
        return "the run was interrupted before it could finish"
    return "the run hit an unexpected error"


def _failure_text(
    status: str,
    trace_link: LangSmithErrorLink | None = None,
    reason_code: str | None = None,
    *,
    follow_up: str | None = None,
) -> str:
    reason = _failure_reason(status, reason_code)
    follow_up = follow_up or _REASON_FOLLOW_UP.get(reason_code or "", _DEFAULT_FOLLOW_UP)
    text = warning(f"Robin wasn't able to finish that — {reason}. {follow_up}")
    if trace_link:
        if trace_link.is_fallback:
            text += (
                " Couldn't link to the specific error trace; "
                f"view this conversation's traces in <{trace_link.url}|LangSmith>."
            )
        else:
            text += f" View the error in <{trace_link.url}|LangSmith>."
    return text


def _failure_reason_code(error: Any, metadata: dict[str, Any], run_id: str | None) -> str | None:
    """Classify the failure, preferring the in-run record over the class name alone.

    The recorded classification is only trusted when it names the same exception
    the run actually died with — a run can log a transient error, recover from it,
    and then fail for an unrelated reason.
    """
    error_type = error.get("error") if isinstance(error, dict) else None
    error_type = error_type if isinstance(error_type, str) else None
    recorded = metadata.get(LAST_MODEL_ERROR_KEY)
    if isinstance(recorded, dict) and recorded.get("error_type") == error_type:
        recorded_run = recorded.get("run_id")
        code = recorded.get("code")
        if isinstance(code, str) and (recorded_run is None or recorded_run == run_id):
            return code
    return code_for_error_type(error_type)


async def _post_failure_reply(
    thread_id: str,
    metadata: dict[str, Any],
    status: str,
    reason_code: str | None = None,
    *,
    invocation_id: str | None = None,
    terminal_error: str | None = None,
    trace_project: str | None = None,
) -> bool:
    """Post a failure reply to the run's originating channel. Best-effort."""
    source = metadata.get("source")
    ctx = SourceContext.from_metadata(metadata)

    if source == "slack" or ctx.slack_thread is not None:
        location = ctx.slack_location
        if location is not None:
            trace_link = await get_langsmith_error_url(
                thread_id, invocation_id, terminal_error, project_name=trace_project
            )
            from openswe.slack.retry import SlackRetry

            slack_text = _failure_text(status, trace_link, reason_code)
            blocks = None
            slack_thread = ctx.slack_thread
            if (
                slack_thread is not None
                and not slack_thread.triggering_bot_id
                and reason_code not in {"context_too_long", "model_unavailable"}
            ):
                retry_text = _failure_text(
                    status,
                    trace_link,
                    reason_code,
                    follow_up="Click Retry to pick this back up.",
                )
                blocks = SlackRetry(
                    channel_id=location[0],
                    thread_ts=slack_thread.thread_ts,
                    user_id=slack_thread.triggering_user_id,
                    reply_thread_ts=slack_thread.reply_thread_ts,
                    nonce=invocation_id or str(uuid.uuid7()),
                ).blocks(retry_text)
                if blocks is not None:
                    slack_text = retry_text
            notice = SlackNotice(
                _RUN_FAILED_NOTICE,
                _failure_text(status, reason_code=reason_code),
                quiet_after=(
                    frozenset({SANDBOX_UNREACHABLE_NOTICE})
                    if reason_code == "sandbox_unreachable"
                    else frozenset()
                ),
            )
            if blocks is not None:
                blocks[0]["block_id"] = notice.block_id
            return await post_slack_thread_reply(
                location[0],
                location[1],
                slack_text,
                blocks=blocks,
                agent_thread_id=thread_id,
                notice=notice,
            )
        return False

    if source in ("github", "github_issue"):
        repo_config = metadata.get("repo")
        number = ctx.pr_number
        if number is None and ctx.github_issue is not None:
            number = ctx.github_issue.number
        if isinstance(repo_config, dict) and isinstance(number, int):
            token = await get_github_app_installation_token()
            if token:
                return await post_github_comment(
                    repo_config,
                    number,
                    _failure_text(status, reason_code=reason_code),
                    token=token,
                )
        return False

    logger.info("No failure-reply channel for thread %s (source=%s)", thread_id, source)
    return False


def _posted_failure_run_ids(metadata: dict[str, Any]) -> list[str]:
    raw = metadata.get(_FAILURE_REPLY_RUN_IDS)
    ids = [item for item in raw if isinstance(item, str) and item] if isinstance(raw, list) else []
    latest = metadata.get(_FAILURE_REPLY_RUN_ID)
    if isinstance(latest, str) and latest and latest not in ids:
        ids.append(latest)
    return ids


def _failure_reply_metadata(metadata: dict[str, Any], run_id: str | None) -> dict[str, Any]:
    if run_id is None:
        return {_FAILURE_REPLY_FLAG: True}
    ids = [item for item in _posted_failure_run_ids(metadata) if item != run_id]
    ids.append(run_id)
    return {
        _FAILURE_REPLY_RUN_ID: run_id,
        _FAILURE_REPLY_RUN_IDS: ids[-_MAX_FAILURE_REPLY_RUN_IDS:],
    }


def _consecutive_failures(metadata: dict[str, Any]) -> int:
    count = metadata.get(_CONSECUTIVE_FAILURES)
    return count if isinstance(count, int) else 0


def _invocation_id(payload: dict[str, Any]) -> str | None:
    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        return None
    try:
        return resolve_invocation_id(metadata)
    except ValueError:
        logger.warning("run-complete: conflicting invocation identifiers")
        return None


async def _finalize_agent_usage_telemetry(
    thread_id: str, status: object, payload: dict[str, Any]
) -> None:
    """Finalize Agent telemetry from the platform's terminal webhook payload."""
    if status not in _TERMINAL_RUN_STATUSES:
        return
    invocation_id = _invocation_id(payload)
    if invocation_id is None:
        return
    values = payload.get("values")
    state = dict(values) if isinstance(values, dict) else None
    if state is not None and isinstance(state.get("messages"), list):
        try:
            state["messages"] = convert_to_messages(state["messages"])
        except _MESSAGE_CONVERSION_ERRORS:
            state = None

    metadata = payload.get("metadata")
    trace_project = metadata.get(TRACE_PROJECT_KEY) if isinstance(metadata, dict) else None
    invocation_started_at = (
        metadata.get("invocation_started_at") if isinstance(metadata, dict) else None
    )

    await finalize_agent_invocation_usage(
        trace_project=trace_project if isinstance(trace_project, str) else None,
        invocation_id=invocation_id,
        thread_id=thread_id,
        invocation_started_at=invocation_started_at
        if isinstance(invocation_started_at, str)
        else None,
        state=state,
        status=str(status),
    )


async def _handle_successful_run(
    thread_id: str, run_id: str | None, payload: dict[str, Any]
) -> dict[str, str]:
    if run_id is None:
        return {"status": "ignored", "reason": "missing run_id"}

    client = langgraph_client()
    try:
        thread = await client.threads.get(thread_id)
    except Exception:  # noqa: BLE001
        logger.warning("run-complete: could not load thread %s", thread_id, exc_info=True)
        return {"status": "error", "reason": "thread fetch failed"}
    metadata = thread.get("metadata") if isinstance(thread, dict) else None
    metadata = metadata if isinstance(metadata, dict) else {}
    if _consecutive_failures(metadata):
        try:
            await client.threads.update(thread_id=thread_id, metadata={_CONSECUTIVE_FAILURES: 0})
        except Exception:  # noqa: BLE001
            logger.warning(
                "Could not reset the consecutive failure count",
                exc_info=True,
                extra={"run_completion": {"thread_id": thread_id}},
            )
    if metadata.get("kind") in {REVIEWER_THREAD_KIND, REVIEWER_SHADOW_THREAD_KIND}:
        return {"status": "ignored", "reason": "not an agent Slack run"}
    await refresh_slack_background_status(thread_id)
    # Slack shows no run cost, so nothing refreshes a reply's footer with it.
    return {"status": "ok", "reason": "run settled"}


def _log_run_failure(thread_id: str, run_id: str | None, status: object, error: object) -> None:
    # The platform serializes the exception (class name, and the message when its
    # type is allowlisted) — there is no traceback to attach on this side.
    error_attributes = (
        {"error": {"kind": error.get("error"), "message": error.get("message")}}
        if isinstance(error, dict)
        else {}
    )
    logger.error(
        "Run failed",
        extra={
            **error_attributes,
            "run_failure": {
                "run_id": run_id,
                "thread_id": thread_id,
                "status": status,
                "error": error,
            },
        },
    )


async def _spend_changed(metadata: dict[str, Any]) -> None:
    """Tell the person a run was billed to that their gateway spend moved."""
    billed = LangSmithModelAccess.for_run({"metadata": metadata}).user_id
    if billed is not None:
        await Topic.GATEWAY_SPEND.invalidate(key=str(billed))


# MDA channels that report a run's failure in their conversation themselves. The
# GitHub channel doesn't, so its issues still get Open SWE's failure reply.
_CHANNELS_REPORTING_FAILURES = frozenset({"linear", "slack"})


async def _stop_baby_sitting(thread_id: str) -> None:
    """Keep CI watches from waking a thread whose model provider blocked its run."""
    try:
        stopped = await stop_after_refusal(thread_id)
    except Exception:
        logger.exception(
            "Could not stop baby-sitting a blocked thread", extra={"thread_id": thread_id}
        )
        return
    if stopped:
        logger.info(
            "Stopped baby-sitting after a blocked run",
            extra={"run_completion": {"thread_id": thread_id, "pull_requests": stopped}},
        )


async def handle_run_completion(payload: dict[str, Any]) -> dict[str, str]:
    """Settle a completed run, enqueue cost refreshes, and post failure replies."""
    status = payload.get("status")
    thread_id = payload.get("thread_id")
    raw_run_id = payload.get("run_id")
    run_id = raw_run_id if isinstance(raw_run_id, str) and raw_run_id else None
    if not isinstance(thread_id, str) or not thread_id:
        return {"status": "ignored", "reason": "missing thread_id"}
    if status in _TERMINAL_RUN_STATUSES:
        failed = status in _TERMINAL_FAILURE_STATUSES
        DashboardRunTimeline.settle_in_background(payload, failed=failed)
        SlackRunTimeline.settle_in_background(payload, failed=failed)
    payload_metadata = payload.get("metadata")
    terminal_status = (
        status if isinstance(status, str) and status in _TERMINAL_RUN_STATUSES else None
    )
    completed_trace_project: str | None = None
    if terminal_status is not None and isinstance(payload_metadata, dict):
        raw_project = payload_metadata.get(TRACE_PROJECT_KEY)
        completed_trace_project = raw_project if isinstance(raw_project, str) else ""
    try:
        await refresh_thread_status(
            thread_id,
            run_id=run_id,
            run_status=terminal_status,
            trace_project=completed_trace_project,
        )
    except Exception:
        # The reconcile job settles it later; the rest of completion must still run.
        logger.warning(
            "Could not refresh the thread status", extra={"thread_id": thread_id}, exc_info=True
        )
    if status in _TERMINAL_RUN_STATUSES:
        await final_message.record(thread_id, payload.get("values"), payload.get("run_ended_at"))
    await _finalize_agent_usage_telemetry(thread_id, status, payload)
    from openswe.review.events import ReviewEvents

    # A review run no model call got through for completes on the runtime's own answer;
    # its pull request is told it failed, and the same head runs again later.
    blocked = await BlockedReview.ended(thread_id, run_id) if status == "success" else None
    await ReviewEvents.completed(thread_id, run_id, "error" if blocked is not None else status)
    try:
        await ReviewOutcomes.completed(thread_id, run_id, status)
    except Exception:
        logger.exception(
            "Could not settle review app work",
            extra={"thread_id": thread_id, "run_id": run_id},
        )
    is_worker = False
    if run_id and isinstance(status, str) and status in _TERMINAL_RUN_STATUSES:
        from openswe.tasks.events import worker_finished

        try:
            is_worker = await worker_finished(thread_id, run_id, status, payload)
        except Exception:
            logger.exception(
                "Could not persist worker completion",
                extra={"thread_id": thread_id, "run_id": run_id},
            )
            raise
    if isinstance(payload_metadata, dict) and status in _TERMINAL_RUN_STATUSES:
        channel_id = payload_metadata.get("slack_channel_id")
        message_ts = payload_metadata.get("slack_concierge_message_ts")
        if isinstance(channel_id, str) and isinstance(message_ts, str) and message_ts:
            await remove_slack_reaction(channel_id, message_ts, "hourglass_flowing_sand")
    channel = channel_of(payload_metadata if isinstance(payload_metadata, dict) else None)
    if isinstance(payload_metadata, dict) and status in _TERMINAL_RUN_STATUSES:
        if pull_request := RunMetadata.model_validate(payload_metadata).pull_request:
            await Topic.PULL_REQUESTS.invalidate(key=pull_request)
        await _spend_changed(payload_metadata)
    if status in _TERMINAL_RUN_STATUSES:
        routed = RoutedWork(thread_id)
        if run_id:
            await routed.report_back(run_id, str(status), payload)
        await routed.settle_origins()
    if is_worker:
        await refresh_slack_background_status(thread_id)
        if status in _TERMINAL_FAILURE_STATUSES:
            _log_run_failure(thread_id, run_id, status, payload.get("error"))
        return {"status": "ok", "reason": "worker completion handled"}
    if status == "success" or status in _TERMINAL_FAILURE_STATUSES:
        await TaskMessage.deliver_to(thread_id)
        await EventSubscription.deliver_to(thread_id, "enqueue")
    if blocked is not None:
        return await blocked.fail()
    if status == "success":
        return await _handle_successful_run(thread_id, run_id, payload)
    if (
        status in _TERMINAL_FAILURE_STATUSES
        and isinstance(payload_metadata, dict)
        and payload_metadata.get("kind") == "thread_wakeup"
    ):
        return {"status": "ignored", "reason": "automated wakeup failure"}
    if status not in _TERMINAL_FAILURE_STATUSES:
        return {"status": "ignored", "reason": f"non-failure status: {status}"}

    error = payload.get("error")
    _log_run_failure(thread_id, run_id, status, error)

    client = langgraph_client()
    try:
        thread = await client.threads.get(thread_id)
    except Exception:  # noqa: BLE001
        logger.warning("run-complete: could not load thread %s", thread_id, exc_info=True)
        return {"status": "error", "reason": "thread fetch failed"}

    metadata = thread.get("metadata") if isinstance(thread, dict) else None
    metadata = metadata if isinstance(metadata, dict) else {}
    await refresh_slack_background_status(thread_id)
    if run_id is None:
        # Payloads without run ids fall back to the old per-thread flag; run-scoped
        # dedupe intentionally does not read it so future runs can still report.
        if metadata.get(_FAILURE_REPLY_FLAG):
            return {"status": "ignored", "reason": "failure reply already posted"}
    elif run_id in _posted_failure_run_ids(metadata):
        return {"status": "ignored", "reason": "failure reply already posted for run"}

    reason_code = _failure_reason_code(error, metadata, run_id)
    if reason_code == "model_refused":
        await _stop_baby_sitting(thread_id)
    review_failure = ReviewRunFailure.of(
        thread_id=thread_id,
        run_id=run_id,
        status=str(status),
        error=error,
        code=reason_code,
        reason=_failure_reason(str(status), reason_code),
        metadata=metadata,
    )
    reported = False
    if review_failure is not None:
        review_failure.log()
        reported = await review_failure.report()

    if channel in _CHANNELS_REPORTING_FAILURES:
        return {"status": "ignored", "reason": "the channel reports the failure"}

    # Only event-woken runs count: a failure on a run a person started always replies
    # and lets later event-woken failures report again.
    event_woken = isinstance(payload_metadata, dict) and payload_metadata.get("kind") in {
        EVENT_MATCH_KIND,
        TASK_MESSAGE_KIND,
    }
    failures = _consecutive_failures(metadata) + 1 if event_woken else 0
    counter = (
        {_CONSECUTIVE_FAILURES: failures} if failures or _consecutive_failures(metadata) else {}
    )
    if failures > _MAX_CONSECUTIVE_FAILURE_REPLIES:
        try:
            await client.threads.update(
                thread_id=thread_id, metadata={_CONSECUTIVE_FAILURES: failures}
            )
        except Exception:  # noqa: BLE001
            logger.warning(
                "Could not record the consecutive failure count",
                exc_info=True,
                extra={"run_completion": {"thread_id": thread_id}},
            )
        logger.warning(
            "Suppressed failure reply after repeated failures",
            extra={"failure_reply": {"thread_id": thread_id, "consecutive_failures": failures}},
        )
        return {"status": "ignored", "reason": "repeated failures"}

    claim_key = f"{thread_id}:{run_id}" if run_id is not None else None
    if claim_key is not None and not await event_claims.claim(
        _FAILURE_REPLY_CLAIM, claim_key, ttl=_FAILURE_REPLY_CLAIM_TTL
    ):
        return {"status": "ignored", "reason": "failure reply already posted for run"}
    error_message = error.get("message") if isinstance(error, dict) else error
    project = (
        payload_metadata.get(TRACE_PROJECT_KEY) if isinstance(payload_metadata, dict) else None
    )
    try:
        posted = await _post_failure_reply(
            thread_id,
            metadata,
            status,
            reason_code,
            invocation_id=_invocation_id(payload),
            terminal_error=error_message if isinstance(error_message, str) else None,
            trace_project=project if isinstance(project, str) else None,
        )
    except BaseException:
        if claim_key is not None:
            await event_claims.release(_FAILURE_REPLY_CLAIM, claim_key)
        raise
    if not posted and claim_key is not None:
        await event_claims.release(_FAILURE_REPLY_CLAIM, claim_key)
    if not posted and not reported:
        return {"status": "ignored", "reason": "no reply posted"}

    try:
        await client.threads.update(
            thread_id=thread_id,
            metadata=_failure_reply_metadata(metadata, run_id) | counter,
        )
    except Exception:  # noqa: BLE001
        logger.warning("run-complete: could not flag thread %s", thread_id, exc_info=True)
    await refresh_slack_background_status(thread_id)
    logger.info(
        "Posted failure reply",
        extra={"failure_reply": {"thread_id": thread_id, "status": status, "code": reason_code}},
    )
    return {"status": "ok", "reason": "failure reply posted"}


async def complete_unannounced_runs(threads: Sequence[IndexedThread]) -> int:
    """Complete the ended runs of ``threads`` on a deployment that sends no completion
    webhook, as the webhook would; how many it completed.

    ``threads`` were busy when the job read them, before its status reconcile marked any
    idle: a run that ends between the two still gets its completion, which reports a
    handoff, a Slack reply or a failure.
    """
    completed = 0
    for thread in threads:
        if thread.runtime != "mda":
            continue
        try:
            completed += await _complete_unannounced(thread)
        except Exception:
            logger.warning(
                "Could not complete a thread's ended runs",
                extra={"thread_id": thread.thread_id},
                exc_info=True,
            )
    return completed


async def _complete_unannounced(thread: IndexedThread) -> int:
    runtime = RUNTIMES.mda_runtime_for(thread.metadata)
    if not await runtime.on_sandbox():
        return 0
    runs = await runtime.recent_runs(thread.thread_id)
    since = datetime.now(UTC) - _UNANNOUNCED_RUN_LOOKBACK
    ended = sorted(
        (run for run in runs if not run.active and run.updated_at and run.updated_at >= since),
        key=lambda run: run.updated_at or since,
    )
    if not ended:
        return 0
    completed = 0
    for run in ended:
        key = f"{thread.thread_id}:{run.run_id}"
        if not await event_claims.claim(
            _UNANNOUNCED_RUN_CLAIM, key, ttl=_UNANNOUNCED_RUN_CLAIM_TTL
        ):
            continue
        try:
            # Its own output, as the webhook carries it: a later run may have changed the
            # thread's state since.
            output = await runtime.run_output(thread.thread_id, run.run_id)
            error = output.pop("__error__", None)
            await handle_run_completion(
                {
                    "thread_id": thread.thread_id,
                    "run_id": run.run_id,
                    "status": run.status,
                    "metadata": run.metadata,
                    "run_ended_at": (run.updated_at or since).isoformat(),
                    "values": None if error is not None else output,
                    "error": error,
                }
            )
        except BaseException:
            await event_claims.release(_UNANNOUNCED_RUN_CLAIM, key)
            raise
        completed += 1
    return completed
