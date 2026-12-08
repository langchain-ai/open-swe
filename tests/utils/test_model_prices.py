import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, tzinfo
from types import SimpleNamespace
from typing import Self

import pytest

from openswe.utils import model_prices
from openswe.utils.model_prices import ModelPrice, ModelPrices

_ANY = ["model", "model_name", "model_id", "model_path", "endpoint_name"]
_VERTEX_OPUS = (
    r"^(((projects/[^/]+/locations/[^/]+/)?publishers/anthropic/models/)|(anthropic/))?"
    r"claude\-opus\-5\-5(@[0-9]{8})?$"
)

# LangSmith's entries for claude-opus-5-5, in its match order (12/07): Vertex's come
# first and match the bare name too; one prices only prompts above 200k tokens.
OPUS_ENTRIES: list[dict[str, object]] = [
    {
        "name": "google_vertex_ai_claude-opus-5-5",
        "start_time": "2026-10-27T00:00:00+00:00",
        "match_path": _ANY,
        "match_pattern": _VERTEX_OPUS,
        "prompt_cost": 8e-6,
        "completion_cost": 4e-5,
        "prompt_cost_details": {"cache_read": 4e-7},
        "provider": "google_vertex_ai",
        "prompt_tokens_above": 200000,
    },
    {
        "name": "google_vertex_ai_claude-opus-5-5",
        "start_time": "2026-10-27T00:00:00+00:00",
        "match_path": _ANY,
        "match_pattern": _VERTEX_OPUS,
        "prompt_cost": 4e-6,
        "completion_cost": 2e-5,
        "prompt_cost_details": {"cache_read": 2e-7},
        "provider": "google_vertex_ai",
        "prompt_tokens_above": None,
    },
    {
        "name": "claude-opus-5-5 (next price)",
        "start_time": "2999-01-01T00:00:00+00:00",
        "match_path": _ANY,
        "match_pattern": r"^claude\-opus\-5\-5(-\d{8}|-latest)?$",
        "prompt_cost": 1.0,
        "completion_cost": 1.0,
        "prompt_cost_details": {},
        "provider": None,
        "prompt_tokens_above": None,
    },
    {
        "name": "claude-opus-5-5",
        "start_time": None,
        "match_path": _ANY,
        "match_pattern": r"^claude\-opus\-5\-5(-\d{8}|-latest)?$",
        "prompt_cost": 4e-6,
        "completion_cost": 2e-5,
        "prompt_cost_details": {
            "cache_read": 2e-7,
            "ephemeral_5m_input_tokens": 5e-6,
            "ephemeral_1h_input_tokens": 8e-6,
            "batch": 2e-6,
        },
        "completion_cost_details": {"batch": 1e-5},
        "provider": None,
        "prompt_tokens_above": None,
    },
]


KIMI_MODEL = "accounts/fireworks/models/kimi-k3p1-pro"
KIMI_ENTRY = {
    "name": "Kimi K3.1 Pro",
    "match_pattern": r"^accounts/fireworks/models/kimi\-k3p1\-pro$",
    "prompt_cost": "0.000002",
    "completion_cost": "0.00001",
    "prompt_cost_details": {"cache_read": "0.0000002"},
}


class _Response:
    def __init__(self, body: object, total: int) -> None:
        self._body = body
        self.headers = {"X-Pagination-Total": str(total)}

    def json(self) -> object:
        return self._body


class _Client:
    def __init__(self, body: object = None, error: Exception | None = None) -> None:
        self.body = OPUS_ENTRIES if body is None else body
        self.error = error
        self.offsets: list[int] = []
        self.fail_at_offset = 0
        self.gate: asyncio.Event | None = None
        self.gate_from_offset = 0
        self.in_flight = 0
        self.max_in_flight = 0

    async def _arequest_with_retries(
        self, _method: str, _url: str, *, params: dict[str, int], stop_after_attempt: int
    ) -> _Response:
        offset = params["offset"]
        self.offsets.append(offset)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.gate is not None and offset >= self.gate_from_offset:
                await self.gate.wait()
        finally:
            self.in_flight -= 1
        if self.error is not None and offset >= self.fail_at_offset:
            raise self.error
        if not isinstance(self.body, list):
            return _Response(self.body, 0)
        return _Response(self.body[offset : offset + params["limit"]], len(self.body))


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Client]:
    fake = _Client()
    monkeypatch.setenv("LANGSMITH_API_KEY", "ls-key")
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://api.smith.langchain.com")
    monkeypatch.setattr(model_prices, "async_langsmith_client", lambda *_: fake)
    monkeypatch.setattr(ModelPrices, "_entries", [])
    monkeypatch.setattr(ModelPrices, "_loaded", False)
    monkeypatch.setattr(ModelPrices, "_refresh_task", None)
    monkeypatch.setattr(ModelPrices, "_resolved", {})
    monkeypatch.setattr(ModelPrices, "_refresh_after", 0)
    monkeypatch.setattr(ModelPrices, "_next_start", None)
    yield fake


async def _refreshed() -> None:
    """Let a background refresh finish."""
    if (task := ModelPrices._refresh_task) is not None:  # noqa: SLF001
        await task


async def test_a_model_is_priced_by_the_entry_langsmith_bills_it_with(client: _Client) -> None:
    """Another provider's, a long-context and a future entry are passed over."""
    price = await ModelPrices.get("claude-opus-5-5", "anthropic")

    assert price == ModelPrice(
        prompt=4e-6, cache_read=2e-7, cache_write=5e-6, cache_write_1h=8e-6, completion=2e-5
    )


async def test_a_provider_specific_entry_prices_its_own_provider(client: _Client) -> None:
    price = await ModelPrices.get("claude-opus-5-5", "google_vertex_ai")

    assert price is not None and price.cache_read == 2e-7 and price.cache_write == 4e-6


def test_a_week_of_opus_replies_prices_as_langsmith_billed_them() -> None:
    """11/30-12/07 Opus 5.5 token totals price within a cent of LangSmith's $22,795.46."""
    price = ModelPrice.from_entry(OPUS_ENTRIES[-1])
    assert price is not None

    cost = price.cost(
        uncached=38_367_508_132 - 35_627_156_326 - 2_715_098_358,
        cache_read=35_627_156_326,
        cache_creation=2_715_098_358,
        output=99_676_386,
    )

    assert cost == pytest.approx(22_795.46, abs=0.01)


def test_hour_long_cache_writes_price_at_their_own_rate() -> None:
    price = ModelPrice(
        prompt=4e-6, cache_read=2e-7, cache_write=5e-6, cache_write_1h=8e-6, completion=2e-5
    )

    cost = price.cost(
        uncached=0, cache_read=0, cache_creation=1_000, cache_creation_1h=400, output=0
    )

    assert cost == pytest.approx(600 * 5e-6 + 400 * 8e-6)


def test_an_entry_without_cache_rates_prices_cached_tokens_as_uncached() -> None:
    price = ModelPrice.from_entry({"prompt_cost": "3e-06", "completion_cost": 1.5e-5})

    assert price == ModelPrice(
        prompt=3e-6, cache_read=3e-6, cache_write=3e-6, cache_write_1h=3e-6, completion=1.5e-5
    )


@pytest.mark.parametrize(
    "entry",
    [
        {"prompt_cost": None, "completion_cost": 1e-5},
        {"prompt_cost": "free", "completion_cost": 1e-5},
        {"prompt_cost": -1, "completion_cost": 1e-5},
        {"prompt_cost": True, "completion_cost": 1e-5},
    ],
)
def test_an_entry_without_usable_rates_prices_nothing(entry: dict[str, object]) -> None:
    assert ModelPrice.from_entry(entry) is None


async def test_a_price_is_looked_up_once_an_hour(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1_000.0
    monkeypatch.setattr(model_prices, "time", SimpleNamespace(monotonic=lambda: now))

    first = await ModelPrices.get("claude-opus-5-5", "anthropic")
    now += 3_599
    assert await ModelPrices.get("claude-opus-5-5", "anthropic") == first
    assert len(client.offsets) == 1

    now += 2
    await ModelPrices.get("claude-opus-5-5", "anthropic")
    await _refreshed()
    assert len(client.offsets) == 2


async def test_concurrent_models_share_a_paginated_refresh(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(model_prices, "_PAGE_SIZE", len(OPUS_ENTRIES))
    client.body = [*OPUS_ENTRIES, KIMI_ENTRY]
    client.gate = asyncio.Event()
    opus = asyncio.create_task(ModelPrices.get("claude-opus-5-5", "anthropic"))
    kimi = asyncio.create_task(ModelPrices.get(KIMI_MODEL, "fireworks"))
    await asyncio.sleep(0)
    client.gate.set()

    opus_price, kimi_price = await asyncio.gather(opus, kimi)

    assert opus_price is not None and opus_price.prompt == 4e-6
    assert kimi_price is not None and kimi_price.prompt == 2e-6
    assert client.offsets == [0, len(OPUS_ENTRIES)]


async def test_a_partial_refresh_keeps_the_last_good_map_and_retries(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(model_prices, "_PAGE_SIZE", len(OPUS_ENTRIES))
    now = 1_000.0
    monkeypatch.setattr(model_prices, "time", SimpleNamespace(monotonic=lambda: now))
    client.body = [*OPUS_ENTRIES, KIMI_ENTRY]
    opus = await ModelPrices.get("claude-opus-5-5", "anthropic")
    assert opus is not None

    now += 3_600
    client.body = [{**row, "prompt_cost": 1.0} for row in OPUS_ENTRIES] + [KIMI_ENTRY]
    client.error = RuntimeError("LangSmith is down")
    client.fail_at_offset = len(OPUS_ENTRIES)
    assert await ModelPrices.get("claude-opus-5-5", "anthropic") == opus
    await _refreshed()
    kimi = await ModelPrices.get(KIMI_MODEL, "fireworks")
    assert kimi is not None and kimi.prompt == 2e-6

    now += 299
    client.error = None
    await ModelPrices.get("claude-opus-5-5", "anthropic")
    assert ModelPrices._refresh_task is None  # noqa: SLF001

    now += 1
    assert await ModelPrices.get("claude-opus-5-5", "anthropic") == opus
    await _refreshed()
    updated = await ModelPrices.get("claude-opus-5-5", "anthropic")
    assert updated is not None and updated.prompt == 1.0


async def test_pages_after_the_first_are_fetched_together(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(model_prices, "_PAGE_SIZE", 1)
    client.body = [*OPUS_ENTRIES, KIMI_ENTRY]
    client.gate = asyncio.Event()
    client.gate_from_offset = 1
    pricing = asyncio.create_task(ModelPrices.get(KIMI_MODEL, "fireworks"))
    async with asyncio.timeout(1):
        while len(client.offsets) < len(client.body):
            await asyncio.sleep(0)
    client.gate.set()

    kimi = await pricing

    assert kimi is not None and kimi.prompt == 2e-6
    assert sorted(client.offsets) == list(range(len(client.body)))
    assert client.max_in_flight == len(client.body) - 1


async def test_a_pod_without_a_map_retries_a_stalled_refresh_in_30_seconds(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page that hangs times out on its own instead of stalling every reply."""
    monkeypatch.setattr(model_prices, "_PAGE_TIMEOUT_SECONDS", 0.01)
    now = 1_000.0
    monkeypatch.setattr(model_prices, "time", SimpleNamespace(monotonic=lambda: now))
    client.gate = asyncio.Event()

    assert await ModelPrices.get("claude-opus-5-5", "anthropic") is None
    now += 29
    assert await ModelPrices.get("claude-opus-5-5", "anthropic") is None
    assert client.offsets == [0]

    now += 1
    client.gate.set()
    price = await ModelPrices.get("claude-opus-5-5", "anthropic")
    assert price is not None and price.prompt == 4e-6


async def test_a_pod_with_a_map_prices_replies_while_it_refreshes(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1_000.0
    monkeypatch.setattr(model_prices, "time", SimpleNamespace(monotonic=lambda: now))
    opus = await ModelPrices.get("claude-opus-5-5", "anthropic")

    now += 3_600
    client.body = [{**row, "prompt_cost": 1.0} for row in OPUS_ENTRIES]
    client.gate = asyncio.Event()
    during = await asyncio.wait_for(ModelPrices.get("claude-opus-5-5", "anthropic"), 1)
    assert during == opus

    client.gate.set()
    await _refreshed()
    after = await ModelPrices.get("claude-opus-5-5", "anthropic")
    assert after is not None and after.prompt == 1.0


async def test_a_scheduled_rate_applies_once_it_takes_effect(
    client: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rate that starts between refreshes is used from its start, not the next refresh."""

    class _Clock(datetime):
        current = datetime(2026, 12, 7, 23, 59, tzinfo=UTC)

        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:  # noqa: ARG003
            return cls.current

    monkeypatch.setattr(model_prices, "datetime", _Clock)
    client.body = [
        {**KIMI_ENTRY, "start_time": "2026-12-08T00:00:00", "prompt_cost": 3e-6},
        KIMI_ENTRY,
    ]
    before = await ModelPrices.get(KIMI_MODEL, "fireworks")
    assert before is not None and before.prompt == 2e-6

    _Clock.current = datetime(2026, 12, 8, 0, 1, tzinfo=UTC)
    after = await ModelPrices.get(KIMI_MODEL, "fireworks")

    assert after is not None and after.prompt == 3e-6
    assert client.offsets == [0]


@pytest.mark.parametrize("body", [[], {"detail": "nope"}])
async def test_a_model_with_no_rates_is_not_priced(client: _Client, body: object) -> None:
    client.body = body

    assert await ModelPrices.get("claude-opus-5-5", "anthropic") is None


async def test_no_api_key_prices_nothing(client: _Client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LANGSMITH_API_KEY")

    assert await ModelPrices.get("claude-opus-5-5", "anthropic") is None
    assert client.offsets == []
