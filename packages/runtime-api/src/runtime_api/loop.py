"""The calls the runtime's model loop makes on the backend.

The runtime's middleware runs the loop: it nudges, routes, assembles each call
and ends the run as the catalog's ``LoopRules`` say. It asks the backend only for
what needs the backend's data or credentials, one named call each: a model's
settings, a reply posted on the model's behalf, and what the end of the run records. The runtime classifies each turn's route itself, and the catalog says which
task the thread belongs to.
The transcript and usage hear of the run's start, each reply and tool call, and the
run's end.

Preparation is a phase call: the backend readies the turn, and graph state it writes
comes back in ``update`` and goes back with every later call in ``state``.

Before each model call the runtime also reads the thread's inbox: what was sent
to the thread while its run worked, and only that. The request names the run and
how its catalog says to read the inbox; the backend keeps what each thread is owed
until a run receives it.
"""

from typing import Final, Literal, TypedDict
from uuid import UUID

from pydantic import AliasChoices, BaseModel, Field, JsonValue

from runtime_api.agent_access_tokens import ActingFor
from runtime_api.catalog import InboxSpec, ModelExperiment, ModelSpec, RouteName
from runtime_api.endpoint import LOOP_CALL_SECONDS, Endpoint
from runtime_api.operations import RunRequest

# Held state a call carries once summarization replaced the conversation's start: the
# index of the first message the model still sees.
VISIBLE_FROM: Final = "visible_from"
# Where an agent's reply says its call's planned model failed and the fallback answered.
MODEL_FALLBACK_KEY: Final = "open_swe_model_fallback"


class ModelFallback(TypedDict):
    """The models a reply's call was planned for and answered by, as their catalog ids."""

    planned: str
    answered: str


# Where an agent's reply says its model differs from the one that wrote the conversation's
# previous reply, and why.
MODEL_SWITCH_KEY: Final = "open_swe_model_switch"
ModelSwitchReason = Literal["provider_fallback", "image_input", "requested", "routed", "other"]


class ModelSwitch(TypedDict):
    """The catalog id of the model the conversation's previous reply came from, and why this
    reply's differs: a provider fallback on either reply, the vision model for an image, a
    model the person asked for, the classifier's route, or anything else, such as changed
    defaults."""

    previous: str
    reason: ModelSwitchReason


# Where an agent's reply says when its model call first streamed, in epoch ms: its
# opening (the first chunk, sent as the provider opens its message), and its first text.
# A call that streamed nothing gave both as it returned. The run-complete webhook times a
# dashboard send by them.
FIRST_OUTPUT_AT_KEY: Final = "open_swe_first_output_at_ms"
FIRST_TEXT_AT_KEY: Final = "open_swe_first_text_at_ms"
REPLY_MODEL_EFFORT_KEY: Final = "open_swe_reply_model_effort"
REPLY_MODEL_ID_KEY: Final = "open_swe_reply_model_id"
# Where an agent's reply says which route its run's model calls took, and whether the
# thread keeps it: False when Jev was unsure, so the route holds for this run alone.
MODEL_ROUTE_KEY: Final = "open_swe_model_route"
MODEL_ROUTE_KEPT_KEY: Final = "open_swe_model_route_kept"
# Where an agent's reply says which arm of the model experiment its run is on.
MODEL_EXPERIMENT_KEY: Final = "open_swe_model_experiment"
MODEL_SELECTION_KEY: Final = "open_swe_model_selection"
# Where an agent's reply says which attempt of its run made it, when not the first: Agent
# Server starts a run again when a deploy drains it or its worker is lost, so a first
# reply from a later attempt waited through that restart, not the run's startup.
RUN_ATTEMPT_KEY: Final = "open_swe_run_attempt"
# Where an agent's reply says when its run's attempt began, in epoch ms: a follow-up queued
# behind a live run is timed from here, since its wait for that run is not its own startup.
RUN_STARTED_AT_KEY: Final = "open_swe_run_started_at_ms"


class RunCall(RunRequest):
    """A call from the loop: the conversation, and the graph state the backend keeps."""

    messages: list[dict[str, JsonValue]] = []
    state: dict[str, JsonValue] = {}
    # The ``task`` calls the calling subagent is nested in; empty for the agent itself.
    namespace: list[str] = []


class InboxItems(BaseModel):
    """What an inbox reply carries: its queued follow-ups, its events and task messages."""

    queued: list[int] = []
    events: list[UUID] = []


class InboxRead(RunRequest):
    # The catalog's ``inbox``; None reads nothing.
    spec: InboxSpec | None = None
    # What earlier model calls received whose receipt the backend may not have yet:
    # received before reading, so none of it comes again.
    received: InboxItems = InboxItems()


class Inbox(BaseModel):
    """What was sent to the thread since the last model call, oldest first."""

    messages: list[dict[str, JsonValue]] = []
    # Graph state taking them changes, such as the surface replies move to.
    update: dict[str, JsonValue] = {}
    # Owed until the run hands them back through ``inbox_received``, once the model
    # call it read them for goes ahead.
    items: InboxItems = InboxItems()


class Prepare(RunCall):
    # Whether the runtime keeps the thread's sandbox, as every run's does, and the sandbox it
    # opened before preparing; None when it could not. An MDA deployed before the field was
    # renamed sends ``in_box``.
    in_sandbox: bool = Field(False, validation_alias=AliasChoices("in_sandbox", "in_box"))
    sandbox_id: str | None = None
    # Why the runtime could not open it, secrets removed.
    sandbox_error: str | None = None
    # What the run's first model call would ask next, asked with the preparation so that
    # call waits on no round trip of its own: the inbox read. A backend from before it
    # answers none.
    inbox: InboxRead | None = None
    # The runtime is still opening the sandbox, and reports it once it is open
    # (``BIND_SANDBOX``): preparing binds the thread to none and reaches none.
    bind_later: bool = False
    memory_guidance: bool = True


class PhaseResult(BaseModel):
    """What a phase's hooks wrote: graph state, messages, and where the loop goes next."""

    update: dict[str, JsonValue] = {}
    messages: list[dict[str, JsonValue]] = []
    jump_to: str | None = None
    # Custom stream events the hooks emitted, for the runtime to emit again.
    events: list[JsonValue] = []


class BindSandbox(RunRequest):
    """The sandbox the runtime opened behind the run's preparation (``Prepare.bind_later``)."""

    # None when the runtime could not open it, and why, secrets removed.
    sandbox_id: str | None = None
    sandbox_error: str | None = None


class SandboxBound(BaseModel):
    """The thread is bound to the sandbox the runtime opened, or has none to work in."""

    # Why the thread has no sandbox to work in, as the person is told once a call needs it.
    unreachable: str | None = None


class GatewayPerson(BaseModel):
    """The person a run's model calls name in the agent access token the runtime mints
    for them with its own deployment key: their LangSmith user, the workspace the usage
    lands in, and the automation that started the run, when one did."""

    ls_user_id: str
    workspace_id: str
    cron_id: str | None = None

    def acting_for(self) -> ActingFor:
        return ActingFor(self.ls_user_id, self.workspace_id, self.cron_id)


class GatewayCredential(BaseModel):
    """What the run's model calls authenticate to the LLM gateway with.

    A run a person started calls models as them: named in an agent access token the
    runtime mints (``person``), or on their LangSmith login (``token``). Any other run
    uses the deployment's own LangSmith key, which never leaves its environment.
    """

    # The person's LangSmith OAuth access token; None for a run the deployment's key serves.
    # A plain string kept out of reprs: a SecretStr would serialize masked over the wire.
    token: str | None = Field(default=None, repr=False)
    person: GatewayPerson | None = None
    # Why the run cannot call models as the person it acts for, which they are told.
    unavailable: str | None = None

    @property
    def kind(self) -> Literal["person", "deployment", "unavailable"]:
        """Which credential this is, for logs: never the token itself."""
        if self.unavailable is not None:
            return "unavailable"
        return "person" if self.token is not None or self.person is not None else "deployment"


class RunSender(BaseModel):
    """Who the invocation a run plays is attributed to, as preparing it found."""

    github_login: str | None = None
    github_user_id: str | None = None
    user_email: str | None = None
    source: str | None = None
    repository: str | None = None


class Prepared(PhaseResult):
    # What ``Prepare.inbox`` read once the turn was ready; None when nothing read it, and
    # the first model call reads it itself (``INBOX``).
    inbox: Inbox | None = None
    # Who the turn is attributed to, which the run hands back with ``run_started``: a later
    # run, with a token of its own, may send that report for it.
    sender: RunSender | None = None
    # Opening route pre-classified on the backend while the run started, if ready in time.
    preclassified_route: str | None = None
    preclassified_persist: bool = True
    preclassified_answers: dict[str, str] = {}
    preclassified_task_type_outcome: str | None = None
    # Current execution instructions section when pre-prepared, to detect admin edits against
    # the checkpoint's ``rendered_execution_prompt``.
    execution_prompt: str | None = None


class ModelCall(BaseModel):
    """What the graph's own middleware says the next model call sends."""

    system_prompt: str
    # Robin-wide execution instructions, sent after ``system_prompt`` and ahead of skills.
    execution_prompt: str = Field(
        default="", validation_alias=AliasChoices("execution_prompt", "workspace_prompt")
    )
    # What only this thread's prompt says, sent after ``system_prompt`` and the run's
    # skills so that every thread shares the cached prefix before it.
    thread_prompt: str = ""
    # Tools the graph's own middleware takes off this call's list.
    hidden_tools: list[str] = []
    model: ModelSpec | None = None
    # What a call to that model goes to instead when the conversation holds an image:
    # None where the model reads images itself.
    vision: ModelSpec | None = None
    # Another provider's model, tried once when a call to ``model`` fails.
    fallback: ModelSpec | None = None


class BeforeModel(PhaseResult):
    # None when a hook sent the loop elsewhere.
    call: ModelCall | None = None


class Report(RunRequest):
    """What the runtime tells the backend happened: only what the report is about, never
    the conversation or the run's state."""

    # The ``task`` calls the reporting subagent is nested in; empty for the agent itself.
    namespace: list[str] = []


class ModelResult(Report):
    response: list[dict[str, JsonValue]]
    # The human messages added since the model last answered, which steering records.
    humans: list[dict[str, JsonValue]] = []
    # Whether the run's model answered before this call, so ``humans`` reached a turn
    # already under way and steered it.
    mid_turn: bool = False
    # Whether this is the agent's first model call on the thread: its prompt cache can be
    # served only by what other threads wrote, which the backend's usage metrics tell apart.
    first_in_thread: bool = False
    # The route the call took, which usage tags the reply with.
    model_route: str | None = None


class ToolCallReport(Report):
    """A tool call the runtime runs: a root ``task`` call's start lists a subagent, and every
    call's result is counted and keeps its images."""

    name: str
    arguments: dict[str, JsonValue] = {}
    tool_call_id: str


class ToolResultReport(ToolCallReport):
    # The call's result, as a tool message.
    result: dict[str, JsonValue]


class RunStarted(Report):
    """The run's turn began: what asked for it, and what preparation chose for it."""

    # The invocation the run is: a later run on the thread may send this report for it.
    invocation_id: str | None = None

    # The human messages since the conversation's last reply; the latest asked for the turn.
    humans: list[dict[str, JsonValue]] = []
    # The model, effort and route preparation chose, and the model experiment's arm.
    model_id: str | None = None
    effort: str | None = None
    model_route: RouteName | None = None
    model_experiment: ModelExperiment | None = None
    # Whom the turn is attributed to, as preparing it found.
    sender: RunSender | None = None


class RunEnded(Report):
    # The invocation the run is: a later run on the thread may send this report for it.
    invocation_id: str | None = None
    # The run's replies without their content: their ids, usage and model, for usage.
    replies: list[dict[str, JsonValue]] = []
    # The kind of the runtime's own answer the run ended on (``outage``, ``model_access``
    # or ``refusal``), when no model call could make its last reply.
    model_failure: str | None = None


class ModelFailed(Report):
    """A model call the run cannot recover from, classified while its exception is intact.

    The run fails with it and never reports its end, and the completion webhook sees
    only the exception's class name: the failure reply reads the code recorded here.
    """

    # ``runtime_api.model_errors.classify_exception``'s code for the exception.
    code: str
    # The exception's class name, which the run fails with.
    error_type: str


class ScoutPlanEnd(RunRequest):
    # What the people who asked for the pull request said, as the scout summarized it.
    human_input_summary: str = ""


class SandboxGone(RunRequest):
    # The sandbox a tool found gone, when its error named it.
    sandbox_id: str | None = None
    # Why, when the sandbox never booted, secrets removed.
    reason: str | None = None


class BrowserReport(RunRequest):
    """The LangSmith browser the runtime opened, or closed, for the thread's agent."""

    browser: str
    opened: bool = True


class InboxReceipt(RunRequest):
    items: InboxItems


class Done(BaseModel):
    """The backend did what it was asked; there is nothing more to say."""


class ReplyOnBehalf(RunCall):
    """The model's final answer, posted for it after it ignored the reply tool."""

    text: str


# Preparation the runtime makes again on a restarted run anyway. It waits up to ten
# minutes on the review scout's walkthrough.
PREPARE = Endpoint("prepare", Prepare, Prepared, seconds=900.0, delivery="idempotent")
# Only reads, so it is safe to send again.
INBOX = Endpoint("inbox", InboxRead, Inbox, seconds=LOOP_CALL_SECONDS, delivery="idempotent")
# What a model call will answer is owed no more; receiving it twice is a no-op.
INBOX_RECEIVED = Endpoint(
    "inbox_received", InboxReceipt, Done, seconds=LOOP_CALL_SECONDS, delivery="idempotent"
)
MODEL_RESULT = Endpoint("model_result", ModelResult, Done, seconds=LOOP_CALL_SECONDS)
TOOL_STARTED = Endpoint("tool_started", ToolCallReport, Done, seconds=LOOP_CALL_SECONDS)
TOOL_RESULT = Endpoint("tool_result", ToolResultReport, Done, seconds=LOOP_CALL_SECONDS)
# The runtime opened the thread's sandbox behind the run's preparation: the backend binds the
# thread to it and gives it its GitHub token. Binding the same sandbox again changes nothing.
BIND_SANDBOX = Endpoint(
    "bind_sandbox", BindSandbox, SandboxBound, seconds=LOOP_CALL_SECONDS, delivery="idempotent"
)
# A tool the runtime ran found the sandbox gone: the backend tells the person.
SANDBOX_UNREACHABLE = Endpoint("sandbox_unreachable", SandboxGone, Done, seconds=LOOP_CALL_SECONDS)
# For the dashboard to show the thread's browser.
BROWSER = Endpoint("browser", BrowserReport, Done, seconds=LOOP_CALL_SECONDS)
# Reads the person's current token, refreshing it when it is near expiry: safe to send again.
GATEWAY_CREDENTIAL = Endpoint(
    "gateway_credential",
    RunRequest,
    GatewayCredential,
    seconds=LOOP_CALL_SECONDS,
    delivery="idempotent",
)
REPLY_ON_BEHALF = Endpoint("reply_on_behalf", ReplyOnBehalf, Done, seconds=LOOP_CALL_SECONDS)
# The run's turn began: the transcript opens it, and the thread and usage record what
# it runs as.
RUN_STARTED = Endpoint("run_started", RunStarted, Done, seconds=LOOP_CALL_SECONDS)
# The run ended: the transcript closes its turn and usage is finalized.
RUN_ENDED = Endpoint("run_ended", RunEnded, Done, seconds=LOOP_CALL_SECONDS)
# A model call failed the run: why, for the failure reply.
MODEL_FAILED = Endpoint("model_failed", ModelFailed, Done, seconds=LOOP_CALL_SECONDS)
# The run ended at its model-call limit: the person is told.
STEP_LIMIT_REACHED = Endpoint("step_limit_reached", RunRequest, Done, seconds=LOOP_CALL_SECONDS)
# A review run ended: its check run on the pull request is settled if it was not.
SETTLE_REVIEW_CHECK = Endpoint("settle_review_check", RunRequest, Done, seconds=LOOP_CALL_SECONDS)
# A scout run ended: what it left unplanned goes to Other.
FINISH_SCOUT_PLAN = Endpoint("finish_scout_plan", ScoutPlanEnd, Done, seconds=LOOP_CALL_SECONDS)
