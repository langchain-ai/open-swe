"""A compact digest of a sender's recent threads for the system prompt.

The digest answers "what has this person been working on?" with metadata that
already exists: generated titles, repositories, and statuses. It is selected
under audience rules that keep even a title from leaking private work into a
shared conversation, and it is background data — never instructions.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Literal

from openswe.github.comments import sanitize_github_comment_body
from openswe.prompts import prompt
from openswe.source_context import SourceContext
from openswe.threads.index import IndexedThread, ThreadSearch
from openswe.threads.store import THREADS
from openswe.threads.summary import (
    _is_automation_thread,
    _is_thread_resolved,
    _metadata_repo,
    thread_is_owner,
    thread_is_private,
    thread_is_unlisted,
    thread_source,
)
from openswe.utils.json_types import JsonObject
from openswe.utils.thread_participants import participant_search_filters

logger = logging.getLogger(__name__)

RECENT_CONTEXT_THREAD_COUNT = 5
RECENT_CONTEXT_TITLE_MAX_CHARS = 160
RECENT_CONTEXT_PAYLOAD_MAX_CHARS = 4_000
RECENT_CONTEXT_TIMEOUT_SECONDS = 1.0
RECENT_CONTEXT_SCAN_CAP = 100
_UNTITLED = "Untitled thread"
type RecentContextAudience = Literal["private", "shared_slack"]
type EligibilityPredicate = Callable[[Mapping[str, object]], bool]


class RecentThreadContext:
    """One entry of the digest, as the prompt section renders it."""

    def __init__(
        self,
        *,
        thread_id: str,
        title: str,
        repo: str | None,
        source: str,
        resolved: bool,
        updated_at_ms: int | None,
    ) -> None:
        self.thread_id = thread_id
        self.title = title
        self.repo = repo
        self.source = source
        self.resolved = resolved
        self.updated_at_ms = updated_at_ms


def _clean_title(raw: object, repo: str | None, source: str) -> str:
    """A bounded, single-line title with a non-empty fallback."""
    text = (
        "".join(char if char.isprintable() and char not in "\r\n" else " " for char in raw)
        if isinstance(raw, str)
        else ""
    )
    collapsed = " ".join(text.split())
    if not collapsed:
        if repo:
            return f"{repo} ({source})"[:RECENT_CONTEXT_TITLE_MAX_CHARS]
        return _UNTITLED
    return collapsed[:RECENT_CONTEXT_TITLE_MAX_CHARS]


def _eligible_for_private_or_dm(metadata: Mapping[str, object], login: str | None) -> bool:
    """Private destination: the sender's own public and privately-owned threads."""
    if thread_is_private(metadata):
        return thread_is_owner(metadata, login)
    return True


def _eligible_for_shared_slack(
    metadata: Mapping[str, object],
    *,
    team_id: str,
    channel_id: str,
    login: str | None,
) -> bool:
    """Shared Slack channel: only this channel's public threads, same Slack team."""
    if thread_is_private(metadata) or not login:
        return False
    ref = SourceContext.from_metadata(metadata).slack_thread
    if ref is None:
        return False
    if not team_id or ref.team_id != team_id:
        return False
    location = ref.location
    return location is not None and location[0] == channel_id


def _excluded(metadata: Mapping[str, object]) -> bool:
    return (
        thread_is_unlisted(metadata)
        or metadata.get("admin_thread") is True
        or _is_automation_thread(metadata)
        or thread_source(metadata) == "incidents_agent"
    )


class RecentContextSelector:
    """Selects the sender's most recently updated eligible threads."""

    def __init__(
        self,
        search: Callable[[ThreadSearch], Awaitable[list[IndexedThread]]],
        *,
        audience: RecentContextAudience,
        login: str | None,
        email: str | None = None,
        exclude_thread_id: str | None = None,
        slack_team_id: str | None = None,
        slack_channel_id: str | None = None,
        scan_cap: int = RECENT_CONTEXT_SCAN_CAP,
    ) -> None:
        self._search = search
        self._audience = audience
        self._login = login
        self._email = email
        self._exclude_thread_id = exclude_thread_id
        self._slack_team_id = slack_team_id or ""
        self._slack_channel_id = slack_channel_id or ""
        self._scan_cap = max(scan_cap, RECENT_CONTEXT_THREAD_COUNT)
        if not login:
            raise ValueError("recent thread context requires a verified sender login")

    async def select(self) -> list[RecentThreadContext]:
        """Newest-first eligible threads, deduplicated by thread ID."""
        if self._audience == "shared_slack":
            return await self._select_shared_slack()
        return await self._select_private()

    async def _select_shared_slack(self) -> list[RecentThreadContext]:
        return await self._collect(self._shared_slack_eligible)

    async def _select_private(self) -> list[RecentThreadContext]:
        return await self._collect(self._private_eligible)

    async def _collect(self, eligible: EligibilityPredicate) -> list[RecentThreadContext]:
        login = self._login
        if not login:
            return []
        metadata_filters = participant_search_filters(login, self._email)
        filter_cap = max(self._scan_cap // len(metadata_filters), RECENT_CONTEXT_THREAD_COUNT)
        # Each identity filter is an independent search; run them together so the
        # lookup costs one round trip per page rather than one per filter.
        per_filter = await asyncio.gather(
            *(
                self._scan(metadata_filter, filter_cap, eligible)
                for metadata_filter in metadata_filters
            )
        )
        selected: dict[str, RecentThreadContext] = {}
        for contexts in per_filter:
            for context in contexts:
                selected.setdefault(context.thread_id, context)
        return self._ordered(selected)

    async def _scan(
        self,
        metadata_filter: JsonObject,
        filter_cap: int,
        eligible: EligibilityPredicate,
    ) -> list[RecentThreadContext]:
        """Eligible threads matching one identity filter, newest first, up to its cap."""
        contexts: list[RecentThreadContext] = []
        offset = 0
        while offset < filter_cap:
            page_size = min(50, filter_cap - offset)
            threads = await self._search(
                ThreadSearch(
                    metadata=metadata_filter,
                    limit=page_size,
                    offset=offset,
                    sort_by="updated_at",
                )
            )
            for thread in threads:
                context = self._context_for(thread, eligible)
                if context is not None:
                    contexts.append(context)
            if len(threads) < page_size:
                break
            offset += page_size
        return contexts

    def _context_for(
        self, thread: IndexedThread, eligible: EligibilityPredicate
    ) -> RecentThreadContext | None:
        metadata = thread.metadata
        thread_id = thread.thread_id
        if (
            not thread_id
            or thread_id == self._exclude_thread_id
            or _excluded(metadata)
            or not eligible(metadata)
        ):
            return None
        _, _, full_name = _metadata_repo(metadata)
        activity_ms = metadata.get("updated_at_ms")
        updated_at = (
            int(activity_ms)
            if isinstance(activity_ms, (int, float))
            else int(thread.updated_at.timestamp() * 1000)
        )
        return RecentThreadContext(
            thread_id=thread_id,
            title=_clean_title(metadata.get("title"), full_name or None, thread_source(metadata)),
            repo=full_name or None,
            source=thread_source(metadata),
            resolved=_is_thread_resolved(metadata),
            updated_at_ms=updated_at,
        )

    def _shared_slack_eligible(self, metadata: Mapping[str, object]) -> bool:
        return _eligible_for_shared_slack(
            metadata,
            team_id=self._slack_team_id,
            channel_id=self._slack_channel_id,
            login=self._login,
        )

    def _private_eligible(self, metadata: Mapping[str, object]) -> bool:
        return _eligible_for_private_or_dm(metadata, self._login)

    @staticmethod
    def _ordered(selected: dict[str, RecentThreadContext]) -> list[RecentThreadContext]:
        return sorted(
            selected.values(),
            key=lambda context: (context.updated_at_ms or 0, context.thread_id),
            reverse=True,
        )[:RECENT_CONTEXT_THREAD_COUNT]


def _format_day(updated_at_ms: int | None) -> str:
    # A day, not a minute: the block is re-sent whenever its text changes.
    if not updated_at_ms:
        return "unknown"
    return datetime.fromtimestamp(updated_at_ms / 1000, tz=UTC).strftime("%Y-%m-%d")


def _render_entries(entries: list[RecentThreadContext]) -> str:
    lines: list[str] = []
    for index, entry in enumerate(entries, 1):
        state = "resolved" if entry.resolved else "unresolved"
        body = "\n".join(
            [
                f"{index}. Topic: {entry.title}",
                f"   Repo: {entry.repo or 'unknown'} · Source: {entry.source}",
                f"   State: {state} · Last active: {_format_day(entry.updated_at_ms)}",
                f"   Thread: {entry.thread_id}",
            ]
        )
        lines.append(sanitize_github_comment_body(body))
    return prompt("system/recent-thread-context", entries="\n".join(lines))


def render_recent_thread_context(entries: list[RecentThreadContext]) -> str:
    """The bounded prompt section, or an empty string when there is nothing to show."""
    if not entries:
        return ""
    section = _render_entries(entries)
    if len(section) <= RECENT_CONTEXT_PAYLOAD_MAX_CHARS:
        return section
    # Drop whole entries from the end until the section fits; never emit a
    # half-rendered one. Each entry costs at least its title length, so a linear
    # scan from the front is the clearest bound.
    for keep in range(len(entries) - 1, 0, -1):
        candidate = _render_entries(entries[:keep])
        if len(candidate) <= RECENT_CONTEXT_PAYLOAD_MAX_CHARS:
            return candidate
    return ""


async def recent_thread_context_section(
    *,
    audience: RecentContextAudience,
    login: str | None,
    email: str | None = None,
    exclude_thread_id: str | None = None,
    slack_team_id: str | None = None,
    slack_channel_id: str | None = None,
) -> str:
    """The prompt section for this sender, or "" when ineligible or unavailable."""
    if not login:
        return ""
    started = time.monotonic()
    try:
        selector = RecentContextSelector(
            THREADS.search,
            audience=audience,
            login=login,
            email=email,
            exclude_thread_id=exclude_thread_id,
            slack_team_id=slack_team_id,
            slack_channel_id=slack_channel_id,
        )
        entries = await asyncio.wait_for(
            selector.select(),
            timeout=RECENT_CONTEXT_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        logger.warning(
            "Recent thread context lookup timed out",
            extra={
                "thread_id": exclude_thread_id or "",
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            },
        )
        return ""
    except Exception:
        logger.warning("Recent thread context lookup failed", exc_info=True)
        return ""
    section = render_recent_thread_context(entries)
    logger.debug(
        "Recent thread context selected",
        extra={
            "thread_id": exclude_thread_id or "",
            "selected": len(entries),
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        },
    )
    return section
