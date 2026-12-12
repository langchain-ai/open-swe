"""People, and the provider identities they sign in with.

One ``users`` row is one person: a synthetic UUIDv7 that stays the same however
they reach Open SWE. Each ``user_identity`` row is one provider account — a
GitHub user or a Slack member — keyed by the provider's immutable
``external_id``, so a renamed GitHub login or a new Slack workspace changes a
column rather than a person's identity. Tables that need to name a person
reference ``users.id`` instead of a provider-specific handle.
"""

import logging
from collections.abc import Awaitable, Collection, Iterable, Mapping
from contextlib import aclosing
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Literal, Self
from uuid import UUID, uuid7

from sqlalchemy import (
    ColumnElement,
    ForeignKey,
    Select,
    Text,
    and_,
    bindparam,
    case,
    delete,
    func,
    literal_column,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column, relationship, selectinload

from openswe.database import postgres
from openswe.database.orm import NOW, Base
from openswe.input_messages import PersonIdentity, split_person_id
from openswe.trace_metadata import ATTRIBUTION_FIELD
from openswe.users.authorization import (
    AccountConflict,
    UnauthorizedUser,
    is_authorized_github_login,
)
from openswe.users.preferences import (
    InvalidPersonalListeningChannel,
    UserPreferences,
    UserPreferencesPatch,
)
from openswe.users.shared_reads import SharedUserReads
from openswe.utils import ttl_cache
from openswe.utils.json_types import JsonObject
from openswe.utils.search import FuzzySearch

if TYPE_CHECKING:
    from openswe.dashboard.langsmith_login import LangSmithAccount

logger = logging.getLogger(__name__)

Provider = Literal["github", "slack", "langsmith"]


class UserIdentity(Base):
    __tablename__ = "user_identity"

    provider: Mapped[Provider] = mapped_column(Text, primary_key=True)
    external_id: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), init=False)
    login: Mapped[str] = mapped_column(server_default="", default="")
    email: Mapped[str] = mapped_column(server_default="", default="")
    team_id: Mapped[str] = mapped_column(server_default="", default="")
    linked_at: Mapped[datetime | None] = mapped_column(server_default=NOW, init=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(server_default=NOW, init=False)

    @classmethod
    def login_in(cls, logins: Collection[str]) -> ColumnElement[bool]:
        """Whether the login is one of the lowercased ``logins``, as ``user_identity_login_idx`` answers."""
        return and_(cls.login != literal_column("''"), func.lower(cls.login).in_(logins))

    @classmethod
    def email_in(cls, emails: Collection[str]) -> ColumnElement[bool]:
        """Whether the email is one of the lowercased ``emails``, as ``user_identity_email_idx`` answers."""
        return and_(cls.email != literal_column("''"), func.lower(cls.email).in_(emails))


class User(Base):
    __tablename__ = "users"

    id: Mapped[UUID] = mapped_column(primary_key=True, default_factory=uuid7)
    display_name: Mapped[str] = mapped_column(server_default="", default="")
    avatar_url: Mapped[str] = mapped_column(server_default="", default="")
    is_admin: Mapped[bool] = mapped_column(default=False)
    preferences: Mapped[JsonObject] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb"), default_factory=dict
    )
    identities: Mapped[list[UserIdentity]] = relationship(
        default_factory=list,
        cascade="all, delete-orphan",
        order_by=lambda: (UserIdentity.provider, UserIdentity.external_id),
    )
    created_at: Mapped[datetime | None] = mapped_column(server_default=NOW, init=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(server_default=NOW, init=False)
    desktop_seen_at: Mapped[datetime | None] = mapped_column(default=None, init=False)

    def login_for(self, provider: Provider) -> str:
        """This person's handle on ``provider``, for display; never an identity key."""
        return self._identity_field(provider, "login") or self.display_name or str(self.id)[:8]

    def billing_trace_metadata(self) -> dict[str, str]:
        """Trace-only attribution to this Robin user."""
        metadata = {
            "user_id": str(self.id),
            "billing_bucket": "user",
            "billed_robin_user_id": str(self.id),
        }
        if self.email:
            metadata["billed_user_email"] = self.email
        if attribution := self.github_login:
            metadata[ATTRIBUTION_FIELD] = attribution
        return metadata

    @property
    def github_login(self) -> str:
        """The GitHub handle, or ``""`` — unlike :meth:`login_for`, never a stand-in."""
        return self._identity_field("github", "login")

    @property
    def github_id(self) -> int | None:
        """GitHub's numeric account id, which survives renames."""
        external_id = self._identity_field("github", "external_id")
        return int(external_id) if external_id.isdigit() else None

    @property
    def langsmith_user_id(self) -> str:
        """The LangSmith user id of the one LangSmith account linked, or ``""`` without
        exactly one."""
        ids = [item.external_id for item in self.identities if item.provider == "langsmith"]
        return ids[0] if len(ids) == 1 else ""

    @property
    def slack_user_id(self) -> str:
        return self._identity_field("slack", "external_id")

    @property
    def slack_team_id(self) -> str:
        return self._identity_field("slack", "team_id")

    @property
    def email(self) -> str:
        """The address to reach this person, work address first.

        Slack's wins because it is verified against the workspace, where the
        GitHub one may be a personal account that is not an org member — the
        distinction :func:`openswe.threads.access.resolve_run_email` turns on.
        """
        return (
            self._identity_field("slack", "email")
            or self._identity_field("github", "email")
            or next((identity.email for identity in self.identities if identity.email), "")
        )

    def _identity_field(
        self, provider: Provider, field: Literal["login", "email", "external_id", "team_id"]
    ) -> str:
        return next(
            (
                getattr(identity, field)
                for identity in self.identities
                if identity.provider == provider
            ),
            "",
        )

    @staticmethod
    def key_id(key: str) -> UUID | None:
        if not key.startswith("user:"):
            return None
        try:
            return UUID(key.removeprefix("user:"))
        except ValueError:
            logger.debug("Ignoring an invalid canonical user key")
            return None

    def used_desktop_within(self, window: timedelta) -> bool:
        return (
            self.desktop_seen_at is not None and self.desktop_seen_at > datetime.now(UTC) - window
        )

    @SharedUserReads.forgets
    async def note_desktop_use(self, *, session: AsyncSession | None = None) -> None:
        """Record that this person has the desktop app open, at most hourly."""
        async with postgres.session(session) as session:
            await session.execute(
                update(User)
                .where(
                    User.id == self.id,
                    or_(
                        User.desktop_seen_at.is_(None),
                        User.desktop_seen_at < func.clock_timestamp() - timedelta(hours=1),
                    ),
                )
                .values(desktop_seen_at=func.clock_timestamp())
            )

    @classmethod
    async def get(cls, user_id: UUID, *, session: AsyncSession | None = None) -> Self | None:
        if session is None:
            # A caller's own transaction may hold writes the shared reads haven't seen.
            return await SharedUserReads.read(
                ("id", user_id), lambda: cls._shared(cls._get(user_id))
            )
        return await cls._get(user_id, session=session)

    @classmethod
    async def _shared(cls, read: Awaitable[Self | None]) -> Self | None:
        """``read``'s person, also shared as what a lookup of their id or of any of their
        identities reads. Not by login: two people may have held one login."""
        read_at = SharedUserReads.version()
        user = await read
        if user is not None:
            SharedUserReads.seed(("id", user.id), user, read_at=read_at)
            for identity in user.identities:
                key = ("identity", identity.provider, identity.external_id)
                SharedUserReads.seed(key, user, read_at=read_at)
        return user

    @classmethod
    async def _get(cls, user_id: UUID, *, session: AsyncSession | None = None) -> Self | None:
        async with postgres.read_session(session) as session:
            return await cls._load(session, user_id)

    @classmethod
    async def for_ids(
        cls, user_ids: Collection[UUID], *, session: AsyncSession | None = None
    ) -> dict[UUID, Self]:
        """The people with these ids, identities loaded; ids with no row are left out."""
        if not user_ids:
            return {}
        async with postgres.session(session) as session:
            users = await session.scalars(
                cls._with_identities(select(cls)).where(cls.id.in_(user_ids))
            )
            return {user.id: user for user in users}

    @classmethod
    async def for_session(
        cls, user_id: UUID | None, github_login: str, *, session: AsyncSession | None = None
    ) -> Self | None:
        """The person a dashboard session belongs to.

        The session's ``user_id`` wins while that row still holds any GitHub
        identity, so a renamed login never falls through to whoever took the old
        handle; only a row whose GitHub identity moved away falls back to the login.
        """
        if user_id is not None:
            user = await cls.get(user_id, session=session)
            if user is not None and any(i.provider == "github" for i in user.identities):
                return user
        return await cls.for_login("github", github_login, session=session)

    @classmethod
    async def for_email(cls, email: str) -> Self | None:
        """The person one of whose identities carries ``email``; most recently seen wins."""
        async with postgres.session() as session:
            return await session.scalar(
                cls._with_identities(select(cls))
                .join(cls.identities)
                .where(
                    UserIdentity.provider != "langsmith",
                    UserIdentity.email_in([email.strip().lower()]),
                )
                .order_by(UserIdentity.last_seen_at.desc())
                .limit(1)
            )

    async def requires_github_link(self) -> bool:
        """Require proof of GitHub when a LangSmith email matches an existing person."""
        email = self._identity_field("langsmith", "email").strip().lower()
        if self.github_login or not email:
            return False
        github_people = select(UserIdentity.user_id).where(UserIdentity.provider == "github")
        async with postgres.session() as session:
            return bool(
                await session.scalar(
                    select(UserIdentity.user_id)
                    .where(
                        UserIdentity.user_id != self.id,
                        UserIdentity.user_id.in_(github_people),
                        UserIdentity.provider != "langsmith",
                        UserIdentity.email_in([email]),
                    )
                    .limit(1)
                )
            )

    @classmethod
    async def for_person(cls, person: PersonIdentity) -> Self | None:
        """The person an ingress named, or ``None``.

        Every ingress — Slack events and clicks, GitHub webhooks, run dispatch —
        names people as ``PersonIdentity`` records. Resolution never creates one:
        people come into being when they sign in, so an unknown identity resolves
        to ``None`` and the caller decides what that means.
        """
        if person["id"].startswith("user:"):
            user_id = cls.key_id(person["id"])
            return await cls.get(user_id) if user_id is not None else None
        platform, external_id = split_person_id(person)
        if platform == "slack" and external_id:
            return await cls.for_identity("slack", external_id)
        if platform == "github" and external_id:
            return await cls._for_github_person(external_id, person)
        login = person.get("github_login", "")
        if login:
            return await cls.for_login("github", login)
        email = person.get("email", "")
        return await cls.for_email(email) if email else None

    @classmethod
    async def _for_github_person(cls, external_id: str, person: PersonIdentity) -> Self | None:
        if external_id.isdigit():
            user = await cls.for_identity("github", external_id)
            if user is not None:
                return user
        login = person.get("github_login") or (external_id if not external_id.isdigit() else "")
        return await cls.for_login("github", login) if login else None

    @classmethod
    async def canonical_person(cls, person: PersonIdentity) -> PersonIdentity:
        """``person`` re-keyed on the ``users`` row behind it, unchanged when unknown.

        One person reaching Open SWE from Slack and from the dashboard is one
        entity the model can match across surfaces, instead of two whose
        relationship it has to infer. Provider handles stay on the record.

        Best effort by design: this sits on the path that starts every run, and
        a nicer identity key is never worth refusing to start one, so a database
        that cannot answer leaves the surface's own key in place.
        """
        try:
            user = await cls.for_person(person)
        except Exception:
            logger.warning(
                "Could not resolve a person; keeping their surface identity",
                extra={"person_key": person["id"]},
                exc_info=True,
            )
            return person
        return person if user is None else user.as_person(person)

    def as_person(self, person: PersonIdentity) -> PersonIdentity:
        """``person`` keyed on this row; only the identity key changes.

        What the agent is told about a person is built from this row by the run,
        so an ingress only needs the key that ties its surface to it.
        """
        return {**person, "id": f"user:{self.id}"}

    @classmethod
    async def login_for_slack(cls, slack_user_id: str | None) -> str | None:
        """GitHub login of the person behind a Slack member id, if they are known."""
        if not slack_user_id or not slack_user_id.strip():
            return None
        user = await cls.for_identity("slack", slack_user_id.strip())
        return (user.github_login or None) if user is not None else None

    @classmethod
    async def login_for_email(cls, email: str | None) -> str | None:
        """GitHub login of the person reachable at ``email``, if they are known."""
        if not email or not email.strip():
            return None
        user = await cls.for_email(email)
        return (user.github_login or None) if user is not None else None

    @classmethod
    async def email_for_login(cls, login: str | None) -> str | None:
        if not login or not login.strip():
            return None
        user = await cls.for_login("github", login.strip())
        return (user.email or None) if user is not None else None

    async def can_read_repository(self, repository: str) -> bool:
        """Whether this person can read ``repository`` (``owner/repo``) on GitHub.

        A yes is trusted as long as ``accessible_repo_full_names`` trusts its
        listing, so access lost on GitHub shows within that window and callers
        that check on every keystroke spend no rate limit; a no is never kept, so
        access granted there shows at once. An expired sign-in raises.
        """
        from openswe.github.repos import ACCESS_FRESH_MS

        if not self.github_login:
            return False
        key = f"github-repository-read:{self.id}:{repository.lower()}"
        hit, cached_value = ttl_cache.get_cached(key)
        if hit:
            return bool(cached_value)
        remaining = await self._cached_repo_remaining_seconds(repository)
        if remaining is not None:
            ttl_cache.set_cached(key, True, remaining)
            return True
        readable = await ttl_cache.cached(
            key,
            ACCESS_FRESH_MS / 1000,
            lambda: self.can_read_repository_now(repository),
            serve_stale=False,
        )
        if not readable:
            ttl_cache.invalidate(key)
        return readable

    async def _cached_repo_remaining_seconds(self, repository: str) -> float | None:
        from openswe.github import repo_cache
        from openswe.github.repos import ACCESS_FRESH_MS

        if not self.github_login or ACCESS_FRESH_MS <= 0:
            return None
        cached = await repo_cache.read_cached_repos(self.github_login)
        if cached is None or cached[1] >= ACCESS_FRESH_MS:
            return None
        repositories = cached[0].get("repositories")
        if not isinstance(repositories, list):
            return None
        target = repository.lower()
        if any(
            isinstance(entry, dict)
            and isinstance(entry.get("full_name"), str)
            and entry["full_name"].lower() == target
            for entry in repositories
        ):
            return (ACCESS_FRESH_MS - cached[1]) / 1000
        return None

    async def can_read_repository_now(self, repository: str) -> bool:
        """Check repository access with GitHub rather than trusting a cached grant."""
        from fastapi import HTTPException

        from openswe.dashboard.repo_access import require_repo_access_for_user

        if not self.github_login:
            return False
        try:
            await require_repo_access_for_user(self.github_login, repository)
        except HTTPException as exc:
            if exc.status_code in {403, 404}:
                return False
            raise
        return True

    async def default_repo(self) -> dict[str, str] | None:
        """This person's global repository default."""
        from openswe.users.records import UserRecords
        from openswe.users.repository_defaults import RepositoryDefaults

        if not self.github_login:
            return None
        profile = await UserRecords("profile").get(self.github_login) or {}
        return RepositoryDefaults.model_validate(profile).repo_config()

    @property
    def typed_preferences(self) -> UserPreferences:
        return UserPreferences.model_validate(self.preferences)

    @classmethod
    async def preferences_for_login(cls, login: str) -> UserPreferences:
        user = await cls.for_login("github", login) if login else None
        return user.typed_preferences if user is not None else UserPreferences()

    @classmethod
    async def concierge_mode_for_slack(cls, slack_user_id: str) -> bool:
        """Whether the person behind this Slack member keeps their bot DM as one conversation."""
        if not slack_user_id:
            return False
        user = await cls.for_identity("slack", slack_user_id)
        return user is not None and user.typed_preferences.concierge_mode

    @classmethod
    async def personally_listens_in(cls, slack_user_id: str, channel_id: str) -> bool:
        if not slack_user_id or not channel_id:
            return False
        user = await cls.for_identity("slack", slack_user_id)
        return (
            user is not None
            and user.slack_user_id == slack_user_id
            and user.typed_preferences.personal_listening_channel_id == channel_id
        )

    @classmethod
    async def update_preferences(
        cls, login: str, patch: UserPreferencesPatch
    ) -> UserPreferences | None:
        """Merge ``patch`` into the preferences of ``login``; ``None`` when nobody has that login."""
        return await cls._merge_preferences(login, patch, keep_existing=False)

    @classmethod
    async def _merge_preferences(
        cls, login: str, patch: UserPreferencesPatch, *, keep_existing: bool
    ) -> UserPreferences | None:
        user = await cls.for_login("github", login) if login else None
        if user is None:
            return None
        changes = patch.model_dump(exclude_none=True)
        if not changes:
            return user.typed_preferences
        return await user.merge_preferences(patch, keep_existing=keep_existing)

    @SharedUserReads.forgets
    async def merge_preferences(
        self,
        patch: UserPreferencesPatch,
        *,
        keep_existing: bool = False,
        session: AsyncSession | None = None,
    ) -> UserPreferences:
        """Persist a typed patch without replacing unrelated saved preferences."""
        from openswe.audit_logs.context import current_audit_log
        from openswe.ui_invalidations.topics import Topic

        if channel_id := patch.personal_listening_channel_id:
            await self.validate_personal_listening_channel(channel_id)
        changes = patch.model_dump(exclude_none=True)
        if not changes:
            return self.typed_preferences
        incoming = bindparam("preferences_patch", changes, type_=JSONB)
        merged = (
            incoming.op("||")(User.preferences)
            if keep_existing
            else User.preferences.op("||")(incoming)
        )
        entry = current_audit_log.get()
        async with postgres.session(session) as session:
            before = (
                await session.scalar(
                    select(User.preferences).where(User.id == self.id).with_for_update()
                )
                if entry is not None
                else None
            )
            stored = await session.scalar(
                update(User)
                .where(User.id == self.id)
                .values(preferences=merged)
                .returning(User.preferences)
            )
            if entry is not None:
                await postgres.AfterCommit.defer(
                    session,
                    partial(entry.record_personal_flags, self.id, before or {}, stored or {}),
                )
            if "default_thread_model" in changes or "default_thread_effort" in changes:
                await Topic.PROFILE.invalidate(session, key=str(self.id))
        return UserPreferences.model_validate(stored or {})

    async def validate_personal_listening_channel(self, channel_id: str) -> None:
        from openswe.slack.channels import SlackChannel
        from openswe.slack.http import SLACK_REQUEST_ERRORS

        if not self.slack_user_id:
            raise InvalidPersonalListeningChannel(
                "Connect Slack before choosing a listening channel"
            )
        try:
            async with aclosing(
                SlackChannel.personal_listening_channels(self.slack_user_id)
            ) as channels:
                async for channel in channels:
                    if channel.id == channel_id:
                        return
        except SLACK_REQUEST_ERRORS as exc:
            raise InvalidPersonalListeningChannel(
                "Couldn't verify the channel with Slack. Try again."
            ) from exc
        raise InvalidPersonalListeningChannel(
            "Choose an internal Slack channel you created and that you and Robin have both joined"
        )

    @classmethod
    async def known_logins(cls, logins: Iterable[str]) -> frozenset[str]:
        """Lowercased GitHub logins among ``logins`` that belong to a person."""
        wanted = {login.strip().lower() for login in logins if login and login.strip()}
        if not wanted:
            return frozenset()
        async with postgres.session() as session:
            rows = await session.scalars(
                select(func.lower(UserIdentity.login)).where(
                    UserIdentity.provider == "github",
                    UserIdentity.login_in(wanted),
                )
            )
            return frozenset(rows.all())

    @classmethod
    async def page(cls, *, offset: int, limit: int, search: str = "") -> tuple[list[Self], int]:
        """One page of people with sign-in identities, oldest first, with the total count."""
        query = select(cls).where(cls.identities.any())
        if search := search.strip():
            fuzzy = FuzzySearch(search)
            query = query.where(
                or_(
                    fuzzy.condition(cls.display_name),
                    cls.identities.any(
                        or_(
                            fuzzy.condition(UserIdentity.login),
                            fuzzy.condition(UserIdentity.email),
                            (UserIdentity.provider == "slack")
                            & fuzzy.condition(UserIdentity.external_id),
                        )
                    ),
                )
            )
        async with postgres.session() as session:
            total = await session.scalar(select(func.count()).select_from(query.subquery())) or 0
            rows = await session.scalars(
                cls._with_identities(query)
                .order_by(cls.created_at, cls.id)
                .offset(offset)
                .limit(limit)
            )
            return list(rows.all()), total

    @classmethod
    async def on_github(cls, *, search: str = "", limit: int = 20) -> list[Self]:
        """People with a GitHub login whose name or login matches ``search``, closest first."""
        github = (UserIdentity.provider == "github") & (UserIdentity.login != "")
        query = select(cls).where(cls.identities.any(github))
        ranking: list[ColumnElement[int]] = []
        if search := search.strip():
            fuzzy = FuzzySearch(search)
            query = query.where(
                or_(
                    fuzzy.condition(cls.display_name),
                    cls.identities.any(github & fuzzy.condition(UserIdentity.login)),
                )
            )
            starts = or_(
                cls.display_name.istartswith(search, autoescape=True),
                cls.display_name.icontains(f" {search}", autoescape=True),
                cls.identities.any(
                    github & UserIdentity.login.istartswith(search, autoescape=True)
                ),
            )
            contains = or_(
                cls.display_name.icontains(search, autoescape=True),
                cls.identities.any(github & UserIdentity.login.icontains(search, autoescape=True)),
            )
            ranking.append(case((starts, 0), (contains, 1), else_=2))
        named = func.lower(func.nullif(cls.display_name, ""))
        async with postgres.session() as session:
            rows = await session.scalars(
                cls._with_identities(query)
                .order_by(*ranking, named.asc().nulls_last(), cls.id)
                .limit(limit)
            )
            return list(rows.all())

    @classmethod
    async def for_identity(
        cls, provider: Provider, external_id: str, *, session: AsyncSession | None = None
    ) -> Self | None:
        """The person owning that provider account, or ``None``."""
        if session is None:
            return await SharedUserReads.read(
                ("identity", provider, external_id),
                lambda: cls._shared(cls._for_identity(provider, external_id)),
            )
        return await cls._for_identity(provider, external_id, session=session)

    @classmethod
    async def _for_identity(
        cls, provider: Provider, external_id: str, *, session: AsyncSession | None = None
    ) -> Self | None:
        async with postgres.read_session(session) as session:
            return await session.scalar(
                cls._with_identities(select(cls))
                .join(cls.identities)
                .where(
                    UserIdentity.provider == provider,
                    UserIdentity.external_id == external_id,
                )
            )

    @classmethod
    async def for_identities(
        cls, provider: Provider, external_ids: Iterable[str]
    ) -> dict[str, Self]:
        """The people owning those provider accounts, keyed by account id; unknown ids are absent."""
        wanted = {external_id for external_id in external_ids if external_id}
        if not wanted:
            return {}
        async with postgres.session() as session:
            rows = await session.execute(
                select(cls, UserIdentity.external_id)
                .join(cls.identities)
                .where(UserIdentity.provider == provider, UserIdentity.external_id.in_(wanted))
                .options(selectinload(cls.identities))
            )
            return {external_id: user for user, external_id in rows.tuples()}

    @classmethod
    async def for_github_logins(
        cls, logins: Collection[str], *, session: AsyncSession | None = None
    ) -> dict[str, Self]:
        """The people behind GitHub ``logins``, keyed by the lowercased login asked for."""
        wanted = {login.lower() for login in logins}
        if not wanted:
            return {}
        async with postgres.session(session) as session:
            rows = await session.execute(
                select(cls, func.lower(UserIdentity.login))
                .join(cls.identities)
                .where(
                    UserIdentity.provider == "github",
                    UserIdentity.login_in(wanted),
                )
                .order_by(UserIdentity.last_seen_at)
            )
            return {login: user for user, login in rows.tuples()}

    @classmethod
    async def for_handle(cls, handle: str) -> Self | None:
        """The person someone named by GitHub login or email address, as when sharing."""
        handle = handle.strip().removeprefix("@")
        if not handle:
            return None
        if "@" in handle:
            return await cls.for_email(handle)
        return await cls.for_login("github", handle)

    @classmethod
    async def automation_creator(cls, record: Mapping[str, object]) -> Self | None:
        """Who created an automation: by stable user id, or by login for rows saved before it."""
        if user_id := record.get("created_by_user_id"):
            try:
                return await cls.get(UUID(str(user_id)))
            except ValueError:
                return None
        login = record.get("created_by")
        if not isinstance(login, str) or not login.strip():
            return None
        return await cls.for_login("github", login.strip())

    @classmethod
    async def for_login(
        cls, provider: Provider, login: str, *, session: AsyncSession | None = None
    ) -> Self | None:
        """The person behind a mutable handle; the most recently seen one wins."""
        if login.startswith("user:"):
            user_id = cls.key_id(login)
            return await cls.get(user_id, session=session) if user_id is not None else None
        if session is None:
            return await SharedUserReads.read(
                ("login", provider, login.lower()),
                lambda: cls._shared(cls._for_login(provider, login)),
            )
        return await cls._for_login(provider, login, session=session)

    @classmethod
    async def _for_login(
        cls, provider: Provider, login: str, *, session: AsyncSession | None = None
    ) -> Self | None:
        async with postgres.read_session(session) as session:
            return await session.scalar(
                cls._with_identities(select(cls))
                .join(cls.identities)
                .where(
                    UserIdentity.provider == provider,
                    UserIdentity.login_in([login.lower()]),
                )
                .order_by(UserIdentity.last_seen_at.desc())
                .limit(1)
            )

    @classmethod
    @SharedUserReads.forgets
    async def sign_in(
        cls,
        provider: Provider,
        external_id: str,
        *,
        login: str = "",
        email: str = "",
        team_id: str = "",
        display_name: str = "",
        avatar_url: str = "",
        admin: bool | None = None,
        authorization: LangSmithAccount | None = None,
    ) -> Self:
        """Get or create the person behind a provider account, in one transaction.

        Known values win; empty ones leave what is stored alone. ``admin`` is
        written only when given, so callers without an opinion leave it be.
        Creating a person requires an authorized GitHub login and raises
        :class:`UnauthorizedUser` otherwise; an existing one is only updated.
        """
        async with postgres.session() as session:
            user_id = await cls._claim(
                session,
                provider,
                external_id,
                login=login,
                email=email,
                team_id=team_id,
                authorization=authorization,
            )
            await session.execute(
                update(cls)
                .where(cls.id == user_id)
                .values(
                    last_seen_at=func.clock_timestamp(),
                    **_known(display_name=display_name, avatar_url=avatar_url),
                    **({} if admin is None else {"is_admin": admin}),
                )
            )
            await session.flush()
            stored = await cls._load(session, user_id)
        if stored is None:
            raise RuntimeError(f"user {user_id} vanished during sign in")
        return stored

    @SharedUserReads.forgets
    async def link(
        self,
        provider: Provider,
        external_id: str,
        *,
        login: str = "",
        email: str = "",
        team_id: str = "",
    ) -> Self:
        """Attach a provider account without moving another person's Slack identity."""
        if provider == "langsmith" or (
            provider == "github" and any(i.provider == "langsmith" for i in self.identities)
        ):
            raise UnauthorizedUser("LangSmith accounts link GitHub only by proving it")
        cls = type(self)
        async with postgres.session() as session:
            upsert = insert(UserIdentity).values(
                user_id=self.id,
                provider=provider,
                external_id=external_id,
                login=login,
                email=email,
                team_id=team_id,
            )
            result = await session.execute(
                upsert.on_conflict_do_update(
                    index_elements=[UserIdentity.provider, UserIdentity.external_id],
                    set_={
                        "user_id": upsert.excluded.user_id,
                        "last_seen_at": func.clock_timestamp(),
                        **_known(login=login, email=email, team_id=team_id),
                    },
                    where=UserIdentity.user_id == self.id if provider == "slack" else None,
                ).returning(UserIdentity.user_id)
            )
            if result.scalar_one_or_none() is None:
                raise AccountConflict(
                    "This Slack account is already linked to another Robin account"
                )
            await session.flush()
            stored = await cls._load(session, self.id)
        if stored is None:
            raise RuntimeError(f"user {self.id} vanished during link")
        return stored

    @SharedUserReads.forgets
    async def join_github(
        self,
        external_id: str,
        *,
        login: str,
        email: str,
        recovery_slack_id: str | None = None,
    ) -> Self:
        """Join this LangSmith person and a GitHub account they proved, returning who holds both.

        A GitHub account someone already used keeps its person, so their threads and
        settings carry over: this person's LangSmith and other identities, and its
        LangSmith login grant, move there. Otherwise the account joins this person.
        """
        from openswe.dashboard.oauth_credentials import OAuthCredential

        if not any(i.provider == "langsmith" for i in self.identities):
            raise UnauthorizedUser("Only LangSmith accounts link a GitHub account")
        cls = type(self)
        async with postgres.session() as session:
            owner = await session.scalar(
                select(UserIdentity.user_id)
                .where(UserIdentity.provider == "github", UserIdentity.external_id == external_id)
                .with_for_update()
            )
            target = owner or self.id
            await session.execute(
                select(cls.id)
                .where(cls.id.in_({self.id, target}))
                .order_by(cls.id)
                .with_for_update()
            )
            if not await session.scalar(
                select(UserIdentity.user_id).where(
                    UserIdentity.user_id == self.id, UserIdentity.provider == "langsmith"
                )
            ):
                raise AccountConflict("Your account changed — sign in again before linking GitHub")
            if recovery_slack_id is not None:
                slack_owner = await session.scalar(
                    select(UserIdentity.user_id)
                    .where(
                        UserIdentity.provider == "slack",
                        UserIdentity.external_id == recovery_slack_id,
                    )
                    .with_for_update()
                )
                if owner is None or slack_owner != owner:
                    raise AccountConflict(
                        "This is not the GitHub account connected to your Slack. "
                        "Try again with the GitHub account you previously used with Robin."
                    )
            if target != self.id:
                if await session.scalar(
                    select(UserIdentity.user_id).where(
                        UserIdentity.user_id == target, UserIdentity.provider == "langsmith"
                    )
                ):
                    raise AccountConflict(
                        "This GitHub account is already linked to another LangSmith account. "
                        "Sign in with that LangSmith account to keep using your existing Robin account."
                    )
                await session.execute(
                    update(UserIdentity)
                    .where(UserIdentity.user_id == self.id, UserIdentity.provider != "github")
                    .values(user_id=target)
                )
                await session.execute(
                    delete(OAuthCredential).where(
                        OAuthCredential.user_id == target,
                        OAuthCredential.provider == "langsmith_login",
                    )
                )
                await session.execute(
                    update(OAuthCredential)
                    .where(
                        OAuthCredential.user_id == self.id,
                        OAuthCredential.provider == "langsmith_login",
                    )
                    .values(user_id=target)
                )
                logger.info(
                    "Moved a LangSmith sign-in to the person owning its GitHub account",
                    extra={"from_user_id": str(self.id), "user_id": str(target)},
                )
            await session.execute(
                delete(UserIdentity).where(
                    UserIdentity.user_id == target,
                    UserIdentity.provider == "github",
                    UserIdentity.external_id != external_id,
                )
            )
            upsert = insert(UserIdentity).values(
                user_id=target, provider="github", external_id=external_id, login=login, email=email
            )
            await session.execute(
                upsert.on_conflict_do_update(
                    index_elements=[UserIdentity.provider, UserIdentity.external_id],
                    set_={
                        "last_seen_at": func.clock_timestamp(),
                        **_known(login=login, email=email),
                    },
                )
            )
            await session.flush()
            stored = await cls._load(session, target)
        if stored is None:
            raise RuntimeError(f"user {target} vanished while linking GitHub")
        return stored

    @property
    def session_login(self) -> str:
        """The ``sub`` of this person's LangSmith session: their GitHub login once linked."""
        return self.github_login or f"user:{self.id}"

    @SharedUserReads.forgets
    async def rename(self, display_name: str) -> None:
        """Replace a person's display name, for the one backfill that knows better."""
        cls = type(self)
        async with postgres.session() as session:
            await session.execute(
                update(cls).where(cls.id == self.id).values(display_name=display_name.strip())
            )
            await session.flush()

    @classmethod
    async def sync_admins(cls, admins: Collection[str]) -> int:
        """Make ``is_admin`` match ``admins``: GitHub logins or identity emails.

        Returns how many rows changed.
        """
        wanted = [entry.strip().lower() for entry in admins if entry.strip()]
        listed = select(UserIdentity.user_id).where(
            or_(
                (UserIdentity.provider == "github") & UserIdentity.login_in(wanted),
                (UserIdentity.provider != "langsmith") & UserIdentity.email_in(wanted),
            )
        )
        async with postgres.session() as session:
            changed = await session.scalars(
                update(cls)
                .where(cls.is_admin != cls.id.in_(listed))
                .values(is_admin=cls.id.in_(listed))
                .returning(cls.id)
            )
            count = len(changed.all())
        logger.info("Synced admins from configuration", extra={"changed_users": count})
        return count

    @classmethod
    @SharedUserReads.forgets
    async def _claim(
        cls,
        session: AsyncSession,
        provider: Provider,
        external_id: str,
        *,
        login: str,
        email: str,
        team_id: str,
        authorization: LangSmithAccount | None = None,
    ) -> UUID:
        """The id of the person owning this identity, creating them when new.

        The identity's unique key is the only serialization point, so a new
        person is inserted speculatively first — the foreign key needs the row —
        and rolled back when the identity upsert reports that a concurrent first
        sign in already claimed it.
        """
        if provider == "langsmith":
            if authorization is None or authorization.sub != external_id:
                raise UnauthorizedUser("LangSmith sign in requires an authorized account")
            from openswe.dashboard.langsmith_login import LangSmithLogin

            authorization.require_allowed_org(await LangSmithLogin().allowed_org())
        owner = await session.scalar(
            select(UserIdentity.user_id).where(
                UserIdentity.provider == provider,
                UserIdentity.external_id == external_id,
            )
        )
        speculative = uuid7() if owner is None else None
        if speculative is not None:
            if provider != "langsmith":
                await _authorize(provider, login)
            await session.execute(insert(cls).values(id=speculative))
        upsert = insert(UserIdentity).values(
            user_id=owner or speculative,
            provider=provider,
            external_id=external_id,
            login=login,
            email=email,
            team_id=team_id,
        )
        claimed = await session.scalar(
            upsert.on_conflict_do_update(
                index_elements=[UserIdentity.provider, UserIdentity.external_id],
                set_={
                    "last_seen_at": func.clock_timestamp(),
                    **_known(login=login, email=email, team_id=team_id),
                },
            ).returning(UserIdentity.user_id)
        )
        if claimed is None:
            raise RuntimeError(f"identity {provider}:{external_id} vanished during sign in")
        if speculative is not None and claimed != speculative:
            await session.execute(delete(cls).where(cls.id == speculative))
            logger.info(
                "Concurrent first sign in resolved to an existing user",
                extra={"user_provider": provider, "user_id": str(claimed)},
            )
        return claimed

    @classmethod
    async def _load(cls, session: AsyncSession, user_id: UUID) -> Self | None:
        return await session.scalar(
            cls._with_identities(select(cls))
            .where(cls.id == user_id)
            .execution_options(populate_existing=True)
        )

    @classmethod
    def _with_identities(cls, statement: Select[Self]) -> Select[Self]:
        return statement.options(selectinload(cls.identities))


def _known(**values: str) -> dict[str, str]:
    """Only the values a caller actually knows, so empty ones never clobber."""
    return {name: value for name, value in values.items() if value}


async def _authorize(provider: Provider, login: str) -> None:
    """Refuse to create a person who may not use Open SWE.

    GitHub membership is the only proof of authorization, so a Slack account
    reaches a user record by ``link``-ing to one, never by creating its own.
    """
    if provider != "github":
        raise UnauthorizedUser(f"a {provider} account cannot establish a new user")
    if not await is_authorized_github_login(login):
        logger.warning(
            "Refused to create a user for an unauthorized GitHub login",
            extra={"github_login": login},
        )
        raise UnauthorizedUser(f"{login or '(no login)'} is not authorized to use Robin")
