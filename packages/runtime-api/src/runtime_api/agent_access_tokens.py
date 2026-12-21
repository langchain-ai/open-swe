"""Agent access tokens that name a person, minted by LangSmith Agent Auth.

A deployment LangSmith lets act for the members of the workspaces that installed its
agent exchanges its own key for a five-minute token naming the workspace and one of its
members (``POST /v1/agent-auth/token``). The LLM gateway and managed tools take that
token (``X-LangSmith-Agent-Access-Token``) as the whole credential, so the call runs as
that person, in that workspace, under their own access.

Agent Auth checks on every mint that the workspace installed the agent, may use it, and
that the person is still an active member of it, so a token is also proof of access.
A run an automation started names it as the token's cron trigger.
"""

import asyncio
import time
import weakref
from collections.abc import Callable, Generator, MutableMapping
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Final

import httpx2

AGENT_ACCESS_TOKEN_HEADER: Final = "X-LangSmith-Agent-Access-Token"  # noqa: S105
CRON_TRIGGER: Final = "cron"
#: A token is minted again once it has this long left, so none sent is about to expire.
RENEW_BEFORE_EXPIRY_SECONDS: Final = 60.0
_MAX_LIFETIME_SECONDS: Final = 300
_TIMEOUT_SECONDS: Final = 5.0
_CLIENT_CREDENTIALS: Final = "client_credentials"
_RETRY_DELAYS_SECONDS: Final[tuple[float, ...]] = (0.1, 0.25)
_RETRYABLE_TRANSPORT_ERRORS: Final = (
    httpx2.NetworkError,
    httpx2.TimeoutException,
    httpx2.RemoteProtocolError,
)


class AgentAccessTokenError(Exception):
    """Agent Auth issued no token."""


class AgentAuthUnavailable(AgentAccessTokenError):
    """Agent Auth could not be asked or answered with a failure of its own, so nothing
    about the person's access may be inferred."""

    def __init__(self, reason: str, status: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status


class AgentAccessTokenRefused(AgentAccessTokenError):
    """Agent Auth refused the request (a 4xx); ``ls_error`` is its reason. This class
    itself means the deployment asked in a way Agent Auth never accepts, which is a
    configuration fault rather than anything about the person."""

    def __init__(self, ls_error: str, status: int) -> None:
        super().__init__(ls_error)
        self.ls_error = ls_error
        self.status = status


class NotAMember(AgentAccessTokenRefused):
    """The person is not an active member of the workspace."""


class WorkspaceNotAllowed(AgentAccessTokenRefused):
    """The agent may not act in the workspace, or it does not exist."""


class AgentNotInstalled(AgentAccessTokenRefused):
    """The workspace has not installed the agent, or an admin disabled it there."""


_REFUSALS: Final[dict[str, type[AgentAccessTokenRefused]]] = {
    "user_not_in_workspace": NotAMember,
    "workspace_not_allowed": WorkspaceNotAllowed,
    "workspace_not_found": WorkspaceNotAllowed,
    "agent_not_registered": AgentNotInstalled,
    "agent_disabled": AgentNotInstalled,
}


@dataclass(frozen=True)
class ActingFor:
    """Whom a token names: a LangSmith user in a workspace, and the automation (cron)
    that started the work, when one did."""

    ls_user_id: str
    workspace_id: str
    cron_id: str | None = None

    def form(self) -> dict[str, str]:
        form = {"ls_workspace_id": self.workspace_id, "ls_user_id": self.ls_user_id}
        if self.cron_id is not None:
            form |= {"ls_trigger_kind": CRON_TRIGGER, "ls_trigger_id": self.cron_id}
        return form


class AgentAccessToken(httpx2.Auth):
    """A minted token as a request's whole LangSmith credential: sent in its own header,
    with no API key or bearer beside it, which the receiving service would try first."""

    def __init__(self, value: str) -> None:
        self.value = value

    def __repr__(self) -> str:
        return "AgentAccessToken(...)"

    def apply(self, headers: MutableMapping[str, str]) -> None:
        for name in ("Authorization", "x-api-key"):
            headers.pop(name, None)
        headers[AGENT_ACCESS_TOKEN_HEADER] = self.value

    def auth_flow(self, request: httpx2.Request) -> Generator[httpx2.Request, httpx2.Response]:
        self.apply(request.headers)
        yield request


@dataclass(frozen=True)
class _Kept:
    value: str = field(repr=False)
    renew_at: float


class AgentAccessTokens:
    """Mints tokens with the deployment's key and keeps each until shortly before it
    expires, per person, workspace, cron and audience. Refusals are never kept: the next
    call asks Agent Auth again, so regained access takes effect at once."""

    def __init__(
        self,
        *,
        token_url: str,
        deployment_key: str,
        transport: httpx2.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        retry_delays: tuple[float, ...] = _RETRY_DELAYS_SECONDS,
    ) -> None:
        self.token_url = token_url
        self._deployment_key = deployment_key
        self._transport = transport
        self._clock = clock
        self._retry_delays = retry_delays
        self._kept: dict[tuple[str, ActingFor], _Kept] = {}
        # A lock belongs to the loop that made it; isolated-loop workers each get their own.
        self._locks: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop,
            weakref.WeakValueDictionary[tuple[str, ActingFor], asyncio.Lock],
        ] = weakref.WeakKeyDictionary()

    def uses(self, token_url: str, deployment_key: str) -> bool:
        """Whether this client mints at ``token_url`` with ``deployment_key``."""
        return self.token_url == token_url and self._deployment_key == deployment_key

    async def token(self, audience: str, acting_for: ActingFor) -> str:
        """A token for ``audience`` naming ``acting_for``; raises
        :class:`AgentAccessTokenError` when Agent Auth issues none."""
        key = (audience, acting_for)
        if (kept := self._fresh(key)) is not None:
            return kept
        async with self._lock(key):
            if (kept := self._fresh(key)) is not None:
                return kept
            asked_at = self._clock()
            value, lifetime = await self._mint(audience, acting_for)
            self._keep(key, _Kept(value, asked_at + lifetime - RENEW_BEFORE_EXPIRY_SECONDS))
            return value

    async def headers(self, audience: str, acting_for: ActingFor) -> dict[str, str]:
        """The request header carrying a token for ``audience`` naming ``acting_for``."""
        return {AGENT_ACCESS_TOKEN_HEADER: await self.token(audience, acting_for)}

    def _fresh(self, key: tuple[str, ActingFor]) -> str | None:
        kept = self._kept.get(key)
        return kept.value if kept is not None and self._clock() < kept.renew_at else None

    def _keep(self, key: tuple[str, ActingFor], kept: _Kept) -> None:
        now = self._clock()
        for stale in [k for k, v in self._kept.items() if v.renew_at <= now]:
            del self._kept[stale]
        self._kept[key] = kept

    def _lock(self, key: tuple[str, ActingFor]) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if (locks := self._locks.get(loop)) is None:
            locks = self._locks[loop] = weakref.WeakValueDictionary()
        if (lock := locks.get(key)) is None:
            lock = locks[key] = asyncio.Lock()
        return lock

    async def _post(self, form: dict[str, str]) -> httpx2.Response:
        delays = iter(self._retry_delays)
        async with httpx2.AsyncClient(
            transport=self._transport, timeout=_TIMEOUT_SECONDS
        ) as client:
            while True:
                try:
                    return await client.post(
                        self.token_url,
                        data=form,
                        headers={"x-api-key": self._deployment_key},
                        follow_redirects=False,
                    )
                except _RETRYABLE_TRANSPORT_ERRORS as exc:
                    if (delay := next(delays, None)) is None:
                        raise AgentAuthUnavailable(type(exc).__name__) from None
                    await asyncio.sleep(delay)
                except httpx2.HTTPError as exc:
                    raise AgentAuthUnavailable(type(exc).__name__) from None

    async def _mint(self, audience: str, acting_for: ActingFor) -> tuple[str, float]:
        """The token and how long it lasts, capped at Agent Auth's five minutes."""
        form = {"grant_type": _CLIENT_CREDENTIALS, "resource": audience, **acting_for.form()}
        response = await self._post(form)
        body = self._body(response)
        status = response.status_code
        if status == HTTPStatus.OK:
            return self._issued(body)
        ls_error = body.get("ls_error") if body is not None else None
        reason = ls_error if isinstance(ls_error, str) and ls_error else str(status)
        if HTTPStatus.BAD_REQUEST <= status < HTTPStatus.INTERNAL_SERVER_ERROR and status not in {
            HTTPStatus.REQUEST_TIMEOUT,
            HTTPStatus.TOO_MANY_REQUESTS,
            499,
        }:
            raise _REFUSALS.get(reason, AgentAccessTokenRefused)(reason, status)
        raise AgentAuthUnavailable(reason, status)

    @staticmethod
    def _body(response: httpx2.Response) -> dict[str, object] | None:
        try:
            body = response.json()
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    @staticmethod
    def _issued(body: dict[str, object] | None) -> tuple[str, float]:
        token = body.get("access_token") if body is not None else None
        expires_in = body.get("expires_in") if body is not None else None
        if not isinstance(token, str) or not token:
            raise AgentAuthUnavailable("token_response_without_token", HTTPStatus.OK)
        if not isinstance(expires_in, int) or expires_in <= 0:
            raise AgentAuthUnavailable("token_response_without_lifetime", HTTPStatus.OK)
        return token, float(min(expires_in, _MAX_LIFETIME_SECONDS))
