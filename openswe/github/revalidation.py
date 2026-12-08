"""Conditional GitHub reads: a repeated GET asks whether its answer changed.

GitHub doesn't count a ``304 Not Modified`` against the token's primary rate limit,
so polling a pull request, its reviews, files or checks costs no quota until one of
them changes. Robin reads the same pull requests from every replica many times an
hour, which on its own used to exhaust the App installation's hourly quota.

Answers are kept in process and, when small enough, in the cache every replica
shares, so a read on one replica revalidates what another fetched.
"""

import asyncio
import base64
import hashlib
import logging
import threading
from collections import OrderedDict
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Self

import httpx2

from openswe.github.metering import INSTALLATION, REVALIDATED, MeteredTransport
from openswe.github.quota_gate import QuotaGate
from openswe.utils.http_pool import pooled_transport

logger = logging.getLogger(__name__)

_GITHUB_API_HOST = "api.github.com"
_SHARED_PREFIX = "openswe:github-etag:v2:"
# Polls repeat a read within minutes. The shared cache is Redis without eviction, so its
# footprint is bounded by entry size times the distinct installation reads in this window.
_SHARED_FOR = timedelta(minutes=10)
# A slow shared cache must cost less than the GitHub read it would save.
_SHARED_READ_TIMEOUT = 0.25
_SHARED_WRITE_TIMEOUT = 2.0
# Headers a 304 carries that are fresher than the kept answer's.
_REFRESHED_HEADERS = frozenset(
    {
        "date",
        "etag",
        "x-github-request-id",
        "x-ratelimit-limit",
        "x-ratelimit-remaining",
        "x-ratelimit-reset",
        "x-ratelimit-resource",
        "x-ratelimit-used",
    }
)


@dataclass(frozen=True, slots=True)
class _Kept:
    etag: str
    headers: httpx2.Headers
    # The body as it came over the wire, still encoded as ``headers`` say.
    raw: bytes

    def dump(self) -> dict[str, Any]:
        return {
            "etag": self.etag,
            "headers": [list(item) for item in self.headers.multi_items()],
            "raw": base64.b64encode(self.raw).decode(),
        }

    @classmethod
    def load(cls, value: object) -> Self | None:
        if not isinstance(value, dict):
            return None
        etag, headers, raw = value.get("etag"), value.get("headers"), value.get("raw")
        if not isinstance(etag, str) or not isinstance(headers, list) or not isinstance(raw, str):
            return None
        try:
            pairs = [(str(name), str(header)) for name, header in headers]
            return cls(etag, httpx2.Headers(pairs), base64.b64decode(raw, validate=True))
        except ValueError, TypeError:
            return None


class RevalidatingTransport(httpx2.AsyncBaseTransport):
    """Sends a GitHub GET with the ETag of the last answer and replays that answer on a 304.

    Only authenticated GETs to the REST API take part. Answers are keyed by the
    credential, the URL and the headers GitHub varies on. An App installation token's
    credential is its installation, so answers outlive the hourly token rotation and are
    shared by every replica's token; any other token's is a hash of the token itself.
    A kept answer is replayed only when GitHub answers ``304`` to the asking token's own
    request, and GitHub's ETag depends on who is asking, so a token never receives an
    answer it could not have read itself. A replayed answer is a 200 whose reason phrase
    stays ``Not Modified``, so request logs still show what GitHub said.

    Each process keeps up to ``max_bytes`` of answers, least recently used going first.
    An installation's answers up to ``max_shared_entry_bytes`` are also kept in the shared
    cache for ten minutes; other credentials' answers never leave the process. The shared
    cache is read under a short deadline and written in the background, so a slow or
    unreachable one only costs the full read it would save.
    """

    def __init__(
        self,
        inner: httpx2.AsyncBaseTransport,
        *,
        max_bytes: int = 64 * 1024 * 1024,
        max_entry_bytes: int = 1024 * 1024,
        max_shared_entry_bytes: int = 32 * 1024,
    ) -> None:
        self.inner = inner
        self.max_bytes = max_bytes
        self.max_entry_bytes = max_entry_bytes
        self.max_shared_entry_bytes = max_shared_entry_bytes
        self._kept: OrderedDict[str, _Kept] = OrderedDict()
        self._bytes = 0
        self._writes: set[asyncio.Task[None]] = set()
        # Each isolated-loop worker thread sends through this one transport.
        self._lock = threading.Lock()

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        key = self._key(request)
        if key is None:
            return await self.inner.handle_async_request(request)
        kept = self._get(key)
        shareable = self._installation(request) is not None
        shared = False
        if kept is None and shareable:
            kept = await self._read_shared(key)
            shared = kept is not None
        if kept is not None:
            request.headers["If-None-Match"] = kept.etag
        response = await self.inner.handle_async_request(request)
        if response.status_code == 304 and kept is not None:
            await response.aclose()
            if shared:
                self._put(key, kept)
            return self._replay(kept, response, request)
        etag = response.headers.get("ETag")
        if (
            response.status_code != 200
            or not etag
            or self._too_large(response)
            or not isinstance(response.stream, httpx2.AsyncByteStream)
        ):
            return response
        raw = b"".join([chunk async for chunk in response.stream])
        await response.aclose()
        if len(raw) <= self.max_entry_bytes:
            fresh = _Kept(etag, response.headers.copy(), raw)
            self._put(key, fresh)
            if shareable and len(raw) <= self.max_shared_entry_bytes:
                self._keep_shared_later(key, fresh)
        return httpx2.Response(
            200,
            headers=response.headers,
            content=raw,
            request=request,
            extensions=response.extensions,
        )

    async def aclose(self) -> None:
        # Every ``github_client`` shares this transport; closing one leaves it open.
        return None

    async def drain(self) -> None:
        """Wait for the shared-cache writes still in flight."""
        if self._writes:
            await asyncio.gather(*self._writes, return_exceptions=True)

    def clear(self) -> None:
        with self._lock:
            self._kept.clear()
            self._bytes = 0

    @staticmethod
    async def _read_shared(key: str) -> _Kept | None:
        from langgraph_api.cache import cache_get

        try:
            async with asyncio.timeout(_SHARED_READ_TIMEOUT):
                value: object = await cache_get(_SHARED_PREFIX + key)
        except Exception:
            logger.warning("GitHub revalidation cache read failed", exc_info=True)
            return None
        return _Kept.load(value)

    def _keep_shared_later(self, key: str, kept: _Kept) -> None:
        task = asyncio.create_task(self._keep_shared(key, kept))
        self._writes.add(task)
        task.add_done_callback(self._writes.discard)

    @staticmethod
    async def _keep_shared(key: str, kept: _Kept) -> None:
        from langgraph_api.cache import cache_set

        try:
            async with asyncio.timeout(_SHARED_WRITE_TIMEOUT):
                await cache_set(_SHARED_PREFIX + key, kept.dump(), _SHARED_FOR)
        except Exception:
            logger.warning("GitHub revalidation cache write failed", exc_info=True)

    @staticmethod
    def _installation(request: httpx2.Request) -> int | None:
        """The App installation a request's token belongs to; ``None`` for any other token."""
        installation = request.extensions.get(INSTALLATION)
        authorization = request.headers.get("Authorization", "")
        if (
            isinstance(installation, int)
            and MeteredTransport.token_kind(authorization) == "installation"
        ):
            return installation
        return None

    @classmethod
    def _credential(cls, request: httpx2.Request, authorization: str) -> str:
        installation = cls._installation(request)
        if installation is not None:
            return f"installation:{installation}"
        return f"token:{authorization}"

    @classmethod
    def _key(cls, request: httpx2.Request) -> str | None:
        authorization = request.headers.get("Authorization")
        if (
            request.method != "GET"
            or request.url.host != _GITHUB_API_HOST
            or not authorization
            or "If-None-Match" in request.headers
            or "Range" in request.headers
        ):
            return None
        varies = "\0".join(
            (
                cls._credential(request, authorization),
                str(request.url),
                request.headers.get("Accept", ""),
                request.headers.get("X-GitHub-Api-Version", ""),
            )
        )
        return hashlib.sha256(varies.encode()).hexdigest()

    def _too_large(self, response: httpx2.Response) -> bool:
        """A body declared larger than an entry may be passes through still streaming."""
        try:
            return int(response.headers.get("Content-Length", "0")) > self.max_entry_bytes
        except ValueError:
            return True

    @staticmethod
    def _replay(
        kept: _Kept, not_modified: httpx2.Response, request: httpx2.Request
    ) -> httpx2.Response:
        headers = kept.headers.copy()
        for name, value in not_modified.headers.items():
            if name.lower() in _REFRESHED_HEADERS:
                headers[name] = value
        return httpx2.Response(
            200,
            headers=headers,
            content=kept.raw,
            request=request,
            extensions={**not_modified.extensions, REVALIDATED: True},
        )

    def _get(self, key: str) -> _Kept | None:
        with self._lock:
            kept = self._kept.get(key)
            if kept is not None:
                self._kept.move_to_end(key)
            return kept

    def _put(self, key: str, kept: _Kept) -> None:
        with self._lock:
            if (previous := self._kept.pop(key, None)) is not None:
                self._bytes -= len(previous.raw)
            self._kept[key] = kept
            self._bytes += len(kept.raw)
            while self._bytes > self.max_bytes and self._kept:
                _, evicted = self._kept.popitem(last=False)
                self._bytes -= len(evicted.raw)


# Metering is outermost, so each request is logged once with what GitHub finally answered,
# held ones included; the gate reads a 304's refreshed quota headers off the replay.
GITHUB_TRANSPORT = MeteredTransport(QuotaGate(RevalidatingTransport(pooled_transport())))
