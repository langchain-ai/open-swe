"""Immutable pull-request file snapshots shared across callers, event loops and replicas.

A file list is fixed by its base and head commits, so once one replica confirms a list it
is kept, compressed, in the cache every replica shares, and another replica reading the
same pull request at the same tips skips the paged REST listing.
"""

import asyncio
import base64
import logging
import threading
import time
import zlib
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

from pydantic import JsonValue, TypeAdapter, ValidationError

type FileList = list[dict[str, JsonValue]]
type CacheKey = tuple[str, str, int, str, str]

logger = logging.getLogger(__name__)

_FILES = TypeAdapter(FileList)
_PAGE_SIZE = 100
_SHARED_PREFIX = "openswe:changed-files:v1:"
# Replicas re-list the same tips within minutes. The shared cache is Redis without
# eviction, so its footprint is bounded by entry size times distinct tips in this window.
_SHARED_FOR = timedelta(hours=1)
# A slow shared cache must cost less than the GitHub pages it would save.
_SHARED_READ_TIMEOUT = 0.25
_SHARED_WRITE_TIMEOUT = 2.0


@dataclass(frozen=True, slots=True)
class PullRequestTips:
    """The base and head commits identifying a pull request's file list."""

    base_sha: str
    head_sha: str

    @classmethod
    async def of(cls, payload: object) -> PullRequestTips | None:
        """Read both tips from a REST pull-request payload."""
        if not isinstance(payload, dict):
            return None
        base, head = payload.get("base"), payload.get("head")
        base_sha = base.get("sha") if isinstance(base, dict) else None
        head_sha = head.get("sha") if isinstance(head, dict) else None
        if not isinstance(base_sha, str) or not base_sha:
            return None
        if not isinstance(head_sha, str) or not head_sha:
            return None
        return cls(base_sha, head_sha)

    async def listed(self, files: Sequence[dict[str, JsonValue]]) -> bool:
        """Check that nonremoved files name this head in their contents URLs."""
        present = [file for file in files if file.get("status") != "removed"]
        return bool(present) and all(
            isinstance(url := file.get("contents_url"), str)
            and parse_qs(urlparse(url).query).get("ref") == [self.head_sha]
            for file in present
        )


@dataclass(frozen=True, slots=True)
class _Kept:
    payload: bytes
    max_pages: int | None
    expires_at: float

    async def files(self, max_pages: int | None) -> FileList:
        """Decode a private copy for each caller, limited to its requested pages."""
        files = _FILES.validate_json(self.payload)
        return files if max_pages is None else files[: max_pages * _PAGE_SIZE]

    def serves(self, max_pages: int | None) -> bool:
        """Whether this snapshot holds every page a read of ``max_pages`` asks for."""
        return self.max_pages is None or (max_pages is not None and max_pages <= self.max_pages)


class ChangedFilesCache:
    """An LRU cache bounded by serialized payload bytes, excluding Python overhead."""

    def __init__(
        self,
        *,
        max_payload_bytes: int = 64 * 1024 * 1024,
        max_entry_payload_bytes: int = 8 * 1024 * 1024,
        ttl_seconds: float = 6 * 60 * 60,
        max_shared_entry_bytes: int = 256 * 1024,
    ) -> None:
        self.max_payload_bytes = max_payload_bytes
        self.max_entry_payload_bytes = max_entry_payload_bytes
        self.ttl_seconds = ttl_seconds
        # Compressed; a larger list stays in the replica that read it.
        self.max_shared_entry_bytes = max_shared_entry_bytes
        self._kept: OrderedDict[CacheKey, _Kept] = OrderedDict()
        self._payload_bytes = 0
        self._inflight: dict[tuple[CacheKey, int | None], Future[_Kept]] = {}
        self._lock = threading.Lock()
        # Confirmations still running, held so none is collected before it finishes.
        self._keeping: set[asyncio.Task[None]] = set()

    async def read(
        self,
        credential: str,
        full_name: str,
        number: int,
        tips: PullRequestTips,
        max_pages: int | None,
        loader: Callable[[], Awaitable[FileList]],
        confirm: Callable[[], Awaitable[PullRequestTips | None]],
    ) -> FileList:
        """Reuse a snapshot or join an identical read already running on any event loop.

        A fresh list is kept only when ``confirm`` reads the same tips after it was
        listed: its ``contents_url`` proves the head, but nothing in it proves the base.
        The caller gets the list without waiting for that confirmation.
        ``credential`` is whose access the caller reads with, so no list is reused
        across authorizations.
        """
        key = (credential, full_name.lower(), number, tips.base_sha, tips.head_sha)
        read_key = (key, max_pages)
        with self._lock:
            kept = self._kept.get(key)
            if kept is not None and kept.expires_at <= time.monotonic():
                self._payload_bytes -= len(self._kept.pop(key).payload)
                kept = None
            if kept is not None and not kept.serves(max_pages):
                kept = None
            if kept is not None:
                self._kept.move_to_end(key)
            future = self._inflight.get(read_key)
            owner = kept is None and future is None
            if owner:
                future = Future()
                self._inflight[read_key] = future
        if kept is not None:
            return await kept.files(max_pages)
        assert future is not None
        if not owner:
            try:
                snapshot = await asyncio.shield(asyncio.wrap_future(future))
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise
                # The task that was reading for everyone was cancelled; read again.
                return await self.read(
                    credential, full_name, number, tips, max_pages, loader, confirm
                )
            except Exception:
                logger.debug(
                    "Shared file read failed; fetching with the caller's loader", exc_info=True
                )
                return await loader()
            return await snapshot.files(max_pages)
        try:
            shared = await self._read_shared(key, max_pages)
            if shared is not None:
                snapshot, files = shared
            else:
                files = await loader()
                snapshot = _Kept(
                    _FILES.dump_json(files),
                    None if max_pages is None or len(files) < max_pages * _PAGE_SIZE else max_pages,
                    time.monotonic() + self.ttl_seconds,
                )
        except BaseException as exc:
            # Leave first, so a waiter that reads again starts a new read rather than this one.
            with self._lock:
                self._inflight.pop(read_key, None)
            if not future.done():
                future.set_exception(exc)
            raise
        if shared is not None:
            # Another replica confirmed these tips before keeping the list.
            self._put(key, snapshot)
            future.set_result(snapshot)
            with self._lock:
                self._inflight.pop(read_key, None)
            return files
        # The list is answered now; whether to keep it is settled after. The read stays
        # in flight until then, so a caller arriving meanwhile shares it instead of
        # listing the files again.
        future.set_result(snapshot)
        keeping = asyncio.create_task(self._keep(key, read_key, snapshot, files, tips, confirm))
        self._keeping.add(keeping)
        keeping.add_done_callback(self._keeping.discard)
        return files

    async def _keep(
        self,
        key: CacheKey,
        read_key: tuple[CacheKey, int | None],
        snapshot: _Kept,
        files: FileList,
        tips: PullRequestTips,
        confirm: Callable[[], Awaitable[PullRequestTips | None]],
    ) -> None:
        """Keep a fresh list once ``confirm`` reads the same tips it was listed at."""
        try:
            if (
                len(snapshot.payload) > self.max_entry_payload_bytes
                or not await tips.listed(files)
                or await confirm() != tips
            ):
                return
            self._put(key, snapshot)
            await self._keep_shared(key, snapshot)
        except Exception:
            # Not keeping it only costs the next read a trip to GitHub.
            logger.warning(
                "Could not confirm a pull request's file list",
                extra={"pr_repo_full_name": key[0], "pr_number": key[1]},
                exc_info=True,
            )
        finally:
            with self._lock:
                self._inflight.pop(read_key, None)

    def _put(self, key: CacheKey, snapshot: _Kept) -> None:
        """Keep ``snapshot`` unless a fuller one for the same tips is already kept."""
        with self._lock:
            previous = self._kept.get(key)
            if previous is not None and not (
                previous.max_pages is not None
                and (snapshot.max_pages is None or snapshot.max_pages >= previous.max_pages)
            ):
                return
            if previous is not None:
                self._payload_bytes -= len(self._kept.pop(key).payload)
            self._kept[key] = snapshot
            self._payload_bytes += len(snapshot.payload)
            while self._payload_bytes > self.max_payload_bytes and self._kept:
                _, evicted = self._kept.popitem(last=False)
                self._payload_bytes -= len(evicted.payload)

    @staticmethod
    def _shared_key(key: CacheKey) -> str:
        credential, full_name, number, base_sha, head_sha = key
        return f"{_SHARED_PREFIX}{credential}:{full_name}:{number}:{base_sha}:{head_sha}"

    async def _read_shared(
        self, key: CacheKey, max_pages: int | None
    ) -> tuple[_Kept, FileList] | None:
        """A list another replica confirmed at these tips, if it holds the pages asked for.

        An entry this replica can't decode, such as one an older release wrote, is a miss.
        """
        from langgraph_api.cache import cache_get

        try:
            async with asyncio.timeout(_SHARED_READ_TIMEOUT):
                value: object = await cache_get(self._shared_key(key))
        except Exception:
            logger.warning("Shared changed-files cache read failed", exc_info=True)
            return None
        if not isinstance(value, dict):
            return None
        pages, packed = value.get("max_pages"), value.get("payload")
        if not isinstance(packed, str) or not (pages is None or isinstance(pages, int)):
            return None
        try:
            payload = zlib.decompress(base64.b64decode(packed, validate=True))
        except ValueError, zlib.error:
            return None
        snapshot = _Kept(payload, pages, time.monotonic() + self.ttl_seconds)
        if not snapshot.serves(max_pages):
            return None
        try:
            files = await snapshot.files(max_pages)
        except ValidationError:
            logger.warning("Shared changed-files cache entry is unreadable", exc_info=True)
            return None
        return snapshot, files

    async def _keep_shared(self, key: CacheKey, snapshot: _Kept) -> None:
        """Share a confirmed list with the other replicas, when small enough."""
        packed = zlib.compress(snapshot.payload)
        if len(packed) > self.max_shared_entry_bytes:
            return
        from langgraph_api.cache import cache_set

        value = {"max_pages": snapshot.max_pages, "payload": base64.b64encode(packed).decode()}
        try:
            async with asyncio.timeout(_SHARED_WRITE_TIMEOUT):
                await cache_set(self._shared_key(key), value, _SHARED_FOR)
        except Exception:
            logger.warning("Shared changed-files cache write failed", exc_info=True)

    async def clear(self) -> None:
        """Discard retained snapshots."""
        with self._lock:
            self._kept.clear()
            self._payload_bytes = 0


CHANGED_FILES = ChangedFilesCache()
