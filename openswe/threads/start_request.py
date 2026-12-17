"""One run asked of a thread, however it was asked for: by ``/commands``, by the runs
routes ``@langchain/react`` calls, or by an answer to the thread's interrupt."""

import copy
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Literal, get_args

from fastapi import HTTPException
from pydantic import BaseModel, JsonValue
from runtime_api.provenance import Provenance

from openswe.dispatch import SERVER_STREAM, TURN_ATTRIBUTION_FIELDS, RunFormat
from openswe.invocation import INVOCATION_ID_KEY, LEGACY_INVOCATION_ID_KEY
from openswe.utils.dashboard_handoff import RELAYED_FROM_KEY

MultitaskStrategy = Literal["reject", "interrupt", "rollback", "enqueue"]
# How a message sent while a run is live waits behind it: ``steer``, for the live run to
# take it into its next model call (MDA's steering), or ``wait``, for that run to end.
type FollowUp = Literal["steer", "wait"]

# The client's configurable key naming the queued message a steer sends again.
PROMOTED_MESSAGE_KEY = "promoted_message_id"


class RunRefused(HTTPException):
    """A run its thread, or the thread's runtime, would not start.

    Its ``status_code`` is the HTTP status a runs API client gets, the runtime's own when
    it refused. ``code`` is the error ``/commands`` answers with in its
    ``{"type": "error"}`` reply; a refusal without one it answers with the status, as every
    other route does.
    """

    def __init__(self, status: int, detail: str, *, code: str | None = None) -> None:
        super().__init__(status, detail)
        self.detail = detail
        self.code = code


class SentRun(BaseModel):
    """The run a message ended up in: its own, or one queued behind the live run, which
    that run may take into its conversation (``steered``) or must wait for (``queued``).

    Only the fields that say which are set; :meth:`reply` is what ``/commands`` answers
    a ``run.start`` with.
    """

    thread_id: str | None = None
    run_id: str | None = None
    message_id: str | None = None
    steered: bool = False
    queued: bool = False

    def reply(self) -> dict[str, JsonValue]:
        return self.model_dump(exclude_unset=True)


@dataclass
class StartRequest:
    """One run asked of a thread, before the backend builds it for whoever asked.

    ``configurable`` holds the keys the client chose, which the backend reads only some
    of. ``command`` answers the thread's interrupt instead of sending ``input``. A run
    streams in ``run_format``: the server's unless the client chose its own.
    ``checkpoint_id`` forks the thread: the run starts from that checkpoint, the one
    before a turn the client edits or regenerates, instead of from the thread's head.
    """

    input: JsonValue = None
    configurable: dict[str, JsonValue] = field(default_factory=dict)
    metadata: dict[str, JsonValue] = field(default_factory=dict)
    multitask_strategy: MultitaskStrategy | None = None
    command: dict[str, JsonValue] | None = None
    run_format: RunFormat = SERVER_STREAM
    follow_up: FollowUp | None = None
    checkpoint_id: str | None = None

    @classmethod
    def of_command(cls, params: Mapping[str, JsonValue]) -> StartRequest:
        """The run a ``/commands`` ``run.start`` asks for. Its stream fields are the
        server's, whatever the client sent."""
        config = params.get("config")
        configurable = config.get("configurable") if isinstance(config, dict) else None
        metadata = params.get("metadata")
        strategy = next(
            (
                known
                for known in get_args(MultitaskStrategy)
                if known == params.get("multitask_strategy")
            ),
            None,
        )
        checkpoint_id = params.get("checkpoint_id")
        return cls(
            input=params.get("input"),
            configurable=dict(configurable) if isinstance(configurable, dict) else {},
            metadata=dict(metadata) if isinstance(metadata, dict) else {},
            multitask_strategy=strategy,
            checkpoint_id=checkpoint_id
            if isinstance(checkpoint_id, str) and checkpoint_id
            else None,
        )

    @classmethod
    def answering(cls, params: Mapping[str, JsonValue]) -> StartRequest:
        """The run a ``/commands`` ``input.respond`` asks for: one that answers each
        interrupt it names, with the state update and jump that come with them."""
        responses = params.get("responses")
        entries = responses if isinstance(responses, list) else [params]
        resume: dict[str, JsonValue] = {}
        for entry in entries:
            interrupt_id = entry.get("interrupt_id") if isinstance(entry, dict) else None
            if not isinstance(interrupt_id, str):
                raise RunRefused(
                    422, "input.respond requires an interrupt_id.", code="invalid_argument"
                )
            resume[interrupt_id] = entry.get("response") if isinstance(entry, dict) else None
        if not resume:
            raise RunRefused(
                422, "input.respond requires at least one response.", code="invalid_argument"
            )
        command: dict[str, JsonValue] = {"resume": resume}
        for key in ("update", "goto"):
            if (value := params.get(key)) is not None:
                command[key] = value
        return cls(command=command)

    @property
    def custom_metadata(self) -> dict[str, JsonValue]:
        """Caller-supplied trace tags without server-owned attribution or routing fields."""
        return {
            key: value
            for key, value in self.metadata.items()
            if key not in TURN_ATTRIBUTION_FIELDS
            and key
            not in {
                INVOCATION_ID_KEY,
                LEGACY_INVOCATION_ID_KEY,
                "invocation_started_at",
                "queued_by",
                "agent_model_id",
                "visibility",
                "owner_type",
                "owner_login",
                "owner_user_id",
                "system_authorization",
                "automation_creator_user_id",
                "automation_system",
                "automation_scope",
                "schedule_id",
                "thread_category",
                "source",
                "origin",
                "created_by",
                "admin_thread",
                "workspace",
                "environment",
            }
        }

    @property
    def promoted_message_id(self) -> str | None:
        """The queued message this send steers with, whose mentions were notified as it queued."""
        promoted = self.configurable.get(PROMOTED_MESSAGE_KEY)
        return promoted if isinstance(promoted, str) and promoted else None

    def as_command(self, *, relayed_from: str | None = None) -> dict[str, JsonValue]:
        """The run as the steps that build it read it: a ``run.start`` command, naming the
        agent thread that relayed it, if one did."""
        params: dict[str, JsonValue] = {
            # Building the run rewrites its input in place, and a start that loses its
            # thread to another run is queued from this request again.
            "input": copy.deepcopy(self.input),
            "config": {"configurable": dict(self.configurable)},
            "metadata": dict(self.metadata),
        }
        if relayed_from:
            params[RELAYED_FROM_KEY] = relayed_from
        return {"method": "run.start", "params": params}

    def built_from(self, command: Mapping[str, JsonValue]) -> StartRequest:
        """This run, as built from ``command`` (:meth:`as_command`) for whoever sent it."""
        params = command.get("params")
        built = StartRequest.of_command(params if isinstance(params, dict) else {})
        return replace(
            built,
            multitask_strategy=self.multitask_strategy,
            command=self.command,
            run_format=self.run_format,
            follow_up=self.follow_up,
            checkpoint_id=self.checkpoint_id,
        )

    @property
    def runtime_strategy(self) -> MultitaskStrategy:
        """A follow-up waits behind the live run and a fork asked to ``interrupt`` stops it;
        any other start that finds the thread busy is refused, then sent as a follow-up."""
        if self.follow_up is not None:
            return "enqueue"
        if self.checkpoint_id is not None and self.multitask_strategy == "interrupt":
            return "interrupt"
        return "reject"

    @property
    def message_id(self) -> str | None:
        """The id of the message the run sends: the latest human input, or the last input."""
        messages = self.input.get("messages") if isinstance(self.input, dict) else None
        if not isinstance(messages, list) or not messages:
            return None
        for candidate in reversed(messages):
            if not isinstance(candidate, dict):
                continue
            provenance = Provenance.of(candidate)
            if provenance is not None and provenance.kind != "human":
                continue
            message_id = candidate.get("id")
            if isinstance(message_id, str) and message_id:
                return message_id
        last = messages[-1]
        message_id = last.get("id") if isinstance(last, dict) else None
        return message_id if isinstance(message_id, str) else None

    @property
    def takeable(self) -> bool:
        """Whether the live run may take this follow-up into its own conversation.

        MDA's ``SteeringMiddleware`` takes only a run whose input is user messages alone,
        so a follow-up carrying anything else, such as a plugin's tool results, waits for
        its own run.
        """
        if self.follow_up != "steer" or self.command is not None:
            return False
        if not isinstance(self.input, dict) or set(self.input) != {"messages"}:
            return False
        messages = self.input["messages"]
        return (
            isinstance(messages, list)
            and bool(messages)
            and all(
                isinstance(message, dict)
                and (message.get("role") or message.get("type")) in {"user", "human"}
                for message in messages
            )
        )
