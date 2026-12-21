"""Thread metadata readers and the summary shape the dashboard renders."""

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, cast
from urllib.parse import urlencode

from fastapi import HTTPException

from openswe.agent_api.client import MDA_RUNTIME, RUNTIME_METADATA_KEY
from openswe.agent_cost import RUN_COST_ESTIMATE_KEY_PREFIX, RUN_COST_KEY_PREFIX, read_run_cost
from openswe.dashboard.admin import is_admin
from openswe.github.pull_requests import DiffStats, PullRequest
from openswe.review.findings import (
    REVIEWER_THREAD_KIND,
    REVIEWER_UNTITLED,
    reviewer_thread_title,
)
from openswe.review.session import ReviewSessionMetadata
from openswe.sandboxes.browsers import ThreadBrowser
from openswe.slack.client import parse_github_pr_url
from openswe.slack.oauth import SLACK_TEAM_ID
from openswe.source_context import SourceContext
from openswe.tasks.schemas import USER_REQUESTED_WORKER_KEY
from openswe.threads.final_message import KEY as FINAL_MESSAGE_KEY
from openswe.threads.identity import ThreadIdentity
from openswe.threads.index import Runtime
from openswe.threads.read_state import THREAD_READ_STATES
from openswe.threads.runtimes import RUNTIMES
from openswe.threads.store import THREADS
from openswe.threads.subagents import ThreadSubagents
from openswe.threads.workflow_review import WorkflowReview
from openswe.trace_metadata import (
    LATEST_RUN_TRACE_PROJECT_KEY,
    LATEST_RUN_TRACE_PROJECT_RUN_ID_KEY,
    TRACE_PROJECT_KEY,
)
from openswe.users import User
from openswe.utils.json_types import (
    JsonObject,
    ThreadLike,
    as_json_object,
    as_thread_dict,
    thread_metadata,
)
from openswe.utils.langsmith import get_langsmith_trace_url
from openswe.utils.timing import phase
from openswe.utils.tracing import default_trace_project

logger = logging.getLogger(__name__)

DASHBOARD_SOURCE = "dashboard"
CLAUDE_CODE_SOURCE = "claude_code"
# Set on a thread the upload_session tool reserved until its transcript is posted.
SESSION_UPLOAD_PENDING_KEY = "session_upload_pending"
# Sources whose threads should surface in the Agents UI (besides "dashboard").
SURFACED_SOURCES: tuple[str, ...] = (
    "dashboard",
    "web",
    "github",
    "slack",
    "linear",
    "schedule",
    "api",
    CLAUDE_CODE_SOURCE,
)
# PR lifecycle states surfaced to the UI for a thread's associated pull request.
_PR_STATES: frozenset[str] = frozenset({"draft", "open", "merged", "closed"})
_SANDBOX_CREATING_SENTINEL = "__creating__"

_ThreadSortBy = Literal["created_at", "updated_at"]

SLACK_BOT_TRIGGER_KIND = "slack_bot"
"""``trigger_kind`` of a thread an allowlisted Slack bot started."""
TRIGGERING_BOT_KEY = "triggering_bot"
"""Metadata key holding the starting bot's ``{team_id}:{bot_id}`` allowlist key."""
BOT_THREAD_READ_ONLY = "This thread was started by a Slack bot. Reply in Slack to steer it."
MIRRORED_SESSION_READ_ONLY = "This historical Claude Code session is read-only."


def _now_ms() -> int:
    return int(datetime.now(UTC).timestamp() * 1000)


def _parse_repo(full_name: str | None) -> dict[str, str] | None:
    if not isinstance(full_name, str):
        return None
    parts = full_name.strip().split("/", 1)
    if len(parts) != 2:
        return None
    owner, name = parts[0].strip(), parts[1].strip()
    if not owner or not name:
        return None
    return {"owner": owner, "name": name}


def _thread_is_busy(thread: ThreadLike) -> bool:
    return thread.get("status") == "busy"


def _thread_id(thread: ThreadLike) -> str | None:
    thread_id = thread.get("thread_id") or thread.get("id")
    return thread_id if isinstance(thread_id, str) and thread_id else None


def _thread_metadata(thread: ThreadLike) -> JsonObject:
    return thread_metadata(thread)


def thread_source(metadata: Mapping[str, Any]) -> str:
    source = metadata.get("source")
    return source if isinstance(source, str) and source else DASHBOARD_SOURCE


def thread_is_owner(metadata: Mapping[str, Any], login: str | None) -> bool:
    owner = metadata.get("owner_login")
    return bool(
        isinstance(owner, str)
        and owner.strip()
        and login
        and owner.strip().lower() == login.strip().lower()
    )


def thread_is_private(metadata: Mapping[str, Any]) -> bool:
    return metadata.get("visibility", "public") != "public"


PLUGIN_CHAT_KEY = "plugin_chat"
"""Thread metadata naming the plugin install whose dock a thread chats in."""

APP_PREVIEW_KEY = "app_preview"
"""Thread metadata set once its agent previews an app it builds beside the thread."""


def chats_beside_plugin(metadata: Mapping[str, object]) -> bool:
    """Whether a plugin may be open beside the thread to answer its tools."""
    return bool(metadata.get(PLUGIN_CHAT_KEY) or metadata.get(APP_PREVIEW_KEY))


def thread_is_unlisted(metadata: Mapping[str, Any]) -> bool:
    """Threads that remain accessible directly but stay out of thread lists."""
    if (
        metadata.get("unlisted") is True
        or metadata.get("review_chat") is True
        or bool(metadata.get(PLUGIN_CHAT_KEY))
    ):
        return True
    slack_thread = SourceContext.from_metadata(metadata).slack_thread
    return slack_thread is not None and slack_thread.is_concierge


def thread_is_readable(
    metadata: Mapping[str, Any], login: str | None = None, email: str | None = None
) -> bool:
    """Private threads are visible to their immutable owner and to instance admins.

    A review chat is readable only by the user it belongs to, so its sidebar row
    can be pinned, archived and marked read.
    """
    if (review := ReviewSessionMetadata.parse(metadata)) is not None:
        return review.owned_by(login)
    if login and ThreadIdentity(login).user_id is not None:
        return thread_is_owner(metadata, login) or (
            not thread_is_private(metadata) and thread_source(metadata) == "slack"
        )
    return thread_source(metadata) in SURFACED_SOURCES and (
        not thread_is_private(metadata)
        or thread_is_owner(metadata, login)
        or (
            not login.startswith("user:") and is_admin(email, login=login)
            if login
            else is_admin(email)
        )
    )


def thread_is_promptable(metadata: Mapping[str, Any], login: str | None) -> bool:
    """Only the owner may prompt, approve, or open a shell into a private thread.

    Historical Claude Code sessions remain read-only.
    """
    if login and ThreadIdentity(login).user_id is not None:
        return thread_is_readable(metadata, login) and thread_source(metadata) != CLAUDE_CODE_SOURCE
    source = thread_source(metadata)
    return (
        source in SURFACED_SOURCES
        and source != CLAUDE_CODE_SOURCE
        and (not thread_is_private(metadata) or thread_is_owner(metadata, login))
    )


def thread_is_bot_triggered(metadata: Mapping[str, Any]) -> bool:
    return metadata.get("trigger_kind") == SLACK_BOT_TRIGGER_KIND


def assert_thread_readable(
    metadata: Mapping[str, Any], login: str | None = None, email: str | None = None
) -> None:
    if not thread_is_readable(metadata, login, email):
        raise HTTPException(404, "thread not found")


def _assert_thread_promptable(
    metadata: Mapping[str, Any], login: str | None, *, allow_bot: bool = False
) -> None:
    """Authorize dashboard mutations, optionally allowing bot-thread workflow decisions."""
    if thread_source(metadata) == CLAUDE_CODE_SOURCE and thread_is_readable(metadata, login):
        raise HTTPException(403, MIRRORED_SESSION_READ_ONLY)
    if not thread_is_promptable(metadata, login):
        raise HTTPException(404, "thread not found")
    if thread_is_bot_triggered(metadata) and not allow_bot:
        raise HTTPException(403, BOT_THREAD_READ_ONLY)
    if metadata.get("curator"):
        raise HTTPException(403, "The memory curator's thread is read-only.")


async def _assert_thread_postable(
    metadata: Mapping[str, Any], login: str, email: str | None = None
) -> None:
    _assert_thread_promptable(metadata, login)
    # A run here would start without the history the upload is about to seed.
    if metadata.get(SESSION_UPLOAD_PENDING_KEY) is True:
        raise HTTPException(409, "this thread is waiting for its session upload")
    if email is None and _is_automation_thread(metadata):
        email = await User.email_for_login(login)
    admin = ThreadIdentity(login).is_admin(email)
    if metadata.get("admin_thread") is True and not admin:
        raise HTTPException(403, "only admins can send messages in this thread")
    if _is_automation_thread(metadata) and not admin:
        from openswe.schedules.policy import AutomationPolicy

        policy = await AutomationPolicy.for_thread(metadata)
        actor = AutomationPolicy(await ThreadIdentity(login).user())
        if not policy.owned_by(actor):
            raise HTTPException(403, "only the creator or an admin can message this automation run")


async def assert_thread_postable(
    metadata: Mapping[str, object], login: str, email: str | None = None
) -> None:
    await _assert_thread_postable(metadata, login, email)


def _metadata_repo(metadata: Mapping[str, Any]) -> tuple[str, str, str]:
    owner = metadata.get("repo_owner")
    name = metadata.get("repo_name")
    if isinstance(owner, str) and isinstance(name, str) and owner and name:
        return owner, name, f"{owner}/{name}"
    repo = metadata.get("repo")
    if isinstance(repo, dict):
        o = repo.get("owner")
        n = repo.get("name")
        if isinstance(o, str) and isinstance(n, str) and o and n:
            return o, n, f"{o}/{n}"
    return "", "", ""


def repo_config_from_metadata(metadata: Mapping[str, Any]) -> dict[str, str]:
    owner, name, _ = _metadata_repo(metadata)
    if owner and name:
        return {"owner": owner, "name": name}
    return {}


def run_status_to_agent_status(thread_status: str | None, run_status: str | None) -> str:
    # "interrupted" wins over a still-``busy`` thread: cancellation is async, so a
    # just-cancelled thread reports busy for a moment and would otherwise look
    # like it is still running. Callers refresh the newest run's real status
    # first, so a follow-up run that superseded an interrupted one reads as
    # pending/running here.
    if run_status == "interrupted":
        return "interrupted"
    if thread_status == "busy" or run_status in {"pending", "running"}:
        return "running"
    if run_status in {"error", "failed", "timeout"}:
        return "error"
    if run_status == "success":
        return "finished"
    return "idle"


def _thread_run_id(metadata: Mapping[str, Any], latest_run_id: str | None) -> str | None:
    if latest_run_id:
        return latest_run_id
    run_id = metadata.get("latest_run_id")
    return run_id if isinstance(run_id, str) and run_id else None


def _is_thread_viewed(metadata: Mapping[str, Any], latest_run_id: str | None) -> bool:
    viewed_at = metadata.get("last_viewed_at_ms")
    viewed_run_id = metadata.get("last_viewed_run_id")
    run_id = _thread_run_id(metadata, latest_run_id)
    if run_id:
        return viewed_run_id == run_id
    return isinstance(viewed_at, (int, float))


def _is_thread_resolved(metadata: Mapping[str, Any]) -> bool:
    return metadata.get("resolved") is True


def thread_source_url(metadata: Mapping[str, Any]) -> str | None:
    slack_thread = SourceContext.from_metadata(metadata).slack_thread
    if slack_thread is None:
        return None
    return slack_thread.permalink.strip() or None


def thread_source_app_url(metadata: Mapping[str, Any]) -> str | None:
    slack_thread = SourceContext.from_metadata(metadata).slack_thread
    team_id = (slack_thread.team_id or SLACK_TEAM_ID).strip() if slack_thread else ""
    if (
        slack_thread is None
        or not team_id
        or not slack_thread.channel_id
        or not slack_thread.thread_ts
        or slack_thread.thread_ts == "0"
    ):
        return None
    return f"slack://channel?{urlencode({'team': team_id, 'id': slack_thread.channel_id, 'message': slack_thread.thread_ts})}"


def _metadata_string(metadata: Mapping[str, Any], key: str) -> str | None:
    value = metadata.get(key)
    return value.strip() if isinstance(value, str) and value.strip() else None


def metadata_title(metadata: Mapping[str, Any]) -> str:
    """The thread's sidebar title, naming reviewer threads that were never titled.

    A reviewer thread's PR identity lives in ``pr`` metadata, which
    ``set_reviewer_thread_metadata`` mirrors into ``title``; older threads
    predate that mirror and get ``Review: #nn <PR title>`` derived here.
    """
    raw_title = metadata.get("title")
    if isinstance(raw_title, str) and raw_title.strip():
        return raw_title
    if metadata.get("kind") == REVIEWER_THREAD_KIND:
        pr = metadata.get("pr")
        if isinstance(pr, Mapping) and (pr.get("number") is not None or pr.get("title")):
            return reviewer_thread_title(pr)
        return REVIEWER_UNTITLED
    return "Untitled agent"


def _is_automation_thread(metadata: Mapping[str, Any]) -> bool:
    return (
        _metadata_string(metadata, "thread_category") == "automation"
        or thread_source(metadata) == "schedule"
        or _metadata_string(metadata, "schedule_id") is not None
    )


def _triggering_bot(metadata: Mapping[str, Any]) -> dict[str, str] | None:
    key = _metadata_string(metadata, TRIGGERING_BOT_KEY)
    if not thread_is_bot_triggered(metadata) or key is None:
        return None
    slack_thread = SourceContext.from_metadata(metadata).slack_thread
    name = slack_thread.triggering_user_name if slack_thread else ""
    return {"key": key, "name": name or key.partition(":")[2]}


def _thread_classification(metadata: Mapping[str, Any]) -> tuple[str, str, str]:
    source = thread_source(metadata)
    origin = _metadata_string(metadata, "origin") or source
    trigger_kind = _metadata_string(metadata, "trigger_kind") or (
        "schedule_test"
        if metadata.get("schedule_test") is True
        else "schedule"
        if source == "schedule" or _metadata_string(metadata, "schedule_id")
        else "user"
    )
    category = _metadata_string(metadata, "thread_category")
    if not category:
        context = SourceContext.from_metadata(metadata)
        if _is_automation_thread(metadata):
            category = "automation"
        elif isinstance(metadata.get("pr_number"), int) or context.pr_number:
            category = "pull_request"
        elif context.github_issue or context.linear_issue:
            category = "issue"
        else:
            category = "interactive"
    return category, origin, trigger_kind


def _thread_timestamp_ms(thread: ThreadLike, field: _ThreadSortBy) -> int:
    metadata = _thread_metadata(thread)
    value = metadata.get(f"{field}_ms")
    if isinstance(value, (int, float)):
        return int(value)
    timestamp = thread.get(field)
    if isinstance(timestamp, str) and timestamp:
        try:
            parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        except ValueError:
            return 0
        return int(parsed.timestamp() * 1000)
    return 0


def thread_updated_ms(thread: ThreadLike) -> int:
    return _thread_timestamp_ms(thread, "updated_at")


def upsert_pull_request_record(records: object, record: dict[str, Any]) -> list[dict[str, Any]]:
    """``metadata["pull_requests"]`` with ``record`` replacing any entry for the same PR."""
    existing = records if isinstance(records, list) else []
    repo = record.get("repo_full_name")
    number = record.get("number")
    url = record.get("url")
    return [
        item
        for item in existing
        if isinstance(item, dict)
        and not (
            item.get("repo_full_name") == repo
            and item.get("number") == number
            or item.get("url") == url
        )
    ] + [record]


def _pull_request_summary(record: object, fallback_title: str) -> dict[str, Any] | None:
    if not isinstance(record, dict):
        return None
    repo_full_name = record.get("repo_full_name")
    number = record.get("number")
    url = record.get("url")
    if (
        not isinstance(repo_full_name, str)
        or repo_full_name.count("/") != 1
        or not isinstance(number, int)
        or isinstance(number, bool)
        or not isinstance(url, str)
    ):
        return None
    title = record.get("title")
    state = record.get("state")
    stats = record.get("diff_stats")
    stats = stats if isinstance(stats, dict) else {}
    return {
        "repoFullName": repo_full_name,
        "number": number,
        "title": title if isinstance(title, str) and title else fallback_title,
        "state": state if state in _PR_STATES else "open",
        "headRef": record.get("head_ref") if isinstance(record.get("head_ref"), str) else "",
        "baseRef": record.get("base_ref") if isinstance(record.get("base_ref"), str) else "main",
        "url": url,
        "author": record.get("author") if isinstance(record.get("author"), str) else None,
        "authorAvatarUrl": (
            record.get("author_avatar_url")
            if isinstance(record.get("author_avatar_url"), str)
            else None
        ),
        "createdAt": record.get("created_at")
        if isinstance(record.get("created_at"), str)
        else None,
        "diffStats": {
            key: max(0, value) if isinstance(value := stats.get(key), int) else 0
            for key in ("files", "additions", "deletions")
        },
    }


class ThreadSummary(dict[str, object]):
    @staticmethod
    def pull_requests_of(metadata: Mapping[str, Any], title: str) -> list[dict[str, Any]]:
        """The thread's pull requests as its summary lists them, the latest last."""
        raw_pull_requests = metadata.get("pull_requests")
        pull_request_records = raw_pull_requests if isinstance(raw_pull_requests, list) else []
        pull_requests = [
            parsed
            for record in pull_request_records
            if (parsed := _pull_request_summary(record, title)) is not None
        ]
        pr_number = metadata.get("pr_number")
        pr_url = metadata.get("pr_url")
        if not pull_requests and isinstance(pr_number, int) and isinstance(pr_url, str):
            full_name = _metadata_repo(metadata)[2]
            pr_ref = parse_github_pr_url(pr_url)
            legacy_repo = (
                full_name
                if full_name.count("/") == 1
                else f"{pr_ref.owner}/{pr_ref.repo}"
                if pr_ref
                else "unknown/unknown"
            )
            legacy_record = {
                "repo_full_name": legacy_repo,
                "number": pr_number,
                "url": pr_url,
                "title": metadata.get("pr_title"),
                "state": metadata.get("pr_state"),
                "head_ref": metadata.get("branch_name"),
                "base_ref": metadata.get("base_branch"),
                "diff_stats": as_json_object(metadata.get("diff_stats")),
            }
            legacy_pr = _pull_request_summary(legacy_record, title)
            if legacy_pr:
                pull_requests.append(legacy_pr)
        return pull_requests

    @classmethod
    async def stored_diff_stats(
        cls, threads: Sequence[ThreadLike]
    ) -> dict[tuple[str, int], DiffStats]:
        """Stored line counts of the threads' pull requests in one read, keyed as
        :meth:`PullRequest.diff_stats_for` keys them; empty when the read fails."""
        return (
            await cls._read_diff_stats(
                [
                    (pr["repoFullName"], pr["number"])
                    for thread in threads
                    for pr in cls.pull_requests_of(thread_metadata(thread), "")
                ]
            )
            or {}
        )

    @staticmethod
    async def _read_diff_stats(
        prs: Sequence[tuple[str, int]],
    ) -> dict[tuple[str, int], DiffStats] | None:
        try:
            return await PullRequest.diff_stats_for(prs)
        except Exception:
            logger.warning("Failed to load stored pull request diff stats", exc_info=True)
            return None

    @classmethod
    async def apply_stored_diff_stats(
        cls,
        summaries: Sequence[dict[str, object]],
        stored: Mapping[tuple[str, int], DiffStats] | None = None,
    ) -> None:
        """Replace the summaries' PR line counts with ``stored`` ones, read here in one
        read unless given."""
        pull_requests: list[tuple[dict[str, object], str, int]] = []
        for summary in summaries:
            records = summary.get("pullRequests")
            if not isinstance(records, list):
                continue
            for record in records:
                if not isinstance(record, dict):
                    continue
                pr = cast(dict[str, object], record)
                repo, number = pr.get("repoFullName"), pr.get("number")
                if isinstance(repo, str) and isinstance(number, int):
                    pull_requests.append((pr, repo, number))
        if not pull_requests:
            return
        from openswe import baby_sit

        refs = [(repo, number) for _, repo, number in pull_requests]
        if stored is None:
            stored = await cls._read_diff_stats(refs)
        try:
            watches = await baby_sit.WATCHES.summaries_for(refs)
        except Exception:
            logger.warning("Failed to load pull request auto-fix summaries", exc_info=True)
            watches = {}
        for pr, repo, number in pull_requests:
            key = (repo.lower(), number)
            if stored is not None:
                pr["diffStats"] = stored.get(key, pr.get("diffStats"))
            watch = watches.get(key)
            pr["autoFix"] = bool(watch and watch.active)
        for summary in summaries:
            records = summary.get("pullRequests")
            if isinstance(records, list) and records and isinstance(records[-1], dict):
                summary["diffStats"] = records[-1].get("diffStats")
                summary["autoFix"] = any(
                    isinstance(r, dict) and r.get("autoFix") is True for r in records
                )

    @staticmethod
    def redact_private(summary: Mapping[str, Any]) -> dict[str, Any]:
        """Strip another person's private thread down to what admin operations need."""
        return {
            "id": summary.get("id"),
            "title": "Private thread",
            "repo": "",
            "repoFullName": "",
            "branch": "",
            "model": "",
            "effort": None,
            "modelSelection": None,
            "adminThread": False,
            "concierge": False,
            "visibility": "private",
            "privateRedacted": True,
            "subagents": [],
            "ownerLogin": None,
            "ownerId": None,
            "continuedFromThreadId": None,
            "projectId": None,
            "planStatus": None,
            "source": None,
            "origin": None,
            "threadCategory": None,
            "triggerKind": None,
            "triggeringBot": None,
            "automationCanPost": None,
            "automationId": None,
            "automationName": None,
            "automationActionPosted": False,
            "status": summary.get("status"),
            "pendingWorkflowApproval": False,
            "latestRunId": summary.get("latestRunId"),
            "latestRunStartedAt": summary.get("latestRunStartedAt"),
            "unreadResponseId": None,
            "viewed": bool(summary.get("viewed", True)),
            "viewedAt": None,
            "resolved": bool(summary.get("resolved", False)),
            "resolvedAt": None,
            "createdAt": summary.get("createdAt"),
            "updatedAt": summary.get("updatedAt"),
            "traceUrl": None,
            "costUsd": None,
            "runCosts": {},
            "runCostEstimates": {},
            "finalMessage": None,
            "sourceUrl": None,
            "sourceAppUrl": None,
            "sandboxId": None,
            "browser": None,
            "messages": [],
        }

    @classmethod
    def redact_other_private(
        cls, summary: Mapping[str, Any], viewer_login: str | None
    ) -> dict[str, Any]:
        """Redact another person's private thread summary, keeping the viewer's own intact."""
        if summary.get("visibility") == "private" and not thread_is_owner(
            {"owner_login": summary.get("ownerLogin")}, viewer_login
        ):
            return cls.redact_private(summary)
        item = dict(summary)
        workers = item.get("taskWorkers")
        if isinstance(workers, list):
            item["taskWorkers"] = [
                cls.redact_other_private(worker, viewer_login)
                if isinstance(worker, Mapping)
                else worker
                for worker in workers
            ]
        return item


def _run_costs(metadata: Mapping[str, Any], prefix: str = RUN_COST_KEY_PREFIX) -> dict[str, float]:
    return {
        key.removeprefix(prefix): cost
        for key, value in metadata.items()
        if key.startswith(prefix) and (cost := read_run_cost(value)) is not None
    }


@dataclass(frozen=True)
class ThreadReadPosition:
    metadata: Mapping[str, object]
    saved: JsonObject | None
    viewer_login: str | None
    run_id: str | None

    @property
    def review(self) -> bool:
        return (
            self.metadata.get("source") == "review_chat"
            or self.metadata.get("kind") == REVIEWER_THREAD_KIND
        )

    @property
    def markers(self) -> Mapping[str, object]:
        session = ReviewSessionMetadata.parse(self.metadata)
        if thread_is_owner(self.metadata, self.viewer_login) or (
            session and session.owned_by(self.viewer_login)
        ):
            return {**self.metadata, **(self.saved or {})}
        return self.saved or {}

    @property
    def response_id(self) -> str | None:
        if self.review:
            return f"review:{self.run_id or ''}:{self.metadata.get('walkthrough_ready_at_ms', '')}"
        return THREAD_READ_STATES.response_id(self.saved or {})

    @property
    def viewed_at(self) -> int | float | None:
        value = self.markers.get("last_viewed_at_ms")
        return value if isinstance(value, (int, float)) else None

    @property
    def viewed(self) -> bool:
        if not self.review:
            return (
                THREAD_READ_STATES.viewed(self.saved or {})
                and self.markers.get("viewed") is not False
            )
        session = ReviewSessionMetadata.parse(self.metadata)
        unseen = (
            session is not None
            and session.model_copy(update={"last_viewed_at_ms": self.viewed_at}).unseen_walkthrough
        )
        return (
            self.markers.get("viewed") is not False
            and _is_thread_viewed(self.markers, self.run_id)
            and not unseen
        )


async def _thread_summary(
    thread: ThreadLike,
    *,
    latest_run_status: str | None = None,
    latest_run_id: str | None = None,
    latest_run_started_at: int | None = None,
    viewer_login: str | None = None,
    read_states: Mapping[str, JsonObject] | None = None,
    owner_ids: Mapping[str, str] | None = None,
    include_automation_capability: bool = True,
    stored_diff_stats: bool = True,
    trace_project: str | None = None,
    trace_link_timeout: float | None = None,
) -> dict[str, Any]:
    """The thread's dashboard summary; ``stored_diff_stats=False`` leaves stored PR line counts to the caller."""
    metadata = thread_metadata(thread)
    workflow_review = WorkflowReview(WorkflowReview.parse(metadata))
    owner, name, full_name = _metadata_repo(metadata)
    created_at = metadata.get("created_at_ms")
    if not isinstance(created_at, (int, float)):
        created_at = _thread_timestamp_ms(thread, "created_at")
    updated_at = metadata.get("updated_at_ms")
    if not isinstance(updated_at, (int, float)):
        updated_at = _thread_timestamp_ms(thread, "updated_at")
    raw_title = metadata.get("title")
    title: str = (
        raw_title if isinstance(raw_title, str) and raw_title.strip() else metadata_title(metadata)
    )
    model = metadata.get("model") if isinstance(metadata.get("model"), str) else "Default"
    effort = metadata.get("effort") if isinstance(metadata.get("effort"), str) else None
    thread_status = thread.get("status") if isinstance(thread.get("status"), str) else "idle"
    metadata_run_status = metadata.get("latest_run_status")
    run_status = latest_run_status or (
        metadata_run_status if isinstance(metadata_run_status, str) else None
    )
    status = run_status_to_agent_status(thread_status, run_status)

    thread_category, origin, trigger_kind = _thread_classification(metadata)
    review = ReviewSessionMetadata.parse(metadata)

    thread_id = thread.get("thread_id") or thread.get("id")
    saved = None
    if viewer_login and isinstance(thread_id, str):
        saved = (
            read_states.get(thread_id)
            if read_states is not None
            else await THREAD_READ_STATES.saved(viewer_login, thread_id)
        )
    read_position = ThreadReadPosition(
        metadata, saved, viewer_login, _thread_run_id(metadata, latest_run_id)
    )
    viewed_at = read_position.viewed_at
    effective_run_id = _thread_run_id(metadata, latest_run_id)
    run_live = thread_status == "busy" or run_status in {"pending", "running"}
    resolved_trace_project = trace_project
    if (
        resolved_trace_project is None
        and not run_live
        and effective_run_id is not None
        and metadata.get(LATEST_RUN_TRACE_PROJECT_RUN_ID_KEY) == effective_run_id
        and isinstance(stored_project := metadata.get(LATEST_RUN_TRACE_PROJECT_KEY), str)
    ):
        resolved_trace_project = stored_project or default_trace_project()
    trace_url = None
    if isinstance(thread_id, str):
        try:
            async with asyncio.timeout(trace_link_timeout):
                trace_url = await get_langsmith_trace_url(thread_id, resolved_trace_project)
        except TimeoutError:
            logger.debug("Timed out resolving the trace link for thread %s", thread_id)

    browser = ThreadBrowser.of(metadata)
    raw_sandbox_id = metadata.get("sandbox_id")
    sandbox_id = (
        raw_sandbox_id
        if isinstance(raw_sandbox_id, str)
        and raw_sandbox_id
        and raw_sandbox_id != _SANDBOX_CREATING_SENTINEL
        else None
    )

    owner_id = None
    if metadata.get("owner_type") != "system":
        owner_id = _metadata_string(metadata, "owner_user_id")
        if owner_id is None and (owner_login := _metadata_string(metadata, "owner_login")):
            identity = ThreadIdentity(owner_login)
            if identity.user_id is not None:
                owner_id = str(identity.user_id)
            elif owner_ids is not None:
                owner_id = owner_ids.get(owner_login.lower())
            elif owner_user := await identity.user():
                owner_id = str(owner_user.id)
    automation_can_post = None
    if include_automation_capability:
        automation_can_post = False
        if _is_automation_thread(metadata) and viewer_login:
            try:
                await _assert_thread_postable(metadata, viewer_login)
                automation_can_post = True
            except HTTPException:
                logger.debug("Automation composer is read-only", extra={"thread_id": thread_id})
    run_started_at = (
        latest_run_started_at
        if latest_run_started_at is not None
        else metadata.get("latest_run_started_at_ms")
    )
    run_costs = _run_costs(metadata)
    summary = ThreadSummary()
    summary |= {
        "id": thread_id,
        "title": title,
        "repo": name,
        "repoFullName": full_name,
        "branch": metadata.get("branch_name") or metadata.get("base_branch") or "main",
        "model": model,
        "effort": effort,
        "modelSelection": (
            "auto"
            if metadata.get("model_route") in {"fast", "balanced", "performance"}
            else (
                metadata.get("model_selection")
                if metadata.get("model_selection") in {"auto", "explicit"}
                # Slack threads recorded no selection before they recorded Auto.
                else "auto"
                if SourceContext.from_metadata(metadata).slack_thread
                else None
            )
        ),
        "adminThread": metadata.get("admin_thread") is True,
        "concierge": bool(
            (slack_thread := SourceContext.from_metadata(metadata).slack_thread)
            and slack_thread.is_concierge
        ),
        "visibility": metadata.get("visibility", "public"),
        "subagents": ThreadSubagents.listed(metadata),
        "ownerLogin": metadata.get("owner_login"),
        "ownerId": owner_id,
        "continuedFromThreadId": metadata.get("continued_from_thread_id"),
        "projectId": _metadata_string(metadata, "project_id"),
        "planStatus": metadata.get("plan_status"),
        "source": thread_source(metadata),
        "origin": origin,
        "threadCategory": thread_category,
        "triggerKind": trigger_kind,
        "triggeringBot": _triggering_bot(metadata),
        "automationCanPost": automation_can_post,
        "automationId": _metadata_string(metadata, "schedule_id"),
        "automationName": _metadata_string(metadata, "schedule_name"),
        "automationActionPosted": (
            thread_category == "automation"
            and _metadata_string(metadata, "automation_action_posted_at") is not None
        ),
        "status": status,
        "pendingWorkflowApproval": workflow_review.pending,
        "latestRunId": _thread_run_id(metadata, latest_run_id),
        "latestRunStartedAt": (
            int(run_started_at) if isinstance(run_started_at, (int, float)) else None
        ),
        "unreadResponseId": read_position.response_id,
        "viewed": read_position.viewed,
        "viewedAt": int(viewed_at) if isinstance(viewed_at, (int, float)) else None,
        "resolved": _is_thread_resolved(metadata),
        "resolvedAt": (
            int(metadata["resolved_at_ms"])
            if isinstance(metadata.get("resolved_at_ms"), (int, float))
            else None
        ),
        "createdAt": int(created_at) if isinstance(created_at, (int, float)) else _now_ms(),
        "updatedAt": int(updated_at) if isinstance(updated_at, (int, float)) else _now_ms(),
        "traceUrl": trace_url,
        "costUsd": sum(run_costs.values()) if run_costs else None,
        "runCosts": run_costs,
        "runCostEstimates": _run_costs(metadata, RUN_COST_ESTIMATE_KEY_PREFIX),
        # The last reply, as its latest settled run left it.
        "finalMessage": _metadata_string(metadata, FINAL_MESSAGE_KEY),
        "sourceUrl": thread_source_url(metadata),
        "sourceAppUrl": thread_source_app_url(metadata),
        "sandboxId": sandbox_id,
        # What the thread's Browser panel offers: its browser to watch, or to open.
        "browser": None if browser is None else browser.state,
    }
    if metadata.get(USER_REQUESTED_WORKER_KEY) is True:
        summary["userRequestedWorker"] = True
    if thread_is_unlisted(metadata):
        summary["unlisted"] = True
    pull_requests = ThreadSummary.pull_requests_of(metadata, title)
    if pull_requests:
        latest_pr = pull_requests[-1]
        summary["pullRequests"] = pull_requests
        summary["pr"] = {
            key: latest_pr[key] for key in ("number", "title", "state", "headRef", "baseRef", "url")
        }
        summary["diffStats"] = latest_pr["diffStats"]
    if review is not None:
        summary["reviewPage"] = {
            "owner": review.repo_owner,
            "repo": review.repo_name,
            "number": review.pr_number,
        }
        if review.walkthrough_state == "building":
            summary["status"] = "running"
        elif status != "running" and review.walkthrough_state == "failed":
            summary["status"] = "error"
        elif status == "idle" and review.walkthrough_state == "ready":
            summary["status"] = "finished"
    # The transcript hydrates client-side from the SDK (`GET …/state` →
    # `stream.messages`); the summary only carries metadata.
    summary["messages"] = []
    if stored_diff_stats:
        await ThreadSummary.apply_stored_diff_stats([summary])
    return summary


async def _refresh_latest_run_metadata(
    client: Any,
    thread: ThreadLike,
    *,
    timings: dict[str, float] | None = None,
    return_minimal: bool = False,
    runs_timeout: float | None = None,
) -> tuple[ThreadLike, str | None, str | None, str | None, int | None]:
    """The thread with its latest run recorded in its metadata, and that run's status, id,
    trace project, and start time (ms), all from one read of the thread's runtime.

    The trace project is ``None`` only when that read failed: a thread with no run yet
    traces into the default project.
    """
    record = timings if timings is not None else {}
    thread_id = thread.get("thread_id") or thread.get("id")
    if not isinstance(thread_id, str) or not thread_id:
        return thread, None, None, None, None
    metadata = thread_metadata(thread)
    runtime: Runtime = "mda" if metadata.get(RUNTIME_METADATA_KEY) == MDA_RUNTIME else "local"
    with phase(record, "runs_list"):
        try:
            async with asyncio.timeout(runs_timeout):
                run = await RUNTIMES.runs_on(runtime, metadata).latest_run(thread_id)
        except Exception:  # noqa: BLE001
            logger.debug("Could not fetch latest run for thread %s", thread_id, exc_info=True)
            return thread, None, None, None, None
    trace_project = THREADS.trace_project_of(run)
    if run is None:
        return thread, None, None, trace_project, None
    run_started_at_ms = int(run.created_at.timestamp() * 1000)
    metadata_update: dict[str, Any] = {}
    if run.status != metadata.get("latest_run_status"):
        metadata_update["latest_run_status"] = run.status
    if run.run_id != metadata.get("latest_run_id"):
        metadata_update["latest_run_id"] = run.run_id
        metadata_update["latest_run_started_at_ms"] = run_started_at_ms
    if not run.active and metadata.get(LATEST_RUN_TRACE_PROJECT_RUN_ID_KEY) != run.run_id:
        # A settled thread's summary reads its trace project from here, not its runtime.
        raw_project = run.metadata.get(TRACE_PROJECT_KEY)
        metadata_update[LATEST_RUN_TRACE_PROJECT_KEY] = (
            raw_project if isinstance(raw_project, str) else ""
        )
        metadata_update[LATEST_RUN_TRACE_PROJECT_RUN_ID_KEY] = run.run_id
    if metadata_update:
        with phase(record, "thread_update"):
            try:
                await client.threads.update(
                    thread_id=thread_id,
                    metadata=metadata_update,
                    **({"return_minimal": True} if return_minimal else {}),
                )
            except Exception:  # noqa: BLE001
                logger.debug(
                    "Could not persist latest run metadata for %s", thread_id, exc_info=True
                )
            else:
                thread = {**as_thread_dict(thread), "metadata": {**metadata, **metadata_update}}
    return thread, run.status, run.run_id, trace_project, run_started_at_ms
