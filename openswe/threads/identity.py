"""Provider-independent identity carried by a person's thread operations."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Self
from uuid import UUID

from openswe.dashboard.options import available_requested_models
from openswe.input_messages import PersonIdentity
from openswe.users import User
from openswe.utils.thread_participants import PARTICIPANT_LOGINS_KEY, participant_search_filters

if TYPE_CHECKING:
    from openswe.dashboard.settings import Settings


@dataclass(frozen=True)
class ThreadIdentity:
    subject: str

    @classmethod
    def of_sender(cls, sender_id: str) -> Self | None:
        """The person a message's recorded sender (:attr:`sender_id`) names; ``None`` for a
        sender that is no person, such as ``system:…``."""
        if sender_id.startswith("user:"):
            return cls(sender_id)
        if sender_id.startswith("github:") and (login := sender_id.removeprefix("github:")):
            return cls(login)
        return None

    @property
    def user_id(self) -> UUID | None:
        if not self.subject.startswith("user:"):
            return None
        return UUID(self.subject.removeprefix("user:"))

    @property
    def github_login(self) -> str | None:
        return None if self.user_id is not None else self.subject

    @property
    def sender_id(self) -> str:
        return self.subject if self.user_id is not None else f"github:{self.subject}"

    @property
    def person(self) -> PersonIdentity:
        person: PersonIdentity = {"id": self.sender_id}
        if self.github_login:
            person["github_login"] = self.github_login
        return person

    def is_admin(self, email: str | None = None) -> bool:
        from openswe.dashboard.admin import is_admin

        return self.github_login is not None and is_admin(email, login=self.subject)

    async def authorize(self) -> None:
        from fastapi import HTTPException

        from openswe.dashboard.langsmith_login import LangSmithLogin

        user = await self.user()
        if user is None:
            raise HTTPException(401, "Sign in with LangSmith to use Robin")
        await LangSmithLogin().authorize_member(user)

    async def user(self) -> User | None:
        if self.user_id is not None:
            return await User.get(self.user_id)
        return await User.for_login("github", self.subject)

    async def participant_search_filters(self, email: str | None = None) -> list[dict[str, Any]]:
        """Metadata filters matching threads this person has participated in, including as
        the ``user:<id>`` that named them before they linked their GitHub login."""
        filters = participant_search_filters(self.subject, email)
        if self.user_id is None and (user := await self.user()) is not None:
            filters.append({PARTICIPANT_LOGINS_KEY: {f"user:{user.id}": True}})
        return filters

    async def personal_model_choice(self, settings: Settings) -> tuple[str | None, str | None]:
        if settings.get("model_selection_enabled") is not True:
            return None, None
        user = await self.user()
        if not user:
            return None, None
        preferences = user.typed_preferences
        preferred = preferences.default_thread_model
        option = available_requested_models(fable_enabled=settings.fable_enabled).get(preferred)
        if option and option.get("can_be_personal_default", option.get("can_be_default", True)):
            effort = preferences.default_thread_effort
            return preferred, effort if effort in option["efforts"] else option["default_effort"]
        return None, None
