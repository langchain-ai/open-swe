from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import httpx
import httpx2
import pytest
from fastapi import FastAPI, HTTPException

from openswe.analytics import gateway, routes
from openswe.dashboard import oauth
from openswe.dashboard.langsmith_login import LangSmithLogin
from openswe.dashboard.principal import LangSmithCaller
from openswe.users import User

# A dashboard request's own credential: a personal API key, or the browser session token
# LangSmith's web app sends, which names no organization. Gateway policies are
# organization-scoped, so each request to them must name the organization the credential
# was verified for; the stored login grant names its own.
REQUEST_CALLERS = {
    "request": LangSmithCaller({"x-api-key": "lsv2_pt_personal"}, "ls-alice", "ws-1", "org-1"),
    "browser": LangSmithCaller(
        {"authorization": "Bearer supabase-session"}, "ls-alice", "ws-1", "org-1"
    ),
}
CARRIED = {
    "stored": {"authorization": "Bearer langsmith-test-token"},
    "request": {"x-api-key": "lsv2_pt_personal", "x-organization-id": "org-1"},
    "browser": {"authorization": "Bearer supabase-session", "x-organization-id": "org-1"},
}


def _principal(monkeypatch, user: User, credential: str) -> gateway.DashboardPrincipal:
    principal = gateway.DashboardPrincipal("github", "alice", user.id)
    if credential == "stored":
        return principal
    monkeypatch.setattr(
        LangSmithLogin, "authorize_user", AsyncMock(side_effect=AssertionError("stored grant"))
    )
    return replace(principal, request_caller=REQUEST_CALLERS[credential])


@pytest.mark.asyncio
async def test_gateway_spend_requires_session():
    app = FastAPI()
    app.include_router(routes.router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/analytics/gateway-spend")
    assert response.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["github", "langsmith", "langsmith_only"])
async def test_gateway_spend_uses_caller_and_matches_provider_counters(
    monkeypatch, langsmith_users, provider
):
    user = langsmith_users.add("alice")
    if provider == "langsmith_only":
        user.identities = [
            identity for identity in user.identities if identity.provider != "github"
        ]
    old_user = User()
    langsmith_users.people[old_user.id] = old_user
    monkeypatch.setattr(
        gateway,
        "datetime",
        Mock(wraps=datetime, now=Mock(return_value=datetime(2026, 12, 31, 23, 30, tzinfo=UTC))),
    )
    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "gateway-spend-test-signing-secret")
    monkeypatch.setattr(gateway, "langsmith_issuer", lambda: "https://smith.example")
    base = {
        "id": "personal",
        "name": "Personal budget",
        "enabled": True,
        "subject_matchers": [{"key": "user_id", "value": "ls-alice"}],
        "config": {
            "version": 3,
            "limits": [
                {"window": "daily", "limit_usd": 10},
                {"window": "daily", "limit_usd": 5, "providers": ["openai"]},
                {"window": "monthly", "limit_usd": 100},
            ],
        },
        "current_spend": [
            {"window": "daily", "spend_usd": 3.25},
            {
                "window": "daily",
                "providers": ["openai"],
                "scope": "provider:openai",
                "spend_usd": 1.5,
            },
        ],
    }

    def respond(request):
        assert request.headers["authorization"] == "Bearer langsmith-test-token"
        if request.url.params.get("subject_matcher_key") != "user_id":
            return httpx2.Response(200, json=[])
        assert dict(request.url.params) == {
            "policy_type": "spend_cap",
            "subject_matcher_key": "user_id",
            "subject_matcher_value": "ls-alice",
        }
        return httpx2.Response(
            200,
            json=[
                base,
                {**base, "enabled": False},
                {**base, "subject_matchers": [{"key": "user_id", "value": "other"}]},
                {
                    **base,
                    "subject_matchers": [
                        {"key": "user_id", "value": "ls-alice"},
                        {"key": "workspace_id", "value": "workspace"},
                    ],
                },
            ],
        )

    monkeypatch.setattr(gateway, "pooled_transport", lambda: httpx2.MockTransport(respond))
    app = FastAPI()
    app.include_router(routes.router, prefix="/dashboard/api")
    session_user = old_user if provider == "langsmith" else user
    token = oauth.issue_session(
        login="alice" if provider == "github" else f"user:{session_user.id}",
        email=None,
        avatar_url=None,
        user_id=str(session_user.id),
        provider="github" if provider == "github" else "langsmith",
        langsmith_subject="ls-alice",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        client.cookies.set(oauth.COOKIE_NAME, token)
        response = await client.get("/dashboard/api/analytics/gateway-spend?user_id=other")
        assert response.status_code == 200
        langsmith_users.revoked.add(user.id)
        revoked = await client.get("/dashboard/api/analytics/gateway-spend")
    assert revoked.status_code == 401
    result = response.json()
    assert result["status"] == "ready"
    assert [limit["spend_usd"] for limit in result["limits"]] == ["3.25", "1.5", None]
    assert [limit["limit_usd"] for limit in result["limits"]] == ["10", "5", "100"]
    assert [limit["resets_at"] for limit in result["limits"]] == ["2027-01-01T00:00:00Z"] * 3


ROBIN = "01a138e6-f2a5-7465-8e9a-c65d24a8df7f"


@pytest.fixture
def production(monkeypatch):
    monkeypatch.setenv("OPENSWE_ENV", "production")
    monkeypatch.delenv("ROBIN_GATEWAY_AGENT_ID", raising=False)


def _policy(policy_id: str, matchers: dict[str, str], *, limit: int, spend: float) -> dict:
    return {
        "id": policy_id,
        "name": policy_id,
        "enabled": True,
        "subject_matchers": [{"key": key, "value": value} for key, value in matchers.items()],
        "config": {"version": 3, "limits": [{"window": "monthly", "limit_usd": limit}]},
        "current_spend": [{"window": "monthly", "spend_usd": spend}],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("credential", ["stored", "request", "browser"])
async def test_gateway_spend_shows_robins_budget_before_the_persons_own(
    monkeypatch, langsmith_users, production, credential
):
    user = langsmith_users.add("alice")
    robin = {"agent_uuid": ROBIN, "model_route": "auto", "obo_user_id": "ls-alice"}
    by_key = {
        "user_id": [_policy("personal", {"user_id": "ls-alice"}, limit=2000, spend=12.5)],
        "obo_user_id": [
            _policy("robin", robin, limit=5000, spend=40),
            {**_policy("off", robin, limit=1, spend=0), "enabled": False},
            _policy("other agent", {**robin, "agent_uuid": "other"}, limit=1, spend=0),
            _policy("someone else", {**robin, "obo_user_id": "ls-bob"}, limit=1, spend=0),
        ],
    }
    sent: list[httpx2.Headers] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.headers)
        return httpx2.Response(
            200, json=by_key[request.url.params.get("subject_matcher_key", "default")]
        )

    monkeypatch.setattr(gateway, "pooled_transport", lambda: httpx2.MockTransport(respond))
    principal = _principal(monkeypatch, user, credential)
    result = await gateway.GatewaySpend.for_person(principal)
    assert result.status == "ready"
    assert [(limit.budget, limit.policy_id, limit.spend_usd) for limit in result.limits] == [
        ("robin", "robin", 40),
        ("personal", "personal", gateway.Decimal("12.5")),
    ]
    assert len(sent) == 2
    for headers in sent:
        carried = {
            name: headers.get(name)
            for name in ("authorization", "x-api-key", "x-tenant-id", "x-organization-id")
        }
        assert {name: value for name, value in carried.items() if value} == CARRIED[credential]


@pytest.mark.asyncio
async def test_robins_budget_shows_unspent_before_the_first_robin_call(
    monkeypatch, langsmith_users, production
):
    user = langsmith_users.add("alice")
    default = {"agent_uuid": ROBIN, "model_route": "auto", "obo_user_id": ""}
    requested: list[dict[str, str]] = []

    def respond(request):
        requested.append(dict(request.url.params))
        key = request.url.params.get("subject_matcher_key")
        if key == "user_id":
            return httpx2.Response(200, json=[])
        if key == "obo_user_id":
            return httpx2.Response(200, json=[])
        robin = _policy("robin", default, limit=5000, spend=0)
        robin.pop("current_spend")
        return httpx2.Response(
            200,
            json=[
                robin,
                _policy("other agent", {**default, "agent_uuid": "other"}, limit=1, spend=0),
                _policy("everyone", {"user_id": ""}, limit=2000, spend=0),
            ],
        )

    monkeypatch.setattr(gateway, "pooled_transport", lambda: httpx2.MockTransport(respond))
    principal = gateway.DashboardPrincipal("github", "alice", user.id)
    result = await gateway.GatewaySpend.for_person(principal)
    assert requested[-1] == {"policy_type": "default_spend_cap"}
    assert [(w.budget, w.policy_id, w.limit_usd, w.spend_usd) for w in result.limits] == [
        ("robin", "robin", 5000, 0)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env", "agent", "expected"),
    [
        pytest.param("preview", None, [], id="preview-shows-no-production-budget"),
        pytest.param("preview", "preview-agent", ["preview-agent"], id="preview-own-agent"),
        pytest.param("production", None, [ROBIN], id="production-default"),
    ],
)
async def test_each_deployment_shows_only_its_own_agents_robin_budget(
    monkeypatch, langsmith_users, env, agent, expected
):
    user = langsmith_users.add("alice")
    monkeypatch.setenv("OPENSWE_ENV", env)
    if agent is None:
        monkeypatch.delenv("ROBIN_GATEWAY_AGENT_ID", raising=False)
    else:
        monkeypatch.setenv("ROBIN_GATEWAY_AGENT_ID", agent)
    budgets = [
        _policy(
            agent_id,
            {"agent_uuid": agent_id, "model_route": "auto", "obo_user_id": "ls-alice"},
            limit=5000,
            spend=1,
        )
        for agent_id in (ROBIN, "preview-agent")
    ]
    keys: list[str | None] = []

    def respond(request):
        key = request.url.params.get("subject_matcher_key")
        keys.append(key)
        return httpx2.Response(200, json=budgets if key == "obo_user_id" else [])

    monkeypatch.setattr(gateway, "pooled_transport", lambda: httpx2.MockTransport(respond))
    principal = gateway.DashboardPrincipal("github", "alice", user.id)
    result = await gateway.GatewaySpend.for_person(principal)
    assert [limit.policy_id for limit in result.limits] == expected
    assert ("obo_user_id" in keys) == bool(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 403, 500])
async def test_an_unreadable_robin_budget_still_shows_the_persons_own_caps(
    monkeypatch, langsmith_users, status, production
):
    user = langsmith_users.add("alice")

    def respond(request):
        if request.url.params["subject_matcher_key"] == "obo_user_id":
            return httpx2.Response(status)
        return httpx2.Response(
            200, json=[_policy("personal", {"user_id": "ls-alice"}, limit=2000, spend=1)]
        )

    monkeypatch.setattr(gateway, "pooled_transport", lambda: httpx2.MockTransport(respond))
    principal = gateway.DashboardPrincipal("github", "alice", user.id)
    result = await gateway.GatewaySpend.for_person(principal)
    assert result.status == "ready"
    assert [(limit.budget, limit.policy_id) for limit in result.limits] == [
        ("personal", "personal")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("credential", ["stored", "request"])
@pytest.mark.parametrize(
    ("status", "expected"),
    [(401, "sign_in_required"), (403, "forbidden"), (500, "unavailable")],
)
async def test_gateway_spend_distinguishes_upstream_failures(
    monkeypatch, langsmith_users, status, expected, credential
):
    user = langsmith_users.add("alice")
    monkeypatch.setattr(
        gateway,
        "pooled_transport",
        lambda: httpx2.MockTransport(lambda request: httpx2.Response(status)),
    )
    principal = _principal(monkeypatch, user, credential)
    assert (await gateway.GatewaySpend.for_person(principal)).status == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("window", "now", "expected"),
    [
        ("hourly", "2026-12-31T23:30:00Z", "2027-01-01T00:00:00Z"),
        ("daily", "2028-02-28T12:00:00Z", "2028-02-29T00:00:00Z"),
        ("weekly", "2026-11-15T23:59:59Z", "2026-11-16T00:00:00Z"),
        ("weekly", "2026-11-16T00:00:00Z", "2026-11-23T00:00:00Z"),
        ("monthly", "2028-01-31T12:00:00Z", "2028-02-01T00:00:00Z"),
        ("monthly", "2026-12-31T23:30:00Z", "2027-01-01T00:00:00Z"),
        ("daily", "2026-11-15T20:00:00-08:00", "2026-11-17T00:00:00Z"),
        ("unknown", "2026-11-15T12:00:00Z", None),
    ],
)
async def test_gateway_cap_resets_at_next_utc_calendar_boundary(window, now, expected):
    limit = gateway.SpendLimit(window=window, limit_usd=10)
    reset = await limit.next_reset(datetime.fromisoformat(now))
    assert reset == (datetime.fromisoformat(expected) if expected else None)


@pytest.mark.asyncio
async def test_legacy_spend_and_missing_counter_are_distinct():
    policy = gateway.SpendPolicy.model_validate(
        {
            "id": "legacy",
            "name": "Monthly budget",
            "enabled": True,
            "subject_matchers": [],
            "config": {"window": "monthly", "limit_usd": 100},
        }
    )
    assert (await policy.usage())[0].spend_usd is None
    policy.current_spend_usd = gateway.Decimal("0")
    assert (await policy.usage())[0].spend_usd == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected"),
    [(401, "sign_in_required"), (403, "sign_in_required"), (503, "unavailable")],
)
async def test_missing_grant_never_uses_a_service_key(
    monkeypatch, langsmith_users, status, expected
):
    user = langsmith_users.add("alice")
    monkeypatch.setattr(
        LangSmithLogin,
        "authorize_user",
        AsyncMock(side_effect=HTTPException(status, "Cannot authorize LangSmith login")),
    )
    transport = Mock()
    monkeypatch.setattr(gateway, "pooled_transport", transport)
    principal = gateway.DashboardPrincipal("github", "alice", user.id)
    result = await gateway.GatewaySpend.for_person(principal)
    assert result.status == expected
    assert result.limits == []
    transport.assert_not_called()
