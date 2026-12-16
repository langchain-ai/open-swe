"""Agent access tokens naming a Robin person, minted with this deployment's own key.

With ``ROBIN_AGENT_ACCESS_TOKENS`` on, Robin names a person to LangSmith (the LLM gateway,
managed tools) with a token Agent Auth mints for this deployment, rather than with that
person's stored LangSmith login. Each names the person's LangSmith user in Robin's
workspace, and Agent Auth checks on every mint that they are still a member of it.
"""

from managed_deepagents._connections import (  # noqa: PLC2701
    PLATFORM_API_URL_ENV,
    resolve_agent_auth_base_url,
)
from managed_deepagents._langsmith_urls import agent_auth_token_url  # noqa: PLC2701
from runtime_api.agent_access_tokens import ActingFor, AgentAccessTokens
from runtime_api.models import gateway_base_url

from openswe.config import ENV
from openswe.dashboard.langsmith_oauth import langsmith_issuer
from openswe.users.models import User
from openswe.utils.http_pool import pooled_transport


class PersonTokens:
    """This deployment's agent access tokens for Robin's people, one client per key."""

    MANAGED_TOOLS_PATH = "/v1/managed-tools"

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
    async def acting_for(user: User, *, cron_id: str | None = None) -> ActingFor | None:
        """Whom a token for ``user`` names: their LangSmith user in Robin's workspace,
        through ``cron_id`` when their automation started the work. ``None`` for someone
        who never signed in with LangSmith."""
        from openswe.dashboard.langsmith_login import LANGSMITH_ORG_DISCOVERY

        identity = next((i for i in user.identities if i.provider == "langsmith"), None)
        if identity is None:
            return None
        _, workspace_id = await LANGSMITH_ORG_DISCOVERY.resolve()
        return ActingFor(identity.external_id, workspace_id, cron_id)


PERSON_TOKENS = PersonTokens()
