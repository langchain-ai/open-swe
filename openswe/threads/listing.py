"""Searching, filtering and paging the thread list behind the Agents UI."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Self

from fastapi import HTTPException
from langgraph_sdk.client import LangGraphClient
from langgraph_sdk.errors import NotFoundError
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from openswe.database import postgres
from openswe.github.pull_requests import DiffStats
from openswe.projects.store import NO_PROJECTS, PROJECT_ID_KEY, PROJECTS, ProjectFiling
from openswe.review.session import ReviewSessionMetadata
from openswe.slack.client import parse_github_pr_url, parse_slack_thread_url
from openswe.slack.records import lookup_slack_link_thread_id
from openswe.slack.routed_work import RoutedWork
from openswe.source_context import SourceContext
from openswe.tasks.schemas import USER_REQUESTED_WORKER_KEY
from openswe.tasks.store import SidebarTaskMembership, sidebar_memberships
from openswe.threads import index
from openswe.threads.identity import ThreadIdentity
from openswe.threads.pins import list_thread_pin_ids, pin_thread, unpin_thread
from openswe.threads.read_state import THREAD_READ_STATES
from openswe.threads.store import THREADS
from openswe.threads.summary import (
    DASHBOARD_SOURCE,
    SLACK_BOT_TRIGGER_KIND,
    SURFACED_SOURCES,
    TRIGGERING_BOT_KEY,
    ThreadSummary,
    _is_automation_thread,
    _is_thread_resolved,
    _metadata_repo,
    _metadata_string,
    _refresh_latest_run_metadata,
    _thread_id,
    _thread_metadata,
    _thread_summary,
    _thread_timestamp_ms,
    _ThreadSortBy,
    assert_thread_readable,
    metadata_title,
    thread_is_bot_triggered,
    thread_is_owner,
    thread_is_private,
    thread_is_readable,
    thread_is_unlisted,
    thread_source,
    thread_updated_ms,
)
from openswe.users import User
from openswe.users.records import UserRecords
from openswe.utils.json_types import JsonObject, ThreadLike, as_thread_dict
from openswe.utils.search import FuzzySearch
from openswe.utils.thread_ops import langgraph_client
from openswe.walkthrough.record import Walkthrough

_THREADS_SEARCH_PAGE = 50
_THREADS_PAGE_SCAN_CAP = 5000
_THREAD_LIST_SELECT: list[index.SelectField] = [
    "thread_id",
    "status",
    "metadata",
    "created_at",
    "updated_at",
]
_PINNED_THREADS_BATCH_SIZE = 1000
_RUN_REFRESH_CONCURRENCY = 8
# A list waits on every row's refresh, so one slow runtime read must not hold the page.
_RUN_REFRESH_TIMEOUT_SECONDS = 2.0
_RUNNING_METADATA_STATUSES = {"pending", "running"}

DashboardThreadScope = Literal["all", "interactive", "automation", "bot"]

logger = logging.getLogger(__name__)


class SidebarOrderScope(BaseModel):
    project: str | None = None
    repo: str | None = None
    ownerless: bool = False

    @property
    def key(self) -> str:
        if self.project and self.project != "none":
            return f"project:{self.project}"
        if self.repo:
            return f"repo:{self.repo.lower()}"
        return "ownerless" if self.ownerless or self.project == "none" else "all"


class SidebarThreadOrderBody(SidebarOrderScope):
    project: str | None = Field(default=None, min_length=1, max_length=64)
    repo: str | None = Field(default=None, min_length=1, max_length=200)
    thread_ids: list[str] = Field(max_length=1000)

    @model_validator(mode="after")
    def validate_scope(self) -> SidebarThreadOrderBody:
        if (
            self.key == "all"
            or (self.project and self.repo)
            or (self.ownerless and (self.repo or self.project not in (None, "none")))
        ):
            raise ValueError("Choose one project, repository, or no-project folder")
        return self


class SidebarThreadOrder(BaseModel):
    thread_ids: list[str] = Field(default_factory=list)
    saved_at_ms: int | None = None

    def rank(self, thread_id: str, created_at_ms: int) -> int:
        if thread_id in self.thread_ids:
            return self.thread_ids.index(thread_id)
        if self.saved_at_ms is not None and created_at_ms > self.saved_at_ms:
            return -1
        return len(self.thread_ids)


class SidebarOrders:
    def __init__(self) -> None:
        self.records = UserRecords("thread_order")

    async def saved(self, login: str, scope: SidebarOrderScope) -> SidebarThreadOrder:
        if scope.key == "all":
            return SidebarThreadOrder()
        record = await self.records.get(login, key=scope.key)
        return SidebarThreadOrder.model_validate(record or {})

    async def ids(self, login: str, scope: SidebarOrderScope) -> list[str]:
        return (await self.saved(login, scope)).thread_ids

    async def reorder(
        self, login: str, body: SidebarThreadOrderBody, *, email: str | None = None
    ) -> None:
        selected = set(body.thread_ids)
        if len(selected) != len(body.thread_ids):
            raise ValueError("thread_ids must not contain duplicates")
        filing = await PROJECTS.filing_for(login)
        project = None if body.project == "none" else body.project
        if project is not None and project not in filing.projects:
            raise ValueError("Project not found")
        searches = await _participant_search_filters(login, email=email)
        if project:
            searches = [*searches, {PROJECT_ID_KEY: project}]
        previous = await self.ids(login, body)
        candidates = await _collect_thread_candidates(
            None,
            searches,
            viewer_login=login,
            viewer_email=email,
            project=project,
            repo=body.repo,
            ownerless=body.ownerless or body.project == "none",
            filing=filing,
            target_per_search=1,
            order_ids=list(dict.fromkeys([*body.thread_ids, *previous])),
        )
        eligible = await self.visible_ids(login, candidates, email=email)
        if not selected.issubset(eligible):
            raise ValueError("Only readable threads in this folder can be reordered")
        retained = [
            thread_id
            for thread_id in previous
            if thread_id not in selected and thread_id in eligible
        ]
        await self.records.put(
            login,
            {
                "thread_ids": [*body.thread_ids, *retained],
                "saved_at_ms": int(datetime.now(UTC).timestamp() * 1000),
            },
            key=body.key,
        )

    async def visible_ids(
        self, login: str, candidates: list[ThreadLike], *, email: str | None
    ) -> set[str]:
        eligible = {str(_thread_id(thread)) for thread in candidates}
        memberships = await sidebar_memberships(list(eligible))
        parents = {
            membership.coordinator_thread_id
            for membership in memberships.values()
            if membership.role == "worker"
        }
        if parents:
            for parent in await THREADS.search(
                index.ThreadSearch(runtime="mda", ids=list(parents), limit=len(parents))
            ):
                if thread_is_readable(parent.metadata, login, email) and not thread_is_unlisted(
                    parent.metadata
                ):
                    eligible.add(parent.thread_id)
        return eligible


SIDEBAR_ORDERS = SidebarOrders()


class _ScoutRunStatus(BaseModel):
    status: str = ""


async def _participant_search_filters(
    login: str, *, email: str | None = None, include_all: bool = False
) -> list[dict[str, Any]]:
    if include_all:
        return [{}]
    return await ThreadIdentity(login).participant_search_filters(email)


def _search_metadata_filter(
    search_filter: dict[str, Any],
    *,
    resolved: bool | None = None,
    source: str | None = None,
    automation_id: str | None = None,
    bot: str | None = None,
    admin_threads: bool | None = None,
) -> dict[str, Any]:
    metadata = dict(search_filter)
    if resolved is True:
        metadata["resolved"] = True
    if source and source != DASHBOARD_SOURCE:
        metadata["source"] = source
    if automation_id:
        metadata["schedule_id"] = automation_id
    if bot:
        metadata[TRIGGERING_BOT_KEY] = bot
    if admin_threads is True:
        metadata["admin_thread"] = True
    return metadata


async def _search_threads_batch(
    metadata: JsonObject,
    *,
    limit: int,
    offset: int,
    sort_by: _ThreadSortBy = "updated_at",
    text: str | None = None,
    status: index.ThreadStatus | None = None,
    conn: AsyncConnection | None = None,
) -> list[ThreadLike]:
    """A page of threads, best ``text`` matches first when there is one.

    The thread index narrows to and ranks ``text`` matches in SQL; callers still
    match each thread exactly with :func:`_metadata_matches_filters`.
    """
    return [
        thread.as_langgraph()
        for thread in await THREADS.search(
            index.ThreadSearch(
                runtime="mda",
                metadata=metadata,
                limit=limit,
                offset=offset,
                sort_by=sort_by,
                activity_order=sort_by == "updated_at",
                text=text,
                status=status,
            ),
            conn=conn,
        )
    ]


def _search_rank(thread: ThreadLike) -> float:
    rank = thread.get("search_rank")
    return float(rank) if isinstance(rank, (int, float)) else 0.0


def _search_matches(values: Sequence[object], query: str) -> bool:
    if expected := parse_github_pr_url(query):
        return any(
            actual is not None
            and actual.owner.lower() == expected.owner.lower()
            and actual.repo.lower() == expected.repo.lower()
            and actual.number == expected.number
            for value in values
            if isinstance(value, str)
            for actual in [parse_github_pr_url(value)]
        )
    search = FuzzySearch(query)
    return any(isinstance(value, (str, int)) and search.matches(str(value)) for value in values)


def _metadata_matches_filters(
    metadata: Mapping[str, Any],
    *,
    resolved: bool | None,
    source: str | None,
    query: str | None,
    scope: DashboardThreadScope = "all",
    automation_id: str | None = None,
    bot: str | None = None,
    repo: str | None = None,
    ownerless: bool = False,
    admin_threads: bool | None = None,
    owner: str | None = None,
    viewer_login: str | None = None,
    redact_other_private: bool = False,
    exclude_sources: Collection[str] = (),
    project: str | None = None,
    filing: ProjectFiling = NO_PROJECTS,
) -> bool:
    """Metadata-only filters that don't require fetching the latest run.

    A thread filed in one of the viewer's projects (``filing``) shows in that
    project's folder rather than in its repository's or among those with none.
    """
    if thread_is_unlisted(metadata):
        return False
    if owner and not thread_is_owner(metadata, owner):
        return False
    if (
        redact_other_private
        and thread_is_private(metadata)
        and not thread_is_owner(metadata, viewer_login)
        and any(
            (
                query,
                repo,
                ownerless,
                source,
                exclude_sources,
                project is not None,
                automation_id,
                bot,
                scope != "all",
                admin_threads is not None,
            )
        )
    ):
        return False
    thread_repo = _metadata_repo(metadata)[2]
    filed = filing.project_for(metadata, thread_repo)
    if project is not None and filed != project:
        return False
    if (repo or ownerless) and filed is not None:
        return False
    if repo and thread_repo.lower() != repo.lower():
        return False
    if ownerless and thread_repo:
        return False
    if admin_threads is not None and (metadata.get("admin_thread") is True) is not admin_threads:
        return False
    is_automation = _is_automation_thread(metadata)
    if scope == "interactive" and is_automation:
        return False
    if scope == "automation" and not is_automation:
        return False
    if automation_id and _metadata_string(metadata, "schedule_id") != automation_id:
        return False
    if scope == "bot" and not thread_is_bot_triggered(metadata):
        return False
    if bot and _metadata_string(metadata, TRIGGERING_BOT_KEY) != bot:
        return False
    if resolved is not None and _is_thread_resolved(metadata) is not resolved:
        return False
    if source and thread_source(metadata) != source:
        return False
    if thread_source(metadata) in exclude_sources:
        return False
    if query:
        pull_requests = metadata.get("pull_requests")
        pull_requests = pull_requests if isinstance(pull_requests, list) else []
        if not _search_matches(
            [
                metadata_title(metadata),
                *_metadata_repo(metadata),
                metadata.get("branch_name"),
                metadata.get("base_branch"),
                metadata.get("pr_url"),
                metadata.get("pr_number"),
                *(
                    value
                    for record in pull_requests
                    if isinstance(record, dict)
                    for value in record.values()
                ),
            ],
            query,
        ):
            return False
    return True


def _summary_matches_filters(
    summary: dict[str, Any],
    *,
    resolved: bool | None,
    viewed: bool | None,
    source: str | None,
    status: str | None,
    query: str | None,
) -> bool:
    if resolved is not None and bool(summary.get("resolved")) is not resolved:
        return False
    if viewed is not None and bool(summary.get("viewed")) is not viewed:
        return False
    if source and summary.get("source") != source:
        return False
    if status and summary.get("status") != status:
        return False
    if query:
        pull_requests = summary.get("pullRequests")
        pull_requests = pull_requests if isinstance(pull_requests, list) else []
        pr = summary.get("pr")
        if not _search_matches(
            [
                summary.get("title"),
                summary.get("repo"),
                summary.get("repoFullName"),
                summary.get("branch"),
                *(pr.values() if isinstance(pr, dict) else ()),
                *(
                    value
                    for record in pull_requests
                    if isinstance(record, dict)
                    for value in record.values()
                ),
            ],
            query,
        ):
            return False
    return True


def _should_refresh_latest_run(thread: ThreadLike) -> bool:
    metadata = _thread_metadata(thread)
    metadata_status = metadata.get("latest_run_status")
    thread_status = thread.get("status")
    return (
        thread_status == "busy"
        or metadata_status in _RUNNING_METADATA_STATUSES
        or not isinstance(metadata_status, str)
    )


async def settle_review_walkthrough(client: Any, thread: ThreadLike) -> ThreadLike:
    """Record a review's walkthrough as ready or failed once its scout has stopped."""
    metadata = _thread_metadata(thread)
    review = ReviewSessionMetadata.parse(metadata)
    thread_id = _thread_id(thread)
    if review is None or review.walkthrough_state != "building" or not thread_id:
        return thread
    try:
        runs = await client.runs.list(
            await index.current_thread_id(review.scout_thread_id), limit=1
        )
    except NotFoundError:
        runs = []
    except Exception:
        logger.warning(
            "Could not read the review scout's runs", exc_info=True, extra={"thread_id": thread_id}
        )
        return thread
    if runs and _ScoutRunStatus.model_validate(runs[0]).status in _RUNNING_METADATA_STATUSES:
        return thread
    requested_at = datetime.fromtimestamp((review.walkthrough_requested_at_ms or 0) / 1000, UTC)
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    try:
        ready = await Walkthrough.generated_since(
            review.repo_owner, review.repo_name, review.pr_number, requested_at
        )
        update: dict[str, Any] = {
            "walkthrough_state": "ready" if ready else "failed",
            "walkthrough_ready_at_ms": now_ms if ready else None,
            "updated_at_ms": now_ms,
        }
        await client.threads.update(thread_id=thread_id, metadata=update)
    except Exception:
        logger.warning(
            "Could not record the review walkthrough's outcome",
            exc_info=True,
            extra={"thread_id": thread_id},
        )
        return thread
    return {**as_thread_dict(thread), "metadata": {**metadata, **update}}


async def _summarize_thread(
    client: Any,
    thread: ThreadLike,
    *,
    viewer_login: str | None = None,
    read_states: Mapping[str, JsonObject] | None = None,
    owner_ids: Mapping[str, str] | None = None,
    refresh_active_run: bool = True,
    minimal_run_update: bool = False,
    stored_diff_stats: bool = True,
) -> dict[str, Any]:
    thread = await settle_review_walkthrough(client, thread)
    latest_run_status = latest_run_id = latest_run_trace_project = latest_run_started_at = None
    if refresh_active_run and _should_refresh_latest_run(thread):
        (
            thread,
            latest_run_status,
            latest_run_id,
            latest_run_trace_project,
            latest_run_started_at,
        ) = await _refresh_latest_run_metadata(
            client,
            thread,
            return_minimal=minimal_run_update,
            runs_timeout=_RUN_REFRESH_TIMEOUT_SECONDS,
        )
    return await _thread_summary(
        thread,
        latest_run_status=latest_run_status,
        latest_run_id=latest_run_id,
        latest_run_started_at=latest_run_started_at,
        viewer_login=viewer_login,
        read_states=read_states,
        owner_ids=owner_ids,
        include_automation_capability=False,
        stored_diff_stats=stored_diff_stats,
        trace_project=latest_run_trace_project,
        trace_link_timeout=_RUN_REFRESH_TIMEOUT_SECONDS,
    )


@dataclass(frozen=True)
class _SummaryReads:
    """What summarizing threads reads from PostgreSQL, read up front for all of them."""

    read_states: Mapping[str, JsonObject]
    owner_ids: Mapping[str, str]
    diff_stats: Mapping[tuple[str, int], DiffStats]

    @classmethod
    async def load(cls, threads: Sequence[ThreadLike], viewer_login: str | None) -> Self:
        """The viewer's read states and the owners' ids in one transaction, alongside the
        pull requests' stored line counts."""
        owner_logins = {
            login.lower()
            for thread in threads
            if (metadata := _thread_metadata(thread)).get("owner_type") != "system"
            and _metadata_string(metadata, "owner_user_id") is None
            and (login := _metadata_string(metadata, "owner_login"))
            and ThreadIdentity(login).user_id is None
        }
        (read_states, owner_ids), diff_stats = await asyncio.gather(
            cls._people(threads, viewer_login, owner_logins),
            ThreadSummary.stored_diff_stats(threads),
        )
        return cls(read_states, owner_ids, diff_stats)

    @staticmethod
    async def _people(
        threads: Sequence[ThreadLike], viewer_login: str | None, owner_logins: set[str]
    ) -> tuple[dict[str, JsonObject], dict[str, str]]:
        if not threads or not (viewer_login or owner_logins):
            return {}, {}
        async with postgres.session() as session:
            read_states = (
                await THREAD_READ_STATES.for_threads(
                    viewer_login,
                    [thread_id for thread in threads if (thread_id := _thread_id(thread))],
                    session=session,
                )
                if viewer_login
                else {}
            )
            owners = await User.for_github_logins(owner_logins, session=session)
        return read_states, {login: str(user.id) for login, user in owners.items()}


async def _summarize_threads(
    client: Any,
    threads: list[ThreadLike],
    *,
    minimal_run_update: bool = False,
    viewer_login: str | None = None,
) -> list[dict[str, Any]]:
    reads = await _SummaryReads.load(threads, viewer_login)
    semaphore = asyncio.Semaphore(_RUN_REFRESH_CONCURRENCY)

    async def summarize(thread: ThreadLike) -> dict[str, Any]:
        async with semaphore:
            return await _summarize_thread(
                client,
                thread,
                refresh_active_run=_should_refresh_latest_run(thread),
                minimal_run_update=minimal_run_update,
                viewer_login=viewer_login,
                read_states=reads.read_states,
                owner_ids=reads.owner_ids,
                stored_diff_stats=False,
            )

    summaries = list(await asyncio.gather(*(summarize(thread) for thread in threads)))
    await ThreadSummary.apply_stored_diff_stats(summaries, reads.diff_stats)
    return summaries


async def _readable_threads_by_id(
    thread_ids: Sequence[str],
    login: str,
    email: str | None,
    *,
    include_private: bool = True,
    resolved: bool | None = None,
    conn: AsyncConnection | None = None,
) -> dict[str, ThreadLike]:
    threads_by_id: dict[str, ThreadLike] = {}
    for offset in range(0, len(thread_ids), _PINNED_THREADS_BATCH_SIZE):
        ids = thread_ids[offset : offset + _PINNED_THREADS_BATCH_SIZE]
        for indexed in await THREADS.search(
            index.ThreadSearch(runtime="mda", ids=list(ids), limit=len(ids)), conn=conn
        ):
            thread = indexed.as_langgraph()
            metadata = _thread_metadata(thread)
            thread_id = _thread_id(thread)
            if (
                thread_id
                and thread_is_readable(metadata, login, email)
                and not thread_is_unlisted(metadata)
                and (include_private or metadata.get("visibility", "public") == "public")
                and (resolved is None or _is_thread_resolved(metadata) is resolved)
            ):
                threads_by_id[thread_id] = thread
    return threads_by_id


def _attach_task_membership(
    summary: JsonObject,
    membership: SidebarTaskMembership,
    readable_parents: Mapping[str, ThreadLike],
) -> None:
    relationship: JsonObject = {"role": membership.role, "taskId": membership.task_id}
    if membership.role == "worker":
        relationship["coordinatorThreadId"] = (
            membership.coordinator_thread_id
            if membership.coordinator_thread_id in readable_parents
            else None
        )
        title = summary.get("title")
        if (
            not isinstance(title, str)
            or not title.strip()
            or title
            in {
                "Untitled agent",
                membership.instructions[:80],
            }
        ):
            label = " ".join(membership.instructions.split())[:64].strip() or "Worker"
            # The tail, as worker launch chips show it: a UUIDv7 starts with a shared timestamp.
            summary["title"] = f"{label} · {membership.thread_id[-8:]}"
        if membership.cancelled:
            summary["status"] = "interrupted"
        elif membership.launch_error:
            summary["status"] = "error"
    summary["taskMembership"] = relationship


@dataclass
class _CollectedCandidates:
    """State gathered while collecting sidebar candidates so paging reuses it."""

    memberships: dict[str, SidebarTaskMembership] = field(default_factory=dict)
    checked_memberships: set[str] = field(default_factory=set)
    parents: dict[str, ThreadLike] = field(default_factory=dict)
    checked_parents: set[str] = field(default_factory=set)
    summaries: dict[str, JsonObject] = field(default_factory=dict)

    async def read_memberships(
        self, thread_ids: Sequence[str], *, session: AsyncSession | None = None
    ) -> None:
        """Note the task memberships of those of ``thread_ids`` not read yet."""
        missing = [
            thread_id for thread_id in thread_ids if thread_id not in self.checked_memberships
        ]
        if missing:
            self.memberships.update(await sidebar_memberships(missing, session=session))
            self.checked_memberships.update(missing)

    async def read_parents(
        self,
        thread_ids: Collection[str],
        login: str,
        email: str | None,
        *,
        include_private: bool,
        resolved: bool | None,
        conn: AsyncConnection | None = None,
    ) -> None:
        """Note the readable coordinators of the workers among ``thread_ids`` not read yet."""
        parent_ids = {
            membership.coordinator_thread_id
            for thread_id in thread_ids
            if (membership := self.memberships.get(thread_id)) is not None
            and membership.role == "worker"
        } - self.checked_parents
        if parent_ids:
            self.parents.update(
                await _readable_threads_by_id(
                    list(parent_ids),
                    login,
                    email,
                    include_private=include_private,
                    resolved=resolved,
                    conn=conn,
                )
            )
            self.checked_parents.update(parent_ids)


async def attach_task_workers(
    client: LangGraphClient,
    summaries: list[JsonObject],
    login: str,
    email: str | None,
    *,
    resolved: bool | None = None,
    include_private: bool = True,
    filter_workers: Callable[
        [list[ThreadLike], Mapping[str, SidebarTaskMembership]], Awaitable[list[ThreadLike]]
    ]
    | None = None,
    filter_worker_summaries: Callable[[JsonObject, SidebarTaskMembership], bool] | None = None,
    metadata_by_id: Mapping[str, Mapping[str, object]] | None = None,
    collected: _CollectedCandidates | None = None,
) -> None:
    """Attach independently readable task children without recursively expanding them."""
    ids = [thread_id for summary in summaries if isinstance(thread_id := summary.get("id"), str)]
    waiting_ids = [
        thread_id
        for summary in summaries
        if summary.get("status") != "running" and isinstance(thread_id := summary.get("id"), str)
    ]
    memberships: dict[str, SidebarTaskMembership] = {}
    if collected is not None:
        memberships = {
            tid: collected.memberships[tid] for tid in ids if tid in collected.memberships
        }
        missing_membership_ids = [tid for tid in ids if tid not in collected.checked_memberships]
    else:
        missing_membership_ids = ids
    related: dict[str, ThreadLike] = dict(collected.parents) if collected is not None else {}
    indexed_by_id: dict[str, index.IndexedThread] = {}
    async with postgres.session() as session:
        if missing_membership_ids:
            memberships.update(await sidebar_memberships(missing_membership_ids, session=session))
        coordinator_ids = [
            key for key, membership in memberships.items() if membership.role == "coordinator"
        ]
        worker_parent_ids = list(dict.fromkeys([*waiting_ids, *coordinator_ids]))
        children = (
            await sidebar_memberships(worker_parent_ids, workers_of=True, session=session)
            if worker_parent_ids
            else {}
        )
        parent_ids = {membership.coordinator_thread_id for membership in memberships.values()}
        fetch_ids = list(
            dict.fromkeys([*(pid for pid in parent_ids if pid not in related), *children])
        )
        conn = await session.connection()
        for offset in range(0, len(fetch_ids), _PINNED_THREADS_BATCH_SIZE):
            batch_ids = fetch_ids[offset : offset + _PINNED_THREADS_BATCH_SIZE]
            for indexed in await THREADS.search(
                index.ThreadSearch(runtime="mda", ids=list(batch_ids), limit=len(batch_ids)),
                conn=conn,
            ):
                indexed_by_id[indexed.thread_id] = indexed
                thread = indexed.as_langgraph()
                metadata = _thread_metadata(thread)
                thread_id = _thread_id(thread)
                if (
                    thread_id
                    and thread_is_readable(metadata, login, email)
                    and not thread_is_unlisted(metadata)
                    and (include_private or metadata.get("visibility", "public") == "public")
                ):
                    related[thread_id] = thread
    waiting_children = {
        tid: membership
        for tid, membership in children.items()
        if membership.coordinator_thread_id in waiting_ids
    }

    async def waiting_for_delegated_work() -> dict[str, bool]:
        try:
            return await RoutedWork.delegated_active_for(
                waiting_ids,
                metadata_by_id=metadata_by_id,
                children=waiting_children,
                preloaded_threads=indexed_by_id,
            )
        except Exception:
            logger.exception("Could not read delegated work status")
            return {}

    coordinator_children = {
        tid: membership
        for tid, membership in children.items()
        if membership.coordinator_thread_id in coordinator_ids
    }
    worker_threads = [
        related[key]
        for key in coordinator_children
        if key in related
        and (resolved is None or _is_thread_resolved(_thread_metadata(related[key])) is resolved)
    ]
    if memberships and filter_workers is not None:
        worker_threads = await filter_workers(worker_threads, coordinator_children)
    waiting, workers = await asyncio.gather(
        waiting_for_delegated_work(),
        _summarize_threads(client, worker_threads, minimal_run_update=True, viewer_login=login),
    )
    for summary in summaries:
        summary["waitingForDelegatedWork"] = waiting.get(str(summary.get("id")), False)
    if not memberships:
        return
    by_parent: dict[str, list[JsonObject]] = {}
    for worker in workers:
        membership = coordinator_children[str(worker["id"])]
        _attach_task_membership(worker, membership, related)
        if filter_worker_summaries is not None and not filter_worker_summaries(worker, membership):
            continue
        by_parent.setdefault(membership.coordinator_thread_id, []).append(worker)
    for summary in summaries:
        thread_id = str(summary["id"])
        if membership := memberships.get(thread_id):
            _attach_task_membership(summary, membership, related)
            if membership.role == "coordinator":
                summary["taskWorkers"] = by_parent.get(thread_id, [])


def _attach_flat_task_memberships(
    summaries: list[JsonObject], memberships: Mapping[str, SidebarTaskMembership]
) -> None:
    # Keep worker notification suppression without fetching parents or children.
    for summary in summaries:
        membership = memberships.get(str(summary["id"]))
        if membership is not None and membership.role == "worker":
            _attach_task_membership(summary, membership, {})


async def _task_hierarchy_page(
    client: LangGraphClient,
    candidates: list[ThreadLike],
    login: str,
    email: str | None,
    *,
    offset: int,
    limit: int,
    resolved: bool | None,
    viewed: bool | None,
    status: str | None,
    include_private: bool,
    sort_by: _ThreadSortBy,
    matches_metadata: Callable[[ThreadLike], bool],
    order: SidebarThreadOrder | None = None,
    collected: _CollectedCandidates | None = None,
) -> JsonObject:
    state = collected if collected is not None else _CollectedCandidates()
    matches = {thread_id: thread for thread in candidates if (thread_id := _thread_id(thread))}
    if any(thread_id not in state.checked_memberships for thread_id in matches):
        async with postgres.session() as session:
            await state.read_memberships(list(matches), session=session)
            await state.read_parents(
                matches,
                login,
                email,
                include_private=include_private,
                resolved=resolved,
                conn=await session.connection(),
            )
    else:
        await state.read_parents(
            matches, login, email, include_private=include_private, resolved=resolved
        )
    memberships = state.memberships
    parents = state.parents
    roots: dict[str, ThreadLike] = {}
    activity: dict[str, int] = {}
    for thread_id, thread in matches.items():
        membership = memberships.get(thread_id)
        parent = (
            parents.get(membership.coordinator_thread_id)
            if membership is not None and membership.role == "worker"
            else None
        )
        root = parent if parent is not None else thread
        root_id = _thread_id(root) or thread_id
        roots[root_id] = root
        activity[root_id] = max(activity.get(root_id, 0), _thread_timestamp_ms(thread, sort_by))
    ordered = sorted(roots, key=lambda key: activity[key], reverse=True)
    if order is not None:
        ordered.sort(
            key=lambda key: order.rank(key, _thread_timestamp_ms(roots[key], "created_at"))
        )
    page_keys = ordered[offset : offset + limit]
    to_summarize = [roots[key] for key in page_keys if key not in state.summaries]
    if to_summarize:
        for summary in await _summarize_threads(client, to_summarize, viewer_login=login):
            state.summaries[str(summary["id"])] = summary
    items = [state.summaries[key] for key in page_keys if key in state.summaries]
    matching_roots = {
        str(summary["id"])
        for summary in items
        if matches_metadata(roots[str(summary["id"])])
        and _summary_matches_filters(
            summary, resolved=resolved, viewed=viewed, source=None, status=status, query=None
        )
    }

    async def filter_workers(
        workers: list[ThreadLike], worker_memberships: Mapping[str, SidebarTaskMembership]
    ) -> list[ThreadLike]:
        beneath_matching_root = {
            worker_id
            for worker_id, membership in worker_memberships.items()
            if membership.coordinator_thread_id in matching_roots
        }
        return [
            worker
            for worker in workers
            if _thread_id(worker) in beneath_matching_root or matches_metadata(worker)
        ]

    def filter_worker_summaries(summary: JsonObject, membership: SidebarTaskMembership) -> bool:
        if membership.coordinator_thread_id in matching_roots:
            return True
        return _summary_matches_filters(
            summary, resolved=resolved, viewed=viewed, source=None, status=status, query=None
        )

    await attach_task_workers(
        client,
        items,
        login,
        email,
        resolved=resolved,
        include_private=include_private,
        filter_workers=filter_workers,
        filter_worker_summaries=(
            filter_worker_summaries if viewed is not None or status is not None else None
        ),
        metadata_by_id={
            str(summary["id"]): _thread_metadata(roots[str(summary["id"])]) for summary in items
        },
        collected=state,
    )
    return {
        "items": items,
        "limit": limit,
        "offset": offset,
        "hasMore": len(ordered) > offset + limit,
    }


async def _collect_thread_candidates(
    client: Any,
    searches: list[dict[str, Any]],
    *,
    resolved: bool | None = None,
    source: str | None = None,
    query: str | None = None,
    scope: DashboardThreadScope = "all",
    automation_id: str | None = None,
    bot: str | None = None,
    repo: str | None = None,
    ownerless: bool = False,
    owned: bool = False,
    admin_threads: bool | None = None,
    exclude_sources: Collection[str] = (),
    viewer_login: str | None = None,
    viewer_email: str | None = None,
    include_private: bool = True,
    redact_other_private: bool = False,
    target_per_search: int | None = None,
    surfaced_only: bool = False,
    sort_by: _ThreadSortBy = "updated_at",
    hierarchy: bool = False,
    viewed: bool | None = None,
    status: str | None = None,
    project: str | None = None,
    filing: ProjectFiling = NO_PROJECTS,
    order_ids: Sequence[str] = (),
    collected: _CollectedCandidates | None = None,
) -> list[ThreadLike]:
    state = collected if collected is not None else _CollectedCandidates()
    seen: dict[str, ThreadLike] = {}
    root_ids: dict[str, str] = {}
    checked_summaries: set[str] = set()
    summary_filters = viewed is not None or status is not None
    if order_ids:
        workers = await sidebar_memberships(list(order_ids), workers_of=True)
        order_ids = list(dict.fromkeys([*order_ids, *workers]))
    # A thread reads as running only while the index marks it busy, from its run's start
    # until the run settles, or while it is a review chat whose walkthrough is building;
    # searching those alone spares summarizing, and asking the runtime about, the rest.
    passes: list[tuple[dict[str, object], index.ThreadStatus | None]] = (
        [
            *((search_filter, "busy") for search_filter in searches),
            *(
                ({**search_filter, "walkthrough_state": "building"}, None)
                for search_filter in searches
            ),
        ]
        if status == "running"
        else [(search_filter, None) for search_filter in searches]
    )
    for search_filter, index_status in passes:
        matched_for_search: set[str] = set()
        offset = 0
        metadata_filter = _search_metadata_filter(
            search_filter,
            resolved=resolved,
            source=source,
            automation_id=automation_id,
            bot=bot,
            admin_threads=admin_threads,
        )
        batch_limit = _THREADS_SEARCH_PAGE
        while offset < _THREADS_PAGE_SCAN_CAP:
            batch_limit = min(batch_limit, _THREADS_PAGE_SCAN_CAP - offset)
            # One transaction reads the page and what placing its threads in the list needs.
            async with postgres.session() as session:
                conn = await session.connection()
                batch = await _search_threads_batch(
                    metadata_filter,
                    limit=batch_limit,
                    offset=offset,
                    sort_by=sort_by,
                    text=query,
                    status=index_status,
                    conn=conn,
                )
                batch_size = len(batch)
                if offset == 0 and order_ids:
                    batch_ids = {tid for thread in batch if (tid := _thread_id(thread))}
                    missing_order_ids = [tid for tid in order_ids if tid not in batch_ids]
                    for start in range(0, len(missing_order_ids), _PINNED_THREADS_BATCH_SIZE):
                        ids = missing_order_ids[start : start + _PINNED_THREADS_BATCH_SIZE]
                        ordered = await THREADS.search(
                            index.ThreadSearch(
                                runtime="mda",
                                metadata=metadata_filter,
                                ids=ids,
                                limit=len(ids),
                                status=index_status,
                            ),
                            conn=conn,
                        )
                        batch = [*batch, *(thread.as_langgraph() for thread in ordered)]
                matching_batch: list[ThreadLike] = []
                for thread in batch:
                    metadata = _thread_metadata(thread)
                    if thread_source(metadata) == "incidents_agent":
                        continue
                    review = ReviewSessionMetadata.parse(metadata)
                    if review is not None and not review.owned_by(viewer_login):
                        continue
                    if metadata.get("visibility", "public") != "public" and (
                        not include_private
                        or not thread_is_readable(metadata, viewer_login, viewer_email)
                    ):
                        continue
                    if surfaced_only and thread_source(metadata) not in SURFACED_SOURCES:
                        continue
                    if not _metadata_matches_filters(
                        metadata,
                        resolved=resolved,
                        source=source,
                        query=query,
                        scope=scope,
                        automation_id=automation_id,
                        bot=bot,
                        repo=repo,
                        ownerless=ownerless,
                        admin_threads=admin_threads,
                        owner=viewer_login if owned else None,
                        viewer_login=viewer_login,
                        redact_other_private=redact_other_private,
                        exclude_sources=exclude_sources,
                        project=project,
                        filing=filing,
                    ):
                        continue
                    thread_id = _thread_id(thread)
                    if not thread_id:
                        continue
                    matching_batch.append(thread)
                new_threads = [
                    thread
                    for thread in matching_batch
                    if (tid := _thread_id(thread))
                    and tid not in checked_summaries
                    and not (hierarchy and tid in root_ids)
                ]
                new_ids = [str(_thread_id(thread)) for thread in new_threads]
                if hierarchy or summary_filters:
                    await state.read_memberships(new_ids, session=session)
                if hierarchy and not summary_filters:
                    await state.read_parents(
                        new_ids,
                        viewer_login or "",
                        viewer_email,
                        include_private=include_private,
                        resolved=resolved,
                        conn=conn,
                    )
            if not batch:
                break
            if summary_filters and new_threads:
                checked_summaries.update(new_ids)
                summaries = await _summarize_threads(client, new_threads, viewer_login=viewer_login)
                if hierarchy:
                    for summary in summaries:
                        if membership := state.memberships.get(str(summary["id"])):
                            _attach_task_membership(summary, membership, {})
                else:
                    _attach_flat_task_memberships(summaries, state.memberships)
                matches: set[str] = set()
                for summary in summaries:
                    if _summary_matches_filters(
                        summary,
                        resolved=resolved,
                        viewed=viewed,
                        status=status,
                        source=None if hierarchy else source,
                        query=None if hierarchy else query,
                    ):
                        matches.add(str(summary["id"]))
                        state.summaries[str(summary["id"])] = summary
                new_threads = [thread for thread in new_threads if _thread_id(thread) in matches]
            if hierarchy:
                new_ids = [str(_thread_id(thread)) for thread in new_threads]
                if summary_filters:
                    await state.read_parents(
                        new_ids,
                        viewer_login or "",
                        viewer_email,
                        include_private=include_private,
                        resolved=resolved,
                    )
                for thread_id in new_ids:
                    membership = state.memberships.get(thread_id)
                    root_ids[thread_id] = (
                        membership.coordinator_thread_id
                        if membership is not None
                        and membership.role == "worker"
                        and membership.coordinator_thread_id in state.parents
                        else thread_id
                    )
                matching_batch = [
                    thread for thread in matching_batch if _thread_id(thread) in root_ids
                ]
            elif summary_filters:
                matching_batch = [
                    thread for thread in matching_batch if _thread_id(thread) in state.summaries
                ]
            for thread in matching_batch:
                thread_id = str(_thread_id(thread))
                matched_for_search.add(root_ids.get(thread_id, thread_id))
                seen.setdefault(thread_id, thread)
            if batch_size < batch_limit:
                break
            if target_per_search is not None and len(matched_for_search) >= target_per_search:
                break
            offset += batch_limit
            if not summary_filters:
                batch_limit = min(batch_limit * 2, 1000)
    return sorted(
        seen.values(),
        key=lambda thread: (_search_rank(thread), _thread_timestamp_ms(thread, sort_by)),
        reverse=True,
    )


async def list_unresolved_dashboard_threads(
    login: str, *, email: str | None = None
) -> list[ThreadLike]:
    seen: dict[str, ThreadLike] = {}
    for metadata in await _participant_search_filters(login, email=email):
        offset = 0
        while batch := await _search_threads_batch(
            metadata, limit=_THREADS_SEARCH_PAGE, offset=offset
        ):
            for thread in batch:
                thread_metadata = _thread_metadata(thread)
                thread_id = _thread_id(thread)
                if (
                    thread_id
                    and thread_source(thread_metadata) in SURFACED_SOURCES
                    and thread_is_readable(thread_metadata, login, email)
                    and not thread_is_unlisted(thread_metadata)
                    and not _is_thread_resolved(thread_metadata)
                ):
                    seen.setdefault(thread_id, thread)
            offset += len(batch)
    return list(seen.values())


async def list_dashboard_threads(
    login: str,
    *,
    email: str | None = None,
    limit: int = 50,
    include_all: bool = False,
    redact_other_private: bool = False,
) -> list[dict[str, Any]]:
    page = await list_dashboard_threads_page(
        login,
        email=email,
        limit=limit,
        offset=0,
        include_all=include_all,
        redact_other_private=redact_other_private,
    )
    return page["items"]


async def _pinned_thread_summaries(
    client: LangGraphClient,
    login: str,
    email: str | None,
) -> list[JsonObject]:
    pin_ids = await list_thread_pin_ids(login)
    threads_by_id: dict[str, ThreadLike] = {}
    # Search by ID independently of sidebar filters/pages, selecting no conversation
    # state. Refresh idle metadata too: external runs and visibility can change.
    for offset in range(0, len(pin_ids), _PINNED_THREADS_BATCH_SIZE):
        batch_ids = pin_ids[offset : offset + _PINNED_THREADS_BATCH_SIZE]
        for indexed in await THREADS.search(
            index.ThreadSearch(runtime="mda", ids=batch_ids, limit=len(batch_ids))
        ):
            thread = indexed.as_langgraph(_THREAD_LIST_SELECT)
            thread_id = _thread_id(thread)
            metadata = _thread_metadata(thread)
            slack_thread = SourceContext.from_metadata(metadata).slack_thread
            if (
                thread_id
                and thread_is_readable(metadata, login, email)
                and not (slack_thread is not None and slack_thread.is_concierge)
            ):
                threads_by_id[thread_id] = thread
    # Search order is unrelated to pin order; deleted/inaccessible IDs are omitted.
    summaries = await _summarize_threads(
        client,
        [threads_by_id[thread_id] for thread_id in pin_ids if thread_id in threads_by_id],
        minimal_run_update=True,
        viewer_login=login,
    )
    await attach_task_workers(
        client,
        summaries,
        login,
        email,
        metadata_by_id={
            thread_id: _thread_metadata(thread) for thread_id, thread in threads_by_id.items()
        },
    )
    return summaries


async def list_dashboard_pinned_threads(
    login: str,
    *,
    email: str | None = None,
) -> list[dict[str, Any]]:
    return await _pinned_thread_summaries(langgraph_client(), login, email)


async def list_dashboard_thread_repos(
    login: str,
    *,
    email: str | None = None,
    include_resolved: bool = False,
    include_automations: bool = False,
    owned: bool = False,
    include_all: bool = False,
    redact_other_private: bool = False,
    exclude_sources: Collection[str] = (),
) -> list[dict[str, Any]]:
    """The sidebar's folders: the viewer's projects and the repositories their other
    threads ran in, newest activity first.

    A project's entry carries its ``projectId`` and is listed even before it has a
    thread.
    """
    filing = await PROJECTS.filing_for(login)
    candidates = await _collect_thread_candidates(
        None,
        await _participant_search_filters(login, email=email, include_all=include_all),
        viewer_login=login,
        viewer_email=email,
        resolved=None if include_resolved else False,
        scope="all" if include_automations else "interactive",
        owned=owned,
        redact_other_private=redact_other_private,
        exclude_sources=exclude_sources,
    )
    repos: dict[str, dict[str, Any]] = {}
    project_activity: dict[str, int] = {}
    for thread in candidates:
        metadata = _thread_metadata(thread)
        if (
            redact_other_private
            and thread_is_private(metadata)
            and not thread_is_owner(metadata, login)
        ):
            continue
        _, name, full_name = _metadata_repo(metadata)
        updated_at = thread_updated_ms(thread)
        if (project_id := filing.project_for(metadata, full_name)) is not None:
            project_activity[project_id] = max(project_activity.get(project_id, 0), updated_at)
            continue
        if not full_name:
            continue
        key = full_name.lower()
        current = repos.get(key)
        if current is None or updated_at > current["updatedAt"]:
            repos[key] = {
                "repoFullName": full_name,
                "name": name,
                "updatedAt": updated_at,
                "projectId": None,
            }
    folders = [
        *repos.values(),
        *(
            {
                "repoFullName": project.repo_full_name,
                "name": project.name,
                "updatedAt": max(
                    project_activity.get(project_id, 0),
                    int(project.updated_at.timestamp() * 1000),
                ),
                "projectId": project_id,
            }
            for project_id, project in filing.projects.items()
        ),
    ]
    return sorted(folders, key=lambda entry: entry["updatedAt"], reverse=True)


async def pin_dashboard_thread(thread_id: str, login: str) -> None:
    client = langgraph_client()
    try:
        thread = await client.threads.get(thread_id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(404, "thread not found") from exc
    if not isinstance(thread, Mapping):
        raise HTTPException(404, "thread not found")
    metadata = _thread_metadata(thread)
    assert_thread_readable(metadata, login)
    if (
        metadata.get("trigger_kind") == "task_delegation"
        and metadata.get(USER_REQUESTED_WORKER_KEY) is not True
    ):
        raise HTTPException(409, "Automatically delegated workers cannot be pinned")
    await pin_thread(login, thread_id)


async def unpin_dashboard_thread(thread_id: str, login: str) -> None:
    await unpin_thread(login, thread_id)


async def list_dashboard_threads_page(
    login: str,
    *,
    email: str | None = None,
    limit: int = 25,
    offset: int = 0,
    include_all: bool = False,
    redact_other_private: bool = False,
    resolved: bool | None = None,
    viewed: bool | None = None,
    source: str | None = None,
    status: str | None = None,
    query: str | None = None,
    scope: DashboardThreadScope = "all",
    automation_id: str | None = None,
    bot: str | None = None,
    repo: str | None = None,
    ownerless: bool = False,
    owned: bool = False,
    exclude_sources: Collection[str] = (),
    filter_participant_login: str | None = None,
    include_private: bool = True,
    surfaced_only: bool = False,
    admin_threads: bool | None = None,
    sort_by: _ThreadSortBy = "updated_at",
    hierarchy: bool = False,
    project: str | None = None,
) -> dict[str, Any]:
    """A page of threads; ``project`` is a project id, ``"none"`` meaning outside every one."""
    client = langgraph_client()
    normalized_query = query.strip() if query else ""
    if parse_slack_thread_url(normalized_query):
        thread_id = await lookup_slack_link_thread_id(normalized_query)
        items = []
        if thread_id and offset <= 0:
            try:
                thread = await client.threads.get(thread_id)
            except NotFoundError:
                thread = None
            if thread is not None:
                metadata = _thread_metadata(thread)
                if (
                    thread_is_readable(metadata, login, email)
                    and (include_private or metadata.get("visibility", "public") == "public")
                    and not (
                        redact_other_private
                        and thread_is_private(metadata)
                        and not thread_is_owner(metadata, login)
                    )
                ):
                    items = [await _summarize_thread(client, thread, viewer_login=login)]
        return {"items": items, "limit": 1, "offset": max(offset, 0), "hasMore": False}
    pr_ref = parse_github_pr_url(normalized_query)
    if pr_ref:
        query = pr_ref.url
    search_login = filter_participant_login or login
    search_email = email if search_login == login else None
    if pr_ref and filter_participant_login is None:
        searches = [{}]
    elif scope == "automation" and filter_participant_login is None:
        searches = [{"thread_category": "automation"}, {"source": "schedule"}]
        # Narrow in the index: filtering every person's runs afterwards scans
        # thousands of threads when the viewer owns few or none.
        if owned and (owner := await ThreadIdentity(login).user()) is not None:
            searches = [{**search, "owner_user_id": str(owner.id)} for search in searches]
    elif scope == "bot" and filter_participant_login is None:
        # Bot threads have no participants, and every signed-in user may read them.
        searches = [{"trigger_kind": SLACK_BOT_TRIGGER_KIND}]
    else:
        searches = await _participant_search_filters(
            search_login, email=search_email, include_all=include_all
        )
    order, filing = SidebarThreadOrder(), NO_PROJECTS
    if project is not None or repo or ownerless:
        order, filing = await asyncio.gather(
            SIDEBAR_ORDERS.saved(
                login, SidebarOrderScope(project=project, repo=repo, ownerless=ownerless)
            ),
            PROJECTS.filing_for(login),
        )
    order_ids = order.thread_ids
    if project == "none":
        # Outside every project is what the "no repository" folder already means.
        project, ownerless = None, True
    elif project is not None:
        if project not in filing.projects:
            return {
                "items": [],
                "limit": min(max(limit, 1), 100),
                "offset": max(offset, 0),
                "hasMore": False,
            }
        # Teammates' threads in a shared project, alongside the viewer's own.
        searches = [*searches, {PROJECT_ID_KEY: project}]
    safe_offset = max(offset, 0)
    safe_limit = min(max(limit, 1), 100)
    summary_filters = viewed is not None or status is not None
    # Text searches scan in relevance order while flat responses sort by timestamp,
    # so only early-exit when scan order matches response order.
    target = (
        None if summary_filters and not hierarchy and bool(query) else safe_offset + safe_limit + 1
    )
    collected = _CollectedCandidates()

    candidates = await _collect_thread_candidates(
        client,
        searches,
        resolved=resolved,
        source=source,
        query=query,
        scope=scope,
        automation_id=automation_id,
        bot=bot,
        repo=repo,
        ownerless=ownerless,
        owned=owned,
        admin_threads=admin_threads,
        exclude_sources=exclude_sources,
        viewer_login=login,
        viewer_email=email,
        include_private=include_private,
        redact_other_private=redact_other_private,
        target_per_search=target,
        surfaced_only=surfaced_only,
        sort_by=sort_by,
        hierarchy=hierarchy,
        viewed=viewed,
        status=status,
        project=project,
        filing=filing,
        order_ids=order_ids,
        collected=collected,
    )
    candidates.sort(
        key=lambda thread: order.rank(
            str(_thread_id(thread)), _thread_timestamp_ms(thread, "created_at")
        )
    )

    if hierarchy:
        page = await _task_hierarchy_page(
            client,
            candidates,
            login,
            email,
            offset=safe_offset,
            limit=safe_limit,
            resolved=resolved,
            viewed=viewed,
            status=status,
            include_private=include_private,
            sort_by=sort_by,
            order=order,
            collected=collected,
            matches_metadata=lambda thread: (
                _metadata_matches_filters(
                    _thread_metadata(thread),
                    resolved=resolved,
                    source=source,
                    query=query,
                    scope=scope,
                    automation_id=automation_id,
                    repo=repo,
                    ownerless=ownerless,
                    admin_threads=admin_threads,
                    owner=login if owned else None,
                    viewer_login=login,
                    redact_other_private=redact_other_private,
                    exclude_sources=exclude_sources,
                    project=project,
                    filing=filing,
                )
                and (
                    not surfaced_only or thread_source(_thread_metadata(thread)) in SURFACED_SOURCES
                )
            ),
        )
        if redact_other_private:
            page["items"] = [
                ThreadSummary.redact_other_private(item, login) for item in page["items"]
            ]
        return page

    if summary_filters:
        filtered = [
            collected.summaries[thread_id]
            for thread in candidates
            if (thread_id := _thread_id(thread)) in collected.summaries
        ]
        summary_sort_field = "createdAt" if sort_by == "created_at" else "updatedAt"
        filtered.sort(key=lambda item: item.get(summary_sort_field, 0), reverse=True)
        filtered.sort(key=lambda item: order.rank(str(item["id"]), int(item.get("createdAt", 0))))
        items = filtered[safe_offset : safe_offset + safe_limit]
        has_more = len(filtered) > safe_offset + safe_limit
    else:
        window = candidates[safe_offset : safe_offset + safe_limit]
        items, memberships = await asyncio.gather(
            _summarize_threads(client, window, viewer_login=login),
            sidebar_memberships([str(_thread_id(thread)) for thread in window]),
        )
        has_more = len(candidates) > safe_offset + safe_limit
        _attach_flat_task_memberships(items, memberships)
    if redact_other_private:
        items = [ThreadSummary.redact_other_private(item, login) for item in items]
    return {"items": items, "limit": safe_limit, "offset": safe_offset, "hasMore": has_more}
