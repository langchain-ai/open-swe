"""Request-scoped dashboard authentication through Robin or LangSmith credentials."""

import asyncio
import hashlib
import json
from collections import OrderedDict
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from http.cookies import SimpleCookie
from time import monotonic, time

import httpx2
from fastapi import HTTPException
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import HTTPConnection

from openswe.config import ENV
from openswe.dashboard.langsmith_api_keys import LangSmithApiKeys
from openswe.dashboard.langsmith_login import (
    LANGSMITH_ORG_DISCOVERY,
    LangSmithAccount,
    LangSmithLogin,
)
from openswe.dashboard.oauth import COOKIE_NAME, decode_session
from openswe.dashboard.principal import AuthorizedClaims, DashboardPrincipal, LangSmithCaller
from openswe.database import postgres
from openswe.users import User
from openswe.utils.http_pool import pooled_transport

# How long LangSmith's answer for a request credential is reused. A revoked session
# or token keeps working here for at most this long; an API key never past its expiry.
VERIFIED_TTL_SECONDS = 60.0
# How long LangSmith's refusal of a credential is reused.
DENIED_TTL_SECONDS = 10.0
MAX_CACHED = 4096


class LangSmithRequestIdentity(BaseModel):
    organization_id: str
    tenant_id: str
    ls_user_id: str = ""
    user_email: str = ""
    service_identity: str = ""
    is_code_evaluator_jwt: bool = False
    expires_at: datetime | None = None

    def cache_seconds(self) -> float:
        if self.expires_at is None:
            return VERIFIED_TTL_SECONDS
        return min(VERIFIED_TTL_SECONDS, self.expires_at.timestamp() - time())


class LangSmithRequestIdentities:
    """LangSmith's answers for the credentials dashboard requests carry."""

    def __init__(self) -> None:
        self.verified: OrderedDict[str, tuple[LangSmithRequestIdentity, float]] = OrderedDict()
        self.denied: OrderedDict[str, tuple[HTTPException, float]] = OrderedDict()
        self.checking: dict[str, asyncio.Task[LangSmithRequestIdentity]] = {}

    async def verify(
        self, credentials: dict[str, str], *, organization_id: str, workspace_id: str
    ) -> LangSmithRequestIdentity:
        digest = hashlib.sha256(
            json.dumps([workspace_id, sorted(credentials.items())]).encode()
        ).hexdigest()
        verified = self.verified.get(digest)
        if verified is not None and verified[1] > monotonic():
            return verified[0]
        denied = self.denied.get(digest)
        if denied is not None and denied[1] > monotonic():
            raise HTTPException(denied[0].status_code, denied[0].detail)
        task = self.checking.get(digest)
        if task is None:
            task = asyncio.create_task(
                self.check(
                    digest, credentials, organization_id=organization_id, workspace_id=workspace_id
                )
            )
            self.checking[digest] = task
            task.add_done_callback(lambda done: self.finish(digest, done))
        # A dashboard load sends several requests at once; they share one check, which
        # one of them going away must not cancel.
        return await asyncio.shield(task)

    async def check(
        self,
        digest: str,
        credentials: dict[str, str],
        *,
        organization_id: str,
        workspace_id: str,
    ) -> LangSmithRequestIdentity:
        headers = {**credentials, "X-Tenant-Id": workspace_id, "Accept": "application/json"}
        # LangSmith's edge limits /auth per source IP, shared by all of Robin, unless the
        # request names its user; LangSmith refuses an X-User-Id that isn't the credential's.
        if (known := self.verified.get(digest)) is not None:
            headers["X-User-Id"] = known[0].ls_user_id
        try:
            async with httpx2.AsyncClient(
                timeout=httpx2.Timeout(5.0, connect=2.0), transport=pooled_transport()
            ) as client:
                response = await client.get(
                    ENV.LANGSMITH_ENDPOINT.get().rstrip("/") + "/auth",
                    headers=headers,
                    follow_redirects=False,
                )
        except httpx2.HTTPError as exc:
            raise HTTPException(503, "LangSmith authentication is temporarily unavailable") from exc
        try:
            identity = self.accepted(
                response, organization_id=organization_id, workspace_id=workspace_id
            )
        except HTTPException as exc:
            if exc.status_code in {401, 403}:
                self.verified.pop(digest, None)
                self.denied[digest] = (exc, monotonic() + DENIED_TTL_SECONDS)
                self.trim(self.denied, digest)
            raise
        self.denied.pop(digest, None)
        if (seconds := identity.cache_seconds()) > 0:
            self.verified[digest] = (identity, monotonic() + seconds)
            self.trim(self.verified, digest)
        return identity

    @staticmethod
    def accepted(
        response: httpx2.Response, *, organization_id: str, workspace_id: str
    ) -> LangSmithRequestIdentity:
        if response.status_code in {401, 403}:
            raise HTTPException(response.status_code, "LangSmith authentication failed")
        if not response.is_success:
            raise HTTPException(503, "LangSmith authentication is temporarily unavailable")
        try:
            identity = LangSmithRequestIdentity.model_validate_json(response.content)
        except ValidationError as exc:
            raise HTTPException(502, "Invalid LangSmith authentication response") from exc
        if identity.organization_id != organization_id or identity.tenant_id != workspace_id:
            raise HTTPException(403, "Your LangSmith workspace is not authorized")
        if (
            identity.service_identity
            or identity.is_code_evaluator_jwt
            or not identity.ls_user_id.strip()
        ):
            raise HTTPException(403, "This operation requires a LangSmith user")
        return identity

    @staticmethod
    def trim[T](entries: OrderedDict[str, tuple[T, float]], digest: str) -> None:
        entries.move_to_end(digest)
        while len(entries) > MAX_CACHED:
            entries.popitem(last=False)

    def finish(self, digest: str, task: asyncio.Task[LangSmithRequestIdentity]) -> None:
        if self.checking.get(digest) is task:
            del self.checking[digest]
        if not task.cancelled():
            task.exception()

    def clear(self) -> None:
        self.verified.clear()
        self.denied.clear()


LANGSMITH_REQUEST_IDENTITIES = LangSmithRequestIdentities()


class DashboardAuthentication:
    def __init__(self, request: HTTPConnection) -> None:
        self.request = request

    async def langsmith_claims(self) -> AuthorizedClaims:
        """Authenticate credentials through the trusted LangSmith endpoint. The claims
        carry the verified credential, so the request's own calls to LangSmith act as it."""
        headers = {
            name: value
            for name in ("authorization", "x-api-key", "x-service-key")
            if (value := self.request.headers.get(name))
        }
        if not headers:
            value = self.request.cookies.get("_ls_oauth_user", "")
            if not value.strip():
                raise HTTPException(401, "not authenticated")
            cookie = SimpleCookie()
            cookie["_ls_oauth_user"] = value
            headers["cookie"] = cookie.output(header="").strip()
        for value in headers.values():
            scheme, _, credential = value.partition(" ")
            token = credential.strip() if scheme.lower() == "bearer" else value.strip()
            if hashlib.sha256(token.encode()).hexdigest() in LangSmithApiKeys.deployment_digests():
                raise HTTPException(
                    403, "Robin's own LangSmith keys cannot authenticate to its API"
                )
        organization_id, workspace_id = await LANGSMITH_ORG_DISCOVERY.resolve()
        tenant = self.request.headers.get("x-tenant-id")
        if tenant is not None and tenant != workspace_id:
            raise HTTPException(403, "Your LangSmith workspace is not authorized")
        identity = await LANGSMITH_REQUEST_IDENTITIES.verify(
            headers, organization_id=organization_id, workspace_id=workspace_id
        )
        user = await User.for_identity("langsmith", identity.ls_user_id)
        if user is None:
            user = await User.sign_in(
                "langsmith",
                identity.ls_user_id,
                email=identity.user_email,
                authorization=LangSmithAccount(
                    sub=identity.ls_user_id, ls_org_id=identity.organization_id
                ),
            )
        return AuthorizedClaims(
            {
                "provider": "langsmith",
                "sub": user.session_login,
                "user_id": str(user.id),
                "langsmith_subject": identity.ls_user_id,
                "tenant_id": identity.tenant_id,
                "email": identity.user_email or user.email,
                "avatar_url": user.avatar_url,
            },
            user,
            LangSmithCaller(
                headers, identity.ls_user_id, identity.tenant_id, identity.organization_id
            ),
        )

    @asynccontextmanager
    async def authorized_person(self) -> AsyncGenerator[tuple[AsyncSession, AuthorizedClaims]]:
        if token := self.request.cookies.get(COOKIE_NAME):
            claims = decode_session(token)
            principal = DashboardPrincipal.from_session(claims)
            if self.request.url.path.startswith("/dashboard/api/"):
                principal.authorize_path(
                    self.request.url.path, self.request.scope.get("method", "GET")
                )
            async with LangSmithLogin().authorized_person(principal) as (session, user):
                yield session, AuthorizedClaims(claims, user)
            return
        claims = await self.langsmith_claims()
        principal = DashboardPrincipal.from_session(claims)
        if self.request.url.path.startswith("/dashboard/api/"):
            principal.authorize_path(self.request.url.path, self.request.scope.get("method", "GET"))
        async with postgres.session() as session:
            yield session, claims
