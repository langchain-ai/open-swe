"""What a model reply cost, priced from the workspace's LangSmith model price map.

LangSmith prices each traced call once its trace lands, which is too late and too far
away for an alert on one thread's spend. These are the same per-token prices, refreshed
hourly from the workspace's price map, so a reply's cost is known
as it is recorded. Long-context and service-tier rates are left out: Robin's replies
price at the base rates (on 11/30-12/07 they matched LangSmith's cost within 0.01% for
the models that make up 93% of spend), which is close enough for an alert.
"""

import asyncio
import logging
import math
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import ClassVar, Final, Self

from openswe.config import ENV
from openswe.utils.langsmith import async_langsmith_client

logger = logging.getLogger(__name__)

_PRICE_MAP_TTL_SECONDS: Final = 3600
# A failed refresh is retried soon while the pod has no map to price with, else later.
_COLD_RETRY_SECONDS: Final = 30
_REFRESH_RETRY_SECONDS: Final = 300
# Per page request. The map is ~14 pages; after the first they are fetched together.
_PAGE_TIMEOUT_SECONDS: Final = 5
_PAGE_SIZE: Final = 100
# An entry whose start time can't be read never takes effect.
_NEVER: Final = datetime.max.replace(tzinfo=UTC)


@dataclass(frozen=True)
class ModelPrice:
    """US dollars per token for each kind of token a reply reports."""

    prompt: float
    cache_read: float
    cache_write: float
    cache_write_1h: float
    completion: float

    @classmethod
    def from_entry(cls, entry: Mapping[str, object]) -> Self | None:
        """The entry's base rates; a missing cache rate is priced as an uncached token."""
        prompt = _rate(entry.get("prompt_cost"))
        completion = _rate(entry.get("completion_cost"))
        if prompt is None or completion is None:
            return None
        raw_details = entry.get("prompt_cost_details")
        details: Mapping[str, object] = raw_details if isinstance(raw_details, Mapping) else {}

        def detail(*keys: str, default: float) -> float:
            return next(
                (rate for key in keys if (rate := _rate(details.get(key))) is not None), default
            )

        cache_write = detail(
            "cache_creation", "cache_write", "ephemeral_5m_input_tokens", default=prompt
        )
        return cls(
            prompt=prompt,
            cache_read=detail("cache_read", default=prompt),
            cache_write=cache_write,
            cache_write_1h=detail(
                "ephemeral_1h_input_tokens", "ephemeral_1hr_input_tokens", default=cache_write
            ),
            completion=completion,
        )

    def cost(
        self,
        *,
        uncached: int,
        cache_read: int,
        cache_creation: int,
        cache_creation_1h: int = 0,
        output: int,
    ) -> float:
        cache_creation_1h = min(cache_creation_1h, cache_creation)
        return (
            uncached * self.prompt
            + cache_read * self.cache_read
            + (cache_creation - cache_creation_1h) * self.cache_write
            + cache_creation_1h * self.cache_write_1h
            + output * self.completion
        )

    def cache_miss_cost(
        self, *, uncached: int, cache_creation: int, cache_creation_1h: int = 0
    ) -> float:
        """What a reply's input cost beyond reading every input token from the cache."""
        cache_creation_1h = min(cache_creation_1h, cache_creation)
        return (
            uncached * (self.prompt - self.cache_read)
            + (cache_creation - cache_creation_1h) * (self.cache_write - self.cache_read)
            + cache_creation_1h * (self.cache_write_1h - self.cache_read)
        )


def _rate(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        rate = float(value)  # ty: ignore[invalid-argument-type]
    except TypeError, ValueError:
        return None
    return rate if math.isfinite(rate) and rate >= 0 else None


def _start_time(entry: Mapping[str, object]) -> datetime | None:
    """When the entry takes effect; an offset-less time is UTC, an unreadable one never."""
    start = entry.get("start_time")
    if not isinstance(start, str):
        return None
    try:
        parsed = datetime.fromisoformat(start)
    except ValueError:
        return _NEVER
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _next_start(entries: list[Mapping[str, object]], now: datetime) -> datetime | None:
    """The soonest entry still waiting to take effect, when matches can change."""
    upcoming = (
        start
        for entry in entries
        if (start := _start_time(entry)) is not None and now < start < _NEVER
    )
    return min(upcoming, default=None)


def _matches(entry: Mapping[str, object], model: str, provider: str, now: datetime) -> bool:
    """Whether LangSmith would price a base-rate call to ``model`` on ``provider`` with it.

    A provider-specific entry (Vertex, Bedrock) can match a bare model name too, so only
    entries for any provider or this one count. Entries above a prompt-size threshold
    price long contexts only, and one that takes effect later doesn't apply yet.
    """
    pattern = entry.get("match_pattern")
    if not isinstance(pattern, str) or entry.get("prompt_tokens_above") is not None:
        return False
    if (entry_provider := entry.get("provider")) and entry_provider != provider:
        return False
    if (start := _start_time(entry)) is not None and start > now:
        return False
    try:
        return re.search(pattern, model) is not None
    except re.error:
        return False


class ModelPrices:
    """The workspace's last complete LangSmith price map, in match priority order."""

    _entries: ClassVar[list[Mapping[str, object]]] = []
    _loaded: ClassVar[bool] = False
    _resolved: ClassVar[dict[tuple[str, str], ModelPrice | None]] = {}
    _refresh_after: ClassVar[float] = 0
    # A scheduled rate changes which entry matches without a refresh.
    _next_start: ClassVar[datetime | None] = None
    _refresh_task: ClassVar[asyncio.Task[None] | None] = None

    @classmethod
    async def get(cls, model: str, provider: str) -> ModelPrice | None:
        """Estimate a reply's price using the most recent complete map."""
        if time.monotonic() >= cls._refresh_after and (api_key := ENV.LANGSMITH_API_KEY.optional()):
            task = cls._refresh_task
            if task is None:
                task = cls._refresh_task = asyncio.create_task(cls._refresh(api_key))
            # Only a pod with no map yet waits. Otherwise replies keep the current map
            # while it refreshes, so a slow LangSmith never delays them.
            if not cls._loaded:
                await asyncio.shield(task)
        now = datetime.now(UTC)
        if cls._next_start is not None and now >= cls._next_start:
            cls._resolved.clear()
            cls._next_start = _next_start(cls._entries, now)
        key = (model, provider)
        if key not in cls._resolved:
            entry = next((row for row in cls._entries if _matches(row, model, provider, now)), None)
            cls._resolved[key] = ModelPrice.from_entry(entry) if entry is not None else None
        return cls._resolved[key]

    @classmethod
    async def _refresh(cls, api_key: str) -> None:
        try:
            entries = await cls._fetch(api_key)
        except Exception:  # noqa: BLE001
            logger.warning(
                "Model price map refresh failed", exc_info=True, extra={"has_map": cls._loaded}
            )
            retry = _REFRESH_RETRY_SECONDS if cls._loaded else _COLD_RETRY_SECONDS
            cls._refresh_after = time.monotonic() + retry
        else:
            cls._entries = entries
            cls._loaded = True
            cls._next_start = _next_start(entries, datetime.now(UTC))
            cls._resolved.clear()
            cls._refresh_after = time.monotonic() + _PRICE_MAP_TTL_SECONDS
        finally:
            cls._refresh_task = None

    @staticmethod
    async def _fetch(api_key: str) -> list[Mapping[str, object]]:
        """Read every page, the first alone for the total and the rest together."""
        endpoint = ENV.LANGSMITH_ENDPOINT.get()
        client = async_langsmith_client(api_key, endpoint)
        base = endpoint.rstrip("/").removesuffix("/api/v1").removesuffix("/api")

        async def page(offset: int) -> tuple[list[Mapping[str, object]], int]:
            async with asyncio.timeout(_PAGE_TIMEOUT_SECONDS):
                response = await client._arequest_with_retries(  # noqa: SLF001
                    "GET",
                    f"{base}/api/v1/model-price-map/",
                    params={"limit": _PAGE_SIZE, "offset": offset},
                    stop_after_attempt=1,
                )
            rows = response.json()
            if not isinstance(rows, list) or not all(isinstance(row, Mapping) for row in rows):
                raise ValueError("Incomplete LangSmith model price map")
            return rows, int(response.headers["X-Pagination-Total"])

        first, total = await page(0)
        offsets = range(_PAGE_SIZE, total, _PAGE_SIZE)
        async with asyncio.TaskGroup() as group:
            rest = [group.create_task(page(offset)) for offset in offsets]
        entries: list[Mapping[str, object]] = []
        for offset, (rows, page_total) in zip(
            [0, *offsets], [(first, total), *(task.result() for task in rest)], strict=True
        ):
            if page_total != total or len(rows) != min(_PAGE_SIZE, total - offset):
                raise ValueError("Incomplete LangSmith model price map")
            entries.extend(rows)
        return entries
