"""LangSmith login and live organization authorization for independent accounts."""

import asyncio
import logging
import secrets
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import TYPE_CHECKING
from urllib.parse import urlencode, urlparse
from uuid import UUID

import httpx2
from fastapi import HTTPException
from pydantic import BaseModel, Field, JsonValue, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from openswe.config import ENV
from openswe.dashboard.langsmith_oauth import langsmith_issuer, langsmith_oauth_configured
from openswe.dashboard.login_lost import login_dropped
from openswe.dashboard.oauth import hash_state_nonce, issue_state, pkce_s256_challenge
from openswe.dashboard.oauth_credentials import (
    OAuthCredential,
    delete_credential,
    load_credential,
    save_credential,
)
from openswe.dashboard.oauth_refresh import refresh_guard
from openswe.database import postgres
from openswe.encryption import decrypt_token, encrypt_token
from openswe.users.authorization import UnauthorizedUser
from openswe.utils.dashboard_links import PublicOrigin
from openswe.utils.http_pool import pooled_transport

if TYPE_CHECKING:
    from openswe.dashboard.principal import DashboardPrincipal
    from openswe.users import User

logger = logging.getLogger(__name__)

LANGSMITH_AUTHORIZATION_TTL = timedelta(minutes=15)
LANGSMITH_WORKSPACE_LOGIN_SINCE = datetime(2026, 11, 12, 4, 15, 14, tzinfo=UTC)
# The callback already registered on the LangSmith OAuth client.
LANGSMITH_LOGIN_CALLBACK_PATH = "/dashboard/api/langsmith/callback"
LANGSMITH_STATE_COOKIE_PATH = "/dashboard/api/langsmith"
# LangSmith's edge rate limiter rejects a request before the app sees it, so
# resending it cannot replay an authorization code.
LANGSMITH_RATE_LIMIT_ATTEMPTS = 3
LANGSMITH_RATE_LIMIT_MAX_WAIT = 2.0
MAX_CACHED_USER_GROUPS = 4096


@dataclass(frozen=True)
class LangSmithAccessToken:
    token: str
    expires_at: datetime | None


class LangSmithAccount(BaseModel):
    sub: str = Field(min_length=1)
    ls_org_id: str
    email: str = ""
    name: str = ""
    picture: str = ""

    def handoff_claims(self) -> dict[str, JsonValue]:
        """What a renewal flow keeps: only whose grant was renewed; the tokens are stored."""
        return {"langsmith_subject": self.sub}

    def require_allowed_org(self, org_id: str) -> None:
        if not org_id or self.ls_org_id != org_id:
            raise UnauthorizedUser("This LangSmith organization is not authorized")


class LangSmithOrgDiscovery:
    def __init__(self) -> None:
        self.identity: tuple[str, str] | None = None
        self.org_id = ""
        self.workspace_id = ""
        self.expires_at = 0.0
        self.lock = asyncio.Lock()

    async def resolve(self) -> tuple[str, str]:
        key = ENV.LANGSMITH_API_KEY.get()
        if not key:
            raise HTTPException(503, "LangSmith login is not configured")
        endpoint = ENV.LANGSMITH_ENDPOINT.get().rstrip("/")
        # The key itself, not a digest: it already lives in this process's environment,
        # and a rotated key must re-run discovery.
        identity = (endpoint, key)
        async with self.lock:
            if self.identity == identity and monotonic() < self.expires_at:
                if not self.org_id or not self.workspace_id:
                    raise HTTPException(
                        503, "LangSmith organization discovery is temporarily unavailable"
                    )
                return self.org_id, self.workspace_id
            try:
                org_id, workspace_id = await self.discover(endpoint, key)
            except HTTPException:
                self.identity = identity
                self.org_id = ""
                self.workspace_id = ""
                self.expires_at = monotonic() + 3
                raise
            self.identity = identity
            self.org_id = org_id
            self.workspace_id = workspace_id
            self.expires_at = monotonic() + LANGSMITH_AUTHORIZATION_TTL.total_seconds()
            return org_id, workspace_id

    async def discover(self, endpoint: str, key: str) -> tuple[str, str]:
        try:
            async with httpx2.AsyncClient(
                timeout=httpx2.Timeout(3.0, connect=1.0), transport=pooled_transport()
            ) as client:
                response = await client.get(
                    endpoint + "/auth/public",
                    headers={"Accept": "application/json", "X-Api-Key": key},
                    follow_redirects=False,
                )
            response.raise_for_status()
            data = response.json()
        except (httpx2.HTTPError, ValueError) as exc:
            raise HTTPException(
                503, "Could not determine the authorized LangSmith organization"
            ) from exc
        org_id = data.get("organization_id") if isinstance(data, dict) else None
        if not isinstance(org_id, str) or not org_id.strip():
            raise HTTPException(503, "Invalid LangSmith deployment organization response")
        workspace_id = data.get("tenant_id") if isinstance(data, dict) else None
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise HTTPException(503, "Invalid LangSmith deployment workspace response")
        return org_id, workspace_id


LANGSMITH_ORG_DISCOVERY = LangSmithOrgDiscovery()


type UserGroupsKey = tuple[str, str, str]


class LangSmithUserGroups:
    """Each linked user's LangSmith group IDs, kept for ``LANGSMITH_AUTHORIZATION_TTL``.

    Trace routing reads them as runs start and sends open, all from Robin's shared egress
    IPs, so an uncached lookup per message exhausts LangSmith's per-IP rate limit. A
    group change therefore reroutes traces only after the cached answer expires. Failed
    lookups are not kept.
    """

    def __init__(self) -> None:
        self.known: OrderedDict[UserGroupsKey, tuple[frozenset[str], float]] = OrderedDict()
        self.looking_up: dict[UserGroupsKey, asyncio.Task[frozenset[str]]] = {}

    async def get(
        self, key: UserGroupsKey, lookup: Callable[[], Awaitable[frozenset[str]]]
    ) -> frozenset[str]:
        known = self.known.get(key)
        if known is not None and known[1] > monotonic():
            return known[0]
        task = self.looking_up.get(key)
        if task is None:
            task = asyncio.create_task(self._remember(key, lookup))
            self.looking_up[key] = task
            task.add_done_callback(lambda done: self._finish(key, done))
        # A run start and its send trace look up the same owner at once; they share one
        # lookup, which one of them going away must not cancel.
        return await asyncio.shield(task)

    async def _remember(
        self, key: UserGroupsKey, lookup: Callable[[], Awaitable[frozenset[str]]]
    ) -> frozenset[str]:
        groups = await lookup()
        self.known[key] = (groups, monotonic() + LANGSMITH_AUTHORIZATION_TTL.total_seconds())
        self.known.move_to_end(key)
        while len(self.known) > MAX_CACHED_USER_GROUPS:
            self.known.popitem(last=False)
        return groups

    def _finish(self, key: UserGroupsKey, task: asyncio.Task[frozenset[str]]) -> None:
        if self.looking_up.get(key) is task:
            del self.looking_up[key]
        if not task.cancelled():
            task.exception()

    def clear(self) -> None:
        self.known.clear()


LANGSMITH_USER_GROUPS = LangSmithUserGroups()


class LangSmithLogin:
    @staticmethod
    def slack_onboarding_url() -> str | None:
        base = PublicOrigin.dashboard_api_base_url()
        return f"{base}/dashboard/api/auth/langsmith/login?connect_slack=true" if base else None

    def __init__(self) -> None:
        self.issuer = langsmith_issuer()
        self.client_id = ENV.LANGSMITH_OAUTH_CLIENT_ID.get()
        self.client_secret = ENV.LANGSMITH_OAUTH_CLIENT_SECRET.get()
        self.org_id = ""
        self.workspace_id = ""

    async def allowed_org(self) -> str:
        self.org_id, self.workspace_id = await LANGSMITH_ORG_DISCOVERY.resolve()
        return self.org_id

    async def require_configured(self) -> None:
        if not langsmith_oauth_configured():
            raise HTTPException(503, "LangSmith login is not configured")
        await self.allowed_org()

    def same_origin(self, url: str) -> str:
        issuer, endpoint = urlparse(self.issuer), urlparse(url)
        if (issuer.scheme, issuer.netloc) != (endpoint.scheme, endpoint.netloc):
            raise HTTPException(502, "LangSmith OAuth endpoint is on another origin")
        if endpoint.username or endpoint.password or endpoint.fragment:
            raise HTTPException(502, "Invalid LangSmith OAuth endpoint")
        return url

    async def request(
        self, method: str, url: str, *, token: str | None = None, data: dict[str, str] | None = None
    ) -> object:
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            async with httpx2.AsyncClient(
                timeout=httpx2.Timeout(15.0, connect=5.0), transport=pooled_transport()
            ) as client:
                for attempt in range(1, LANGSMITH_RATE_LIMIT_ATTEMPTS + 1):
                    response = await client.request(
                        method, self.same_origin(url), headers=headers, data=data
                    )
                    if response.status_code != 429 or attempt == LANGSMITH_RATE_LIMIT_ATTEMPTS:
                        break
                    await asyncio.sleep(self.rate_limit_wait(response, attempt))
        except httpx2.RequestError as exc:
            raise HTTPException(503, "LangSmith authorization is temporarily unavailable") from exc
        if not response.is_success:
            raise self.failure(response)
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise HTTPException(502, "Invalid LangSmith authorization response") from exc

    @staticmethod
    def rate_limit_wait(response: httpx2.Response, attempt: int) -> float:
        try:
            requested = float(response.headers.get("Retry-After", ""))
        except ValueError:
            requested = 0.5 * attempt
        return min(requested, LANGSMITH_RATE_LIMIT_MAX_WAIT) if requested >= 0 else 0.0

    @staticmethod
    def failure(response: httpx2.Response) -> HTTPException:
        try:
            body: object = response.json()
        except ValueError:
            body = None
        if response.status_code in {401, 403} or (
            isinstance(body, dict) and body.get("error") == "invalid_grant"
        ):
            return HTTPException(401, "LangSmith authorization expired or revoked — sign in again")
        logger.warning(
            "LangSmith authorization request failed",
            extra={
                "status_code": response.status_code,
                "langsmith_path": response.request.url.path,
            },
        )
        return HTTPException(503, "LangSmith authorization is temporarily unavailable")

    async def metadata(self) -> dict[str, str]:
        await self.require_configured()
        data = await self.request("GET", self.issuer + "/.well-known/openid-configuration")
        if not isinstance(data, dict) or data.get("issuer") != self.issuer:
            raise HTTPException(502, "Invalid LangSmith OAuth issuer")
        endpoints: dict[str, str] = {}
        for name in ("authorization_endpoint", "token_endpoint", "userinfo_endpoint"):
            endpoint = data.get(name)
            if not isinstance(endpoint, str) or not endpoint:
                raise HTTPException(502, "Incomplete LangSmith OAuth discovery")
            endpoints[name] = self.same_origin(endpoint)
        revocation_endpoint = data.get("revocation_endpoint")
        if isinstance(revocation_endpoint, str) and revocation_endpoint:
            endpoints["revocation_endpoint"] = self.same_origin(revocation_endpoint)
        return endpoints

    async def start(
        self,
        *,
        redirect_uri: str,
        redirect_to: str,
        nonce: str | None,
        handoff_challenge: str | None,
        handoff_port: int | None,
        connect_slack: bool = False,
        connect_challenge: str | None = None,
        linking_user_id: str | None = None,
    ) -> str:
        endpoints = await self.metadata()
        verifier = secrets.token_urlsafe(32)
        state = issue_state(
            redirect_to=redirect_to,
            nonce_hash=hash_state_nonce(nonce) if nonce is not None else None,
            handoff_challenge=handoff_challenge,
            handoff_port=handoff_port,
            provider="langsmith",
            encrypted_code_verifier=encrypt_token(verifier),
            redirect_uri=redirect_uri,
            connect_slack=connect_slack,
            connect_challenge=connect_challenge,
            linking_user_id=linking_user_id,
        )
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": pkce_s256_challenge(verifier),
            "code_challenge_method": "S256",
            "scope": "openid profile email offline_access",
            "resource": self.issuer,
            "organization_id": self.org_id,
            "workspace_id": self.workspace_id,
        }
        return endpoints["authorization_endpoint"] + "?" + urlencode(params)

    async def account(
        self, token: str, *, userinfo_endpoint: str | None = None
    ) -> LangSmithAccount:
        await self.require_configured()
        # The organization list is fetched alongside the identity, but read only once the
        # identity is valid, so its errors still come first.
        listing = asyncio.ensure_future(
            self.request("GET", self.issuer + "/orgs?skip_create=true", token=token)
        )
        try:
            data = await self.request(
                "GET", userinfo_endpoint or self.issuer + "/userinfo", token=token
            )
            try:
                account = LangSmithAccount.model_validate(data)
            except ValidationError as exc:
                raise HTTPException(502, "Invalid LangSmith identity response") from exc
            try:
                account.require_allowed_org(self.org_id)
            except UnauthorizedUser as exc:
                raise HTTPException(403, "Your LangSmith organization is not authorized") from exc
        except BaseException:
            # The identity's error is the one raised; a failed listing's is dropped.
            listing.add_done_callback(lambda task: task.cancelled() or task.exception())
            listing.cancel()
            raise
        organizations = await listing
        if not isinstance(organizations, list):
            raise HTTPException(502, "Invalid LangSmith organization response")
        if not any(isinstance(org, dict) and org.get("id") == self.org_id for org in organizations):
            raise HTTPException(
                403, "Your LangSmith account is not a member of the authorized organization"
            )
        return account

    async def complete(
        self, state: Mapping[str, object], code: str
    ) -> tuple[LangSmithAccount, dict[str, object], str, datetime]:
        """The account, tokens, token endpoint, and the time just before the tokens were requested."""
        if state.get("provider") != "langsmith":
            raise HTTPException(400, "Invalid LangSmith OAuth state")
        encrypted_verifier = state.get("encrypted_code_verifier")
        redirect_uri = state.get("redirect_uri")
        if not isinstance(encrypted_verifier, str) or not isinstance(redirect_uri, str):
            raise HTTPException(400, "Incomplete LangSmith OAuth state")
        verifier = decrypt_token(encrypted_verifier)
        if not verifier:
            raise HTTPException(400, "Invalid LangSmith OAuth verifier")
        endpoints = await self.metadata()
        requested_at = datetime.now(UTC)
        data = await self.request(
            "POST",
            endpoints["token_endpoint"],
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "code_verifier": verifier,
                "redirect_uri": redirect_uri,
                "resource": self.issuer,
            },
        )
        tokens = self.tokens(data)
        account = await self.account(
            str(tokens["access_token"]), userinfo_endpoint=endpoints["userinfo_endpoint"]
        )
        return account, tokens, endpoints["token_endpoint"], requested_at

    async def keep(
        self,
        user: User,
        account: LangSmithAccount,
        tokens: dict[str, object],
        token_endpoint: str,
        requested_at: datetime,
    ) -> None:
        """Store the grant a sign-in returned as ``user``'s, and retire their lost-login warning."""
        from openswe.notifications.service import AppNotification

        key = f"user:{user.id}"
        async with refresh_guard("langsmith_login", key):
            await self.save(
                key,
                tokens,
                token_endpoint,
                email=account.email or None,
                requested_at=requested_at,
            )
            try:
                await AppNotification.resolve(user.id, key_prefix="langsmith-login-lost:")
            except Exception:
                logger.warning(
                    "Could not retire a recovered login warning",
                    extra={"robin_user_id": str(user.id)},
                    exc_info=True,
                )

    async def renew(
        self, user_id: UUID | None, state: Mapping[str, object], code: str
    ) -> LangSmithAccount:
        """Finish a sign-in someone started to renew their own grant; refuse another account's."""
        from openswe.users import User

        account, tokens, token_endpoint, requested_at = await self.complete(state, code)
        user = await User.for_identity("langsmith", account.sub)
        if user is None or user.id != user_id:
            raise HTTPException(
                403, "Sign in to LangSmith with the account you use Robin with, then try again"
            )
        await self.keep(user, account, tokens, token_endpoint, requested_at)
        return account

    @staticmethod
    def tokens(data: object) -> dict[str, object]:
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("access_token"), str)
            or not data["access_token"]
        ):
            raise HTTPException(502, "LangSmith OAuth returned no access token")
        return data

    async def save(
        self,
        key: str,
        tokens: dict[str, object],
        token_endpoint: str,
        *,
        previous: OAuthCredential | None = None,
        email: str | None = None,
        authorized_until: datetime | None = None,
        requested_at: datetime | None = None,
    ) -> None:
        """Store `tokens`, expiring `expires_in` after `requested_at`.

        LangSmith starts the lifetime when it issues the token, so `requested_at` is
        the time just before the token request; it defaults to now.
        """
        refresh_token = tokens.get("refresh_token")
        expires_in = tokens.get("expires_in")
        if not isinstance(expires_in, int | float) or expires_in <= 0:
            raise HTTPException(502, "LangSmith OAuth returned no token expiry")
        await save_credential(
            "langsmith_login",
            key,
            encrypted_access_token=encrypt_token(str(tokens["access_token"])),
            encrypted_refresh_token=encrypt_token(refresh_token)
            if isinstance(refresh_token, str) and refresh_token
            else previous.encrypted_refresh_token
            if previous
            else None,
            access_token_expires_at=(requested_at or datetime.now(UTC))
            + timedelta(seconds=expires_in),
            client_id=self.client_id,
            token_endpoint=self.same_origin(token_endpoint),
            account_email=email,
            login_authorized_until=authorized_until,
            login_authorized_org_id=self.org_id if authorized_until else None,
        )

    async def access_token(self, key: str) -> str | None:
        from openswe.users import User

        user = await User.for_login("github", key)
        if user is None:
            return None
        if not any(item.provider == "langsmith" for item in user.identities):
            return None
        return await self.authorize_user(user)

    async def authorize_member(self, user: User) -> None:
        """Let ``user`` use Robin only while LangSmith says they may: with
        ``ROBIN_AGENT_ACCESS_TOKENS`` on, as Agent Auth's membership check on a token that
        names them (``PERSON_TOKENS.authorize``); otherwise through their stored login."""
        from openswe.dashboard.agent_access_tokens import PERSON_TOKENS

        if PERSON_TOKENS.enabled():
            await PERSON_TOKENS.authorize(user)
        else:
            await self.authorize_user(user)

    async def authorize_user(self, user: User) -> str:
        """Authorize a Robin person through their own linked LangSmith login."""
        from openswe.dashboard.principal import DashboardPrincipal

        identity = next((item for item in user.identities if item.provider == "langsmith"), None)
        if identity is None:
            raise HTTPException(401, "Sign in with LangSmith to use Robin")
        principal = DashboardPrincipal(
            "langsmith", f"user:{user.id}", user.id, identity.external_id
        )
        return (await self.authorize_session(principal, user=user)).token

    async def user_group_ids(self, user: User, ls_user_id: str) -> set[str]:
        """The linked user's workspace and organization group IDs, as of at most
        ``LANGSMITH_AUTHORIZATION_TTL`` ago: with ``ROBIN_AGENT_ACCESS_TOKENS`` on, as the
        gateway reads them for a token naming the user; otherwise through their stored
        login."""
        from openswe.dashboard.agent_access_tokens import PERSON_TOKENS

        if PERSON_TOKENS.enabled():
            return set(await PERSON_TOKENS.user_group_ids(user))
        organization_id, workspace_id = await LANGSMITH_ORG_DISCOVERY.resolve()
        groups = await LANGSMITH_USER_GROUPS.get(
            (str(user.id), ls_user_id, workspace_id),
            lambda: self.fetch_user_group_ids(user, ls_user_id, organization_id, workspace_id),
        )
        return set(groups)

    async def fetch_user_group_ids(
        self, user: User, ls_user_id: str, organization_id: str, workspace_id: str
    ) -> frozenset[str]:
        token = await self.authorize_user(user)
        async with httpx2.AsyncClient(
            timeout=httpx2.Timeout(5.0, connect=2.0), transport=pooled_transport()
        ) as client:
            response = await client.get(
                ENV.LANGSMITH_ENDPOINT.get().rstrip("/") + "/auth",
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Tenant-Id": workspace_id,
                    "X-User-Id": ls_user_id,
                },
                follow_redirects=False,
            )
            response.raise_for_status()
            data = response.json()
        if (
            not isinstance(data, dict)
            or data.get("organization_id") != organization_id
            or data.get("tenant_id") != workspace_id
            or data.get("ls_user_id") != ls_user_id
        ):
            return frozenset()
        group_ids: set[str] = set()
        for field in ("user_group_ids", "org_user_group_ids"):
            groups = data.get(field)
            if isinstance(groups, list):
                group_ids.update(group for group in groups if isinstance(group, str))
        return frozenset(group_ids)

    async def credential(self, key: str, *, session: AsyncSession | None = None) -> OAuthCredential:
        async with postgres.session(session) as session:
            credential = await load_credential("langsmith_login", key, session=session)
            if credential is None or credential.client_id != self.client_id:
                raise HTTPException(401, "LangSmith login expired — sign in again")
            signed_in = await credential.signed_in_since(
                LANGSMITH_WORKSPACE_LOGIN_SINCE, session=session
            )
        if not signed_in:
            raise HTTPException(
                401, "Sign in with LangSmith again to authorize Robin in its workspace"
            )
        return credential

    def needs_refresh(self, credential: OAuthCredential) -> bool:
        return (
            credential.access_token_expires_at is None
            or datetime.now(UTC) + timedelta(minutes=2) >= credential.access_token_expires_at
        )

    def checked_token(self, credential: OAuthCredential) -> str:
        token = decrypt_token(credential.encrypted_access_token)
        if not token:
            raise HTTPException(401, "LangSmith login expired — sign in again")
        return token

    async def check_identity(self, token: str, principal: DashboardPrincipal) -> None:
        account = await self.account(token)
        if account.sub != principal.langsmith_subject:
            raise HTTPException(401, "LangSmith login identity changed — sign in again")

    async def refresh(self, principal: DashboardPrincipal) -> LangSmithAccessToken | None:
        async with refresh_guard("langsmith_login", principal.subject):
            credential = await self.credential(principal.subject)
            if not self.needs_refresh(credential):
                return None
            refresh = decrypt_token(credential.encrypted_refresh_token or "")
            if not refresh:
                raise HTTPException(401, "LangSmith login expired — sign in again")
            requested_at = datetime.now(UTC)
            data = await self.request(
                "POST",
                credential.token_endpoint,
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh,
                    "client_id": credential.client_id,
                    "client_secret": self.client_secret,
                    "resource": self.issuer,
                },
            )
            tokens = self.tokens(data)
            await self.save(
                principal.subject,
                tokens,
                credential.token_endpoint,
                previous=credential,
                email=credential.account_email,
                authorized_until=None,
                requested_at=requested_at,
            )
            rotated = await self.credential(principal.subject)
            try:
                return await self.authorize_credential(rotated, principal)
            except HTTPException as exc:
                if exc.status_code in {401, 403}:
                    if await delete_credential(
                        "langsmith_login",
                        principal.subject,
                        encrypted_access_token=rotated.encrypted_access_token,
                    ):
                        await login_dropped(principal.subject, reason=str(exc.detail))
                raise

    def cached_token(self, credential: OAuthCredential) -> str | None:
        token = self.checked_token(credential)
        now = datetime.now(UTC)
        if (
            credential.login_authorized_org_id == self.org_id
            and credential.login_authorized_until is not None
            and credential.login_authorized_until > now
            and credential.access_token_expires_at is not None
            and credential.access_token_expires_at > now
        ):
            return token
        return None

    @asynccontextmanager
    async def authorized_person(
        self, principal: DashboardPrincipal
    ) -> AsyncIterator[tuple[AsyncSession, User]]:
        """Share local authorization reads; release the transaction for provider calls."""
        await self.require_configured()
        async with postgres.session() as session:
            user = await principal.user(session=session)
            if user is None:
                raise HTTPException(401, "Sign in with LangSmith to use Robin")
            identity = next(
                (item for item in user.identities if item.provider == "langsmith"), None
            )
            if identity is None:
                raise HTTPException(401, "Sign in with LangSmith to use Robin")
            principal = replace(
                principal,
                provider="langsmith",
                subject=f"user:{user.id}",
                user_id=user.id,
                langsmith_subject=identity.external_id,
            )
            credential = await self.credential(principal.subject, session=session)
            try:
                cached = (
                    not self.needs_refresh(credential) and self.cached_token(credential) is not None
                )
            except HTTPException:
                logger.debug("Cached login token could not be read", exc_info=True)
                cached = False
            if cached:
                yield session, user
                return
        await self.authorize_loaded(principal, credential)
        async with postgres.session() as session:
            yield session, user

    @asynccontextmanager
    async def authorized_read(self, principal: DashboardPrincipal) -> AsyncIterator[AsyncSession]:
        async with self.authorized_person(principal) as (session, _user):
            yield session

    async def authorize_credential(
        self, credential: OAuthCredential, principal: DashboardPrincipal
    ) -> LangSmithAccessToken:
        token = self.cached_token(credential)
        if token is None:
            token = self.checked_token(credential)
            authorized_until = datetime.now(UTC) + LANGSMITH_AUTHORIZATION_TTL
            await self.check_identity(token, principal)
            if not await credential.authorize_login(self.org_id, authorized_until):
                raise HTTPException(401, "LangSmith login expired — sign in again")
        return LangSmithAccessToken(token, credential.access_token_expires_at)

    async def authorize_session(
        self, principal: DashboardPrincipal, *, user: User | None = None
    ) -> LangSmithAccessToken:
        await self.require_configured()
        user = user if user is not None else await principal.user()
        if user is not None:
            principal = replace(principal, subject=f"user:{user.id}", user_id=user.id)
        credential = await self.credential(principal.subject)
        return await self.authorize_loaded(principal, credential)

    async def authorize_loaded(
        self, principal: DashboardPrincipal, credential: OAuthCredential
    ) -> LangSmithAccessToken:
        key = principal.subject
        try:
            if self.needs_refresh(credential):
                token = await self.refresh(principal)
                if token is not None:
                    return token
                credential = await self.credential(key)
            return await self.authorize_credential(credential, principal)
        except HTTPException as exc:
            if exc.status_code in {401, 403}:
                if await delete_credential(
                    "langsmith_login",
                    key,
                    encrypted_access_token=credential.encrypted_access_token,
                ):
                    await login_dropped(key, reason=str(exc.detail))
            raise

    async def logout(self, key: str) -> None:
        async with refresh_guard("langsmith_login", key):
            credential = await load_credential("langsmith_login", key)
            await delete_credential("langsmith_login", key)
        if credential is None:
            return
        try:
            endpoints = await self.metadata()
        except HTTPException:
            logger.warning("Could not discover LangSmith revocation endpoint", exc_info=True)
            return
        endpoint = endpoints.get("revocation_endpoint")
        if endpoint is None:
            return
        for encrypted in (
            credential.encrypted_refresh_token,
            credential.encrypted_access_token,
        ):
            token = decrypt_token(encrypted or "")
            if token:
                try:
                    await self.request(
                        "POST",
                        endpoint,
                        data={
                            "token": token,
                            "client_id": credential.client_id,
                            "client_secret": self.client_secret,
                        },
                    )
                except HTTPException:
                    logger.warning("Could not revoke LangSmith token remotely", exc_info=True)
