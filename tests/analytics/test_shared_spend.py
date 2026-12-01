import logging

import httpx2
import pytest

from openswe.analytics import shared_spend
from openswe.analytics.shared_spend import SharedKeySpend

POLICY_ID = "21a6a0f3-6122-45b9-bf48-f7305b11b618"


def _policy(**overrides: object) -> dict[str, object]:
    return {
        "id": POLICY_ID,
        "name": "bf4fc078-f5c5-4300-a584-aa4b93b4f3b9",
        "enabled": True,
        "subject_matchers": [{"key": "api_key_id", "value": "bf4fc078"}],
        "config": {"window": "monthly", "limit_usd": 90000},
        "current_spend_usd": 72000.5,
        **overrides,
    }


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEWAY_SPEND_POLICY_ID", POLICY_ID)
    monkeypatch.setenv("LANGSMITH_GATEWAY_API_KEY", "gateway-test-key")
    monkeypatch.setenv("LANGSMITH_ENDPOINT", "https://smith.example/")


def _serve(monkeypatch: pytest.MonkeyPatch, response: httpx2.Response) -> list[httpx2.Request]:
    seen: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return response

    monkeypatch.setattr(shared_spend, "pooled_transport", lambda: httpx2.MockTransport(respond))
    return seen


@pytest.mark.asyncio
@pytest.mark.usefixtures("configured")
@pytest.mark.parametrize(
    ("enabled", "spend", "alert_pct"),
    [(True, 72000.5, 80.0), (False, 87300.0, 0.0), (False, None, 0.0), (True, None, None)],
)
async def test_logs_spend_against_the_cap(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    enabled: bool,
    spend: float | None,
    alert_pct: float | None,
) -> None:
    seen = _serve(
        monkeypatch, httpx2.Response(200, json=_policy(enabled=enabled, current_spend_usd=spend))
    )
    with caplog.at_level(logging.INFO, logger=shared_spend.logger.name):
        await SharedKeySpend.sample(None)  # type: ignore[arg-type]

    [request] = seen
    assert str(request.url) == (
        f"https://smith.example/api/v1/platform/gateway-policies/{POLICY_ID}"
    )
    assert request.headers["x-api-key"] == "gateway-test-key"
    records = [r for r in caplog.records if r.message == "Gateway spend"]
    if alert_pct is None:
        assert not records
        return
    [record] = records
    assert record.gateway_spend_policy_id == POLICY_ID
    assert record.gateway_spend_policy_enabled is enabled
    assert record.gateway_spend_window == "monthly"
    assert record.gateway_spend_usd == spend
    assert record.gateway_spend_limit_usd == 90000.0
    assert record.gateway_spend_used_pct == alert_pct
    assert record.gateway_spend_resets_at


@pytest.mark.asyncio
@pytest.mark.usefixtures("configured")
@pytest.mark.parametrize("status", [401, 403, 500])
async def test_a_failed_read_logs_a_warning_and_no_spend(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    _serve(monkeypatch, httpx2.Response(status, json={"detail": "nope"}))
    with caplog.at_level(logging.INFO, logger=shared_spend.logger.name):
        await SharedKeySpend.sample(None)  # type: ignore[arg-type]

    assert not [r for r in caplog.records if r.message == "Gateway spend"]
    [warning] = [r for r in caplog.records if r.message == "Gateway spend sample failed"]
    assert warning.status_code == status


@pytest.mark.asyncio
async def test_does_nothing_without_a_policy(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("GATEWAY_SPEND_POLICY_ID", raising=False)
    seen = _serve(monkeypatch, httpx2.Response(200, json=_policy()))
    with caplog.at_level(logging.INFO, logger=shared_spend.logger.name):
        await SharedKeySpend.sample(None)  # type: ignore[arg-type]

    assert seen == []
    assert not caplog.records
