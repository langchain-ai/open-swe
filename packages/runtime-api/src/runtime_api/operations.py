"""The backend's operations, which the runtime's tools call to do their work.

An operation takes its arguments and returns its result. The tool call around it,
with its result message, errors and transcript, is the runtime's.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from runtime_api.endpoint import Endpoint


class RunRequest(BaseModel):
    """Every call names the run it belongs to; the token says whose run it is."""

    run_id: str | None = None


class LocalReview(BaseModel):
    """The runtime's review of a call that would act on the person's own machine.

    The desktop runs a cleared call without asking only inside a grant the person gave
    the thread; anything else it shows them first. The runtime sets this, never the model.
    """

    cleared: bool
    # Why the call was not cleared: a risk the classifier named, ``credential_access`` for
    # a path that holds credentials, or ``unsure``.
    concern: str | None = None


class RunOperation(RunRequest):
    # A body that fails validation is never quoted back: it may carry credentials.
    model_config = ConfigDict(hide_input_in_errors=True)

    name: str
    arguments: dict[str, JsonValue] = {}
    # Identifies this call, for operations that are idempotent per request.
    request_id: str
    # The run state keys the operation's spec says it reads.
    state: dict[str, JsonValue] = {}
    # The conversation so far, for an operation whose spec says it reads it.
    messages: list[dict[str, JsonValue]] | None = None
    # The catalog's grant for this operation, which the backend checks against the run.
    grant: str | None = None
    # What the runtime read of each connection the operation's spec names, by slug, for
    # this call alone; kept out of the repr, so nothing that prints the call shows them.
    credentials: dict[str, str] = Field(default={}, repr=False)
    # The runtime's review, for an operation that acts on the person's own machine.
    local_review: LocalReview | None = None


class PullRequestHead(BaseModel):
    """A pull request by its repository and head branch."""

    repo: str
    branch: str


class OperationResult(BaseModel):
    # What the model reads, as a tool result's content.
    content: str | list[JsonValue]
    status: Literal["success", "error"] = "success"
    # The content is JSON text LangChain made of the dict or list the tool returned, which
    # code mode hands the code as that value rather than as text.
    json_content: bool = False
    # Data the dashboard renders, as a tool result's artifact.
    artifact: JsonValue = None
    # An id the result message must carry, such as a client tool's pending result.
    message_id: str | None = None
    # Run state the operation changed.
    state: dict[str, JsonValue] = {}
    # The pull requests the operation opened or found, for the turn's git metadata.
    pull_requests: list[PullRequestHead] = []
    # Custom stream events the operation emitted, for the run to emit.
    events: list[JsonValue] = []
    # The thread's sandbox did not answer; the backend has told the person, and the run ends.
    sandbox_unreachable: bool = False
    # Browser sessions MCP results carried, by handle: kept by the run, never shown the model.
    sessions: dict[str, dict[str, JsonValue]] = {}


OPERATION = Endpoint("operation", RunOperation, OperationResult)


class ShellCheck(RunRequest):
    """A shell command a tool is about to run in the thread's sandbox."""

    tool: str
    command: str


class ShellVerdict(BaseModel):
    allowed: bool
    # The command to run in its place, such as an approved push with its fix applied.
    command: str | None = None
    # Why it was refused, as the tool result's content.
    refusal: str | None = None


CHECK_SHELL = Endpoint("check_shell", ShellCheck, ShellVerdict)
