"""Connect flows started by Robin mounted in LangSmith, which holds no Robin cookie.

The mounted page authenticates with LangSmith's headers, which a browser navigation to a
provider's consent page can't carry. So the page starts a flow with an authenticated POST,
sending the page to return to and the PKCE S256 challenge of a verifier it generated and
keeps, and gets back the provider's consent page. The signed state the provider returns
carries the flow: who started it, the page, the challenge. The callback reduces what the
provider proved to a short-lived code bound to that challenge and that person, the desktop
app's connect handoff, and sends the browser back to the page with the code in the URL
fragment, which no server or log on the way sees. The page redeems the code with another
authenticated POST, as the person who started the flow and with the verifier, which never
left the page before; only then is the account linked.

Nothing is stored between the steps, and no state cookie binds the callback to the browser
that started the flow: the mounted page can't set one on the callback's host. The verifier
binds the result instead. Whoever completes consent, only the page holding the verifier can
redeem the code, and only as the person who started the flow.
"""

import logging
import re
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Annotated, Any, Final, Literal, Protocol, Self
from urllib.parse import urlsplit, urlunsplit

from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field, JsonValue
from starlette.requests import Request

from openswe.dashboard.authentication import DashboardAuthentication
from openswe.dashboard.langsmith_login import LANGSMITH_ORG_DISCOVERY
from openswe.dashboard.oauth import (
    S256_CHALLENGE,
    allowed_dashboard_origins,
    bind_audit_session,
    issue_connect_handoff,
    issue_state,
    redeem_connect_handoff,
)
from openswe.dashboard.principal import AuthorizedClaims
from openswe.users.models import User

logger = logging.getLogger(__name__)

Provider = Literal["github", "slack", "langsmith"]

RESULT_PARAM: Final = "robin_connect"


class EmbeddedConnectStart(BaseModel):
    """Start a connect flow that returns to ``return_to``, a page of the mounted Robin.

    ``challenge`` is the PKCE S256 challenge of the verifier the page keeps to redeem the
    result: ``BASE64URL(SHA256(verifier))``, unpadded.
    """

    return_to: str
    challenge: Annotated[str, Field(pattern=f"^{S256_CHALLENGE.pattern}$")]
    slack_recovery: str | None = None


class EmbeddedConnectLaunch(BaseModel):
    """The provider's consent page, which the page navigates to."""

    url: str


class EmbeddedConnectRedeem(BaseModel):
    """The result code the flow returned with, and the verifier whose challenge started it."""

    code: str
    verifier: str


class EmbeddedConnectResult(BaseModel):
    """Whether the account is linked; otherwise the Slack recovery to offer, and why."""

    connected: bool
    slack_recovery: str | None = None
    error: str | None = None


class Proof(Protocol):
    """What a provider's callback proved, reduced to inert claims a result code may carry."""

    def handoff_claims(self) -> dict[str, JsonValue]: ...


@dataclass(frozen=True)
class EmbeddedConnect:
    """A connect flow the mounted Robin started, as the provider's callback finds it in the
    signed state."""

    provider: Provider
    # Validated when the flow starts: a page of the mounted Robin, in this deployment's workspace.
    return_url: str
    challenge: str
    # The person who started the flow; only they can redeem its result.
    user_id: str
    slack_recovery: str | None

    @staticmethod
    async def requester(request: Request) -> AuthorizedClaims:
        """The LangSmith person the mounted page's request authenticates as.

        Only LangSmith's own credentials count: a Robin cookie the browser may also hold
        for this host could belong to someone else.
        """
        claims = await DashboardAuthentication(request).langsmith_claims()
        bind_audit_session(request, claims)
        return claims

    @staticmethod
    async def return_url_for(value: str) -> str:
        """``value`` if it is a page of Robin mounted in this deployment's LangSmith workspace."""
        _organization_id, workspace_id = await LANGSMITH_ORG_DISCOVERY.resolve()
        candidate = value.strip()
        parsed = urlsplit(candidate)
        origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or parsed.username is not None
            or parsed.password is not None
            or "\\" in candidate
            or origin not in allowed_dashboard_origins()
            or not re.fullmatch(rf"/o/{re.escape(workspace_id)}/robin(?:/.*)?", parsed.path)
        ):
            logger.warning("Rejected an embedded connect return", extra={"return_origin": origin})
            raise HTTPException(400, "Connect from Robin in your LangSmith workspace")
        return candidate

    @staticmethod
    def failure_message(exc: HTTPException) -> str:
        if isinstance(exc.detail, dict):
            message = exc.detail.get("message")
            if isinstance(message, str):
                return message
        return str(exc.detail)

    @classmethod
    async def begin(cls, provider: Provider, body: EmbeddedConnectStart, user: User) -> Self:
        """The flow ``user`` starts, once its return page is checked."""
        return cls(
            provider=provider,
            return_url=await cls.return_url_for(body.return_to),
            challenge=body.challenge,
            user_id=str(user.id),
            slack_recovery=body.slack_recovery,
        )

    def state(self) -> str:
        """The signed OAuth state carrying this flow to the provider's callback."""
        return issue_state(
            redirect_to=self.return_url,
            nonce_hash=None,
            connect_challenge=self.challenge,
            linking_user_id=self.user_id,
            slack_recovery=self.slack_recovery,
        )

    @classmethod
    def resuming(cls, state: dict[str, Any], provider: Provider) -> Self | None:
        """The flow a callback's verified state carries; ``None`` for other flows."""
        challenge = state.get("connect_challenge")
        if not isinstance(challenge, str):
            return None
        return_url = state.get("redirect_to")
        user_id = state.get("linking_user_id")
        recovery = state.get("slack_recovery")
        if not isinstance(return_url, str) or not isinstance(user_id, str):
            raise HTTPException(400, "invalid connect state")
        return cls(
            provider=provider,
            return_url=return_url,
            challenge=challenge,
            user_id=user_id,
            slack_recovery=recovery if isinstance(recovery, str) else None,
        )

    async def settle(self, proof: Awaitable[Proof]) -> str:
        """The return page with what the provider proved, or why it failed."""
        try:
            claims = (await proof).handoff_claims()
        except HTTPException as exc:
            return self.finish({"failure": self.failure_message(exc)})
        except Exception:
            logger.exception("Embedded connect callback failed", extra={"provider": self.provider})
            return self.finish({"failure": "Couldn't finish connecting — please try again"})
        return self.finish(claims)

    def finish(self, outcome: dict[str, JsonValue]) -> str:
        """The return page, its fragment carrying the outcome as a code only this flow's
        verifier and person can redeem.

        Any fragment the page had follows the code, for the page to restore once it took it.
        """
        code = issue_connect_handoff(
            provider=self.provider,
            purpose="langsmith",
            challenge=self.challenge,
            claims={**outcome, "user_id": self.user_id, "slack_recovery": self.slack_recovery},
        )
        parts = urlsplit(self.return_url)
        fragment = f"{RESULT_PARAM}={code}" + (f"&{parts.fragment}" if parts.fragment else "")
        return urlunsplit(parts._replace(fragment=fragment))

    @staticmethod
    def redeem(provider: Provider, body: EmbeddedConnectRedeem, user: User) -> dict[str, Any]:
        """What a flow ``user`` started proved, given its code and verifier; raise what failed."""
        claims = redeem_connect_handoff(
            provider=provider, purpose="langsmith", code=body.code, verifier=body.verifier
        )
        if claims.get("user_id") != str(user.id):
            raise HTTPException(400, "This connection was started by someone else — connect again")
        failure = claims.get("failure")
        if isinstance(failure, str):
            raise HTTPException(400, failure)
        return claims


EmbeddedRequesterDep = Annotated[AuthorizedClaims, Depends(EmbeddedConnect.requester)]
