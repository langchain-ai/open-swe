"""The desktop Slack connect flow hands off through the loopback port.

Consent runs in the user's own browser, which holds neither the desktop app's
session cookie nor the flow's state cookie — the mismatch that made connecting
fail with "oauth state mismatch". What replaces the cookie check is a PKCE
handoff whose code says what was connected but never whose account to connect
it to, so the link can only ever land on the session the app itself holds.
"""

import base64
import hashlib
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse
from uuid import uuid7

import jwt
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from openswe.dashboard import routes
from openswe.dashboard.oauth import COOKIE_NAME, issue_connect_handoff, issue_session
from openswe.slack import connect
from openswe.slack.oauth import SlackIdentity
from openswe.slack.recovery import SlackRecovery
from openswe.users import AccountConflict, User

_VERIFIER = "desktop-connect-verifier"
_CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(_VERIFIER.encode()).digest()).decode().rstrip("=")
)
_APP_ORIGIN = {"origin": "robin://app"}


@pytest.fixture
def links(monkeypatch: pytest.MonkeyPatch, langsmith_users) -> list[dict[str, Any]]:
    """Stub the Slack legs and collect the account links they produce."""
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://dashboard.example")
    monkeypatch.setenv("DASHBOARD_API_BASE_URL", "https://dashboard.example")
    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "test-secret")

    async def fake_exchange(code: str, redirect_uri: str) -> str:
        return "xoxp-test"

    async def fake_identity(access_token: str) -> SlackIdentity:
        return SlackIdentity(
            user_id="U123",
            team_id="T1",
            email="alice@slack.example",
            email_verified=True,
            name="alice",
        )

    collected: list[dict[str, Any]] = []
    user = langsmith_users.add("alice")

    async def fake_link(provider: str, external_id: str, **kwargs: Any) -> User:
        collected.append({"provider": provider, "external_id": external_id, **kwargs})
        return user

    monkeypatch.setattr(user, "link", fake_link)
    monkeypatch.setattr(User, "for_session", AsyncMock(return_value=user))
    monkeypatch.setattr(connect, "slack_oauth_configured", lambda: True)
    monkeypatch.setattr(
        connect,
        "build_authorize_url",
        lambda *, redirect_uri, state: f"https://slack.example/authorize?state={state}",
    )
    monkeypatch.setattr(connect, "exchange_slack_code", fake_exchange)
    monkeypatch.setattr(connect, "fetch_slack_identity", fake_identity)
    monkeypatch.setattr(connect, "verify_team", lambda identity: None)
    return collected


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(routes.router)
    return TestClient(app, base_url="https://dashboard.example")


def _start_desktop_slack_flow(client: TestClient) -> str:
    """Run the login and callback legs; return the loopback handoff code."""
    login = client.get(
        "/dashboard/api/slack/login",
        params={"desktop_handoff": _CHALLENGE, "desktop_port": 51234},
        follow_redirects=False,
    )
    state = parse_qs(urlparse(login.headers["location"]).query)["state"][0]

    # The browser that follows this carries no state cookie, as a real one won't.
    callback = _client().get(
        "/dashboard/api/slack/callback",
        params={"code": "slack-code", "state": state},
        follow_redirects=False,
    )
    assert callback.status_code == 302
    location = urlparse(callback.headers["location"])
    assert (location.scheme, location.netloc, location.path) == (
        "http",
        "127.0.0.1:51234",
        "/callback",
    )
    return parse_qs(location.query)["code"][0]


def test_desktop_slack_connect_links_under_the_session_the_app_holds(
    links: list[dict[str, Any]],
) -> None:
    with _client() as client:
        client.cookies.set(
            COOKIE_NAME,
            issue_session(login="alice", email=None, avatar_url=None, user_id=str(uuid7())),
        )
        handoff = _start_desktop_slack_flow(client)
        assert links == [], "the callback alone must not link an account"

        wrong_verifier = client.post(
            "/dashboard/api/slack/desktop/exchange",
            json={"code": handoff, "verifier": "not-the-verifier"},
            headers=_APP_ORIGIN,
        )
        assert wrong_verifier.status_code == 400

        wrong_provider = client.post(
            "/dashboard/api/github/desktop/exchange",
            json={"code": handoff, "verifier": _VERIFIER},
            headers=_APP_ORIGIN,
        )
        assert wrong_provider.status_code == 400

        # The same proof minted for Robin mounted in LangSmith links to whoever started
        # that flow, so the app's session must not take it.
        page_code = issue_connect_handoff(
            provider="slack",
            purpose="langsmith",
            challenge=_CHALLENGE,
            claims=jwt.decode(handoff, "test-secret", algorithms=["HS256"]),
        )
        wrong_purpose = client.post(
            "/dashboard/api/slack/desktop/exchange",
            json={"code": page_code, "verifier": _VERIFIER},
            headers=_APP_ORIGIN,
        )
        assert wrong_purpose.status_code == 400
        assert links == []

        exchange = client.post(
            "/dashboard/api/slack/desktop/exchange",
            json={"code": handoff, "verifier": _VERIFIER},
            headers=_APP_ORIGIN,
        )
        assert exchange.status_code == 200
        assert links == [
            {
                "provider": "slack",
                "external_id": "U123",
                "email": "alice@slack.example",
                "team_id": "T1",
            }
        ]

    # A JWT is signed but not encrypted, and this one rides in a URL the browser
    # records — so a login in there would let anyone who saw it attach their own
    # Slack account to that login instead.
    payload = jwt.decode(handoff, "test-secret", algorithms=["HS256"])
    assert "alice" not in payload.values()
    assert set(payload) == {
        "slack_user_id",
        "email",
        "team_id",
        "provider",
        "purpose",
        "challenge",
        "iat",
        "exp",
    }


async def test_conflicting_slack_exchange_returns_private_session_bound_recovery(
    links, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    with _client() as client:
        client.cookies.set(
            COOKIE_NAME,
            issue_session(login="alice", email=None, avatar_url=None, user_id=str(uuid7())),
        )
        handoff = _start_desktop_slack_flow(client)
        user = User.for_session.return_value
        monkeypatch.setattr(user, "link", AsyncMock(side_effect=AccountConflict("already linked")))
        result = client.post(
            "/dashboard/api/slack/desktop/exchange",
            json={"code": handoff, "verifier": _VERIFIER},
            headers=_APP_ORIGIN,
        )
        assert result.status_code == 409
        detail = result.json()["detail"]
        assert detail["code"] == "slack_account_conflict"
        token = detail["recovery_token"]
        assert (await SlackRecovery.read(token, user.id)).slack_user_id == "U123"
        with pytest.raises(HTTPException):
            await SlackRecovery.read(token, uuid7())
        with pytest.raises(HTTPException):
            await SlackRecovery.read("tampered" + token, user.id)
        assert links == []
        monkeypatch.setattr("openswe.slack.recovery.time.time", lambda: 1)
        expired = await SlackRecovery(user.id, "U123").issue()
        with pytest.raises(HTTPException):
            await SlackRecovery.read(expired, user.id)
