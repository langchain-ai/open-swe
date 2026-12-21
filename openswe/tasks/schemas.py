import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, JsonValue, TypeAdapter
from runtime_api.sandbox_setup import GitIdentity

from openswe.invocation import resolve_invocation_id
from openswe.source_context import SourceContext
from openswe.threads.identity import ThreadIdentity
from openswe.trace_metadata import RunOrigin
from openswe.users import User
from openswe.utils.background_task_state import RUNNING_MONITORS_KEY, RunningWorkKey

logger = logging.getLogger(__name__)

_JSON_OBJECT = TypeAdapter(dict[str, JsonValue])
USER_REQUESTED_WORKER_KEY = "user_requested_worker"
WORKER_INHERITS_AUTO_KEY = "worker_inherits_auto"
WORKER_AUTO_OVERRIDDEN_KEY = "worker_auto_overridden"


async def user_for_login(login: str) -> User | None:
    identity_key = ThreadIdentity(login)
    if identity_key.user_id is not None:
        return await identity_key.user()
    user = await User.for_login("github", login)
    if user is None:
        return None
    identity = next((item for item in user.identities if item.provider == "github"), None)
    return await User.for_identity("github", identity.external_id) if identity is not None else None


class ThreadMetadata(BaseModel):
    model_config = ConfigDict(extra="allow")
    __pydantic_extra__: dict[str, JsonValue] = Field(init=False)

    owner_type: Literal["user", "system"] | None = None
    owner_user_id: UUID | None = None
    owner_login: str | None = None
    task_id: UUID | None = None
    sandbox_host_thread_id: str | None = None
    sandbox_id: str | None = None
    # "mda": Managed Deep Agents owns the sandbox; "external": caller-supplied LangSmith sandbox.
    sandbox_owner: Literal["mda", "external"] | None = None
    sandbox_work_dir: str | None = None
    sandbox_base_proxy_config: dict[str, JsonValue] | None = None
    visibility: Literal["public", "private"] = "public"
    admin_thread: bool = False
    github_token_repositories: list[str] | None = None
    running_background_tasks: list[str] = Field(default_factory=list)
    background_task_requesters: dict[str, UUID] = Field(default_factory=dict)
    monitor_requesters: dict[str, UUID] = Field(default_factory=dict)
    source: str = "dashboard"
    title: str | None = None
    repo_owner: str | None = None
    repo_name: str | None = None
    repo: dict[str, JsonValue] | None = None
    repo_explicitly_none: bool = False
    model_selection: Literal["auto", "explicit"] | None = None
    model: str | None = None
    effort: str | None = None

    def json_metadata(self) -> dict[str, JsonValue]:
        return _JSON_OBJECT.validate_python(self.model_dump(mode="json", exclude_unset=True))

    async def mda_sandbox_deleted(self) -> bool:
        """Whether LangSmith confirms deleted the sandbox of MDA's the thread is bound to; not
        when it is bound to none of MDA's, or LangSmith cannot tell."""
        if self.sandbox_owner != "mda" or self.sandbox_id is None:
            return False
        from openswe.sandboxes.providers.langsmith import sandbox_exists

        try:
            return not await sandbox_exists(self.sandbox_id)
        except Exception:
            logger.warning(
                "Could not tell whether a thread's sandbox still exists",
                extra={"sandbox_id": self.sandbox_id},
                exc_info=True,
            )
            return False

    @classmethod
    async def for_new_thread(cls, metadata: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
        values = dict(metadata)
        if values.get("owner_type") == "user" and not values.get("owner_user_id"):
            login = values.get("owner_login")
            if isinstance(login, str) and login:
                try:
                    owner = await ThreadIdentity(login).user()
                except Exception:
                    logger.warning("Could not resolve new thread owner", exc_info=True)
                else:
                    if owner is not None:
                        values["owner_user_id"] = str(owner.id)
        return values

    def owner_subject(self, owner: User) -> str:
        if self.owner_login and self.owner_login.startswith("user:"):
            if ThreadIdentity(self.owner_login).user_id != owner.id:
                raise PermissionError("Task identity does not match its owner")
            return self.owner_login
        return owner.github_login

    async def work_requester(self, key: RunningWorkKey, work_id: str) -> User | None:
        """Who started this thread's sandbox command or monitor ``work_id``, as recorded then."""
        requesters = (
            self.monitor_requesters
            if key == RUNNING_MONITORS_KEY
            else self.background_task_requesters
        )
        user_id = requesters.get(work_id)
        return await User.get(user_id) if user_id is not None else None

    async def owner_if_any(self) -> User | None:
        """The owning person, by the pinned ``owner_user_id`` first; None for system threads."""
        if self.owner_type == "system":
            return None
        if self.owner_user_id is not None:
            return await User.get(self.owner_user_id)
        return await user_for_login(self.owner_login) if self.owner_login else None

    async def git_identity(self) -> GitIdentity:
        """Use Robin's identity in a shared Slack sandbox, otherwise the owner's if linked."""
        if self.visibility == "public":
            metadata: Mapping[str, object] = {**(self.model_extra or {}), "source": self.source}
            if self.sandbox_host_thread_id is not None:
                from openswe.sandboxes.state import get_sandbox_metadata

                metadata = await get_sandbox_metadata(self.sandbox_host_thread_id)
            if SourceContext.from_metadata(metadata).is_shared_slack(metadata.get("source")):
                return GitIdentity()
        owner = await self.owner_if_any()
        if owner is None or not owner.github_login:
            return GitIdentity()
        login = owner.github_login
        return GitIdentity(
            name=owner.display_name or login, email=f"{login}@users.noreply.github.com"
        )

    async def owner(self) -> User:
        if self.owner_type != "user":
            raise PermissionError("Task operations require a user-owned thread")
        if self.owner_user_id is not None:
            user = await User.get(self.owner_user_id)
        else:
            user = await user_for_login(self.owner_login or "")
        if user is None:
            raise PermissionError("The thread owner needs a Robin account")
        return user


class LaunchedThread(BaseModel):
    """What MDA records on an async subagent's thread when a run launches it."""

    subagent_name: str | None = None
    parent_thread_id: str | None = None


class Thread(BaseModel):
    metadata: ThreadMetadata = Field(default_factory=ThreadMetadata)
    status: str | None = None


class ContentBlock(BaseModel):
    text: str | None = None


class Message(BaseModel):
    role: str = Field(default="", validation_alias=AliasChoices("type", "role"))
    content: str | list[ContentBlock | str] = ""
    tool_calls: list[dict[str, JsonValue]] = Field(default_factory=list)

    @property
    def text(self) -> str:
        if isinstance(self.content, str):
            return self.content
        return "\n".join(
            block.text for block in self.content if isinstance(block, ContentBlock) and block.text
        )


class ThreadState(BaseModel):
    messages: list[Message] = Field(default_factory=list)

    def answer(self, limit: int) -> str:
        for message in reversed(self.messages):
            if message.role in {"human", "user"}:
                break
            if message.role in {"ai", "assistant"} and not message.tool_calls:
                if answer := message.text.strip():
                    return answer[:limit]
        return ""


class RunMetadata(BaseModel):
    invocation_id: str | None = None
    prepare_run_id: str | None = None

    def invocation(self) -> str | None:
        return resolve_invocation_id(self.model_dump(exclude_unset=True))


class RunError(BaseModel):
    error: str = ""
    message: str = ""


class RunPayload(BaseModel):
    metadata: RunMetadata | None = None
    values: ThreadState | None = None
    error: RunError | str | None = None

    @classmethod
    def parse(cls, value: object) -> Self:
        return cls.model_validate(value)

    @staticmethod
    def origin(payload: Mapping[str, object]) -> RunOrigin:
        """The ended run's cause, independent of whether its result can be parsed."""
        metadata = payload.get("metadata")
        kwargs = payload.get("kwargs")
        context = kwargs.get("context") if isinstance(kwargs, dict) else None
        return RunOrigin.resolve(
            metadata.get("origin") if isinstance(metadata, dict) else None,
            inherited=context.get("origin") if isinstance(context, dict) else None,
        )

    def failure(self, status: str, limit: int) -> str:
        error = self.error
        detail = (
            ": ".join(part for part in (error.error, error.message) if part)
            if isinstance(error, RunError)
            else error or ""
        )
        return (detail.strip() or f"The invocation ended with status {status}.")[:limit]


class Run(BaseModel):
    run_id: str
    status: str
    updated_at: datetime | None = None
    metadata: RunMetadata = Field(default_factory=RunMetadata)

    @property
    def live(self) -> bool:
        return self.status in {"pending", "running"}

    @property
    def ended_at(self) -> datetime | None:
        """When the run, once finished, ended: its last update, in UTC."""
        if self.live or self.updated_at is None:
            return None
        return self.updated_at if self.updated_at.tzinfo else self.updated_at.replace(tzinfo=UTC)


class _PendingTask(BaseModel):
    interrupts: list[JsonValue] = []


class StateSnapshot(BaseModel):
    values: ThreadState = Field(default_factory=ThreadState)
    interrupts: list[JsonValue] = []
    tasks: list[_PendingTask] = []

    @property
    def waiting(self) -> bool:
        """Paused on ``interrupt()``: its run ends as ``success``, only the checkpoint shows the pause."""
        return bool(self.interrupts) or any(task.interrupts for task in self.tasks)
