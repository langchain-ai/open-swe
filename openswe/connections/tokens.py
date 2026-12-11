"""A connection's token from Agent Auth, for a person or Robin's bot, to inject as an auth
header when a sandbox calls the connection's host through the sandbox proxy callback; and
the connections Robin's bot profile holds a credential for, for the Connections page.

Only the connection and credential ids are cached, briefly; a token is read on every call.
"""

import asyncio
import logging
from collections.abc import Collection, Mapping
from datetime import datetime
from http import HTTPStatus
from typing import Final, Literal
from urllib.parse import quote, urlencode

import httpx2
from managed_deepagents._agent_auth import AgentAuth, AgentAuthContext
from managed_deepagents._agent_auth_http import (  # noqa: PLC2701
    AGENT_AUTH_TIMEOUT_SECONDS,
    agent_auth_headers,
)
from managed_deepagents._langsmith_urls import agent_auth_path  # noqa: PLC2701
from pydantic import BaseModel

from openswe.config import ENV
from openswe.connections.views import AgentAuthConnection, ConnectionRows
from openswe.threads.runtimes import RUNTIMES
from openswe.utils.http_pool import pooled_transport
from openswe.utils.time import parse_iso
from openswe.utils.ttl_cache import cached

logger = logging.getLogger(__name__)

OwnerType = Literal["user", "profile"]
IDS_TTL_SECONDS: Final = 60
OAUTH_PROVIDERS_PATH: Final = "/v1/agent-auth/oauth-providers"


class Token(BaseModel):
    value: str
    expires_at: datetime | None = None


class _Credential(BaseModel):
    kind: str
    credential_id: str


class _Refused(Exception):
    """A read Agent Auth did not answer with a usable body; ``status`` is its HTTP status."""

    def __init__(self, status: int | None) -> None:
        super().__init__(status)
        self.status = status


class ConnectionTokens:
    """One read of connection ``slug``'s token for ``host``, as one owner in a workspace."""

    def __init__(
        self,
        context: AgentAuthContext,
        owner: tuple[OwnerType, str],
        slug: str,
        host: str,
    ) -> None:
        self.context = context
        self.owner_type, self.owner_id = owner
        self.slug = slug
        self.host = host

    @classmethod
    async def for_person(cls, ls_user_id: str, slug: str, host: str) -> Token | None:
        """The token the LangSmith user ``ls_user_id`` connected as ``slug``, or ``None``."""
        try:
            agent_auth = await RUNTIMES.mda_runtime.workspace_agent_auth()
            if agent_auth is None or not (workspace := agent_auth.context.workspace_id):
                return None
            principal = await asyncio.to_thread(
                agent_auth.resolve_principal,
                {"provider": "langsmith", "issuer": workspace, "subject": ls_user_id},
            )
            return await cls(agent_auth.context, ("user", principal), slug, host).read()
        except Exception as exc:  # noqa: BLE001
            cls._log(slug, host, None, logging.WARNING, error=type(exc).__name__)
            return None

    @classmethod
    async def for_bot(cls, slug: str, host: str) -> Token | None:
        """The token a workspace admin connected as ``slug`` for Robin's bot, or ``None``."""
        try:
            profile = ENV.LMT_BOT_PROFILE_ID.optional() or None
            agent_auth = await RUNTIMES.mda_runtime.workspace_agent_auth()
            if profile is None or agent_auth is None:
                return None
            return await cls(agent_auth.context, ("profile", profile), slug, host).read()
        except Exception as exc:  # noqa: BLE001
            cls._log(slug, host, None, logging.WARNING, error=type(exc).__name__)
            return None

    @staticmethod
    def _log(
        slug: str, host: str, status: int | None, level: int, *, error: str | None = None
    ) -> None:
        """One line, never a traceback: its frames and messages could carry the token. A
        failure is named by its exception type only."""
        logger.log(
            level,
            "Could not read a connection token",
            extra={"slug": slug, "host": host, "status": status, "error": error},
        )

    async def read(self) -> Token | None:
        """The token, or ``None`` after one log line when Agent Auth refuses or fails; a
        missing connection or credential is info, anything else a warning."""
        try:
            async with httpx2.AsyncClient(
                transport=pooled_transport(), timeout=AGENT_AUTH_TIMEOUT_SECONDS
            ) as client:
                credential = await self._credential(client)
                if credential.kind == "oauth2":
                    return await self._oauth2(client, credential.credential_id)
                if credential.kind == "secret":
                    return await self._secret(client, credential.credential_id)
                raise _Refused(None)
        except _Refused as refused:
            status = refused.status
        except httpx2.HTTPError:
            status = None
        level = logging.INFO if status == HTTPStatus.NOT_FOUND else logging.WARNING
        self._log(self.slug, self.host, status, level)
        return None

    async def _credential(self, client: httpx2.AsyncClient) -> _Credential:
        key = f"connection-token:{self.context.workspace_id}:{self.slug}:{self.owner_type}:{self.owner_id}"
        return await cached(
            key, IDS_TTL_SECONDS, lambda: self._load_credential(client), serve_stale=False
        )

    async def _load_credential(self, client: httpx2.AsyncClient) -> _Credential:
        """Raises ``_Refused`` for a read that fails or finds no credential, so none is cached."""
        listing = await self._get(
            client, agent_auth_path.connections(urlencode({"slug": self.slug, "page_size": 1}))
        )
        connection_id, kind = self._connection(listing)
        owned = await self._get(
            client,
            agent_auth_path.connection(
                connection_id,
                urlencode(
                    {
                        "credential_owner_type": self.owner_type,
                        "credential_owner_id": self.owner_id,
                    }
                ),
            ),
        )
        credential = owned.get("credential")
        credential_id = credential.get("credential_id") if isinstance(credential, dict) else None
        if not isinstance(credential_id, str) or not credential_id:
            raise _Refused(404)
        return _Credential(kind=kind, credential_id=credential_id)

    def _connection(self, listing: dict[str, object]) -> tuple[str, str]:
        items = listing.get("items")
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict) or item.get("slug") != self.slug:
                continue
            connection_id = item.get("id") or item.get("connection_id")
            nested = item.get("credential")
            kind = nested.get("kind") if isinstance(nested, dict) else item.get("kind")
            if isinstance(connection_id, str) and connection_id and isinstance(kind, str):
                return connection_id, kind
        raise _Refused(404)

    async def _oauth2(self, client: httpx2.AsyncClient, credential_id: str) -> Token:
        query = urlencode({"target_origin": f"https://{self.host}"})
        body = await self._get(
            client, f"{agent_auth_path.credential_oauth2(credential_id)}?{query}"
        )
        oauth2 = body.get("oauth2")
        value = oauth2.get("access_token") if isinstance(oauth2, dict) else None
        if not isinstance(oauth2, dict) or not isinstance(value, str) or not value:
            raise _Refused(None)
        expires_at = oauth2.get("expires_at")
        return Token(
            value=value, expires_at=parse_iso(expires_at if isinstance(expires_at, str) else None)
        )

    async def _secret(self, client: httpx2.AsyncClient, credential_id: str) -> Token:
        body = await self._get(client, agent_auth_path.credential_secret(credential_id))
        secret = body.get("secret")
        if isinstance(secret, dict) and len(secret) == 1:
            [secret] = secret.values()
        if not isinstance(secret, str) or not secret:
            raise _Refused(None)
        return Token(value=secret)

    async def _get(self, client: httpx2.AsyncClient, path: str) -> dict[str, object]:
        response = await client.get(
            f"{self.context.base_url}{path}",
            headers=agent_auth_headers(
                api_key=self.context.api_key, workspace_id=self.context.workspace_id
            ),
        )
        if response.status_code >= 400:
            raise _Refused(response.status_code)
        try:
            body = response.json()
        except ValueError:
            raise _Refused(response.status_code) from None
        if not isinstance(body, dict):
            raise _Refused(response.status_code)
        return body


class AgentAuthUnavailable(Exception):
    """Agent Auth could not be read, so nothing about a connection may be inferred."""

    def __init__(self, status: int | str | None = None) -> None:
        super().__init__(status)
        self.status = status


class AgentAuthDirectory:
    """Connections in the workspace's Agent Auth, read one at a time with Robin's deployment
    key and without a token: those Robin's bot profile holds a credential for, and an OAuth
    provider's origins. Every read raises :class:`AgentAuthUnavailable` rather than guess."""

    PAGE_SIZE: Final = 100
    MAX_PAGES: Final = 5

    @staticmethod
    async def _agent_auth() -> AgentAuth:
        agent_auth = await RUNTIMES.mda_runtime.workspace_agent_auth()
        if agent_auth is None or not agent_auth.context.workspace_id:
            raise AgentAuthUnavailable
        return agent_auth

    @staticmethod
    def _key_headers(context: AgentAuthContext) -> dict[str, str]:
        return agent_auth_headers(api_key=context.api_key, workspace_id=context.workspace_id)

    @classmethod
    async def held_by_bot(cls) -> set[str]:
        """The ids of the connections Robin's LMT bot profile holds a credential for, API
        keys included."""
        profile = ENV.LMT_BOT_PROFILE_ID.optional() or None
        if profile is None:
            raise AgentAuthUnavailable
        agent_auth = await cls._agent_auth()
        async with cls._client() as client:
            items = await cls._pages(
                client,
                agent_auth.context.base_url + agent_auth_path.credentials(),
                cls._key_headers(agent_auth.context),
                {"owner_type": "profile", "owner_id": profile},
            )
        return {
            connection_id
            for item in items
            if isinstance(item, dict)
            and isinstance(connection_id := item.get("connection_id"), str)
        }

    @classmethod
    async def bot_connections(cls, exclude: Collection[str] = ()) -> list[AgentAuthConnection]:
        """The connections the bot's page lists of those Robin's bot profile holds a
        credential for (``ConnectionRows.api_only``, none in ``exclude``), each OAuth one
        with its provider's origins (none where the provider can't be read). A credential
        names its connection by id only, so each is read by id; those left out cost no
        provider read."""
        held = sorted(await cls.held_by_bot())
        agent_auth = await cls._agent_auth()
        context = agent_auth.context
        async with cls._client() as client:
            found = await asyncio.gather(*(cls._by_id(client, context, i) for i in held))
            connections = ConnectionRows.api_only([c for c in found if c is not None], exclude)
            origins = await asyncio.gather(
                *(cls._origins(client, context, c.oauth_provider_id) for c in connections)
            )
        return [
            connection.model_copy(update={"allowed_origins": allowed}) if allowed else connection
            for connection, allowed in zip(connections, origins, strict=True)
        ]

    @classmethod
    async def by_slug(cls, slug: str) -> AgentAuthConnection | None:
        """The connection ``slug``, or none where the workspace has no such connection."""
        agent_auth = await cls._agent_auth()
        context = agent_auth.context
        async with cls._client() as client:
            body = await cls._get(
                client,
                context.base_url + agent_auth_path.connections(),
                cls._key_headers(context),
                {"slug": slug, "page_size": "1"},
            )
        items = body.get("items")
        found = (cls._connection(item) for item in (items if isinstance(items, list) else []))
        return next((c for c in found if c is not None and c.slug == slug), None)

    @classmethod
    async def allowed_origins(cls, slug: str) -> list[str]:
        """The origins the OAuth provider of connection ``slug`` is bound to; none for an
        API key, a provider that names none, or one that can't be read."""
        connection = await cls.by_slug(slug)
        if connection is None:
            return []
        agent_auth = await cls._agent_auth()
        async with cls._client() as client:
            found = await cls._origins(client, agent_auth.context, connection.oauth_provider_id)
        return found or []

    @staticmethod
    def _client() -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=pooled_transport(), timeout=AGENT_AUTH_TIMEOUT_SECONDS)

    @classmethod
    async def _by_id(
        cls, client: httpx2.AsyncClient, context: AgentAuthContext, connection_id: str
    ) -> AgentAuthConnection | None:
        """The connection ``connection_id``; none for one deleted since its credential was
        listed."""
        url = context.base_url + agent_auth_path.connection(connection_id)
        try:
            body = await cls._get(client, url, cls._key_headers(context))
        except AgentAuthUnavailable as exc:
            if exc.status == HTTPStatus.NOT_FOUND:
                return None
            raise
        return cls._connection(body)

    @classmethod
    async def _pages(
        cls,
        client: httpx2.AsyncClient,
        url: str,
        headers: Mapping[str, str],
        query: Mapping[str, str] | None = None,
    ) -> list[object]:
        items: list[object] = []
        cursor: str | None = None
        for _ in range(cls.MAX_PAGES):
            params = {
                **(query or {}),
                "page_size": str(cls.PAGE_SIZE),
                **({"cursor": cursor} if cursor else {}),
            }
            body = await cls._get(client, url, headers, params)
            page = body.get("items")
            items.extend(page if isinstance(page, list) else [])
            cursor = (
                next_cursor if isinstance(next_cursor := body.get("next_cursor"), str) else None
            )
            if not cursor:
                return items
        logger.warning("Agent Auth listing hit its page cap", extra={"page_cap": cls.MAX_PAGES})
        return items

    @staticmethod
    async def _get(
        client: httpx2.AsyncClient,
        url: str,
        headers: Mapping[str, str],
        params: Mapping[str, str] | None = None,
    ) -> dict[str, object]:
        try:
            response = await client.get(url, headers=dict(headers), params=params)
            body = response.json() if response.is_success else None
        except (httpx2.HTTPError, ValueError) as exc:
            raise AgentAuthUnavailable(type(exc).__name__) from None
        if not isinstance(body, dict):
            raise AgentAuthUnavailable(response.status_code)
        return body

    @staticmethod
    def _connection(item: object) -> AgentAuthConnection | None:
        if not isinstance(item, dict):
            return None
        credential = item.get("credential")
        if not isinstance(credential, dict):
            return None
        kind, provider = credential.get("kind"), credential.get("oauth_provider_id")
        connection_id, slug, name = item.get("id"), item.get("slug"), item.get("display_name")
        if not (isinstance(connection_id, str) and isinstance(slug, str) and isinstance(kind, str)):
            return None
        return AgentAuthConnection(
            id=connection_id,
            slug=slug,
            display_name=name if isinstance(name, str) and name else slug,
            kind=kind,
            oauth_provider_id=provider if isinstance(provider, str) and provider else None,
            internal=item.get("internal") is True,
        )

    @classmethod
    async def _origins(
        cls, client: httpx2.AsyncClient, context: AgentAuthContext, provider_id: str | None
    ) -> list[str] | None:
        """The provider's allowed origins; none for an API key or a provider it can't read,
        kept a minute since a page reads every one."""
        if provider_id is None:
            return None
        url = f"{context.base_url}{OAUTH_PROVIDERS_PATH}/{quote(provider_id, safe='')}"

        async def load() -> list[str]:
            origins = (await cls._get(client, url, cls._key_headers(context))).get(
                "allowed_origins"
            )
            return [o for o in origins if isinstance(o, str)] if isinstance(origins, list) else []

        key = f"agent-auth-provider-origins:{context.workspace_id}:{provider_id}"
        try:
            return await cached(key, IDS_TTL_SECONDS, load, serve_stale=False)
        except AgentAuthUnavailable:
            logger.warning("Could not read an OAuth provider", extra={"provider_id": provider_id})
            return None
