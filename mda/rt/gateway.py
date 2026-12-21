"""Model calls through the LLM gateway as whoever the run acts for.

A run a person started calls models as them; any other run on this deployment's own
key (``runtime_api.models.gateway_api_key``). The backend decides which from the run's
token (``gateway_credential``). It names the person, and this deployment mints an agent
access token naming them with its own key (``RuntimeTokens``), since the gateway takes
only a token whose agent is this deployment's; or it hands over the person's current
LangSmith login token. It never hands over a key.

Local runs with a configured LANGSMITH_GATEWAY_API_KEY use that key for model calls.

Models are built once for every run (``rt.models``), so the one ``GATEWAY_BEARER``
every gateway-routed model holds finds, on each request, the run it serves and that
run's credential and current model route.
"""

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from typing import Final

from langchain.agents.middleware.types import ModelRequest, ModelResponse
from managed_deepagents._connections import resolve_agent_auth_base_url  # noqa: PLC2701
from managed_deepagents._langsmith_env import resolve_platform_injected_api_key  # noqa: PLC2701
from managed_deepagents._langsmith_urls import agent_auth_token_url  # noqa: PLC2701
from runtime_api.agent_access_tokens import (
    AgentAccessToken,
    AgentAccessTokenRefused,
    AgentAccessTokens,
    AgentAuthUnavailable,
    NotAMember,
)
from runtime_api.endpoint import call
from runtime_api.gateway_auth import GatewayBearer
from runtime_api.loop import GATEWAY_CREDENTIAL, GatewayCredential, GatewayPerson
from runtime_api.models import GatewayModelRoute, gateway_api_key, gateway_base_url
from runtime_api.operations import RunRequest

from rt.backend import STATE_KEY, BackendCallError, Run, RunLocal, current_run

logger = logging.getLogger(__name__)

# The backend refreshes a person's token once it has two minutes left. A credential is
# read again once it is a minute old; until it is 90 seconds old a model call keeps using
# it while the read runs, so no token sent is ever expired.
_KEEP_SECONDS: Final = 60.0
_STALE_SECONDS: Final = 90.0


class GatewaySignInRequired(RuntimeError):
    """The run acts for a person whose LangSmith login can no longer call models."""


class RuntimeTokens:
    """Agent access tokens this deployment mints with the key the platform injected, for
    the gateway, naming the person the backend names."""

    NOT_A_MEMBER = (
        "Robin calls models as the person this run acts for, and LangSmith says they are no "
        "longer a member of Robin's LangSmith workspace. A workspace admin can add them back."
    )
    REFUSED = (
        "LangSmith won't let Robin call models as the person this run acts for right now. "
        "Ask whoever runs Robin to check its LangSmith workspace setup."
    )

    def __init__(self) -> None:
        self._client: AgentAccessTokens | None = None

    def client(self) -> AgentAccessTokens:
        """The minting client, made again when the key or endpoint changes."""
        key = resolve_platform_injected_api_key(os.environ)
        if not key:
            raise AgentAuthUnavailable("no_deployment_key")
        token_url = agent_auth_token_url(resolve_agent_auth_base_url(os.environ))
        if self._client is None or not self._client.uses(token_url, key):
            self._client = AgentAccessTokens(token_url=token_url, deployment_key=key)
        return self._client

    @staticmethod
    def audience() -> str:
        """The gateway, as Agent Auth issues tokens for it (the variable MDA reads too)."""
        configured = os.environ.get("LANGSMITH_AGENT_ACCESS_TOKEN_GATEWAY_AUDIENCE", "").strip()
        return (configured or gateway_base_url()).rstrip("/")

    async def token(self, person: GatewayPerson) -> AgentAccessToken:
        """A gateway token naming ``person``; raises ``GatewaySignInRequired`` when Agent
        Auth refuses to name them, and ``AgentAuthUnavailable`` when it can't be asked."""
        try:
            value = await self.client().token(self.audience(), person.acting_for())
        except NotAMember as exc:
            raise GatewaySignInRequired(self.NOT_A_MEMBER) from exc
        except AgentAccessTokenRefused as exc:
            logger.error(
                "Agent Auth refused to name a run's person",
                extra={"ls_error": exc.ls_error, "status_code": exc.status},
            )
            raise GatewaySignInRequired(self.REFUSED) from exc
        return AgentAccessToken(value)


class _KeptCredential:
    """One run's gateway credential, asked of the backend at most once a minute, off the
    model call's path while the one kept is still safe to send."""

    def __init__(self) -> None:
        self._credential: GatewayCredential | None = None
        self._fetched_at = 0.0
        self._lock = asyncio.Lock()
        self._ahead: asyncio.Task[GatewayCredential] | None = None
        self._refreshing: asyncio.Task[GatewayCredential] | None = None

    async def get(self, run: Run) -> GatewayCredential:
        clock = asyncio.get_running_loop()
        async with self._lock:
            kept = self._credential
            age = clock.time() - self._fetched_at
            if kept is not None and age < _KEEP_SECONDS:
                return kept
            # A lapsed login waits for the backend's answer, so signing in again takes
            # effect on the next call.
            if kept is not None and kept.unavailable is None and age < _STALE_SECONDS:
                self._refresh(run)
                return kept
            # Too old to send: wait on the read already under way rather than race it, and
            # read again only if it failed.
            if (refreshing := self._refreshing) is not None and not refreshing.done():
                try:
                    return await asyncio.shield(refreshing)
                except BackendCallError:
                    pass
            return await self._read(run)

    async def _read(self, run: Run) -> GatewayCredential:
        # Its age counts from the asking, an upper bound on how long the backend's token
        # has been out.
        asked_at = asyncio.get_running_loop().time()
        credential = await call(run.backend, GATEWAY_CREDENTIAL, RunRequest())
        # A read asked before the one kept answers its caller but does not replace it.
        if asked_at >= self._fetched_at:
            self._credential = credential
            self._fetched_at = asked_at
            logger.info(
                "Read the run's gateway credential",
                extra={"gateway_credential": credential.kind},
            )
        return credential

    def _refresh(self, run: Run) -> None:
        """Read it again in the background, once at a time; a failure leaves the kept one
        until it is too old to send, when a call reads it itself."""
        if self._refreshing is None or self._refreshing.done():
            self._refreshing = asyncio.create_task(self._read(run))
            self._refreshing.add_done_callback(self._log_refresh_failure)

    @staticmethod
    def _log_refresh_failure(read: asyncio.Task[GatewayCredential]) -> None:
        if not read.cancelled() and (error := read.exception()) is not None:
            logger.warning("Could not refresh the run's gateway credential", exc_info=error)

    def read_ahead(self, run: Run) -> None:
        """Start asking for it, once: whoever asks next waits on this read, not their own."""
        if self._ahead is None:
            self._ahead = asyncio.create_task(self.get(run))
            self._ahead.add_done_callback(self._log_failure)

    @staticmethod
    def _log_failure(read: asyncio.Task[GatewayCredential]) -> None:
        if not read.cancelled() and (error := read.exception()) is not None:
            # The model call asks again itself.
            logger.warning(
                "Could not read the run's gateway credential ahead of its first model call",
                exc_info=error,
            )


def model_requested(state: object) -> bool | None:
    """Whether the run's checkpointed state says the person named a model; None if it
    holds no choice, as a subagent's own state does not."""
    held = state.get(STATE_KEY) if isinstance(state, Mapping) else None
    if not isinstance(held, Mapping):
        return None
    requested = held.get("requested_model")
    return isinstance(requested, str) and bool(requested)


def model_route(state: object, run: Run) -> GatewayModelRoute:
    """Attribute unpinned calls to Auto, including workers pinned to its choice."""
    loop = run.catalog.loop
    routing = loop.routing
    requested = model_requested(state)
    if requested is None:
        requested = run.requested
    auto = (
        loop.inherited_auto
        or loop.model_experiment in ("balanced", "performance")
        or (routing is not None and routing.mode in ("auto", "fast"))
    )
    return "auto" if auto and requested is False else "default"


class RunGateway:
    """The gateway credential of the run in progress."""

    def __init__(self) -> None:
        self._kept = RunLocal(_KeptCredential)
        self._tokens = RuntimeTokens()
        self._route: ContextVar[GatewayModelRoute] = ContextVar(
            "gateway_model_route", default="default"
        )

    async def call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
        *,
        run: Run,
    ) -> ModelResponse:
        """Attribute the call to Auto when Auto chose its model.

        Every model a routed run calls is Robin's choice, tier fallbacks and retries on
        another provider included, unless the person asked for one by name.
        """
        token = self._route.set(model_route(request.state, run))
        try:
            return await handler(request)
        finally:
            self._route.reset(token)

    def read_ahead(self) -> None:
        """Start reading the gateway credential of a run that calls models, so its first
        model call, which checks it before the provider hears, finds it kept."""
        run = current_run()
        if (
            self._uses_local_key()
            or run.catalog.models is None
            or not run.has_run
            or run.awaiting_adoption
        ):
            return
        self._kept.get(run).read_ahead(run)

    @staticmethod
    def _uses_local_key() -> bool:
        return os.environ.get("MDA_LOCAL_DEV") == "1" and bool(
            os.environ.get("LANGSMITH_GATEWAY_API_KEY", "").strip()
        )

    async def credential(self) -> GatewayCredential:
        """The run's credential; this deployment's key outside a run that may ask for one.

        A backend that cannot answer (mid-rollout, or one from before this call) leaves
        the call on this deployment's key rather than failing the run; nothing is kept,
        so the next call asks again. Only a login the backend says is gone stops calls.
        """
        try:
            run = current_run()
        except RuntimeError:
            # No graph context (BackendCallError is one too): not a run's call.
            logger.warning("A gateway model call outside a run uses the deployment key")
            return GatewayCredential()
        if not run.has_run or run.awaiting_adoption:
            return GatewayCredential()
        if self._uses_local_key():
            return GatewayCredential()
        try:
            return await self._kept.get(run).get(run)
        except BackendCallError:
            logger.warning("Could not read the run's gateway credential", exc_info=True)
            return GatewayCredential()

    async def unavailable(self) -> str | None:
        """Why the run cannot call models as the person it acts for, checked before a call.

        A failure inside a request's own auth reaches the loop as a connection error it
        retries, so the loop asks first and tells the person instead.
        """
        credential = await self.credential()
        if credential.unavailable is not None or credential.person is None:
            return credential.unavailable
        try:
            await self._tokens.token(credential.person)
        except GatewaySignInRequired as refused:
            return str(refused)
        except AgentAuthUnavailable as exc:
            # The call asks again itself, and fails as an outage the loop retries.
            logger.warning(
                "Agent Auth could not name a run's person ahead of its model call",
                extra={"reason": exc.reason, "status_code": exc.status},
            )
        return None

    async def route(self) -> GatewayModelRoute:
        """The current call's attribution, independent of cached models and other tasks."""
        return self._route.get()

    async def token(self) -> str | AgentAccessToken:
        """The credential for one gateway request."""
        credential = await self.credential()
        if credential.unavailable is not None:
            raise GatewaySignInRequired(credential.unavailable)
        if credential.person is not None:
            return await self._tokens.token(credential.person)
        if credential.token is not None:
            return credential.token
        key = gateway_api_key()
        if key is None:
            raise RuntimeError("No LANGSMITH_GATEWAY_API_KEY or LANGSMITH_API_KEY is set")
        return key


RUN_GATEWAY = RunGateway()
GATEWAY_BEARER = GatewayBearer(RUN_GATEWAY.token, route=RUN_GATEWAY.route)
