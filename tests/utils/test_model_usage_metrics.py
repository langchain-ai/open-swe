import logging
import socket
from collections.abc import Iterator

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from openswe.utils.model_prices import ModelPrice, ModelPrices
from openswe.utils.model_usage_metrics import CallPosition, ModelUsageMetrics

# gemini-4-carbon's base rates in LangSmith's price map, per token.
CARBON = ModelPrice(
    prompt=4e-6, cache_read=2e-7, cache_write=4e-6, cache_write_1h=4e-6, completion=2e-5
)


@pytest.fixture(autouse=True)
def prices(monkeypatch: pytest.MonkeyPatch) -> dict[str, ModelPrice]:
    """LangSmith's price map, as the models it prices."""
    known = {"gemini-4-carbon": CARBON}

    async def get(model: str, _provider: str) -> ModelPrice | None:
        return known.get(model)

    monkeypatch.setattr(ModelPrices, "get", get)
    return known


@pytest.fixture
def dogstatsd(monkeypatch: pytest.MonkeyPatch) -> Iterator[socket.socket]:
    """A DogStatsD stand-in on loopback, which the process's socket sends to."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    listener.bind(("127.0.0.1", 0))
    listener.settimeout(2)
    monkeypatch.delenv("DD_DOGSTATSD_URL", raising=False)
    monkeypatch.delenv("DD_AGENT_HOST", raising=False)
    monkeypatch.setenv("DD_DOGSTATSD_PORT", str(listener.getsockname()[1]))
    monkeypatch.setenv("OPENSWE_ENV", "production")
    monkeypatch.setattr(ModelUsageMetrics, "_socket", None)
    yield listener
    listener.close()
    if ModelUsageMetrics._socket is not None:
        ModelUsageMetrics._socket.close()


@pytest.mark.parametrize(
    ("position", "input_tokens", "cache_read", "cache_creation", "large_context_miss"),
    [
        ("first", 30_000, 20_000, 4_000, 0),
        ("followup", 366_991, 0, 0, 1),
        ("followup", 377_821, 366_992, 0, 0),
        ("followup", 381_309, 377_822, 0, 0),
        ("followup", 663_361, 32_731, 630_626, 1),
        ("followup", 99_999, 0, 99_999, 0),
        ("followup", 100_000, 19_999, 80_001, 1),
        ("followup", 100_000, 20_000, 80_000, 0),
        ("first", 100_000, 0, 100_000, 0),
        ("subagent", 100_000, 0, 100_000, 0),
    ],
)
async def test_a_reply_counts_its_uncached_input_apart_from_the_cache(
    dogstatsd: socket.socket,
    caplog: pytest.LogCaptureFixture,
    position: CallPosition,
    input_tokens: int,
    cache_read: int,
    cache_creation: int,
    large_context_miss: int,
) -> None:
    """``input_tokens`` includes the cache's tokens: the uncached part is what is left."""
    caplog.set_level(logging.INFO, logger="openswe.utils.model_usage_metrics")
    reply = AIMessage(
        id="reply-1",
        content="private reply content",
        usage_metadata={
            "input_tokens": input_tokens,
            "output_tokens": 10,
            "total_tokens": input_tokens + 10,
            "input_token_details": {
                "cache_read": cache_read,
                "cache_creation": cache_creation,
            },
        },
        response_metadata={
            "model_provider": "google_genai",
            "model_name": "gemini-4-carbon",
            "open_swe_invocation_id": "invocation-1",
            "open_swe_model_route": "performance",
            "open_swe_model_route_kept": False,
            "open_swe_model_experiment": "router",
        },
    )

    await ModelUsageMetrics.record(
        [HumanMessage(content="private prompt"), AIMessage(content="no usage"), reply],
        position=position,
        thread_id="thread-1",
        billed_robin_user_id="user-1",
    )

    tags = (
        "openswe_env:production,provider:google_genai,model:gemini-4-carbon,"
        f"call_position:{position},model_route:performance,model_experiment:router"
    )
    uncached = input_tokens - cache_read - cache_creation
    assert dogstatsd.recv(4096).decode().splitlines() == [
        f"openswe_model_usage_tokens:{uncached}|c|#token_type:input,{tags}",
        f"openswe_model_usage_tokens:{cache_read}|c|#token_type:cache_read,{tags}",
        f"openswe_model_usage_tokens:{cache_creation}|c|#token_type:cache_creation,{tags}",
        f"openswe_model_usage_calls:1|c|#{tags}",
        f"openswe_model_large_context_cache_misses:{large_context_miss}|c|#{tags}",
    ]
    observed = [r for r in caplog.records if r.message == "Model usage observed"]
    assert len(observed) == 2
    assert observed[0].__dict__["usage_present"] is False
    assert observed[0].__dict__["input_tokens"] == 0
    assert observed[0].__dict__["cost_usd"] is None
    assert (
        observed[1].__dict__.items()
        >= {
            "usage_present": True,
            "input_tokens": input_tokens,
            "uncached_input_tokens": uncached,
            "cache_read_tokens": cache_read,
            "cache_creation_tokens": cache_creation,
            "provider": "google_genai",
            "model": "gemini-4-carbon",
            "call_position": position,
            "openswe_env": "production",
            "thread_id": "thread-1",
            "reply_id": "reply-1",
            "invocation_id": "invocation-1",
            "output_tokens": 10,
            "billed_robin_user_id": "user-1",
            "model_failure": None,
            "model_route": "performance",
            "model_route_kept": False,
            "model_experiment": "router",
        }.items()
    )
    assert observed[1].__dict__["cost_usd"] == pytest.approx(
        uncached * 4e-6 + cache_read * 2e-7 + cache_creation * 4e-6 + 10 * 2e-5
    )
    assert "private" not in caplog.text


async def test_an_uncached_reply_still_counts_zero_cache_tokens(
    dogstatsd: socket.socket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A group that never hits the cache keeps every token type's series, at zero."""
    monkeypatch.setenv("OPENSWE_ENV", "prod")
    reply = AIMessage(
        content="done",
        usage_metadata={"input_tokens": 30_000, "output_tokens": 10, "total_tokens": 30_010},
        response_metadata={"model_provider": "openai", "model_name": "gpt-6.1"},
    )

    await ModelUsageMetrics.record([reply], position="first")

    tags = (
        "openswe_env:production,provider:openai,model:gpt-6.1,call_position:first,"
        "model_route:none,model_experiment:none"
    )
    assert dogstatsd.recv(4096).decode().splitlines() == [
        f"openswe_model_usage_tokens:30000|c|#token_type:input,{tags}",
        f"openswe_model_usage_tokens:0|c|#token_type:cache_read,{tags}",
        f"openswe_model_usage_tokens:0|c|#token_type:cache_creation,{tags}",
        f"openswe_model_usage_calls:1|c|#{tags}",
        f"openswe_model_large_context_cache_misses:0|c|#{tags}",
    ]


@pytest.mark.parametrize("agent", ["unconfigured", "bad_host", "closed_socket"])
async def test_a_reply_never_raises_into_its_report_without_an_agent(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    agent: str,
) -> None:
    """Usage stays observable, while only configured transport failures warn."""
    monkeypatch.setattr(ModelUsageMetrics, "_socket", None)
    for key in ("DD_API_KEY", "DD_DOGSTATSD_URL", "DD_AGENT_HOST", "DD_DOGSTATSD_PORT"):
        monkeypatch.delenv(key, raising=False)
    sender = None
    if agent == "bad_host":
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        monkeypatch.setattr(socket, "socket", lambda *_args: sender)
        monkeypatch.setenv("DD_AGENT_HOST", "not a host")
    elif agent == "closed_socket":
        monkeypatch.setenv("DD_API_KEY", "configured")
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender.close()
        monkeypatch.setattr(ModelUsageMetrics, "_socket", sender)
    caplog.set_level(logging.INFO, logger="openswe.utils.model_usage_metrics")
    reply = AIMessage(
        id="reply-1",
        content="done",
        usage_metadata={"input_tokens": 5, "output_tokens": 1, "total_tokens": 6},
    )

    await ModelUsageMetrics.record([reply], position="followup", thread_id="thread-1")

    observed = [r for r in caplog.records if r.message == "Model usage observed"]
    assert len(observed) == 1
    assert observed[0].__dict__["uncached_input_tokens"] == 5
    failures = [r for r in caplog.records if r.levelno >= logging.WARNING]
    if agent == "unconfigured":
        assert not failures
        assert ModelUsageMetrics._socket is None
    else:
        assert sender is not None and sender.fileno() == -1
        assert len(failures) == 1
        assert failures[0].message == "Model usage metrics were not sent"
        assert failures[0].exc_info is not None
        assert failures[0].__dict__["thread_id"] == "thread-1"
        assert failures[0].__dict__["reply_id"] == "reply-1"


async def test_anthropic_cache_writes_use_their_ttl_rates(
    prices: dict[str, ModelPrice], caplog: pytest.LogCaptureFixture
) -> None:
    prices["claude-opus-5-5"] = ModelPrice(
        prompt=4e-6, cache_read=4e-7, cache_write=5e-6, cache_write_1h=8e-6, completion=2e-5
    )
    caplog.set_level(logging.INFO, logger="openswe.utils.model_usage_metrics")
    reply = AIMessage(
        content="done",
        usage_metadata={
            "input_tokens": 660_000,
            "output_tokens": 0,
            "total_tokens": 660_000,
            "input_token_details": {
                "cache_read": 50_000,
                "cache_creation": 0,
                "ephemeral_5m_input_tokens": 100_000,
                "ephemeral_1h_input_tokens": 500_000,
            },
        },
        response_metadata={"model_provider": "anthropic", "model_name": "claude-opus-5-5"},
    )

    await ModelUsageMetrics.record([reply], position="followup")

    (observed,) = [r for r in caplog.records if r.message == "Model usage observed"]
    assert observed.__dict__["cost_usd"] == pytest.approx(4.56)
    # What the uncached input and both cache writes cost over cache reads.
    assert observed.__dict__["cache_miss_cost_usd"] == pytest.approx(
        10_000 * 3.6e-6 + 100_000 * 4.6e-6 + 500_000 * 7.6e-6
    )
    assert observed.__dict__["uncached_input_tokens"] == 10_000
    assert observed.__dict__["cache_creation_tokens"] == 600_000


async def test_a_model_langsmith_does_not_price_logs_no_cost(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unpriced reply carries no cost rather than $0, so it never lowers a thread's sum."""
    caplog.set_level(logging.INFO, logger="openswe.utils.model_usage_metrics")
    reply = AIMessage(
        content="done",
        usage_metadata={"input_tokens": 30_000, "output_tokens": 10, "total_tokens": 30_010},
        response_metadata={"model_provider": "openai", "model_name": "gpt-unpriced"},
    )

    await ModelUsageMetrics.record([reply], position="first", thread_id="thread-1")

    (observed,) = [r for r in caplog.records if r.message == "Model usage observed"]
    assert observed.__dict__["cost_usd"] is None
    assert observed.__dict__["cache_miss_cost_usd"] is None
    assert observed.__dict__["billed_robin_user_id"] is None


async def test_a_reply_robin_stopped_before_calling_a_model_logs_why(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Robin's own message for a run it stopped carries no usage; the log says why."""
    caplog.set_level(logging.INFO, logger="openswe.utils.model_usage_metrics")
    reply = AIMessage(
        content="Robin couldn't get your LangSmith login from LangSmith just now.",
        response_metadata={"open_swe_model_failure": "model_access"},
    )

    await ModelUsageMetrics.record([reply], position="followup", thread_id="thread-1")

    (observed,) = [r for r in caplog.records if r.message == "Model usage observed"]
    assert (
        observed.__dict__.items()
        >= {
            "model_failure": "model_access",
            "model": "unknown",
            "usage_present": False,
            "cost_usd": None,
        }.items()
    )
