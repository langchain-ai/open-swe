"""A person's LangSmith access, for any feature that calls LangSmith as them.

LangSmith is the only sign-in, so its login grant (``openswe.dashboard.langsmith_login``)
is the credential; ``langsmith_access_token`` is the entry point for callers.
"""

import asyncio
import logging
from typing import TYPE_CHECKING, Final, Self
from uuid import UUID

from fastapi import HTTPException
from runtime_api.agent_access_tokens import (
    ActingFor,
    AgentAccessToken,
    AgentAccessTokenRefused,
    AgentAuthUnavailable,
    NotAMember,
)
from runtime_api.loop import GatewayCredential, GatewayPerson
from runtime_api.models import gateway_api_key

from openswe.agent_api.connections import SENDER_USER_KEY
from openswe.config import ENV
from openswe.dashboard.login_lost import login_lost
from openswe.trace_metadata import MODEL_KEY_FIELD, ROBIN_MODEL_KEY
from openswe.users.models import User

if TYPE_CHECKING:
    from langchain_core.runnables import RunnableConfig
    from runtime_api.gateway_auth import GatewayBearer


logger = logging.getLogger(__name__)

#: Run metadata naming the Robin user a run's spend is billed to (``trace_metadata``).
BILLED_USER_KEY: Final = "billed_robin_user_id"

#: Waits before asking LangSmith again after a temporary failure to read a login's token.
OAUTH_RETRY_DELAYS: tuple[float, ...] = (0.5, 2.0)


class LangSmithOAuthError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def langsmith_issuer() -> str:
    return ENV.LANGSMITH_CONNECTION_URL.get().rstrip("/")


def langsmith_oauth_configured() -> bool:
    """Whether the LangSmith OAuth client credentials are set."""
    return ENV.LANGSMITH_OAUTH_CLIENT_ID.is_set() and ENV.LANGSMITH_OAUTH_CLIENT_SECRET.is_set()


async def langsmith_access_token(login: str) -> str | None:
    """The person's current LangSmith login token, refreshed when near expiry.

    ``None`` when they must sign in with LangSmith again; a temporary failure raises
    :class:`LangSmithOAuthError`.
    """
    if not langsmith_oauth_configured():
        return None
    from openswe.dashboard.langsmith_login import LangSmithLogin

    try:
        return await LangSmithLogin().access_token(login)
    except HTTPException as exc:
        if exc.status_code in {401, 403}:
            return None
        raise LangSmithOAuthError(exc.status_code, str(exc.detail)) from exc


class LangSmithSignInRequired(RuntimeError):
    """A run would call models as a person whose LangSmith login can no longer be used."""


class LangSmithModelAccess:
    """Whose LangSmith credential a run's model calls carry through the LLM gateway.

    A run a person started with their own message (``SENDER_USER_KEY``: from the
    dashboard, or as a channel's verified sender) calls models as them, on their LangSmith
    login, so the usage lands on the workspace they signed in to and under its spend
    limits; once that login is gone, it asks them to sign in again.

    A run billed to a person it didn't hear from (``billed_robin_user_id`` with the
    ``user`` bucket: their automation, a wakeup or worker of work they started) calls
    models on their login too, so its spend lands on the same budget the trace already
    charges it to. A login that has lapsed doesn't fall back to
    the deployment's key: the run stops and asks that person to sign in again. The backend
    works the billed person out for every run and never takes it from a caller
    (``TURN_ATTRIBUTION_FIELDS``), and the run's token signs it.

    LangSmith failing to hand over a login's token stops the run too, after a couple of
    tries, rather than spending the deployment's key in that person's place.

    With ``ROBIN_AGENT_ACCESS_TOKENS`` on, the run names the person instead of carrying
    their login: the runtime mints an agent access token naming their LangSmith user in
    Robin's workspace with its own key, through the automation that started the run when
    one did. The backend first mints one itself, so a person Agent Auth won't name (no
    longer a member) is told before any call, as for a lapsed login.

    Pull request reviews and walkthroughs are billed to the PR author for attribution but
    count as shared spend (``MODEL_KEY_FIELD``), so they use the deployment's own key even
    when the author requested one themselves, as does any other run (a system thread, a channel's own run, a billed person who never
    signed in with LangSmith).
    """

    SIGN_IN_AGAIN = (
        "Robin calls models as you, through your LangSmith login, and that login has "
        "expired or was revoked. Sign in to Robin again, then retry."
    )

    BILLED_SIGN_IN_AGAIN = (
        "Robin bills this run to {person}'s LangSmith login, and that login has expired or "
        "was revoked. They need to sign in to Robin again, then retry."
    )

    LANGSMITH_UNREACHABLE = (
        "Robin couldn't get {person} LangSmith login from LangSmith just now, so it "
        "stopped rather than call models on another account. Retry in a few minutes."
    )

    NOT_A_MEMBER = (
        "Robin calls models as {person} LangSmith account, which is no longer a member of "
        "Robin's LangSmith workspace. Ask a workspace admin to add it back, then retry."
    )

    NOT_AVAILABLE = (
        "LangSmith won't let Robin call models as {person} LangSmith account right now, so "
        "it stopped rather than call models on another account. Ask whoever runs Robin to "
        "check its LangSmith workspace setup."
    )

    def __init__(
        self, user_id: UUID | None, *, sent: bool = True, cron_id: str | None = None
    ) -> None:
        self.user_id = user_id
        # Whether the person sent the run's message, so it's theirs to sign in again.
        self.sent = sent
        # The automation that started a run nobody sent, named in its agent access token.
        self.cron_id = cron_id

    @classmethod
    def for_run(cls, config: RunnableConfig) -> Self:
        from openswe.dashboard.agent_access_tokens import PERSON_TOKENS

        metadata = config.get("metadata") or {}
        if not langsmith_oauth_configured() and not PERSON_TOKENS.enabled():
            return cls(None)
        if metadata.get(MODEL_KEY_FIELD) == ROBIN_MODEL_KEY:
            return cls(None)
        sender = metadata.get(SENDER_USER_KEY)
        if isinstance(sender, str) and sender:
            return cls(User.key_id(f"user:{sender}"))
        billed = metadata.get(BILLED_USER_KEY)
        if metadata.get("billing_bucket") == "user" and isinstance(billed, str) and billed:
            return cls(User.key_id(f"user:{billed}"), sent=False, cron_id=cls._automation(config))
        return cls(None)

    @staticmethod
    def _automation(config: RunnableConfig) -> str | None:
        """The automation that started the run, as Agent Auth takes a cron's ID (a UUID)."""
        configurable = config.get("configurable") or {}
        metadata = config.get("metadata") or {}
        schedule = configurable.get("schedule_id") or metadata.get("schedule_id")
        if not isinstance(schedule, str):
            return None
        try:
            return str(UUID(schedule))
        except ValueError:
            return None

    async def credential(self) -> GatewayCredential:
        """What the run authenticates to the gateway with."""
        from openswe.dashboard.agent_access_tokens import PERSON_TOKENS

        if self.user_id is None:
            return GatewayCredential()
        if PERSON_TOKENS.enabled():
            return await self._naming()
        try:
            token = await self._access_token()
        except LangSmithOAuthError:
            logger.warning(
                "LangSmith could not hand over a run's login token",
                extra={"robin_user_id": str(self.user_id)},
                exc_info=True,
            )
            person = "your" if self.sent else f"{await self._name()}'s"
            return GatewayCredential(unavailable=self.LANGSMITH_UNREACHABLE.format(person=person))
        if token is not None:
            return GatewayCredential(token=token)
        if self.sent:
            return GatewayCredential(unavailable=self.SIGN_IN_AGAIN)
        person = await self._person()
        if person is not None and not any(i.provider == "langsmith" for i in person.identities):
            # Never signed in with LangSmith, like a pull request author who isn't a Robin
            # user: there is no login of theirs to bill.
            logger.info(
                "A run's billed person never signed in with LangSmith",
                extra={"billed_robin_user_id": str(self.user_id)},
            )
            return GatewayCredential()
        logger.warning(
            "A run's billed person has no usable LangSmith login",
            extra={"billed_robin_user_id": str(self.user_id)},
        )
        # Their review or automation stops where they won't see it; tell them directly.
        await login_lost(self.user_id)
        return GatewayCredential(
            unavailable=self.BILLED_SIGN_IN_AGAIN.format(person=self._named_person(person))
        )

    async def _naming(self) -> GatewayCredential:
        """The person the runtime names in its own token, once Agent Auth has minted one
        naming them here: the same membership check the runtime's mint makes."""
        from openswe.dashboard.agent_access_tokens import PERSON_TOKENS

        assert self.user_id is not None
        log = {"robin_user_id": str(self.user_id)}
        person = None
        try:
            person = await User.get(self.user_id)
            if person is None:
                logger.warning("Could not find a run's billed person", extra=log)
                return GatewayCredential(
                    unavailable=self.LANGSMITH_UNREACHABLE.format(person=self._whose(None))
                )
            acting_for = await PERSON_TOKENS.acting_for(person, cron_id=self.cron_id)
            if acting_for is None:
                if self.sent:
                    return GatewayCredential(unavailable=self.SIGN_IN_AGAIN)
                logger.info("A run's billed person never signed in with LangSmith", extra=log)
                return GatewayCredential()
            await self._agent_access_token(acting_for)
        except NotAMember:
            logger.info("A run's person is not a member of Robin's workspace", extra=log)
            return GatewayCredential(
                unavailable=self.NOT_A_MEMBER.format(person=self._whose(person))
            )
        except AgentAccessTokenRefused as exc:
            logger.error(
                "Agent Auth refused to name a run's person",
                extra={**log, "ls_error": exc.ls_error, "status_code": exc.status},
            )
            return GatewayCredential(
                unavailable=self.NOT_AVAILABLE.format(person=self._whose(person))
            )
        except AgentAuthUnavailable as exc:
            logger.warning(
                "Agent Auth could not name a run's person",
                extra={**log, "reason": exc.reason, "status_code": exc.status},
            )
            return GatewayCredential(
                unavailable=self.LANGSMITH_UNREACHABLE.format(person=self._whose(person))
            )
        except Exception:
            logger.exception("Could not resolve a run's personal gateway credential", extra=log)
            return GatewayCredential(
                unavailable=self.LANGSMITH_UNREACHABLE.format(person=self._whose(person))
            )
        return GatewayCredential(
            person=GatewayPerson(
                ls_user_id=acting_for.ls_user_id,
                workspace_id=acting_for.workspace_id,
                cron_id=acting_for.cron_id,
            )
        )

    @staticmethod
    async def _agent_access_token(acting_for: ActingFor) -> str:
        """A gateway token naming ``acting_for``, minted with this deployment's key, asked
        again after a temporary failure."""
        from openswe.dashboard.agent_access_tokens import PERSON_TOKENS

        for delay in (*OAUTH_RETRY_DELAYS, None):
            try:
                return await PERSON_TOKENS.client().token(
                    PERSON_TOKENS.gateway_audience(), acting_for
                )
            except AgentAuthUnavailable:
                if delay is None:
                    raise
                await asyncio.sleep(delay)
        raise AssertionError("unreachable")

    def _whose(self, person: User | None) -> str:
        return "your" if self.sent else f"{self._named_person(person)}'s"

    async def _access_token(self) -> str | None:
        for delay in (*OAUTH_RETRY_DELAYS, None):
            try:
                return await langsmith_access_token(f"user:{self.user_id}")
            except LangSmithOAuthError:
                if delay is None:
                    raise
                await asyncio.sleep(delay)
        raise AssertionError("unreachable")

    async def _person(self) -> User | None:
        assert self.user_id is not None
        try:
            return await User.get(self.user_id)
        except Exception:
            logger.warning("Could not read a run's billed person", exc_info=True)
            return None

    @staticmethod
    def _named_person(person: User | None) -> str:
        name = (person.github_login or person.email) if person is not None else None
        return name or "the person it's billed to"

    async def _name(self) -> str:
        return self._named_person(await self._person())

    async def token(self) -> str | AgentAccessToken:
        """The credential for one gateway request the backend itself makes for the run."""
        if ENV.LANGSMITH_LANGGRAPH_API_VARIANT.get() == "local_dev":
            if key := ENV.LANGSMITH_GATEWAY_API_KEY.optional():
                return key
        credential = await self.credential()
        if credential.unavailable is not None:
            raise LangSmithSignInRequired(credential.unavailable)
        if credential.person is not None:
            return AgentAccessToken(await self._agent_access_token(credential.person.acting_for()))
        if credential.token is not None:
            return credential.token
        key = gateway_api_key()
        if key is None:
            raise RuntimeError("No LANGSMITH_GATEWAY_API_KEY or LANGSMITH_API_KEY is set")
        return key

    def bearer(self) -> GatewayBearer:
        from runtime_api.gateway_auth import GatewayBearer

        return GatewayBearer(self.token)
