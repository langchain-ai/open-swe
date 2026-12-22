"""GitHub App OAuth code-exchange, signed-JWT sessions, and the dashboard's cookies."""

import base64
import hashlib
import hmac
import logging
import re
import secrets
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Self
from urllib.parse import quote, urlparse
from uuid import UUID

import httpx2
import jwt
from fastapi import Depends, HTTPException, Request, Response
from fastapi.security import APIKeyCookie
from pydantic import BaseModel, Field, ValidationError, model_validator
from starlette.requests import HTTPConnection

from openswe.config import ENV
from openswe.github.org_membership import MembershipVerificationError
from openswe.github.token_auth import bearer_github_token
from openswe.users.authorization import (
    allowed_logins,
    allowed_orgs,
    is_authorized_github_login,
)
from openswe.utils.dashboard_links import (
    DashboardLinks,
    PublicOrigin,
    dashboard_api_base_url,
    dashboard_base_url,
    dashboard_is_same_origin,
)
from openswe.utils.http import DEFAULT_HTTP_TIMEOUT

logger = logging.getLogger(__name__)

COOKIE_NAME = "osw_session"
SESSION_COOKIE = APIKeyCookie(name=COOKIE_NAME, scheme_name="DashboardSession", auto_error=False)
STATE_COOKIE_NAME = "osw_oauth_state"
AUTH_PATH = "/dashboard/api/auth"
GITHUB_CALLBACK_PATH = f"{AUTH_PATH}/callback"
MCP_SIGN_IN_CALLBACK_PATH = f"{AUTH_PATH}/mcp/callback"
DESKTOP_APP_ORIGINS = frozenset({"robin://app", "open-swe://app"})
SESSION_TTL_SECONDS = 7 * 24 * 60 * 60
STATE_TTL_SECONDS = 600
HANDOFF_TTL_SECONDS = 120
TERMINAL_TICKET_TTL_SECONDS = 60
TERMINAL_TICKET_AUDIENCE = "open-swe-cloud-terminal"
UPLOAD_TICKET_TTL_SECONDS = 60 * 60
UPLOAD_TICKET_AUDIENCE = "open-swe-session-upload"
JWT_ALG = "HS256"


def issue_terminal_ticket(*, login: str, email: str | None, thread_id: str) -> str:
    now = int(time.time())
    payload = {
        "aud": TERMINAL_TICKET_AUDIENCE,
        "sub": login,
        "email": email,
        "thread_id": thread_id,
        "iat": now,
        "exp": now + TERMINAL_TICKET_TTL_SECONDS,
    }
    return jwt.encode(payload, _secret(), algorithm=JWT_ALG)


def decode_terminal_ticket(token: str, *, thread_id: str) -> dict[str, Any]:
    try:
        payload = jwt.decode(
            token,
            _secret(),
            algorithms=[JWT_ALG],
            audience=TERMINAL_TICKET_AUDIENCE,
            options={"require": ["aud", "sub", "thread_id", "iat", "exp"]},
        )
    except jwt.PyJWTError as exc:
        raise HTTPException(401, "invalid terminal ticket") from exc
    login = payload.get("sub")
    ticket_thread_id = payload.get("thread_id")
    if not isinstance(login, str) or not login or not isinstance(ticket_thread_id, str):
        raise HTTPException(401, "invalid terminal ticket")
    if not hmac.compare_digest(ticket_thread_id, thread_id):
        raise HTTPException(401, "invalid terminal ticket")
    email = payload.get("email")
    return {"sub": login, "email": email if isinstance(email, str) else None}


class UploadTicket(BaseModel):
    """Who may fill which reserved session-upload thread, or import any number of sessions."""

    sub: str = Field(min_length=1)
    email: str | None = None
    user_id: str | None = None
    thread_id: str | None = Field(default=None, min_length=1)
    import_header: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _one_target(self) -> Self:
        if (self.thread_id is None) == (self.import_header is None):
            raise ValueError("an upload ticket holds either a thread_id or an import_header")
        return self


def issue_upload_ticket(
    *,
    login: str,
    email: str | None,
    user_id: str | None,
    thread_id: str | None = None,
    import_header: dict[str, Any] | None = None,
) -> str:
    now = int(time.time())
    payload = {
        "aud": UPLOAD_TICKET_AUDIENCE,
        "sub": login,
        "email": email,
        "user_id": user_id,
        "thread_id": thread_id,
        "import_header": import_header,
        "iat": now,
        "exp": now + UPLOAD_TICKET_TTL_SECONDS,
    }
    return jwt.encode(payload, _secret(), algorithm=JWT_ALG)


def decode_upload_ticket(token: str) -> UploadTicket:
    try:
        payload = jwt.decode(
            token,
            _secret(),
            algorithms=[JWT_ALG],
            audience=UPLOAD_TICKET_AUDIENCE,
            options={"require": ["aud", "sub", "iat", "exp"]},
        )
        return UploadTicket.model_validate(payload)
    except (jwt.PyJWTError, ValidationError) as exc:
        raise HTTPException(401, "invalid or expired upload code") from exc


GITHUB_APP_CLIENT_ID = ENV.GITHUB_APP_CLIENT_ID.get()
GITHUB_APP_CLIENT_SECRET = ENV.GITHUB_APP_CLIENT_SECRET.get()


def _secret() -> str:
    s = ENV.DASHBOARD_JWT_SECRET.get()
    if not s:
        raise HTTPException(500, "DASHBOARD_JWT_SECRET not configured")
    return s


def allowed_dashboard_origins() -> set[str]:
    """Origins permitted for dashboard frontend requests and post-login redirects.

    Built from DASHBOARD_BASE_URL plus any DASHBOARD_ALLOWED_ORIGINS and
    DASHBOARD_ALIAS_URLS entries so the dashboard itself, its alias domains and
    its preview deploys are allowed — but nothing else.
    """
    origins: set[str] = set(PublicOrigin.aliases())
    base = dashboard_base_url()
    if base:
        origins.add(_origin_of(base))
    for entry in ENV.DASHBOARD_ALLOWED_ORIGINS.get().split(","):
        entry = entry.strip()
        if entry:
            origins.add(_origin_of(entry))
    origins.discard("")
    return origins


def _origin_of(url: str) -> str:
    """Normalize a URL or Origin header value to ``scheme://host[:port]``."""
    trimmed = url.strip().rstrip("/")
    if not trimmed or trimmed.lower() == "null":
        return ""
    parsed = urlparse(trimmed)
    if not parsed.scheme or not parsed.hostname:
        return ""
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower()
    try:
        port = parsed.port
    except ValueError:
        return ""
    if port is None:
        return f"{scheme}://{host}"
    default_port = 443 if scheme == "https" else 80 if scheme == "http" else None
    if default_port is not None and port == default_port:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def sanitize_redirect_to(redirect_to: str | None) -> str:
    """Return a safe post-login redirect URL."""
    fallback = DashboardLinks.landing_base_url()
    if not redirect_to:
        return fallback
    trimmed = redirect_to.strip()
    if safe_relative := DashboardLinks.safe_relative_route(trimmed):
        if not fallback:
            return safe_relative
        base = urlparse(fallback)
        mount = base.path.rstrip("/")
        path = urlparse(safe_relative).path
        if mount and (path == mount or path.startswith(f"{mount}/")):
            if DashboardLinks.is_blocked_redirect_path(path.removeprefix(mount)):
                return fallback
            return f"{base.scheme}://{base.netloc}{safe_relative}"
        return f"{fallback.rstrip('/')}{safe_relative}"
    parsed = urlparse(trimmed)
    route = DashboardLinks.route(trimmed)
    if DashboardLinks.is_blocked_redirect_path(parsed.path) or (
        route is not None and DashboardLinks.is_blocked_redirect_path(urlparse(route).path)
    ):
        return fallback
    candidate_origin = _origin_of(trimmed)
    if not candidate_origin:
        return fallback
    if candidate_origin in allowed_dashboard_origins() or route is not None:
        return trimmed
    logger.warning("Rejected redirect_to=%r — origin not in allowlist", redirect_to)
    return fallback


def validate_github_login_allowlist() -> None:
    if allowed_orgs() or allowed_logins():
        return
    message = "ALLOWED_GITHUB_ORGS or ALLOWED_GITHUB_USERS must be configured"
    logger.error(message)
    raise RuntimeError(message)


async def enforce_github_login_gate(login: str) -> None:
    try:
        if await is_authorized_github_login(login, strict=True):
            return
    except MembershipVerificationError as exc:
        detail = "GitHub organization membership could not be verified."
        if exc.status_codes:
            statuses = ", ".join(str(code) for code in exc.status_codes)
            detail += f" GitHub returned HTTP {statuses} for membership checks."
        if exc.rate_limited:
            detail += " GitHub rate-limited a membership check."
        raise HTTPException(503, detail) from exc
    logger.warning(
        "Rejected dashboard login",
        extra={"github_login": login, "reason": "not in allowed users or orgs"},
    )
    raise HTTPException(403, "your GitHub account is not authorized")


def issue_session(
    *,
    login: str,
    email: str | None,
    avatar_url: str | None,
    user_id: str,
    provider: Literal["github", "langsmith"] = "github",
    langsmith_subject: str | None = None,
) -> str:
    now = int(time.time())
    payload = {
        "sub": login,
        "email": email,
        "avatar_url": avatar_url,
        "user_id": user_id,
        "iat": now,
        "exp": now + SESSION_TTL_SECONDS,
        "purpose": "session",
    }
    if provider == "langsmith":
        payload.update(provider=provider, langsmith_subject=langsmith_subject)
    return jwt.encode(payload, _secret(), algorithm=JWT_ALG)


def rebind_session(session: dict[str, Any], user_id: str) -> str:
    """``session`` re-signed for ``user_id``, keeping its expiry."""
    return jwt.encode({**session, "user_id": user_id}, _secret(), algorithm=JWT_ALG)


def session_user_id(session: dict[str, Any]) -> UUID | None:
    """The person a session was minted for, or ``None`` for one issued without."""
    raw = session.get("user_id")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return UUID(raw)
    except ValueError:
        return None


def decode_session(token: str) -> dict[str, Any]:
    try:
        payload = jwt.decode(token, _secret(), algorithms=[JWT_ALG])
    except jwt.PyJWTError as e:
        raise HTTPException(401, f"invalid session: {e}") from e
    if "challenge" in payload or payload.get("purpose", "session") != "session":
        raise HTTPException(401, "invalid session purpose")
    return payload


def new_state_nonce() -> str:
    """A fresh random nonce used to bind state JWT ↔ browser cookie."""
    return secrets.token_urlsafe(32)


def hash_state_nonce(nonce: str) -> str:
    """HMAC the nonce so the value stored on the wire isn't reversible.

    We compare ``hash_state_nonce(cookie_nonce) == state.nonce_hash`` at
    callback time. Using HMAC over a constant-time digest also gives us
    timing-attack resistance via :func:`hmac.compare_digest` at the call
    site.
    """
    return hmac.new(_secret().encode(), nonce.encode(), hashlib.sha256).hexdigest()


def issue_state(
    *,
    redirect_to: str,
    nonce_hash: str | None,
    handoff_challenge: str | None = None,
    handoff_port: int | None = None,
    provider: Literal["github", "langsmith"] = "github",
    encrypted_code_verifier: str | None = None,
    redirect_uri: str | None = None,
    connect_slack: bool = False,
    linking_user_id: str | None = None,
    slack_recovery: str | None = None,
    connect_challenge: str | None = None,
) -> str:
    now = int(time.time())
    payload: dict[str, Any] = {
        "redirect_to": redirect_to,
        "iat": now,
        "exp": now + STATE_TTL_SECONDS,
    }
    if provider == "langsmith":
        payload.update(
            provider=provider,
            encrypted_code_verifier=encrypted_code_verifier,
            redirect_uri=redirect_uri,
        )
    if connect_slack:
        payload["connect_slack"] = True
    if linking_user_id is not None:
        payload["linking_user_id"] = linking_user_id
    if slack_recovery is not None:
        payload["slack_recovery"] = slack_recovery
    if nonce_hash is not None:
        payload["nonce_hash"] = nonce_hash
    if connect_challenge is not None:
        payload["connect_challenge"] = connect_challenge
    if handoff_challenge and handoff_port:
        payload["handoff_challenge"] = handoff_challenge
        payload["handoff_port"] = handoff_port
    return jwt.encode(payload, _secret(), algorithm=JWT_ALG)


def is_dashboard_state(state: str) -> bool:
    """Whether ``state`` is shaped like one ``issue_state`` minted, valid or not."""
    try:
        jwt.get_unverified_header(state)
    except jwt.DecodeError:
        return False
    return True


def decode_state(state: str) -> dict[str, Any]:
    try:
        return jwt.decode(state, _secret(), algorithms=[JWT_ALG])
    except jwt.PyJWTError as e:
        raise HTTPException(400, f"invalid state: {e}") from e


S256_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")


def pkce_s256_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def valid_handoff_challenge(value: str | None) -> str | None:
    """Return the desktop app's PKCE S256 challenge, or ``None`` when absent."""
    if not value:
        return None
    if not S256_CHALLENGE.fullmatch(value):
        raise HTTPException(400, "invalid desktop handoff challenge")
    return value


def desktop_callback_url(port: int, code: str) -> str:
    """Loopback redirect target for the desktop app's local login listener.

    Only the port crosses the wire; the host and path are fixed here so this
    can never be steered into an open redirect.
    """
    return f"http://127.0.0.1:{port}/callback?code={quote(code, safe='')}"


def _mint_handoff(*, challenge: str, claims: dict[str, Any]) -> str:
    """Sign a PKCE-bound code for the browser to hand back to the desktop app.

    A JWT is signed but not encrypted, and this one rides in a URL the browser
    records, so its claims have to be inert to whoever reads them: the identity
    a session is minted from, never a session itself; what was connected, never
    whose account to connect it to.
    """
    now = int(time.time())
    return jwt.encode(
        {**claims, "challenge": challenge, "iat": now, "exp": now + HANDOFF_TTL_SECONDS},
        _secret(),
        algorithm=JWT_ALG,
    )


def _decode_handoff(*, code: str, verifier: str) -> dict[str, Any]:
    """Return a handoff code's claims, proving the caller holds the verifier.

    The code reaches a loopback port through the user's browser, so redeeming
    it also requires the verifier the challenge committed to — and that never
    leaves the desktop app.
    """
    try:
        payload = jwt.decode(code, _secret(), algorithms=[JWT_ALG])
    except jwt.PyJWTError as e:
        raise HTTPException(400, f"invalid handoff code: {e}") from e
    challenge = payload.get("challenge")
    if not isinstance(challenge, str):
        raise HTTPException(400, "malformed handoff code")
    if not hmac.compare_digest(pkce_s256_challenge(verifier), challenge):
        raise HTTPException(400, "handoff verifier mismatch")
    return payload


def issue_desktop_handoff(
    *,
    login: str,
    email: str | None,
    avatar_url: str | None,
    challenge: str,
    user_id: str,
    provider: Literal["github", "langsmith"] = "github",
    langsmith_subject: str | None = None,
) -> str:
    """Mint the code the browser hands back after a desktop login."""
    claims: dict[str, object] = {
        "sub": login,
        "email": email,
        "avatar_url": avatar_url,
        "user_id": user_id,
        "purpose": "login",
    }
    if provider == "langsmith":
        claims.update(provider=provider, langsmith_subject=langsmith_subject)
    return _mint_handoff(challenge=challenge, claims=claims)


def redeem_desktop_handoff(*, code: str, verifier: str) -> str:
    """Mint the session a desktop handoff code was issued for."""
    payload = _decode_handoff(code=code, verifier=verifier)
    if payload.get("purpose") != "login":
        raise HTTPException(400, "handoff purpose mismatch")
    provider = payload.get("provider", "github")
    if provider not in {"github", "langsmith"}:
        raise HTTPException(400, "invalid handoff provider")
    login = payload.get("sub")
    user_id = payload.get("user_id")
    if not isinstance(login, str) or not login or not isinstance(user_id, str) or not user_id:
        raise HTTPException(400, "malformed handoff code")
    email = payload.get("email")
    avatar_url = payload.get("avatar_url")
    return issue_session(
        login=login,
        email=email if isinstance(email, str) else None,
        avatar_url=avatar_url if isinstance(avatar_url, str) else None,
        user_id=user_id,
        provider=provider,
        langsmith_subject=payload.get("langsmith_subject"),
    )


# Who redeems a connect code: Robin mounted in LangSmith, which links it to the person who
# started the flow, or the desktop app, which links it to the session it holds.
ConnectPurpose = Literal["langsmith", "desktop"]


def issue_connect_handoff(
    *, provider: str, purpose: ConnectPurpose, challenge: str, claims: dict[str, Any]
) -> str:
    """Mint the code the browser hands back after a connect flow."""
    return _mint_handoff(
        challenge=challenge, claims={**claims, "provider": provider, "purpose": purpose}
    )


def redeem_connect_handoff(
    *, provider: str, purpose: ConnectPurpose, code: str, verifier: str
) -> dict[str, Any]:
    """Return a connect code's claims, pinned to the provider and flow that minted them.

    Without the pins, a code from one connect flow could be redeemed by another
    provider's endpoint, or by a flow that links it to someone else.
    """
    payload = _decode_handoff(code=code, verifier=verifier)
    code_provider = payload.get("provider")
    if not isinstance(code_provider, str) or not hmac.compare_digest(code_provider, provider):
        raise HTTPException(400, "handoff provider mismatch")
    if payload.get("purpose") != purpose:
        raise HTTPException(400, "handoff purpose mismatch")
    return payload


def desktop_handoff_from_state(state_payload: dict[str, Any]) -> tuple[str, int] | None:
    """Return the PKCE challenge and loopback port a desktop flow was started with."""
    challenge = state_payload.get("handoff_challenge")
    port = state_payload.get("handoff_port")
    if isinstance(challenge, str) and isinstance(port, int):
        return challenge, port
    return None


# Dashboard route where users manage their GitHub↔Slack link.
PROFILE_SETTINGS_PATH = "/my-settings/connections"


def build_settings_url() -> str | None:
    """Return the dashboard Connections settings URL, or ``None`` if not configured.

    This is a plain, token-free link: it carries no per-user identity, so it is
    safe to share in a public Slack thread. The user signs in with GitHub from
    their own session and connects Slack via verified OIDC on the settings page.
    """
    frontend_base = DashboardLinks.base_url()
    if not frontend_base:
        return None
    return f"{frontend_base}{PROFILE_SETTINGS_PATH}"


async def require_session(
    request: HTTPConnection, _cookie: str | None = Depends(SESSION_COOKIE)
) -> dict[str, Any]:
    from openswe.dashboard.authentication import DashboardAuthentication

    async with DashboardAuthentication(request).authorized_person() as (_db, authorized):
        pass
    bind_audit_session(request, authorized)
    return authorized


def bind_audit_session(request: HTTPConnection, session: dict[str, object]) -> None:
    from openswe.audit_logs.middleware import bind_actor
    from openswe.audit_logs.models import AuditLogEnrichments

    login = session.get("sub")
    bind_actor(
        request,
        user_id=session_user_id(session),
        enrichments=AuditLogEnrichments(
            actor_kind="person", actor_login=login if isinstance(login, str) else None
        ),
    )


def optional_session(request: HTTPConnection) -> dict[str, Any] | None:
    """The caller's session, where another credential may serve instead.

    An unreadable cookie reads as no session: a route that accepts more than one
    kind of credential has to go on and try the others.
    """
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    try:
        return decode_session(token)
    except HTTPException:
        logger.debug("Ignoring an unreadable session cookie on a multi-credential route")
        return None


def request_origin(request: HTTPConnection) -> str | None:
    """Return the request's origin (scheme + host + port), if present and valid."""
    raw_origin = request.headers.get("origin")
    if raw_origin is not None:
        if raw_origin.strip().lower() == "null":
            return None
        origin = _origin_of(raw_origin)
        return origin if origin else None
    referer = request.headers.get("referer")
    if referer:
        origin = _origin_of(referer)
        return origin if origin else None
    return None


def require_same_origin(request: HTTPConnection) -> None:
    """Reject cross-site cookie-authenticated mutations (CSRF defense).

    No-op when no dashboard origins are configured (local setups without
    ``DASHBOARD_BASE_URL`` / ``DASHBOARD_ALLOWED_ORIGINS``).
    """
    allowed = allowed_dashboard_origins()
    if not allowed:
        return
    allowed.update(DESKTOP_APP_ORIGINS)
    request_base_origin = _origin_of(str(request.base_url))
    if request_base_origin:
        allowed.add(request_base_origin)
    origin = request_origin(request)
    if not origin or origin not in allowed:
        logger.warning(
            "Rejected %s %s — origin %r not in allowlist",
            request.scope.get("method", "WEBSOCKET"),
            request.url.path,
            origin,
        )
        raise HTTPException(403, "CSRF check failed")


def require_same_origin_for_mutations(request: HTTPConnection) -> None:
    if request.scope["type"] == "websocket":
        require_same_origin(request)
        return
    if request.scope.get("method") in {"GET", "HEAD", "OPTIONS"}:
        return
    # The origin allowlist defends the ambient session cookie. A request whose
    # only credential is an explicit header (a bearer token, or a LangSmith key in
    # X-Api-Key) can't be forged by a browser, so it has nothing to defend.
    if not isinstance(request, Request):
        raise HTTPException(400, "invalid request")
    explicit = bearer_github_token(request) or request.headers.get("x-api-key", "").strip()
    if explicit and not request.cookies.get(COOKIE_NAME):
        return
    require_same_origin(request)


def expires_at_from_github_response(data: dict[str, Any], *, field: str) -> str | None:
    """Convert GitHub ``expires_in`` / ``refresh_token_expires_in`` to an ISO timestamp."""
    raw = data.get(field)
    if not isinstance(raw, int | float) or raw <= 0:
        return None
    return (datetime.now(UTC) + timedelta(seconds=int(raw))).isoformat()


class GithubOAuthError(HTTPException):
    """A GitHub OAuth token endpoint error, carrying GitHub's ``error`` code."""

    def __init__(self, status_code: int, detail: str, *, error_code: str | None = None) -> None:
        super().__init__(status_code, detail)
        self.error_code = error_code


# Error codes GitHub returns when a refresh token can never mint a new access
# token again (the user must re-authorize). Anything else is treated as
# transient so we don't needlessly drop a usable authorization.
UNRECOVERABLE_REFRESH_ERROR_CODES = frozenset({"bad_refresh_token", "unauthorized_client"})


def is_unrecoverable_refresh_error(exc: BaseException) -> bool:
    """Whether ``exc`` means the stored refresh token is permanently dead."""
    return (
        isinstance(exc, GithubOAuthError)
        and (exc.error_code or "") in UNRECOVERABLE_REFRESH_ERROR_CODES
    )


async def _request_github_tokens(body: dict[str, str]) -> dict[str, Any]:
    if not GITHUB_APP_CLIENT_ID or not GITHUB_APP_CLIENT_SECRET:
        raise HTTPException(500, "GitHub App OAuth not configured")
    async with httpx2.AsyncClient(timeout=DEFAULT_HTTP_TIMEOUT) as client:
        resp = await client.post(
            "https://github.com/login/oauth/access_token",
            headers={"Accept": "application/json"},
            data=body,
        )
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict):
        raise HTTPException(502, "unexpected GitHub OAuth response")
    if data.get("error"):
        raise GithubOAuthError(
            400,
            f"github oauth error: {data.get('error_description') or data['error']}",
            error_code=str(data["error"]),
        )
    return data


async def exchange_code(code: str) -> dict[str, Any]:
    """Exchange an OAuth authorization code for user-to-server tokens."""
    data = await _request_github_tokens(
        {
            "client_id": GITHUB_APP_CLIENT_ID,
            "client_secret": GITHUB_APP_CLIENT_SECRET,
            "code": code,
        }
    )
    if not data.get("access_token"):
        raise HTTPException(400, f"oauth exchange failed: {data}")
    return data


async def refresh_user_access_token(refresh_token: str) -> dict[str, Any]:
    """Rotate an expiring user access token using its refresh token."""
    data = await _request_github_tokens(
        {
            "client_id": GITHUB_APP_CLIENT_ID,
            "client_secret": GITHUB_APP_CLIENT_SECRET,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }
    )
    if not data.get("access_token"):
        raise HTTPException(400, f"oauth refresh failed: {data}")
    return data


class GithubUser(BaseModel):
    """The GitHub account a dashboard session is minted from."""

    id: int
    login: str
    name: str | None = None
    avatar_url: str | None = None
    email: str | None = None


async def fetch_github_user(access_token: str) -> tuple[GithubUser, str | None]:
    """Return ``(user, primary_email)`` for the authenticated user."""
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    async with httpx2.AsyncClient(timeout=DEFAULT_HTTP_TIMEOUT) as client:
        u = await client.get("https://api.github.com/user", headers=headers)
        u.raise_for_status()
        user = GithubUser.model_validate(u.json())
        email = user.email
        if not email:
            e = await client.get("https://api.github.com/user/emails", headers=headers)
            if e.status_code == 200:
                primary = next((x for x in e.json() if x.get("primary")), None)
                if primary:
                    email = primary.get("email")
    return user, email


def frontend_base_url() -> str:
    v = DashboardLinks.landing_base_url()
    if not v:
        raise HTTPException(500, "DASHBOARD_BASE_URL not configured")
    return v


def cookie_security() -> tuple[bool, Literal["lax", "none"]]:
    """Cookie ``secure``/``samesite`` flags derived from where the dashboard is served.

    On the API's own origin (the bundled dashboard, or local dev) the session
    cookie is ``SameSite=Lax``, ``Secure`` only over HTTPS since ``Secure``
    cookies are rejected on ``http://localhost``. A dashboard on another origin
    (the split deployment) needs ``Secure; SameSite=None`` for the browser to
    send the cookie cross-site. With no dashboard at all there is no other origin
    to allow, and the origin check that guards cross-site cookies has nothing to
    check against, so the cookie stays ``Lax``.
    """
    secure = dashboard_api_base_url().startswith("https://")
    if not secure or not dashboard_base_url() or dashboard_is_same_origin():
        return secure, "lax"
    return True, "none"


def set_session_cookie(response: Response, jwt_token: str) -> None:
    secure, samesite = cookie_security()
    response.set_cookie(
        key=COOKIE_NAME,
        value=jwt_token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        secure=secure,
        samesite=samesite,
        path="/",
    )


def set_state_cookie(response: Response, nonce: str, *, path: str = "/dashboard/api/auth") -> None:
    # SameSite=Lax so GitHub's top-level redirect back to /auth/callback
    # still presents this cookie; the cookie is single-purpose and lives
    # only for the duration of one OAuth round-trip.
    secure, _ = cookie_security()
    response.set_cookie(
        key=STATE_COOKIE_NAME,
        value=nonce,
        max_age=STATE_TTL_SECONDS,
        httponly=True,
        secure=secure,
        samesite="lax",
        path=path,
    )


def clear_state_cookie(response: Response, *, path: str = "/dashboard/api/auth") -> None:
    secure, _ = cookie_security()
    response.delete_cookie(STATE_COOKIE_NAME, path=path, samesite="lax", secure=secure)


class DesktopConnectExchange(BaseModel):
    """Body of a desktop connect handoff redemption."""

    code: str
    verifier: str
