import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from openswe.dashboard.desktop_environments import DesktopEnvironment, alternative_environments
from openswe.dashboard.langsmith_login import LANGSMITH_ORG_DISCOVERY
from openswe.dashboard.routes import router
from openswe.utils.dashboard_links import PublicOrigin


def test_alternative_environments_keep_url_colons_and_skip_malformed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "OPENSWE_ALTERNATIVE_ENVS",
        "preview:https://preview.example:8443/app, staging: https://staging.example ,bogus,ftp:ftp://x",
    )
    assert alternative_environments() == [
        DesktopEnvironment(name="preview", url="https://preview.example:8443/app"),
        DesktopEnvironment(name="staging", url="https://staging.example"),
    ]


def test_dashboard_origins_list_the_configured_origin_then_its_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://robin.example/")
    monkeypatch.setenv(
        "DASHBOARD_ALIAS_URLS", "https://openswe.example, https://ROBIN.example, not a url"
    )
    assert PublicOrigin.all() == ["https://robin.example", "https://openswe.example"]


def test_dashboard_origins_are_empty_without_a_dashboard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DASHBOARD_BASE_URL", raising=False)
    monkeypatch.delenv("DASHBOARD_ALIAS_URLS", raising=False)
    monkeypatch.setattr("openswe.utils.dashboard_links.is_single_origin", lambda: False)
    assert PublicOrigin.all() == []


async def test_desktop_environments_advertise_the_dashboard_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://robin.example/robin/")
    monkeypatch.setenv("DASHBOARD_ALIAS_URLS", "https://alias.example")
    monkeypatch.setenv("OPENSWE_ALTERNATIVE_ENVS", "preview:https://preview.example")
    monkeypatch.setenv("DASHBOARD_LINK_BASE_URL", "https://smith.example/o/ws-1/robin/")
    monkeypatch.delenv("LANGSMITH_DESKTOP_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.setenv("LANGGRAPH_URL", "https://agent.example/base")
    app = FastAPI()
    app.include_router(router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/dashboard/api/desktop/environments")
    assert response.status_code == 200
    assert response.json() == {
        "environments": [{"name": "preview", "url": "https://preview.example"}],
        "dashboard_origins": ["https://robin.example", "https://alias.example"],
        "dashboard_base_url": "https://robin.example/robin",
        "dashboard_link_base_url": "https://smith.example/o/ws-1/robin",
        "langsmith_sign_in": None,
        "acp_url": "wss://agent.example/base/acp",
    }


async def test_desktop_environments_name_the_public_langsmith_application(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LANGSMITH_DESKTOP_OAUTH_CLIENT_ID", "lsc_desktop")
    monkeypatch.setenv("LANGSMITH_CONNECTION_URL", "https://api.smith.example/")

    async def resolve() -> tuple[str, str]:
        return "org-1", "ws-1"

    monkeypatch.setattr(LANGSMITH_ORG_DISCOVERY, "resolve", resolve)
    app = FastAPI()
    app.include_router(router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/dashboard/api/desktop/environments")
    assert response.json()["langsmith_sign_in"] == {
        "issuer": "https://api.smith.example",
        "client_id": "lsc_desktop",
        "organization_id": "org-1",
        "workspace_id": "ws-1",
    }


async def test_desktop_environments_omit_sign_in_while_the_workspace_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LANGSMITH_DESKTOP_OAUTH_CLIENT_ID", "lsc_desktop")

    async def resolve() -> tuple[str, str]:
        raise HTTPException(503, "LangSmith organization discovery is temporarily unavailable")

    monkeypatch.setattr(LANGSMITH_ORG_DISCOVERY, "resolve", resolve)
    app = FastAPI()
    app.include_router(router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/dashboard/api/desktop/environments")
    assert response.status_code == 200
    assert response.json()["langsmith_sign_in"] is None
