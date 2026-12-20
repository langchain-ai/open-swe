"""What the desktop app learns from the backend before signing in.

The alternate backends it offers to switch to until it restarts, the origins that
serve this dashboard, and the frontend its links point at, whose links it opens as its own.
"""

import logging
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from openswe.config import ENV
from openswe.dashboard.langsmith_login import LANGSMITH_ORG_DISCOVERY
from openswe.dashboard.langsmith_oauth import langsmith_issuer
from openswe.utils.dashboard_links import DashboardLinks, PublicOrigin, dashboard_base_url
from openswe.utils.thread_ops import LangGraphOrigin

logger = logging.getLogger(__name__)

router = APIRouter()


class DesktopEnvironment(BaseModel):
    name: str
    url: str

    @classmethod
    def parse(cls, entry: str) -> DesktopEnvironment | None:
        """Read one ``name:url`` entry; the URL keeps its own colons."""
        name, _, url = (part.strip() for part in entry.partition(":"))
        target = urlsplit(url)
        if not name or target.scheme not in ("http", "https") or not target.netloc:
            return None
        return cls(name=name, url=url)


class DesktopLangSmithSignIn(BaseModel):
    """The public LangSmith OAuth application the desktop app signs in with itself.

    The app runs the authorization code flow with PKCE against ``issuer`` and calls this
    backend with the token it gets, scoped to this deployment's organization and workspace.
    """

    issuer: str
    client_id: str
    organization_id: str
    workspace_id: str

    @classmethod
    async def configured(cls) -> DesktopLangSmithSignIn | None:
        client_id = ENV.LANGSMITH_DESKTOP_OAUTH_CLIENT_ID.get()
        if not client_id:
            return None
        try:
            organization_id, workspace_id = await LANGSMITH_ORG_DISCOVERY.resolve()
        except HTTPException as exc:
            logger.warning("Desktop LangSmith sign-in is unavailable", extra={"detail": exc.detail})
            return None
        return cls(
            issuer=langsmith_issuer(),
            client_id=client_id,
            organization_id=organization_id,
            workspace_id=workspace_id,
        )


class DesktopEnvironments(BaseModel):
    environments: list[DesktopEnvironment]
    # The dashboard's own origin first, then its aliases (``DASHBOARD_ALIAS_URLS``).
    dashboard_origins: list[str]
    # The dashboard's public base URL, path prefix included; None when there is no dashboard.
    dashboard_base_url: str | None = None
    # Base URL of the links this deployment sends, path prefix included, such as Robin
    # mounted in LangSmith. Only paths under it are Robin's; the rest of that origin is not.
    dashboard_link_base_url: str | None = None
    # None while this deployment has no public application for the desktop app, which
    # then signs in through Robin's own session.
    langsmith_sign_in: DesktopLangSmithSignIn | None = None
    # Where Agent Client Protocol clients open their WebSocket: the LangGraph server
    # itself, since the dashboard's origin may be a proxy that forwards no WebSockets.
    acp_url: str


def alternative_environments() -> list[DesktopEnvironment]:
    environments: list[DesktopEnvironment] = []
    for entry in ENV.OPENSWE_ALTERNATIVE_ENVS.get_list():
        environment = DesktopEnvironment.parse(entry)
        if environment is None:
            logger.warning(
                "Ignoring malformed OPENSWE_ALTERNATIVE_ENVS entry", extra={"entry": entry}
            )
            continue
        environments.append(environment)
    return environments


@router.get("/desktop/environments")
async def api_desktop_environments() -> DesktopEnvironments:
    return DesktopEnvironments(
        environments=alternative_environments(),
        dashboard_origins=PublicOrigin.all(),
        dashboard_base_url=dashboard_base_url() or None,
        dashboard_link_base_url=DashboardLinks.base_url() or None,
        langsmith_sign_in=await DesktopLangSmithSignIn.configured(),
        acp_url=LangGraphOrigin.websocket_url("/acp"),
    )
