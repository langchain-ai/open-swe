"""Connecting Slack from Robin mounted in LangSmith, which holds no Robin cookie.

The mounted page authenticates with LangSmith's headers, so the flow it starts, not a
Robin cookie in the browser that finishes consent, decides whose account is linked; and
only the page that started it, as the same LangSmith person, can redeem the result.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlparse
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from starlette.requests import Request

from openswe.dashboard import auth_routes, routes
from openswe.dashboard.authentication import DashboardAuthentication
from openswe.dashboard.langsmith_login import (
    LANGSMITH_ORG_DISCOVERY,
    LangSmithAccount,
    LangSmithLogin,
)
from openswe.dashboard.oauth import COOKIE_NAME, issue_session, pkce_s256_challenge
from openswe.dashboard.principal import AuthorizedClaims
from openswe.slack import connect
from openswe.slack.oauth import SlackIdentity
from openswe.users import User

_RETURN = "https://smith.example/o/ws-1/robin/my-settings/connections?tab=accounts#slack"
# The verifier the starting page generates and keeps; it sends only the challenge.
_VERIFIER = "alice-tab-verifier-0123456789abcdefghijklmnopq"
_CHALLENGE = pkce_s256_challenge(_VERIFIER)


@pytest.fixture
async def people(registry_db: None, monkeypatch: pytest.MonkeyPatch) -> dict[str, User]:
    """Alice and Bob as LangSmith people, each authenticated by an ``x-test-person`` header."""
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://robin.example")
    monkeypatch.setenv("DASHBOARD_API_BASE_URL", "https://robin.example")
    monkeypatch.setenv("DASHBOARD_ALLOWED_ORIGINS", "https://smith.example")
    monkeypatch.setenv("GITHUB_APP_CLIENT_ID", "github-client")
    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "test-session-signing-key-at-least-32-bytes")

    async def resolve() -> tuple[str, str]:
        return "org-1", "ws-1"

    monkeypatch.setattr(LANGSMITH_ORG_DISCOVERY, "resolve", resolve)
    users = {
        name: await User.sign_in(
            "langsmith",
            f"ls-{name}",
            authorization=LangSmithAccount(sub=f"ls-{name}", ls_org_id="org-1"),
        )
        for name in ("alice", "bob")
    }

    async def langsmith_claims(self: DashboardAuthentication) -> AuthorizedClaims:
        assert isinstance(self.request, Request)
        name = self.request.headers.get("x-test-person")
        if name not in users:
            raise HTTPException(401, "not authenticated")
        user = users[name]
        return AuthorizedClaims(
            {
                "provider": "langsmith",
                "sub": user.session_login,
                "user_id": str(user.id),
                "langsmith_subject": f"ls-{name}",
            },
            user,
        )

    async def identity(code: str) -> SlackIdentity:
        return SlackIdentity(
            user_id="U123", team_id="T1", email="alice@slack.example", email_verified=True, name=""
        )

    monkeypatch.setattr(DashboardAuthentication, "langsmith_claims", langsmith_claims)
    monkeypatch.setattr(connect, "slack_oauth_configured", lambda: True)
    monkeypatch.setattr(
        connect,
        "build_authorize_url",
        lambda *, redirect_uri, state: f"https://slack.example/authorize?state={state}",
    )
    monkeypatch.setattr(connect, "_verified_slack_identity", identity)
    return users


def _client() -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(routes.router)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://robin.example"
    )


def _as(name: str) -> dict[str, str]:
    return {"x-test-person": name, "origin": "https://smith.example"}


async def test_only_the_page_that_started_slack_connect_links_it(people: dict[str, User]) -> None:
    page = _client()
    started = await page.post(
        "/dashboard/api/slack/connect",
        json={"return_to": _RETURN, "challenge": _CHALLENGE},
        headers=_as("alice"),
    )
    assert started.status_code == 200
    state = parse_qs(urlparse(started.json()["url"]).query)["state"][0]

    # Bob is signed in to Robin in the browser that runs Alice's consent.
    browser = _client()
    browser.cookies.set(
        COOKIE_NAME,
        issue_session(login="bob", email=None, avatar_url=None, user_id=str(people["bob"].id)),
    )
    callback = await browser.get(
        "/dashboard/api/slack/callback",
        params={"code": "c", "state": state},
        follow_redirects=False,
    )
    assert callback.status_code == 302
    back = urlparse(callback.headers["location"])
    assert (back.netloc, back.path, back.query) == (
        "smith.example",
        "/o/ws-1/robin/my-settings/connections",
        "tab=accounts",
    )
    result = parse_qs(back.fragment)["robin_connect"][0]
    assert back.fragment == f"robin_connect={result}&slack"
    assert await User.for_identity("slack", "U123") is None

    for name, verifier in (("bob", _VERIFIER), ("alice", "someone-elses-verifier")):
        refused = await page.post(
            "/dashboard/api/slack/connect/redeem",
            json={"code": result, "verifier": verifier},
            headers=_as(name),
        )
        assert refused.status_code == 400
    assert await User.for_identity("slack", "U123") is None

    redeemed = await page.post(
        "/dashboard/api/slack/connect/redeem",
        json={"code": result, "verifier": _VERIFIER},
        headers=_as("alice"),
    )
    assert redeemed.json() == {"connected": True, "slack_recovery": None, "error": None}
    linked = await User.for_identity("slack", "U123")
    assert linked is not None and linked.id == people["alice"].id


@pytest.mark.parametrize(
    "return_to",
    [
        "https://evil.example/o/ws-1/robin/my-settings/connections",
        "https://smith.example/o/ws-2/robin/my-settings/connections",
        "https://smith.example/o/ws-1/datasets",
        "https://user@smith.example/o/ws-1/robin",
        "/o/ws-1/robin/my-settings/connections",
    ],
)
@pytest.mark.usefixtures("people")
async def test_connect_returns_only_to_robin_in_this_workspace(return_to: str) -> None:
    response = await _client().post(
        "/dashboard/api/github/connect",
        json={"return_to": return_to, "challenge": _CHALLENGE},
        headers=_as("alice"),
    )
    assert response.status_code == 400


async def test_cancelled_consent_tells_the_page_why(people: dict[str, User]) -> None:
    started = await _client().post(
        "/dashboard/api/slack/connect",
        json={"return_to": _RETURN, "challenge": _CHALLENGE},
        headers=_as("alice"),
    )
    state = parse_qs(urlparse(started.json()["url"]).query)["state"][0]
    callback = await _client().get(
        "/dashboard/api/slack/callback",
        params={"error": "access_denied", "state": state},
        follow_redirects=False,
    )
    result = parse_qs(urlparse(callback.headers["location"]).fragment)["robin_connect"][0]
    redeemed = await _client().post(
        "/dashboard/api/slack/connect/redeem",
        json={"code": result, "verifier": _VERIFIER},
        headers=_as("alice"),
    )
    assert redeemed.status_code == 400
    assert redeemed.json()["detail"] == "Slack sign-in was cancelled — please retry"


async def test_langsmith_renewal_keeps_only_the_starters_own_grant(
    people: dict[str, User], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(auth_routes, "langsmith_oauth_configured", lambda: True)
    signed_in_as: list[str] = []
    kept: list[UUID] = []

    async def metadata(self: LangSmithLogin) -> dict[str, str]:
        return {"authorization_endpoint": "https://langsmith.example/authorize"}

    async def complete(
        self: LangSmithLogin, state: Mapping[str, object], code: str
    ) -> tuple[LangSmithAccount, dict[str, object], str, datetime]:
        account = LangSmithAccount(sub=signed_in_as[-1], ls_org_id="org-1")
        return account, {"access_token": "t"}, "https://langsmith.example/token", datetime.now(UTC)

    async def keep(self: LangSmithLogin, user: User, *_: object) -> None:
        kept.append(user.id)

    monkeypatch.setattr(LangSmithLogin, "metadata", metadata)
    monkeypatch.setattr(LangSmithLogin, "complete", complete)
    monkeypatch.setattr(LangSmithLogin, "keep", keep)

    for account, outcome in (("ls-bob", 400), ("ls-alice", 200)):
        signed_in_as.append(account)
        started = await _client().post(
            "/dashboard/api/langsmith/connect",
            json={"return_to": _RETURN, "challenge": _CHALLENGE},
            headers=_as("alice"),
        )
        state = parse_qs(urlparse(started.json()["url"]).query)["state"][0]
        callback = await _client().get(
            "/dashboard/api/langsmith/callback",
            params={"code": "c", "state": state},
            follow_redirects=False,
        )
        assert COOKIE_NAME not in callback.cookies, "renewal issues no Robin session"
        result = parse_qs(urlparse(callback.headers["location"]).fragment)["robin_connect"][0]
        redeemed = await _client().post(
            "/dashboard/api/langsmith/connect/redeem",
            json={"code": result, "verifier": _VERIFIER},
            headers=_as("alice"),
        )
        assert redeemed.status_code == outcome
    assert kept == [people["alice"].id]
