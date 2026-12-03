from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openswe.dashboard.oauth import require_session
from openswe.sandboxes.browsers import BrowserWindow, LangSmithBrowser, ThreadBrowser, WindowLinks
from openswe.threads import browser


@pytest.mark.parametrize(
    ("method", "headers", "expected_origin"),
    [
        ("GET", {"Origin": "https://smith.langchain.com"}, "https://smith.langchain.com"),
        (
            "GET",
            {"Referer": "https://smith.langchain.com/robin/agents/tid"},
            "https://smith.langchain.com",
        ),
        ("POST", {"Origin": "https://smith.langchain.com"}, "https://smith.langchain.com"),
        (
            "GET",
            {"Origin": "https://other.example", "Host": "other.example"},
            "https://robin.langchain.dev",
        ),
        ("GET", {}, "https://robin.langchain.dev"),
    ],
)
def test_thread_browser_scopes_act_link_to_trusted_frontend(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    headers: dict[str, str],
    expected_origin: str,
) -> None:
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://robin.langchain.dev")
    monkeypatch.setenv("DASHBOARD_ALLOWED_ORIGINS", "https://smith.langchain.com")
    monkeypatch.delenv("DASHBOARD_ALIAS_URLS", raising=False)
    monkeypatch.setattr(
        browser,
        "get_promptable_thread_metadata",
        AsyncMock(return_value={"browser_name": "test-browser", "browser_opened": True}),
    )
    window = BrowserWindow(id="window-id")
    monkeypatch.setattr(LangSmithBrowser, "window_named", AsyncMock(return_value=window))
    monkeypatch.setattr(ThreadBrowser, "open", AsyncMock(return_value=window))
    monkeypatch.setattr(browser.Topic.THREAD_BROWSERS, "invalidate", AsyncMock())
    links = AsyncMock(
        return_value=WindowLinks(
            view_url="https://window.example/view",
            act_url="https://window.example/act",
            expires_at=datetime(2030, 1, 1, tzinfo=UTC),
        ),
    )
    monkeypatch.setattr(LangSmithBrowser, "links", links)
    app = FastAPI()
    app.include_router(browser.router)
    app.dependency_overrides[require_session] = lambda: {"sub": "ada"}

    with TestClient(app, base_url="https://robin.langchain.dev") as client:
        response = client.request(method, "/threads/tid/browser", headers=headers)

    assert response.status_code == 200
    assert response.json()["act_url"] == "https://window.example/act"
    assert response.headers["Cache-Control"] == "no-store"
    links.assert_awaited_once_with(window.id, embed_origins=[expected_origin])
