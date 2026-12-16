import json
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import httpx
import httpx2
import pytest
from fastapi import FastAPI

from openswe.analytics import gateway, gateway_history, routes
from openswe.analytics.gateway_history import GatewaySpendHistory
from openswe.dashboard import oauth
from openswe.dashboard.langsmith_login import LangSmithLogin
from openswe.dashboard.principal import LangSmithCaller

TOTAL = gateway_history._TOTAL
ROUTES = gateway_history._ROUTES


@pytest.fixture
def history(monkeypatch):
    """The gateway workspace, today, and an empty cache; returns the requests made."""
    gateway_history._KEPT.clear()
    monkeypatch.setattr(gateway_history, "langsmith_issuer", lambda: "https://smith.example")

    async def workspace():
        return "workspace-1"

    monkeypatch.setattr(gateway_history, "resolve_tenant_id", workspace)
    monkeypatch.setattr(
        gateway_history,
        "datetime",
        Mock(wraps=datetime, now=Mock(return_value=datetime(2026, 12, 7, 15, 23, tzinfo=UTC))),
    )
    requests: list[httpx2.Request] = []
    return requests


def _serve(monkeypatch, requests, *, projects=None, points=(), status=200):
    def respond(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        if request.url.path == "/sessions":
            return httpx2.Response(
                status, json=[{"id": "project-1"}] if projects is None else projects
            )
        assert request.url.path == "/charts/preview"
        return httpx2.Response(200, json={"data": list(points)})

    monkeypatch.setattr(gateway_history, "pooled_transport", lambda: httpx2.MockTransport(respond))


def _point(series: str, day: str, value: float | None, group: str | None = None) -> dict:
    return {"series_id": series, "timestamp": f"{day}T00:00:00", "value": value, "group": group}


@pytest.mark.asyncio
async def test_daily_robin_spend_splits_auto_from_everything_else(
    monkeypatch, langsmith_users, history
):
    user = langsmith_users.add("alice")
    _serve(
        monkeypatch,
        history,
        points=[
            _point(TOTAL, "2026-12-06", 10.5),
            _point(ROUTES, "2026-12-06", 6.25, "auto"),
            _point(ROUTES, "2026-12-06", 3.0, "default"),
            _point(TOTAL, "2026-12-07", 2.0),
            _point(ROUTES, "2026-12-07", None, "auto"),
        ],
    )

    result = await GatewaySpendHistory.for_person(
        gateway.DashboardPrincipal("github", "alice", user.id)
    )

    assert result.status == "ready"
    assert len(result.days) == gateway_history.DAYS
    assert result.days[0].day.isoformat() == "2026-11-08"
    assert [(d.day.isoformat(), d.auto_usd, d.other_usd) for d in result.days[-2:]] == [
        # Calls without a route count as everything else, as the person's own caps do.
        ("2026-12-06", Decimal("6.25"), Decimal("4.25")),
        ("2026-12-07", Decimal(0), Decimal("2.0")),
    ]
    sessions, chart = history
    for request in history:
        assert request.headers["authorization"] == "Bearer langsmith-test-token"
        assert request.headers["x-tenant-id"] == "workspace-1"
    assert dict(sessions.url.params) == {"name": "gateway", "limit": "1"}
    body = json.loads(chart.content)
    assert body["bucket_info"] == {
        "start_time": "2026-11-08T00:00:00+00:00",
        "end_time": "2026-12-08T00:00:00+00:00",
        "stride": {"days": 1},
    }
    total, routes = body["chart"]["series"]
    assert total["filters"]["session"] == ["project-1"]
    assert '"gateway.user_id"), eq(metadata_value, "ls-alice")' in total["filters"]["filter"]
    assert '"gateway.service"), eq(metadata_value, "robin")' in total["filters"]["filter"]
    assert routes["filters"] == total["filters"]
    assert routes["group_by"] == {"attribute": "metadata", "path": "gateway.model_route"}

    # A reload within five minutes checks the person can still see the project, and
    # keeps the chart query.
    again = await GatewaySpendHistory.for_person(
        gateway.DashboardPrincipal("github", "alice", user.id)
    )
    assert again == result
    assert [request.url.path for request in history[2:]] == ["/sessions"]

    _serve(
        monkeypatch,
        history,
        points=[_point(TOTAL, "2026-12-07", 2.0)],
    )
    different = await GatewaySpendHistory.for_person(
        gateway.DashboardPrincipal("github", "alice", user.id), "24h"
    )
    assert len(different.hours) == 25
    assert different.hours[-1].hour == datetime(2026, 12, 7, 15, tzinfo=UTC)
    assert different.hours[9].other_usd == Decimal("2.0")
    assert not different.days
    assert json.loads(history[4].content)["bucket_info"] == {
        "start_time": "2026-12-06T15:23:00+00:00",
        "end_time": "2026-12-07T15:23:00+00:00",
        "stride": {"hours": 1},
    }

    # Once LangSmith stops listing the project to them, what was kept is not served.
    _serve(monkeypatch, history, projects=[])
    revoked = await GatewaySpendHistory.for_person(
        gateway.DashboardPrincipal("github", "alice", user.id)
    )
    assert revoked.status == "unavailable"
    assert [request.url.path for request in history[5:]] == ["/sessions"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("period", "start_day", "count"), [("7d", "2026-11-30", 7), ("30d", "2026-11-07", 30)]
)
async def test_rolling_daily_buckets_keep_their_start_time(
    monkeypatch, langsmith_users, history, period, start_day, count
):
    user = langsmith_users.add("alice")
    _serve(
        monkeypatch,
        history,
        points=[{"series_id": TOTAL, "timestamp": "2026-12-06T15:23:00Z", "value": 2.0}],
    )
    result = await GatewaySpendHistory.for_person(
        gateway.DashboardPrincipal("github", "alice", user.id), period
    )

    bucket_info = json.loads(history[-1].content)["bucket_info"]
    assert bucket_info == {
        "start_time": f"{start_day}T15:23:00+00:00",
        "end_time": "2026-12-07T15:23:00+00:00",
        "stride": {"days": 1},
    }
    assert len(result.days) == count
    assert result.days[0].starts_at == datetime.fromisoformat(bucket_info["start_time"])
    assert result.days[-1].starts_at == datetime(2026, 12, 6, 15, 23, tzinfo=UTC)
    assert result.days[-1].other_usd == Decimal("2.0")


@pytest.mark.asyncio
async def test_langsmith_only_session_does_not_report_zero_for_an_unlisted_project(
    monkeypatch, langsmith_users, history
):
    user = langsmith_users.add("alice")
    user.identities = [identity for identity in user.identities if identity.provider != "github"]
    _serve(monkeypatch, history, projects=[])
    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "gateway-history-test-signing-secret")
    token = oauth.issue_session(
        login=f"user:{user.id}",
        email=None,
        avatar_url=None,
        user_id=str(user.id),
        provider="langsmith",
        langsmith_subject="ls-alice",
    )
    app = FastAPI()
    app.include_router(routes.router, prefix="/dashboard/api")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        client.cookies.set(oauth.COOKIE_NAME, token)
        response = await client.get("/dashboard/api/analytics/gateway-spend/history")
        restricted = await client.get("/dashboard/api/analytics/pr-merge-rate-by-model")

    assert response.status_code == 200
    assert response.json() == {"status": "unavailable", "days": []}
    assert restricted.status_code == 403
    assert [request.url.path for request in history] == ["/sessions"]


@pytest.mark.asyncio
@pytest.mark.parametrize("credential", ["stored", "request"])
@pytest.mark.parametrize(
    ("status", "expected"), [(401, "sign_in_required"), (403, "forbidden"), (500, "unavailable")]
)
async def test_a_login_langsmith_refuses_says_why_and_is_not_kept(
    monkeypatch, langsmith_users, history, status, expected, credential
):
    user = langsmith_users.add("alice")
    _serve(monkeypatch, history, status=status)
    principal = gateway.DashboardPrincipal("github", "alice", user.id)
    if credential == "request":
        # A dashboard request reads with the credential it authenticated with.
        monkeypatch.setattr(
            LangSmithLogin, "authorize_user", AsyncMock(side_effect=AssertionError("stored grant"))
        )
        principal = replace(
            principal,
            request_caller=LangSmithCaller({"authorization": "Bearer request"}, "ls-alice", "ws"),
        )

    assert (await GatewaySpendHistory.for_person(principal)).status == expected
    await GatewaySpendHistory.for_person(principal)
    assert len(history) == 2
    assert {request.headers["authorization"] for request in history} == {
        "Bearer request" if credential == "request" else "Bearer langsmith-test-token"
    }
    # The gateway project's workspace, whichever credential reads it.
    assert {request.headers["x-tenant-id"] for request in history} == {"workspace-1"}


@pytest.mark.asyncio
async def test_no_workspace_to_read_is_unavailable(monkeypatch, langsmith_users, history):
    user = langsmith_users.add("alice")

    async def none():
        return None

    monkeypatch.setattr(gateway_history, "resolve_tenant_id", none)

    result = await GatewaySpendHistory.for_person(
        gateway.DashboardPrincipal("github", "alice", user.id)
    )

    assert result.status == "unavailable"


@pytest.mark.asyncio
async def test_all_time_includes_spend_before_last_30_days(monkeypatch, langsmith_users, history):
    user = langsmith_users.add("alice")
    _serve(
        monkeypatch,
        history,
        projects=[{"id": "project-1", "start_time": "2026-08-01T13:20:00Z"}],
        points=[_point(TOTAL, "2026-08-01", 3.0), _point(ROUTES, "2026-08-01", 2.0, "auto")],
    )
    result = await GatewaySpendHistory.for_person(
        gateway.DashboardPrincipal("github", "alice", user.id), "all"
    )
    assert result.status == "ready"
    assert result.days[0].auto_usd == Decimal("2.0")
    assert result.days[0].other_usd == Decimal("1.0")
    assert len(result.days) <= 30
    assert (
        json.loads(history[-1].content)["bucket_info"]["start_time"] == "2026-08-01T00:00:00+00:00"
    )
