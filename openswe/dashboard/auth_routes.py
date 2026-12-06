"""Dashboard login, logout, desktop handoff redemption, and the session identity."""

import hmac
import logging
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from openswe.config import ENV
from openswe.dashboard.deps import SESSION_DEP, DashboardReadDep, session_is_admin
from openswe.dashboard.dev_login import GhUnavailable, dev_login_enabled, gh_credentials
from openswe.dashboard.embedded_connect import (
    EmbeddedConnect,
    EmbeddedConnectLaunch,
    EmbeddedConnectRedeem,
    EmbeddedConnectResult,
    EmbeddedConnectStart,
    EmbeddedRequesterDep,
)
from openswe.dashboard.github_link import GitHubLink
from openswe.dashboard.langsmith_login import (
    LANGSMITH_LOGIN_CALLBACK_PATH,
    LANGSMITH_STATE_COOKIE_PATH,
    LangSmithLogin,
)
from openswe.dashboard.langsmith_oauth import langsmith_oauth_configured
from openswe.dashboard.oauth import (
    COOKIE_NAME,
    DESKTOP_APP_ORIGINS,
    MCP_SIGN_IN_CALLBACK_PATH,
    SESSION_TTL_SECONDS,
    STATE_COOKIE_NAME,
    DesktopConnectExchange,
    clear_state_cookie,
    cookie_security,
    decode_session,
    decode_state,
    desktop_callback_url,
    desktop_handoff_from_state,
    enforce_github_login_gate,
    frontend_base_url,
    hash_state_nonce,
    is_dashboard_state,
    issue_connect_handoff,
    issue_desktop_handoff,
    issue_session,
    issue_state,
    new_state_nonce,
    optional_session,
    rebind_session,
    redeem_connect_handoff,
    redeem_desktop_handoff,
    require_session,
    sanitize_redirect_to,
    session_user_id,
    set_session_cookie,
    set_state_cookie,
    valid_handoff_challenge,
)
from openswe.dashboard.principal import DashboardPrincipal
from openswe.dashboard.profiles import (
    upsert_access_token,
)
from openswe.dashboard.user_preferences import get_user_preferences
from openswe.slack.oauth import slack_base_url, slack_oauth_configured
from openswe.slack.recovery import SlackRecovery
from openswe.users import User
from openswe.users.authorization import allowed_orgs
from openswe.utils.build_info import build_info
from openswe.utils.dashboard_links import PublicOrigin

router = APIRouter(tags=["auth"])

logger = logging.getLogger(__name__)

# Module-level so a local harness can point the browser leg at a fake consent
# page and still run the real login/callback code.
GITHUB_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"


@router.get("/auth/login")
async def auth_login(request: Request, redirect_to: str | None = None) -> RedirectResponse:
    """Everyone signs in with LangSmith; locally without it, as the `gh` CLI's user."""
    if (
        dev_login_enabled()
        and not langsmith_oauth_configured()
        and not request.query_params.get("desktop")
    ):
        return RedirectResponse(
            "/dashboard/api/auth/dev-login?"
            + urlencode({"redirect_to": sanitize_redirect_to(redirect_to)}),
            status_code=302,
        )
    query = f"?{request.url.query}" if request.url.query else ""
    return RedirectResponse(f"/dashboard/api/auth/langsmith/login{query}", status_code=302)


@router.get("/github/login")
async def github_link_login(
    redirect_to: str | None = None,
    slack_recovery: str | None = None,
    desktop_handoff: str | None = None,
    desktop_port: int | None = Query(default=None, ge=1024, le=65535),
    _session: dict[str, Any] = SESSION_DEP,
) -> RedirectResponse:
    """Start linking a GitHub account to the signed-in LangSmith person."""
    client_id = ENV.GITHUB_APP_CLIENT_ID.get()
    if not client_id:
        raise HTTPException(500, "GITHUB_APP_CLIENT_ID not configured")
    if slack_recovery:
        user = await DashboardPrincipal.from_session(_session).user()
        if user is None:
            raise HTTPException(401, "Robin account not found — sign in again")
        try:
            await SlackRecovery.read(slack_recovery, user.id)
        except HTTPException as exc:
            if exc.status_code != 400 or desktop_handoff:
                raise
            return RedirectResponse(
                await SlackRecovery.redirect(slack_recovery, str(exc.detail)), status_code=302
            )
    nonce = new_state_nonce()
    state = issue_state(
        redirect_to=sanitize_redirect_to(redirect_to) or frontend_base_url(),
        nonce_hash=hash_state_nonce(nonce),
        handoff_challenge=valid_handoff_challenge(desktop_handoff),
        handoff_port=desktop_port,
        slack_recovery=slack_recovery,
    )
    response = RedirectResponse(
        GitHubLink.consent_url(GITHUB_AUTHORIZE_URL, client_id, state), status_code=302
    )
    set_state_cookie(response, nonce)
    return response


@router.post("/github/connect")
async def github_connect_start(
    body: EmbeddedConnectStart,
    claims: EmbeddedRequesterDep,
) -> EmbeddedConnectLaunch:
    """Start linking GitHub from Robin mounted in LangSmith, which holds no Robin cookie."""
    client_id = ENV.GITHUB_APP_CLIENT_ID.get()
    if not client_id:
        raise HTTPException(500, "GITHUB_APP_CLIENT_ID not configured")
    if body.slack_recovery:
        await SlackRecovery.read(body.slack_recovery, claims.user.id)
    flow = await EmbeddedConnect.begin("github", body, claims.user)
    return EmbeddedConnectLaunch(
        url=GitHubLink.consent_url(GITHUB_AUTHORIZE_URL, client_id, flow.state())
    )


@router.post("/github/connect/redeem")
async def github_connect_redeem(
    body: EmbeddedConnectRedeem,
    claims: EmbeddedRequesterDep,
) -> EmbeddedConnectResult:
    """Link the GitHub account a finished connect flow proved to the person who started it."""
    result = EmbeddedConnect.redeem("github", body, claims.user)
    recovery = result.get("slack_recovery")
    slack_recovery = recovery if isinstance(recovery, str) else None
    try:
        await GitHubLink.from_handoff(result).join(
            DashboardPrincipal.from_session(claims), slack_recovery=slack_recovery
        )
    except HTTPException as exc:
        if not slack_recovery or exc.status_code not in {400, 409}:
            raise
        return EmbeddedConnectResult(
            connected=False,
            slack_recovery=slack_recovery,
            error=EmbeddedConnect.failure_message(exc),
        )
    return EmbeddedConnectResult(connected=True)


@router.post("/github/desktop/exchange")
async def github_link_desktop_exchange(
    body: DesktopConnectExchange, response: Response, session: dict[str, Any] = SESSION_DEP
) -> dict[str, Any]:
    """Finish a desktop GitHub link with the app's own session."""
    claims = redeem_connect_handoff(
        provider="github", purpose="desktop", code=body.code, verifier=body.verifier
    )
    principal = DashboardPrincipal.from_session(session)
    recovery = claims.get("slack_recovery")
    user = await GitHubLink.from_handoff(claims).join(
        principal, slack_recovery=recovery if isinstance(recovery, str) else None
    )
    token = GitHubLink.session(principal, user, session.get("email"))
    set_session_cookie(response, token)
    return {"connected": True, "session": token, "expires_in": SESSION_TTL_SECONDS}


@router.get("/auth/dev-login")
async def auth_dev_login(redirect_to: str | None = None) -> Response:
    """Sign in locally as the `gh` CLI's user, with no GitHub App involved.

    Refused outside `langgraph dev`, and still subject to the login allowlist.
    """
    if not dev_login_enabled():
        raise HTTPException(404, "not found")
    try:
        credentials = await gh_credentials()
    except GhUnavailable as exc:
        raise HTTPException(503, f"gh CLI unavailable: {exc}") from exc

    await enforce_github_login_gate(credentials.login)
    signed_in = await User.sign_in(
        "github",
        credentials.external_id,
        login=credentials.login,
        email=credentials.email,
        display_name=credentials.display_name,
        avatar_url=credentials.avatar_url,
    )
    await upsert_access_token(credentials.login, credentials.email, credentials.token)
    session_jwt = issue_session(
        login=credentials.login,
        email=credentials.email or None,
        avatar_url=credentials.avatar_url or None,
        user_id=str(signed_in.id),
    )
    logger.info("Signed in from the gh CLI", extra={"github_login": credentials.login})
    response = RedirectResponse(
        sanitize_redirect_to(redirect_to) or frontend_base_url(), status_code=302
    )
    set_session_cookie(response, session_jwt)
    return response


@router.get("/auth/callback")
async def auth_callback(request: Request, state: str, code: str | None = None) -> Response:
    if not is_dashboard_state(state):
        # The GitHub App has this one callback, so MCP sign-ins return here too.
        return RedirectResponse(f"{MCP_SIGN_IN_CALLBACK_PATH}?{request.url.query}", 302)
    state_payload = decode_state(state)
    if state_payload.get("provider", "github") != "github":
        raise HTTPException(400, "oauth provider mismatch")
    flow = EmbeddedConnect.resuming(state_payload, "github")
    if flow is not None:
        # The flow, not a Robin cookie this browser may hold, names who started it.
        return RedirectResponse(
            flow.finish({"failure": "GitHub linking was cancelled — please retry"})
            if code is None
            else await flow.settle(GitHubLink.from_code(code)),
            status_code=302,
        )
    if code is None:
        raise HTTPException(400, "GitHub linking was cancelled — please retry")
    state_nonce_hash = state_payload.get("nonce_hash")
    cookie_nonce = request.cookies.get(STATE_COOKIE_NAME)
    handoff = desktop_handoff_from_state(state_payload)
    if handoff is None and (
        not isinstance(state_nonce_hash, str)
        or not cookie_nonce
        or not hmac.compare_digest(hash_state_nonce(cookie_nonce), state_nonce_hash)
    ):
        # Either the cookie went missing (different browser, expired,
        # cookies blocked) or the state was issued for a different session.
        raise HTTPException(400, "oauth state mismatch — please retry")

    link = await GitHubLink.from_code(code)
    recovery = state_payload.get("slack_recovery")
    slack_recovery = recovery if isinstance(recovery, str) else None
    if handoff is not None:
        # The app finishes the link under the session it holds.
        challenge, port = handoff
        handoff_code = issue_connect_handoff(
            provider="github",
            purpose="desktop",
            challenge=challenge,
            claims={**link.handoff_claims(), "slack_recovery": slack_recovery},
        )
        response = RedirectResponse(desktop_callback_url(port, handoff_code), status_code=302)
        clear_state_cookie(response)
        return response

    session = await require_session(request)
    principal = DashboardPrincipal.from_session(session)
    try:
        user = await link.join(principal, slack_recovery=slack_recovery)
    except HTTPException as exc:
        if not slack_recovery or exc.status_code not in {400, 409}:
            raise
        error = exc.detail["message"] if isinstance(exc.detail, dict) else str(exc.detail)
        response = RedirectResponse(
            await SlackRecovery.redirect(slack_recovery, error), status_code=302
        )
        clear_state_cookie(response)
        return response
    redirect_to = (
        f"{frontend_base_url()}/my-settings/connections"
        if slack_recovery
        else sanitize_redirect_to(state_payload.get("redirect_to")) or frontend_base_url()
    )
    response = RedirectResponse(redirect_to, status_code=302)
    set_session_cookie(response, GitHubLink.session(principal, user, session.get("email")))
    clear_state_cookie(response)
    return response


class DesktopHandoffExchange(BaseModel):
    code: str
    verifier: str


@router.post("/auth/desktop/exchange")
async def auth_desktop_exchange(body: DesktopHandoffExchange) -> dict[str, object]:
    token = redeem_desktop_handoff(code=body.code, verifier=body.verifier)
    await DashboardPrincipal.from_session(decode_session(token)).authorize(
        path="/dashboard/api/auth/desktop/exchange"
    )
    return {"session": token, "expires_in": SESSION_TTL_SECONDS}


class DesktopLangSmithAccess(BaseModel):
    api_url: str
    expires_at: datetime
    headers: dict[str, str]


@router.post("/auth/desktop/langsmith-access")
async def auth_desktop_langsmith_access(
    request: Request, response: Response
) -> DesktopLangSmithAccess:
    """Return the signed-in person's credential and request context for LangSmith."""
    if request.headers.get("origin") not in DESKTOP_APP_ORIGINS:
        raise HTTPException(403, "LangSmith access requires the Robin desktop app")
    session = optional_session(request)
    if session is None:
        raise HTTPException(401, "Sign in with LangSmith to use Robin")
    principal = DashboardPrincipal.from_session(session)
    if principal.provider != "langsmith" or principal.langsmith_subject is None:
        raise HTTPException(401, "Sign in with LangSmith to use Robin")

    login = LangSmithLogin()
    access_token = await login.authorize_session(principal)
    if access_token.expires_at is None or access_token.expires_at <= datetime.now(UTC):
        raise HTTPException(401, "LangSmith login expired — sign in again")

    response.headers["Cache-Control"] = "no-store"
    return DesktopLangSmithAccess(
        api_url=login.issuer,
        expires_at=access_token.expires_at,
        headers={
            "Authorization": f"Bearer {access_token.token}",
            "X-Organization-Id": login.org_id,
            "X-Tenant-Id": login.workspace_id,
            "X-User-Id": principal.langsmith_subject,
        },
    )


@router.post("/auth/logout")
async def auth_logout(request: Request) -> Response:
    session = optional_session(request)
    if session is not None:
        try:
            principal = DashboardPrincipal.from_session(session)
            key = principal.subject
            if principal.provider == "github":
                user = await principal.user()
                if user is not None:
                    key = f"user:{user.id}"
            await LangSmithLogin().logout(key)
        except Exception:
            logger.warning("Could not revoke LangSmith grant during logout", exc_info=True)
    response = Response(status_code=204)
    secure, samesite = cookie_security()
    response.delete_cookie(COOKIE_NAME, path="/", samesite=samesite, secure=secure)
    return response


@router.get("/me")
async def me(request: Request, response: Response, reader: DashboardReadDep) -> dict[str, Any]:
    session = reader.claims
    principal = reader.principal
    user = reader.user
    if (
        request.cookies.get(COOKIE_NAME)
        and user is not None
        and session_user_id(session) != user.id
    ):
        # The dashboard boots here, so every stale cookie is repaired on its next load.
        set_session_cookie(response, rebind_session(session, str(user.id)))
        logger.info(
            "Rebound a stale session to its user",
            extra={"github_login": session["sub"], "user_id": str(user.id)},
        )
    if principal.provider == "langsmith" and user is not None and request.cookies.get(COOKIE_NAME):
        set_session_cookie(response, GitHubLink.session(principal, user, reader.email))
        principal = DashboardPrincipal.from_session({**session, "sub": user.session_login})
    preferences = await get_user_preferences(principal.subject, session=reader.session)
    return {
        "login": principal.subject,
        "auth_provider": principal.provider,
        "github_login": principal.github_login,
        "requires_github_link": False,
        "display_name": user.display_name if user else "",
        "email": session.get("email") or (user.email or None if user else None),
        "avatar_url": (user.avatar_url if user else None) or session.get("avatar_url"),
        "user_id": str(user.id) if user else session.get("user_id"),
        "slack_user_id": (user.slack_user_id or None) if user else None,
        "is_admin": session_is_admin(session),
        # The web UI shows these organizations' repositories by name alone; plugins never see the list.
        "base_orgs": list(allowed_orgs()),
        "follow_up_behavior": preferences["follow_up_behavior"],
        "auto_show_changes": preferences["auto_show_changes"],
        # Whether new threads are stamped `transcript: v2` (`openswe/threads/runs.py`),
        # so the thread the UI seeds after `run.start` can carry the same stamp.
        "transcript_recording": True,
        "slack_oauth_enabled": slack_oauth_configured(),
        "api_base_url": PublicOrigin.dashboard_api_base_url(),
        "slack_base_url": slack_base_url(),
        "build_info": build_info(),
    }


@router.get("/auth/langsmith/login")
async def auth_langsmith_login(
    redirect_to: str | None = None,
    connect_slack: bool = False,
    desktop: bool = False,
    desktop_handoff: str | None = None,
    desktop_port: int | None = Query(default=None, ge=1024, le=65535),
) -> RedirectResponse:
    if connect_slack:
        if desktop or desktop_handoff is not None or desktop_port is not None:
            raise HTTPException(400, "Slack onboarding requires browser sign-in")
        if not slack_oauth_configured():
            raise HTTPException(503, "Slack OAuth is not configured")
    challenge = valid_handoff_challenge(desktop_handoff)
    if (challenge is None) != (desktop_port is None):
        raise HTTPException(
            400, "Desktop LangSmith login requires a PKCE challenge and loopback port"
        )
    nonce = new_state_nonce()
    url = await LangSmithLogin().start(
        redirect_uri=PublicOrigin.dashboard_api_base_url() + LANGSMITH_LOGIN_CALLBACK_PATH,
        redirect_to=sanitize_redirect_to(redirect_to) or frontend_base_url(),
        nonce=nonce,
        handoff_challenge=challenge,
        handoff_port=desktop_port,
        connect_slack=connect_slack,
    )
    response = RedirectResponse(url, status_code=302)
    set_state_cookie(response, nonce, path=LANGSMITH_STATE_COOKIE_PATH)
    return response


@router.post("/langsmith/connect")
async def langsmith_connect_start(
    body: EmbeddedConnectStart,
    claims: EmbeddedRequesterDep,
) -> EmbeddedConnectLaunch:
    """Renew the LangSmith grant from Robin mounted in LangSmith, which holds no Robin cookie."""
    if not langsmith_oauth_configured():
        raise HTTPException(503, "LangSmith login is not configured")
    if body.slack_recovery is not None:
        raise HTTPException(400, "Slack recovery continues by connecting GitHub")
    flow = await EmbeddedConnect.begin("langsmith", body, claims.user)
    url = await LangSmithLogin().start(
        redirect_uri=PublicOrigin.dashboard_api_base_url() + LANGSMITH_LOGIN_CALLBACK_PATH,
        redirect_to=flow.return_url,
        nonce=None,
        handoff_challenge=None,
        handoff_port=None,
        connect_challenge=flow.challenge,
        linking_user_id=flow.user_id,
    )
    return EmbeddedConnectLaunch(url=url)


@router.post("/langsmith/connect/redeem")
async def langsmith_connect_redeem(
    body: EmbeddedConnectRedeem,
    claims: EmbeddedRequesterDep,
) -> EmbeddedConnectResult:
    """Confirm a renewal flow the requester started; the callback already stored their grant."""
    EmbeddedConnect.redeem("langsmith", body, claims.user)
    return EmbeddedConnectResult(connected=True)


@router.get("/langsmith/callback")
async def auth_langsmith_callback(
    request: Request, state: str, code: str | None = None
) -> Response:
    """Finish LangSmith sign-in on the callback the LangSmith OAuth client registers."""
    payload = decode_state(state)
    if payload.get("provider") != "langsmith":
        raise HTTPException(400, "oauth provider mismatch")
    if (
        payload.get("redirect_uri")
        != PublicOrigin.dashboard_api_base_url() + LANGSMITH_LOGIN_CALLBACK_PATH
    ):
        raise HTTPException(400, "LangSmith sign-in used another callback — please retry")
    login = LangSmithLogin()
    flow = EmbeddedConnect.resuming(payload, "langsmith")
    if flow is not None:
        # The flow names whose grant this renews; no Robin session is issued.
        return RedirectResponse(
            flow.finish({"failure": "LangSmith sign-in was cancelled — please retry"})
            if not code
            else await flow.settle(login.renew(UUID(flow.user_id), payload, code)),
            status_code=302,
        )
    handoff = desktop_handoff_from_state(payload)
    nonce_hash = payload.get("nonce_hash")
    cookie_nonce = request.cookies.get(STATE_COOKIE_NAME)
    if handoff is None and (
        not isinstance(nonce_hash, str)
        or not cookie_nonce
        or not hmac.compare_digest(hash_state_nonce(cookie_nonce), nonce_hash)
    ):
        raise HTTPException(400, "oauth state mismatch — please retry login")
    if not code:
        raise HTTPException(400, "LangSmith sign-in was cancelled — please retry")
    account, tokens, token_endpoint, requested_at = await login.complete(payload, code)
    user = await User.sign_in(
        "langsmith",
        account.sub,
        email=account.email,
        display_name=account.name,
        avatar_url=account.picture,
        authorization=account,
    )
    await login.keep(user, account, tokens, token_endpoint, requested_at)
    if handoff is None:
        session_jwt = issue_session(
            login=user.session_login,
            email=account.email or None,
            avatar_url=account.picture or None,
            user_id=str(user.id),
            provider="langsmith",
            langsmith_subject=account.sub,
        )
        redirect_to = sanitize_redirect_to(payload.get("redirect_to")) or frontend_base_url()
        if payload.get("connect_slack") is True:
            redirect_to = PublicOrigin.dashboard_api_base_url() + "/dashboard/api/slack/login"
        response = RedirectResponse(redirect_to, status_code=302)
        set_session_cookie(response, session_jwt)
        clear_state_cookie(response, path=LANGSMITH_STATE_COOKIE_PATH)
        return response
    challenge, port = handoff
    handoff_code = issue_desktop_handoff(
        login=user.session_login,
        email=account.email or None,
        avatar_url=account.picture or None,
        user_id=str(user.id),
        provider="langsmith",
        langsmith_subject=account.sub,
        challenge=challenge,
    )
    response = RedirectResponse(desktop_callback_url(port, handoff_code), status_code=302)
    clear_state_cookie(response, path=LANGSMITH_STATE_COOKIE_PATH)
    return response
