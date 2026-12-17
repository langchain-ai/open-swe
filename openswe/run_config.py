"""The shape of ``configurable`` — the per-run contract every graph reads.

``configurable`` rides in the ``RunnableConfig`` of every agent and reviewer
run. It is assembled by webhooks, the dashboard, and cron launchers,
merged and re-written at several hops, and then read in ~40 modules.

The same three rules that govern :mod:`openswe.source_context` apply here, for the
same reasons:

**Unknown keys survive.** Writers add keys this module has never heard of, and
call sites read a configurable, add to it, and pass it on. ``extra="allow"``
plus :meth:`RunConfig.dump` (which excludes unset fields) keeps that round-trip
byte-identical.

**Parsing never raises, and never loses more than it has to.** Nothing validates
``configurable`` on write, so a single malformed value must not cost the run its
``thread_id``. A field that fails validation is dropped and the rest is kept.

**Everything is optional.** Which keys are present depends on the graph and the
trigger; a reviewer run has no ``agent_model_id`` and a Slack run has no
``pr_number``.
"""

import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self
from uuid import UUID

from langgraph.config import get_config
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    ValidationError,
    model_validator,
)
from pydantic_core import PydanticSerializationError, to_jsonable_python

from openswe.client_tools import ClientToolSpec
from openswe.invocation import resolve_invocation_id
from openswe.page_commands.offers import PageSession
from openswe.source_context import GitHubIssueRef, LinearIssueRef, SlackThreadRef
from openswe.trace_metadata import RunOrigin

if TYPE_CHECKING:
    from openswe.users import User

logger = logging.getLogger(__name__)


def _reject_bool(value: Any) -> Any:
    """Bools are ints to pydantic, so ``pr_number=True`` would silently mean PR 1."""
    if isinstance(value, bool):
        raise ValueError("bool is not a valid integer here")
    return value


Int = Annotated[int, BeforeValidator(_reject_bool)]


class Repo(BaseModel):
    """A GitHub repository as ``configurable["repo"]`` carries it."""

    model_config = ConfigDict(extra="allow")

    owner: str = ""
    name: str = ""

    @classmethod
    def parse(cls, raw: Any) -> Self | None:
        if isinstance(raw, cls):
            return raw
        if not isinstance(raw, Mapping):
            return None
        try:
            return cls.model_validate(dict(raw))
        except ValidationError:
            logger.warning("Unparseable repo config, ignoring", exc_info=True)
            return None

    @property
    def full_name(self) -> str:
        """``owner/name``, or ``""`` when either half is missing."""
        return f"{self.owner}/{self.name}" if self.owner and self.name else ""

    def __bool__(self) -> bool:
        return bool(self.owner and self.name)


class GitHubPROrIssueRef(BaseModel):
    """A cross-repo PR/issue target, which may name a repo other than the run's."""

    model_config = ConfigDict(extra="allow")

    number: Int | None = None
    repo: Repo | None = None


class PluginChatConfig(BaseModel):
    """The plugin a thread chats beside: the tools its frame runs, and what it says about them."""

    chat_id: str
    plugin: str
    """The plugin's display name."""
    prefix: str
    """What every one of its tool names starts with, so none can stand in for another tool."""
    tools: list[ClientToolSpec] = Field(default_factory=list)
    instructions: str = ""


# Where a review run publishes: to the pull request, an eval's snapshot, or a shadow's record.
type ReviewDestination = Literal["github", "eval", "shadow"]


class PrHandoffTarget(BaseModel):
    """The pushed branch a teammate's **Open draft PR** click approved opening."""

    owner: str
    repo: str
    head: str
    base: str

    def allows(self, *, owner: str, repo: str, head: str, base: str) -> bool:
        """Whether a PR from ``head`` into ``base`` on ``owner/repo`` is the approved one."""
        return (self.owner.lower(), self.repo.lower(), self.head, self.base) == (
            owner.lower(),
            repo.lower(),
            head,
            base,
        )


class AutomationSlackReply(BaseModel):
    """The immutable reply destination of a verified Slack automation event."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    channel_id: str = Field(pattern=r"^[CG][A-Z0-9]{8,}$", max_length=40)
    thread_ts: str = Field(pattern=r"^[0-9]+\.[0-9]+$", max_length=40)
    triggering_user_id: str | None = Field(default=None, pattern=r"^[UW][A-Z0-9]+$", max_length=40)


class RunConfig(BaseModel):
    model_config = ConfigDict(extra="allow")

    # Identity and provenance
    thread_id: str | None = None
    run_id: str | None = None
    invocation_id: str | None = None
    prepare_run_id: str | None = None
    invocation_started_at: str | None = None
    offload_conversation: bool = False
    local_access_bridge_id: str | None = None
    client_tools: list[ClientToolSpec] = Field(default_factory=list)
    plugin_chat: PluginChatConfig | None = None
    # The dashboard page the message came from, which the run queues page commands for.
    page: PageSession | None = None
    # Where the thread lives, set when it is created (a Slack thread stays "slack").
    source: str | None = None
    # What started this run, which can differ from source; see RunOrigin.
    origin: RunOrigin | None = None
    task: str | None = None
    execution: str | None = None

    # Actor
    user_id: str | None = None
    # False when the person has no linked GitHub account, so the run gets no GitHub access.
    github_linked: bool = True
    github_login: str | None = None
    github_user_id: str | None = None
    user_email: str | None = None
    # The API key or workflow behind a system thread's run.
    started_by_id: str | None = None

    # Repository
    repo: Repo | None = None
    repo_private: bool | None = None
    repo_explicitly_none: bool | None = None
    branch_name: str | None = None

    # Where the run came from
    slack_thread: SlackThreadRef | None = None
    linear_issue: LinearIssueRef | None = None
    github_issue: GitHubIssueRef | None = None
    github_pr_or_issue: GitHubPROrIssueRef | None = None

    # Pull request under review
    pr_number: Int | None = None
    pr_url: str | None = None
    # The review page a dashboard message was sent from; unset for every other origin.
    review_page_pr_url: str | None = None
    review_page_message_id: str | None = None
    pr_title: str | None = None
    head_sha: str | None = None
    base_sha: str | None = None
    last_reviewed_sha: str | None = None
    re_review: bool | None = None
    diff_text: str | None = None
    diff_line_set: dict[str, Any] | None = None

    # The review guide message whose "Next" this run records before the model runs.

    # Reviewer run shape
    reviewer_event: str | None = None
    # A draft the preview run won't capture keeps apps that browse in its code review.
    review_apps_inline: StrictBool = False
    reviewer_thread_id: str | None = None
    finding_reply_id: str | None = None
    finding_reply_body: str | None = None
    finding_reply_author: str | None = None
    review_trace_link_enabled: bool | None = None

    # Model selection
    agent_model_id: str | None = None
    resolved_agent_model_id: str | None = None
    resolved_agent_effort: str | None = None
    agent_effort: str | None = None
    model_selection: str | None = None
    model_selection_changed: bool = False
    model_override_reason: Literal["image_input"] | None = None
    reviewer_model_id: str | None = None
    reviewer_reasoning_effort: str | None = None
    reviewer_subagent_model_id: str | None = None
    reviewer_subagent_reasoning_effort: str | None = None

    # Behavior toggles
    draft_prs: bool | None = None
    admin_thread: bool | None = None
    personal_settings_tools_enabled: StrictBool = False
    slack_ask: bool | None = None
    slack_kickoff_eligible: bool | None = None
    slack_option_selection: StrictBool = False
    # Set by an Open draft PR click: the only PR this run may open, always as a draft.
    slack_pr_handoff: PrHandoffTarget | None = None
    # First run of a thread broken out from another Slack thread.
    slack_breakout: bool | None = None
    # Slash command callback the `/oswe` acknowledgement is replaced through.
    slack_ask_response_url: str | None = None
    slack_action_token: str | None = None
    # The Slack message whose kept search grant this run may use. Only the turn that
    # message starts sets it; runs that copy `slack_thread` later don't.
    slack_search_message_ts: str | None = None
    # `@Open SWE /btw`: the Slack thread the one public answer is posted in.
    slack_by_the_way_thread_ts: str | None = None
    slack_by_the_way_message_ts: str | None = None
    # Set on a private thread whose transcript was copied from a collaborative one.
    continued_from_thread_id: str | None = None

    # Eval harness
    eval: bool | None = None
    reviewer_eval: bool | None = None
    # A shadow review, which records what it would publish (``openswe.review.shadow``).
    review_shadow: bool | None = None

    # Background jobs
    reviewer_pick_wake_id: str | None = None
    watch_key: str | None = None
    schedule_id: str | None = None
    automation_invocation_id: str | None = None
    automation_slack_reply: AutomationSlackReply | None = None
    background_task_completion: bool | None = None
    # A proactive check-in, which reads what others wrote and runs with nobody watching.
    proactive_check_in: bool | None = None
    background_requester_id: UUID | None = None
    background_billed_user_id: UUID | None = None

    @model_validator(mode="before")
    @classmethod
    def legacy_auth_provider(cls, data: object) -> object:
        if isinstance(data, Mapping) and "auth_provider" in data:
            data = dict(data)
            if data.pop("auth_provider") == "langsmith":
                data["github_linked"] = False
        return data

    @staticmethod
    def unlinked(configurable: Mapping[str, object]) -> bool:
        """Whether a raw ``configurable`` is for a person with no linked GitHub account."""
        return (
            configurable.get("github_linked") is False
            or configurable.get("auth_provider") == "langsmith"
        )

    @model_validator(mode="after")
    def without_github(self) -> Self:
        if not self.github_linked:
            self.github_login = None
            self.github_user_id = None
            self.repo = None
            self.repo_explicitly_none = True
        return self

    @classmethod
    def parse(cls, raw: Any) -> Self:
        """Parse a ``configurable`` mapping, dropping only the fields that fail."""
        if isinstance(raw, cls):
            return raw
        if not isinstance(raw, Mapping):
            return cls()
        data = dict(raw)
        try:
            invocation_id = resolve_invocation_id(data)
        except ValueError:
            logger.warning("Conflicting invocation identifiers, ignoring both")
            data.pop("invocation_id", None)
            data.pop("prepare_run_id", None)
        else:
            if invocation_id is not None:
                data["invocation_id"] = invocation_id
        for _ in range(len(cls.model_fields) + 1):
            try:
                return cls.model_validate(data)
            except ValidationError as exc:
                dropped = {
                    str(error["loc"][0])
                    for error in exc.errors()
                    if error.get("loc") and str(error["loc"][0]) in data
                }
                if not dropped:
                    logger.warning("Unparseable configurable, ignoring", exc_info=True)
                    return cls()
                logger.warning("Dropping unparseable configurable keys: %s", sorted(dropped))
                for key in dropped:
                    del data[key]
        return cls()

    @classmethod
    def from_config(cls, config: Any) -> Self:
        """Parse the ``configurable`` out of a ``RunnableConfig``."""
        if not isinstance(config, Mapping):
            return cls()
        return cls.parse(config.get("configurable"))

    @classmethod
    def from_runtime(cls) -> Self:
        """Parse the running graph's own ``configurable``."""
        return cls.from_config(cls.runtime_config())

    @staticmethod
    def runtime_config() -> Mapping[str, object]:
        """The running graph's whole ``RunnableConfig``, its run metadata included."""
        return get_config()

    def dump(self) -> dict[str, Any]:
        """The JSON value to store, preserving exactly the keys that were set.

        LangGraph Platform puts a ``ProxyUser`` in ``langgraph_auth_user``, so an
        extra can be any object; dropping it beats raising and losing the rest.
        """
        try:
            encoded = self.model_dump(mode="json", exclude_unset=True)
        except PydanticSerializationError:
            logger.warning("Dropping unserializable configurable keys", exc_info=True)
            encoded = {}
            for key, value in self.model_dump(exclude_unset=True).items():
                try:
                    encoded[key] = to_jsonable_python(value)
                except PydanticSerializationError:
                    continue
        if not self.github_linked:
            encoded["auth_provider"] = "langsmith"
        return encoded

    def get(self, key: str) -> Any:
        """Value for ``key``, whether it is a declared field or an extra."""
        if key in type(self).model_fields:
            return getattr(self, key)
        return (self.model_extra or {}).get(key)

    @property
    def repo_full_name(self) -> str:
        return self.repo.full_name if self.repo else ""

    @property
    def mcp_caller(self) -> str | None:
        """The GitHub login of a person calling a tool over remote MCP, outside any thread.

        Every graph run carries a thread id, so only the MCP server builds such a config;
        the results go back to that person alone, as in a private thread they own.
        """
        if self.thread_id or self.source != "mcp" or not self.github_login:
            return None
        return self.github_login

    @property
    def sender_id(self) -> str | None:
        """Who the run acts for, in the form ``Principal.sender_id`` records."""
        if not self.github_linked and self.user_id:
            return f"user:{self.user_id}"
        if self.github_login:
            return f"github:{self.github_login}"
        if self.started_by_id:
            return f"system:{self.started_by_id.replace(':', '/')}"
        return None

    @property
    def unattended(self) -> bool:
        """Whether an automation started the run, so no one waits on its start."""
        return self.source == "schedule" or self.schedule_id is not None

    @property
    def is_eval(self) -> bool:
        return self.eval is True or self.reviewer_eval is True

    @property
    def posts_only_new_findings(self) -> bool:
        """Whether a review run's ``publish_review`` posts only the findings first seen at its
        head: a re-review, or a run for a newly deployed preview, which adds what its apps'
        work turns up to the commit's review."""
        return bool(self.re_review) or self.reviewer_event == "preview_ready"

    @property
    def review_destination(self) -> ReviewDestination:
        """Where a review run's ``publish_review`` goes."""
        if self.is_eval:
            return "eval"
        if self.review_shadow:
            return "shadow"
        return "github"

    @property
    def slack_ask_mode(self) -> bool:
        """A one-off `/oswe` question (ephemeral answer, no Slack thread), until it continues on the web."""
        return (
            self.source == "slack"
            and self.slack_ask is True
            and self.slack_thread is not None
            and bool(self.slack_thread.triggering_user_id.strip())
        )

    @property
    def slack_context(self) -> bool:
        """Whether the run has trusted Slack source context.

        A web follow-up counts: its `slack_thread` is copied from the thread's own
        metadata, never from the client, and keeping the tools registered across a
        surface switch is what keeps the prompt prefix cacheable.
        """
        if self.source not in {"slack", "schedule", "incidents_agent", "github", "dashboard"}:
            return False
        if self.slack_thread is None:
            return False
        if self.slack_ask_mode:
            return bool(self.slack_thread.channel_id.strip())
        return bool(self.slack_thread.channel_id.strip() and self.slack_thread.thread_ts.strip())

    async def github_requester(self) -> User | None:
        """The person whose GitHub account this run acts for, if it acts for one."""
        from openswe.users import User

        if not self.github_linked or not self.github_login:
            return None
        return await User.for_login("github", self.github_login)

    async def automation_creator(self) -> User | None:
        """Resolve the saved personal automation creator for spend attribution."""
        from openswe.schedules.store import get_agent_schedule, schedule_thread_metadata
        from openswe.users import User

        if not self.schedule_id:
            return None
        metadata = await schedule_thread_metadata(self)
        if (
            metadata is None
            or metadata.get("schedule_id") != self.schedule_id
            or metadata.get("automation_system") is True
        ):
            return None
        if creator_id := metadata.get("automation_creator_user_id"):
            try:
                return await User.get(UUID(str(creator_id)))
            except ValueError:
                return None
        record = await get_agent_schedule(self.schedule_id)
        if record is None or record.get("system") is True:
            return None
        return await User.automation_creator(record)
