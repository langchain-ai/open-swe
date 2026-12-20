"""Who a run acts for, and the credential rules that follow from it.

A person is a LangSmith ``tenant_id`` plus LangSmith user id. Robin's ``users.id``
rides along until that table is retired. A GitHub login or Slack id is a linked
account, used only to call that provider.

The thread's visibility and owner type are never kept on a ``RunAuth``: every rule
reads them from the thread when it is asked, so a thread shared mid-run loses
personal credentials on the next call, though the run's token lives for days.

The rules, by the thread a run is on and who starts it:

=====================================  =================================  ==========================================
Thread and sender                      Personal credentials               A pull request opens as
=====================================  =================================  ==========================================
Private thread, its owner sends        The owner's                        The owner
Private thread, anyone else sends      Refused                            Refused
Public thread                          None: Robin's GitHub App and bots  The thread's owner, by the pinned
                                                                          ``owner_user_id`` first; the App for a
                                                                          system thread
Shared Slack conversation              None                               The authenticated requester, who must
                                                                          have GitHub linked
Person signed in with LangSmith only   Their own private thread, as       Refused: GitHub is not linked
                                       ``user:<users.id>``
GitHub webhook                         None: always the GitHub App        The GitHub App
                                       (``get_or_resolve_thread_github_
                                       token``)
Pull request review                    By the thread, as above            Billed to the pull request's author
                                                                          (``RunMetadata.billing_metadata``)
=====================================  =================================  ==========================================

A refusal for a person with no GitHub linked raises ``PermissionError``; every other
refusal raises ``RuntimeError``. A saved owner matches a GitHub login ignoring case,
and a ``user:<users.id>`` owner exactly.
"""

import logging
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, ClassVar, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, JsonValue

from openswe.agent_api.connections import ACTING_USER_KEY, SENDER_USER_KEY
from openswe.run_config import RunConfig
from openswe.source_context import SourceContext
from openswe.utils.json_types import JsonObject, thread_metadata

if TYPE_CHECKING:
    from openswe.users import User

logger = logging.getLogger(__name__)


class PRRequesterRequired(RuntimeError):
    """A Slack run's pull request needs a signed-in person to ask for it."""


class RunPerson(BaseModel):
    """The person a run acts for, under every name the run carries for them."""

    model_config = ConfigDict(frozen=True)

    CARRIED_KEYS: ClassVar[frozenset[str]] = frozenset(
        {
            "user_id",
            "github_linked",
            "auth_provider",
            "github_login",
            "github_user_id",
            "user_email",
        }
    )

    # Robin's ``users.id``, as the run config carries it.
    user_id: str | None = None
    # The LangSmith user id, the identity key with the run's ``tenant_id``.
    ls_user_id: str | None = None
    # A linked account, for calling GitHub; never an identity key.
    github_login: str | None = None
    # False for a person signed in with LangSmith only, who has no GitHub access.
    github_linked: bool = True
    email: str | None = None

    @classmethod
    def of(cls, user: User, *, github_linked: bool | None = None) -> Self:
        """The person ``user`` is; ``github_linked=False`` when the run may not use their
        GitHub account, such as one with no token Robin can use."""
        linked = bool(user.github_login) if github_linked is None else github_linked
        return cls(
            user_id=str(user.id),
            github_login=user.github_login if linked else None,
            github_linked=linked,
        )

    @classmethod
    def of_config(cls, cfg: RunConfig) -> Self:
        return cls(
            user_id=cfg.user_id,
            github_login=cfg.github_login,
            github_linked=cfg.github_linked,
            email=cfg.user_email,
        )

    @classmethod
    def carried(cls, cfg: RunConfig) -> dict[str, JsonValue]:
        """The keys that name ``cfg``'s person, for a later run started on their behalf."""
        dumped = cfg.dump()
        return {
            key: dumped[key]
            for key in cls.CARRIED_KEYS
            if key in dumped and dumped[key] is not None
        }

    def configure(self, configurable: dict[str, JsonValue]) -> None:
        """Write this person into a run config: their GitHub login, or, with none linked,
        their ``users.id`` and a run with no GitHub access or repository."""
        if not self.github_linked:
            configurable.pop("github_login", None)
            configurable.update(
                user_id=self.user_id,
                github_linked=False,
                auth_provider="langsmith",
                repo_explicitly_none=True,
            )
        elif self.github_login:
            configurable["github_login"] = self.github_login

    def matches(self, other: RunPerson) -> bool:
        """Whether ``other`` is this person by every name both of them carry."""
        return (
            self.github_linked == other.github_linked
            and (self.github_login or "").strip().lower()
            == (other.github_login or "").strip().lower()
            and (self.user_id is None or other.user_id is None or self.user_id == other.user_id)
        )

    @property
    def subject(self) -> str | None:
        """This person as a thread's ``owner_login`` names them: their GitHub login, or
        ``user:<users.id>`` with none linked."""
        if not self.github_linked:
            return f"user:{self.user_id}" if self.user_id else None
        return (self.github_login or "").strip() or None


class RunOwner(BaseModel):
    """Who owns the thread a run is on."""

    model_config = ConfigDict(frozen=True)

    type: Literal["user", "system"] | None = None
    # The owner's ``users.id``, pinned when the thread was created.
    user_id: UUID | None = None
    # The owner's LangSmith user id, which a thread smith-go creates carries.
    ls_user_id: str | None = None

    @classmethod
    def of(cls, metadata: Mapping[str, object]) -> Self:
        owner_type = metadata.get("owner_type")
        owner_user_id = metadata.get("owner_user_id")
        ls_user_id = metadata.get("owner_ls_user_id")
        try:
            user_id = UUID(str(owner_user_id)) if owner_user_id else None
        except ValueError:
            user_id = None
        return cls(
            type="user" if owner_type == "user" else "system" if owner_type == "system" else None,
            user_id=user_id,
            ls_user_id=ls_user_id if isinstance(ls_user_id, str) and ls_user_id else None,
        )


class RunAuth(BaseModel):
    """Who a run acts for, and what it may do as them on its thread."""

    model_config = ConfigDict(frozen=True)

    thread_id: str | None = None
    person: RunPerson = RunPerson()
    # The API key or workflow behind a system thread's run.
    started_by_id: str | None = None
    owner: RunOwner | None = None
    # The LangSmith tenant, from the thread's metadata only.
    tenant_id: str | None = None
    # Whom the run acts as, whose message started it, and whom its spend is billed to,
    # as the run's metadata names them.
    acting_user_id: str | None = None
    sender_user_id: str | None = None
    billed_user_id: str | None = None
    slack_pr_request: Literal["option", "background", "unattributed_background"] | None = None

    @staticmethod
    def _text(values: Mapping[str, object] | None, key: str) -> str | None:
        value = (values or {}).get(key)
        return value if isinstance(value, str) and value else None

    @classmethod
    def of(
        cls,
        cfg: RunConfig,
        *,
        run_metadata: Mapping[str, object] | None = None,
        thread: Mapping[str, object] | None = None,
        thread_id: str | None = None,
    ) -> Self:
        """The run's auth from its config, its run metadata, and its thread's metadata."""
        slack_pr_request = None
        if cfg.source == "slack":
            if cfg.background_task_completion:
                slack_pr_request = (
                    "background" if cfg.background_requester_id else "unattributed_background"
                )
            elif cfg.slack_option_selection:
                slack_pr_request = "option"
        return cls(
            thread_id=thread_id or cfg.thread_id,
            person=RunPerson.of_config(cfg),
            started_by_id=cfg.started_by_id,
            owner=RunOwner.of(thread) if thread is not None else None,
            tenant_id=cls._text(thread, "tenant_id"),
            acting_user_id=cls._text(run_metadata, ACTING_USER_KEY),
            sender_user_id=cls._text(run_metadata, SENDER_USER_KEY),
            billed_user_id=cls._text(run_metadata, "billed_robin_user_id"),
            slack_pr_request=slack_pr_request,
        )

    @classmethod
    def from_config(
        cls, config: Mapping[str, object] | None = None, *, thread_id: str | None = None
    ) -> Self:
        """The auth of the run ``config`` configures, or of the running graph when None."""
        if config is None:
            config = RunConfig.runtime_config()
        run_metadata = config.get("metadata")
        return cls.of(
            RunConfig.from_config(config),
            run_metadata=run_metadata if isinstance(run_metadata, Mapping) else None,
            thread_id=thread_id,
        )

    @classmethod
    async def at_start(
        cls, cfg: RunConfig, *, run_metadata: Mapping[str, object], thread_id: str
    ) -> Self:
        """The run's auth as its token signs it, with the person's ``users.id`` and the
        thread's owner as the run starts.

        The person's id is the run config's, else the one their GitHub login resolves to;
        never one an email or a Slack id resolves to.
        """
        from openswe.users import User
        from openswe.utils.thread_reads import read_thread

        try:
            thread: JsonObject | None = thread_metadata(await read_thread(thread_id))
        except LookupError:
            logger.info("The run's thread is not indexed; signing no owner", exc_info=True)
            thread = None
        auth = cls.of(cfg, run_metadata=run_metadata, thread=thread, thread_id=thread_id)
        person = auth.person
        if person.user_id is None and person.github_linked and person.github_login:
            user = await User.for_login("github", person.github_login)
            if user is not None:
                person = person.model_copy(update={"user_id": str(user.id)})
        auth = auth.model_copy(update={"person": person})
        # How many runs the owner check by id can cover, which its comparisons alone can't say.
        logger.info(
            "Run auth signed",
            extra={
                "thread_id": thread_id,
                "owner_type": auth.owner.type if auth.owner is not None else None,
                "has_person_user_id": person.user_id is not None,
                "has_owner_user_id": auth.owner is not None and auth.owner.user_id is not None,
            },
        )
        return auth

    @staticmethod
    @contextmanager
    def bind(auth: RunAuth | None) -> Generator[None]:
        """Make ``auth``, as the run's token signed it, the one the rules compare with."""
        token = _signed.set(auth)
        try:
            yield
        finally:
            _signed.reset(token)

    @classmethod
    def current(cls, cfg: RunConfig) -> RunAuth | None:
        """The signed auth of the run ``cfg`` configures; None unless one is bound for the
        same thread and person."""
        return cls.of(cfg).signed()

    def signed(self) -> RunAuth | None:
        """The bound auth, when it was signed for this auth's thread and person."""
        signed = _signed.get()
        if signed is None:
            return None
        if signed.thread_id != self.thread_id or not signed.person.matches(self.person):
            logger.info(
                "Signed run auth is for another thread or person",
                extra={"thread_id": self.thread_id, "signed_thread_id": signed.thread_id},
            )
            return None
        return signed

    @property
    def sender_login(self) -> str | None:
        """The GitHub login of the person whose own message started the run, when the run
        acts for them; None for anyone else, such as the thread's owner."""
        person = self.person
        if not person.github_linked or not person.user_id or self.sender_user_id != person.user_id:
            return None
        return (person.github_login or "").strip() or None

    def compare_owner_rules(self, by_login: bool) -> None:
        """Log whether comparing the signed ids decides ownership as comparing logins does,
        which still decides it. A run signed without both ids compares nothing; ``at_start``
        logs which runs those are."""
        owner_id = self.owner.user_id if self.owner is not None else None
        if owner_id is None or self.person.user_id is None:
            return
        by_id = str(owner_id) == self.person.user_id
        extra = {
            "thread_id": self.thread_id,
            "owner_by_id": by_id,
            "owner_by_login": by_login,
            "owner_user_id": str(owner_id),
            "person_user_id": self.person.user_id,
        }
        if by_id == by_login:
            logger.info("Run owner check by id agrees with the check by login", extra=extra)
        else:
            logger.warning("Run owner check by id disagrees with the check by login", extra=extra)

    async def thread_scope(self) -> JsonObject:
        """The thread's metadata, read now, once its visibility and owner type are known."""
        # The run token's module imports this one, and the thread store imports that.
        from openswe.utils.thread_reads import read_thread

        if not self.thread_id:
            raise RuntimeError("Cannot resolve credential scope without a thread_id")
        metadata = thread_metadata(await read_thread(self.thread_id))
        visibility = metadata.get("visibility", "public")
        if visibility not in ("public", "private"):
            raise RuntimeError("Cannot resolve credentials for an unknown thread visibility")
        owner_type = metadata.get("owner_type")
        if owner_type not in (None, "user", "system"):
            raise RuntimeError("Cannot resolve credentials for an unknown thread owner type")
        if owner_type == "system" and visibility != "public":
            raise RuntimeError("System threads cannot use private credentials")
        return metadata

    def owns(self, metadata: Mapping[str, object]) -> bool:
        """Whether the run's person is the thread's saved owner."""
        owner = metadata.get("owner_login")
        subject = self.person.subject
        if not isinstance(owner, str) or subject is None:
            by_login = False
        elif self.person.github_linked:
            by_login = owner.strip().lower() == subject.lower()
        else:
            # A thread they made before linking GitHub reads as their login once they have.
            by_login = owner == subject or metadata.get("owner_user_id") == self.person.user_id
        if (signed := self.signed()) is not None:
            signed.compare_owner_rules(by_login)
        return by_login

    def private_owner(self, metadata: Mapping[str, object]) -> str | None:
        """The run's person when this is a private thread they own, else None."""
        if metadata.get("visibility", "public") == "public" or not self.owns(metadata):
            return None
        return self.person.subject

    def _required_private_owner(self, metadata: Mapping[str, object]) -> str:
        owner = metadata.get("owner_login")
        if not isinstance(owner, str) or not owner.strip():
            raise RuntimeError("Private thread has no credential owner")
        login = self.private_owner(metadata)
        if login is None:
            raise RuntimeError(
                "Personal credentials require the private thread owner to start the run"
            )
        return login

    async def private_credential_login(self) -> str | None:
        """Whose personal integrations the run may use: the private thread's owner, when
        they started it; None in a public thread, which runs as Robin's bot."""
        metadata = await self.thread_scope()
        if (
            metadata.get("merge_queue_watchdog") is True
            or metadata.get("visibility", "public") == "public"
        ):
            return None
        if not self.person.github_linked:
            if not self.owns(metadata):
                raise PermissionError("Personal credentials require the private thread owner")
            return self.person.subject
        return self._required_private_owner(metadata)

    @staticmethod
    async def is_public_listening_channel(metadata: Mapping[str, object]) -> bool:
        """Whether the thread is in a public Slack channel Robin listens to."""
        from openswe.routing.store import INTEGRATIONS

        slack = SourceContext.from_metadata(metadata).slack_thread
        return (
            metadata.get("visibility", "public") == "public"
            and slack is not None
            and bool(slack.channel_id)
            and await INTEGRATIONS.listens_to_channel(slack.channel_id)
        )

    async def pr_author_login(self, *, for_creation: bool = False) -> str | None:
        """Resolve whose GitHub authorization may open the pull request."""
        metadata = await self.thread_scope()
        if metadata.get("merge_queue_watchdog") is True:
            raise PermissionError("Validation watchdogs cannot author pull requests")
        if not self.person.github_linked:
            raise PermissionError("GitHub is not linked for this thread")
        if metadata.get("visibility", "public") == "private":
            return self._required_private_owner(metadata)
        context = SourceContext.from_metadata(metadata)
        slack = context.slack_thread
        shared_slack = for_creation and context.is_shared_slack(metadata.get("source"))
        if for_creation and isinstance(host_id := metadata.get("sandbox_host_thread_id"), str):
            from openswe.sandboxes.state import get_sandbox_metadata

            host = await get_sandbox_metadata(host_id)
            if SourceContext.from_metadata(host).is_shared_slack(host.get("source")):
                raise PermissionError(
                    "Open the pull request from the shared Slack conversation, not its worker"
                )
        request = self.slack_pr_request if for_creation else None
        if request == "unattributed_background" and (shared_slack or slack is not None):
            raise PRRequesterRequired(
                "PR creation requires an authenticated requester for this Slack work"
            )
        if (
            shared_slack
            or request in ("option", "background")
            or await self.is_public_listening_channel(metadata)
        ):
            login = (self.person.github_login or "").strip()
            if (
                not login
                or slack is None
                or not slack.channel_id
                or (for_creation and request != "background" and not self.person.user_id)
            ):
                raise PRRequesterRequired(
                    "PR creation requires an authenticated requester in Slack"
                )
            return login
        owner = metadata.get("owner_login")
        if (
            metadata.get("owner_type") == "system"
            or not isinstance(owner, str)
            or not owner.strip()
        ):
            if metadata.get("owner_type") == "user":
                raise RuntimeError("User-owned thread has no GitHub owner for PR creation")
            return None
        login = owner.strip()
        if metadata.get("owner_user_id") or login.startswith("user:"):
            from openswe.tasks.schemas import ThreadMetadata

            user = await ThreadMetadata.model_validate(metadata).owner_if_any()
            login = user.github_login if user is not None else ""
        if not login:
            raise RuntimeError("The thread's owner has no linked GitHub account to open the PR as")
        return login


_signed: ContextVar[RunAuth | None] = ContextVar("run_auth", default=None)
