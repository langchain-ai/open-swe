"""Agent access tokens naming a Robin person, minted with this deployment's own key.

With ``ROBIN_AGENT_ACCESS_TOKENS`` on, Robin names a person to LangSmith (the LLM gateway,
managed tools) with a token Agent Auth mints for this deployment, rather than with that
person's stored LangSmith login. Each names the person's LangSmith user in Robin's
workspace, and Agent Auth checks on every mint that they are still a member of it.
"""

import logging

import httpx2
from fastapi import HTTPException
from managed_deepagents._connections import (  # noqa: PLC2701
    PLATFORM_API_URL_ENV,
    resolve_agent_auth_base_url,
)
from managed_deepagents._langsmith_urls import agent_auth_token_url  # noqa: PLC2701
from runtime_api.agent_access_tokens import (
    AGENT_ACCESS_TOKEN_HEADER,
    ActingFor,
    AgentAccessTokenRefused,
    AgentAccessTokens,
    AgentAuthUnavailable,
    NotAMember,
)
from runtime_api.models import gateway_base_url

from openswe.config import ENV
from openswe.dashboard.langsmith_oauth import langsmith_issuer
from openswe.users.models import User
from openswe.utils.http_pool import pooled_transport

logger = logging.getLogger(__name__)


class RobinNotAvailable(HTTPException):
    """Agent Auth refused Robin itself in its workspace (not installed, disabled, not
    allowed there, or asked wrongly). It refuses everyone alike, so it is not one person's
    revoked access and signing in again won't fix it."""

    def __init__(self) -> None:
        super().__init__(403, "Robin is not available in your LangSmith workspace")


class PersonTokens:
    """This deployment's agent access tokens for Robin's people, one client per key."""

    MANAGED_TOOLS_PATH = "/v1/managed-tools"
    # The gateway's answer to whom a token naming a user authenticated as.
    GATEWAY_CALLER_PATH = "/v1/agent-access-token/caller"

    def __init__(self) -> None:
        self._client: AgentAccessTokens | None = None

    @staticmethod
    def enabled() -> bool:
        return ENV.ROBIN_AGENT_ACCESS_TOKENS.get_bool()

    @staticmethod
    def gateway_audience() -> str:
        return (
            ENV.LANGSMITH_AGENT_ACCESS_TOKEN_GATEWAY_AUDIENCE.optional() or gateway_base_url()
        ).rstrip("/")

    @classmethod
    def managed_tools_audience(cls) -> str:
        return langsmith_issuer() + cls.MANAGED_TOOLS_PATH

    def client(self) -> AgentAccessTokens:
        """The minting client, made again when the key or endpoint changes; raises
        ``RuntimeError`` without a deployment key."""
        key = ENV.ROBIN_AGENT_AUTH_API_KEY.optional()
        if key is None:
            raise RuntimeError("ROBIN_AGENT_ACCESS_TOKENS is on without ROBIN_AGENT_AUTH_API_KEY")
        token_url = agent_auth_token_url(
            resolve_agent_auth_base_url({PLATFORM_API_URL_ENV: ENV.LANGSMITH_ENDPOINT.get()})
        )
        if self._client is None or not self._client.uses(token_url, key):
            self._client = AgentAccessTokens(
                token_url=token_url, deployment_key=key, transport=pooled_transport()
            )
        return self._client

    @staticmethod
    async def acting_for(
        user: User, *, cron_id: str | None = None, workspace_id: str | None = None
    ) -> ActingFor | None:
        """Whom a token for ``user`` names: their LangSmith user in ``workspace_id``, else
        Robin's workspace, through ``cron_id`` when their automation started the work.
        ``None`` for someone who never signed in with LangSmith."""
        from openswe.dashboard.langsmith_login import LANGSMITH_ORG_DISCOVERY

        identity = next((i for i in user.identities if i.provider == "langsmith"), None)
        if identity is None:
            return None
        if workspace_id is None:
            _, workspace_id = await LANGSMITH_ORG_DISCOVERY.resolve()
        return ActingFor(identity.external_id, workspace_id, cron_id)

    async def authorize(self, user: User) -> None:
        """Let ``user`` use Robin only while they are a member of Robin's workspace, which
        Agent Auth checks on minting a token that names them. Raises ``HTTPException``: 401
        for someone who never signed in with LangSmith, 403 for a refusal, 503 when Agent
        Auth can't tell. A refusal of Robin itself raises :class:`RobinNotAvailable`, which
        signing in again can't fix.

        Admission reuses a kept token, so removal from the workspace takes effect once that
        token is renewed: at most about four minutes after Agent Auth minted it."""
        acting_for = await self.acting_for(user)
        if acting_for is None:
            raise HTTPException(401, "Sign in with LangSmith to use Robin")
        log = {"robin_user_id": str(user.id)}
        try:
            await self.client().token(self.gateway_audience(), acting_for)
        except NotAMember as exc:
            logger.info("LangSmith user is not a member of Robin's workspace", extra=log)
            raise HTTPException(403, "You are not a member of Robin's LangSmith workspace") from exc
        except AgentAuthUnavailable as exc:
            logger.warning(
                "Agent Auth could not check a person's access",
                extra={**log, "reason": exc.reason, "status_code": exc.status},
            )
            raise HTTPException(
                503, "Could not check your LangSmith access; retry shortly"
            ) from exc
        except AgentAccessTokenRefused as exc:
            # Robin isn't installed in or allowed in its workspace, or asked wrongly: the
            # same for everyone, so an operator has to act.
            logger.error(
                "Agent Auth refused to name a person for Robin",
                extra={**log, "ls_error": exc.ls_error, "status_code": exc.status},
            )
            raise RobinNotAvailable from exc

    async def user_group_ids(self, user: User) -> frozenset[str]:
        """``user``'s LangSmith User Groups in Robin's workspace and its organization, as the
        gateway loads them for a token naming them; kept like the stored login's answer
        (``LANGSMITH_USER_GROUPS``). Raises ``ValueError`` for someone who never signed in
        with LangSmith, and ``AgentAccessTokenError`` or ``httpx2.HTTPError`` when the
        groups can't be read."""
        from openswe.dashboard.langsmith_login import LANGSMITH_USER_GROUPS

        acting_for = await self.acting_for(user)
        if acting_for is None:
            raise ValueError("Missing a linked LangSmith identity")
        return await LANGSMITH_USER_GROUPS.get(
            (str(user.id), acting_for.ls_user_id, acting_for.workspace_id),
            lambda: self._fetch_user_group_ids(acting_for),
        )

    async def _fetch_user_group_ids(self, acting_for: ActingFor) -> frozenset[str]:
        token = await self.client().token(self.gateway_audience(), acting_for)
        async with httpx2.AsyncClient(
            timeout=httpx2.Timeout(5.0, connect=2.0), transport=pooled_transport()
        ) as client:
            response = await client.get(
                gateway_base_url() + self.GATEWAY_CALLER_PATH,
                headers={AGENT_ACCESS_TOKEN_HEADER: token, "Accept": "application/json"},
                follow_redirects=False,
            )
            response.raise_for_status()
            data = response.json()
        if (
            not isinstance(data, dict)
            or data.get("workspace_id") != acting_for.workspace_id
            or data.get("ls_user_id") != acting_for.ls_user_id
        ):
            raise ValueError("The gateway named someone else for a person's token")
        group_ids: set[str] = set()
        for field in ("user_group_ids", "organization_user_group_ids"):
            groups = data.get(field)
            if isinstance(groups, list):
                group_ids.update(group for group in groups if isinstance(group, str))
        return frozenset(group_ids)


PERSON_TOKENS = PersonTokens()
