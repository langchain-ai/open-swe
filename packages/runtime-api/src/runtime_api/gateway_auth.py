"""Gateway calls that ask for their credential on every request.

A run's model calls go through the LangSmith LLM Gateway as whoever the run acts for:
an agent access token naming a person, a person's LangSmith OAuth token, or the
deployment's LangSmith API key for system work. The gateway takes a key or OAuth token
as ``Authorization: Bearer``, and an agent access token in its own header with nothing
beside it. Either token lasts minutes, far shorter than a run, so each SDK here asks for
the credential again before every request instead of holding a key.

The provider SDKs wired by ``GatewayBearer`` stay the caller's dependencies.
"""

import json
import re
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Mapping
from dataclasses import dataclass
from typing import Final, Self

import anthropic
import httpx
import httpx2
import openai
from fireworks import AsyncFireworks
from fireworks import DefaultAsyncHttpxClient as FireworksAsyncHttpxClient

from runtime_api.agent_access_tokens import AGENT_ACCESS_TOKEN_HEADER, AgentAccessToken
from runtime_api.model_errors import ModelFailureCause, model_failure_reply
from runtime_api.models import GATEWAY_MODEL_ROUTE_HEADER, GatewayModelRoute

type GatewayToken = Callable[[], Awaitable[str | AgentAccessToken]]
"""The credential for one gateway request, asked for again before each one: a bearer,
or an agent access token."""

# SDK constructors insist on a key; the bearer auth replaces it on every request.
PLACEHOLDER_API_KEY = "langsmith-gateway"
_PROVIDER_KEY_HEADERS = ("x-api-key", "x-goog-api-key")
_VERTEX_MISSING_SECRET_MESSAGES = (
    "add vertex_project or service account json credentials with project_id to workspace secrets",
    "add vertex service account json credentials to workspace secrets",
)


GATEWAY_METADATA_HEADER: Final = "x-langsmith-gateway-metadata"
PROVIDER_NAMES: Final = {
    "anthropic": "Anthropic",
    "openai": "OpenAI",
    "google": "Google",
    "gemini": "Google",
    "vertex": "Google Vertex",
    "fireworks": "Fireworks",
    "baseten": "Baseten",
    "xai": "xAI",
    "langchain": "LangSmith",
    "langsmith": "LangSmith",
}


def _gateway_metadata(error: BaseException) -> Mapping[str, object]:
    """The gateway's own account of ``error``'s request, from its response header."""
    headers = getattr(getattr(error, "response", None), "headers", None)
    raw = headers.get(GATEWAY_METADATA_HEADER) if headers is not None else None
    try:
        metadata = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        return {}
    return metadata if isinstance(metadata, Mapping) else {}


def _text_field(metadata: Mapping[str, object], name: str) -> str | None:
    value = metadata.get(name)
    return value if isinstance(value, str) else None


@dataclass(frozen=True)
class GatewayFailure:
    """A credential or access rejection, independent of the provider SDK."""

    status: int
    message: str
    outcome: str | None = None
    error_source: str | None = None
    provider: str | None = None

    @classmethod
    def of(cls, error: BaseException) -> GatewayFailure | None:
        """Read provider status errors and their wrapped causes without looping."""
        seen: set[int] = set()
        while id(error) not in seen:
            seen.add(id(error))
            status = getattr(error, "status_code", None)
            if not isinstance(status, int):
                status = getattr(error, "code", None)
            message = f"{error} {getattr(error, 'body', '')}".lower()
            if isinstance(status, int):
                if status == 400 and any(
                    phrase in message for phrase in _VERTEX_MISSING_SECRET_MESSAGES
                ):
                    return cls(424, f"{message} vertex_service_account_json")
                if (
                    status in {401, 402, 403}
                    or (status == 424 and "workspace secret" in message and "missing" in message)
                    or (status == 503 and "credential validation failed" in message)
                ):
                    metadata = _gateway_metadata(error)
                    return cls(
                        status,
                        message,
                        outcome=_text_field(metadata, "outcome"),
                        error_source=_text_field(metadata, "error_source"),
                        provider=_text_field(metadata, "provider"),
                    )
            cause = error.__cause__ or error.__context__
            if cause is None:
                break
            error = cause
        return None

    @property
    def cause(self) -> ModelFailureCause:
        """Why the call failed, as the agent's reply names it."""
        if self.status == 402:
            if "blocked by gateway policies" in self.message:
                return "spend_limit_reached"
            return "billing_policy_blocked"
        if self.status == 403:
            return "model_access_denied"
        if self.status == 424:
            return "provider_key_missing"
        if self.status == 401 and (
            self.outcome == "upstream_error" or self.error_source == "upstream"
        ):
            return "provider_key_invalid"
        if self.status == 401 and self.error_source == "request":
            return "agent_credential_rejected"
        return "credential_rejected"

    @property
    def access_message(self) -> str:
        """Describe remediation without echoing provider bodies or credential material."""
        key_name = re.search(
            r"\b(?:(?:OPENAI|ANTHROPIC|GOOGLE|GEMINI|FIREWORKS|BASETEN|XAI)_API_KEY|VERTEX_SERVICE_ACCOUNT_JSON)\b",
            self.message.upper(),
        )
        return model_failure_reply(
            self.cause,
            provider=PROVIDER_NAMES.get((self.provider or "").lower()),
            key_name=key_name.group() if key_name else None,
        )


class GatewayBearer:
    """Resolve the credential and model route just before each gateway request."""

    def __init__(
        self,
        token: GatewayToken,
        *,
        route: Callable[[], Awaitable[GatewayModelRoute]] | None = None,
    ) -> None:
        self.token = token
        self.route = route

    @classmethod
    def static(cls, api_key: str) -> Self:
        """Authenticate every gateway request with one static LangSmith key."""

        async def _token() -> str:
            return api_key

        return cls(_token)

    async def authorize(self, headers: httpx.Headers | httpx2.Headers) -> None:
        token = await self.token()
        for name in _PROVIDER_KEY_HEADERS:
            headers.pop(name, None)
        if isinstance(token, AgentAccessToken):
            token.apply(headers)
        else:
            headers.pop(AGENT_ACCESS_TOKEN_HEADER, None)
            headers["Authorization"] = f"Bearer {token}"
        headers[GATEWAY_MODEL_ROUTE_HEADER] = (
            await self.route() if self.route is not None else "default"
        )

    def sdk_overrides(
        self, provider: str, base_url: str, *, timeout: float | None
    ) -> dict[str, object]:
        """``init_chat_model`` kwargs that authenticate ``provider``'s SDK this way."""
        match provider:
            case "anthropic":
                return {
                    "api_key": PLACEHOLDER_API_KEY,
                    "anthropic_proxy": None,
                    "http_async_client": anthropic.DefaultAsyncHttpxClient(
                        timeout=timeout, auth=_Httpx2BearerAuth(self)
                    ),
                }
            case "openai" | "baseten" | "xai" | "langsmith":
                return {
                    "api_key": PLACEHOLDER_API_KEY,
                    "http_async_client": openai.DefaultAsyncHttpxClient(
                        timeout=timeout, auth=_Httpx2BearerAuth(self)
                    ),
                }
            case "fireworks":
                # ChatFireworks keeps a client it is given; it retries itself, so the SDK must not.
                client = AsyncFireworks(
                    api_key=PLACEHOLDER_API_KEY,
                    base_url=base_url,
                    timeout=timeout,
                    max_retries=0,
                    http_client=FireworksAsyncHttpxClient(auth=_HttpxBearerAuth(self)),
                )
                return {"api_key": PLACEHOLDER_API_KEY, "async_client": client.chat.completions}
            case "google_genai":
                # An explicit transport makes google-genai use httpx, and so this auth, over aiohttp.
                return {
                    "api_key": PLACEHOLDER_API_KEY,
                    "client_args": {
                        "auth": _HttpxBearerAuth(self),
                        "transport": httpx.AsyncHTTPTransport(),
                    },
                }
            case _:
                return {"api_key": PLACEHOLDER_API_KEY}


class _HttpxBearerAuth(httpx.Auth):
    """Fireworks' and google-genai's clients (httpx)."""

    def __init__(self, bearer: GatewayBearer) -> None:
        self._bearer = bearer

    def sync_auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response]:
        raise NotImplementedError("Gateway bearer auth is async-only")

    async def async_auth_flow(
        self, request: httpx.Request
    ) -> AsyncGenerator[httpx.Request, httpx.Response]:
        await self._bearer.authorize(request.headers)
        yield request


class _Httpx2BearerAuth(httpx2.Auth):
    """OpenAI's and Anthropic's clients (httpx2)."""

    def __init__(self, bearer: GatewayBearer) -> None:
        self._bearer = bearer

    def sync_auth_flow(self, request: httpx2.Request) -> Generator[httpx2.Request, httpx2.Response]:
        raise NotImplementedError("Gateway bearer auth is async-only")

    async def async_auth_flow(
        self, request: httpx2.Request
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        await self._bearer.authorize(request.headers)
        yield request
