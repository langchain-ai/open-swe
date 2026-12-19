"""Open SWE's middleware around each model call, run here as the catalog's ``LoopRules`` say.

Before each call it ends the run where a rule says to, adds the thread's task
context, picks the call's route and model, and assembles its system prompt and tool
list. A thread's route is classified here, once, alongside the run's
preparation (``rt.routing``). After an answer that calls no tool, it
asks again for the reply or CLI result the run owes. When the run ends, it asks
for the graph's own end-of-run work and reports the end, neither of which the run
waits for.

The backend answers only what needs its data or credentials, one named call each
(``runtime_api.loop``). Graph state the loop reads or writes is the backend's held
state (``open_swe_state``), which preparation fills.
"""

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Collection, Mapping, Sequence
from typing import Final
from xml.etree import ElementTree

from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    BaseMessage,
    HumanMessage,
    ToolMessage,
    messages_to_dict,
)
from langgraph.config import get_stream_writer
from pydantic import JsonValue, TypeAdapter
from runtime_api.catalog import (
    CLIENT_CALL_PENDING,
    JOINED_TASK_CONTEXT,
    LoopRules,
    Nudging,
    ReplyRules,
    RunModels,
    TaskContext,
    kept_route,
)
from runtime_api.endpoint import call
from runtime_api.loop import (
    FINISH_SCOUT_PLAN,
    REPLY_ON_BEHALF,
    RUN_ENDED,
    SETTLE_REVIEW_CHECK,
    STEP_LIMIT_REACHED,
    BeforeModel,
    ModelCall,
    PhaseResult,
    ReplyOnBehalf,
    RunEnded,
    ScoutPlanEnd,
)
from runtime_api.model_errors import is_model_failure_reply, model_failure_kind
from runtime_api.models import model_for
from runtime_api.operations import RunRequest
from runtime_api.provenance import Provenance
from runtime_api.route_questions import TaskRoute

from rt.backend import (
    OpenSweBackend,
    RunLocal,
    harness_message,
    run_call,
)
from rt.background_notices import RECORD_TOOLS, SENDER, BackgroundNotice
from rt.input_messages import input_message_text
from rt.routing import Route, RouteClassifier
from rt.tools import STATE_KEY, run_id

logger = logging.getLogger(__name__)

# What ``ModelCallLimitMiddleware`` ends a run with once it reaches its limit.
_LIMIT_MARKER: Final = "Model call limits exceeded"
_SUMMARIZATION_EVENT: Final = "_summarization_event"
# Held state: the classifier already labeled the thread's first request for its trace.
_SHADOWED: Final = "jev_shadowed"
_json_dicts = TypeAdapter(list[dict[str, JsonValue]])
# Starts the id of each message that tells the model its role in the thread's task.
_ROLE: Final = "task-role:"
# What only a task message carries: the fence around another task thread's words, and
# the display metadata repeating them.
_TASK_CONTENT_MARKERS: Final = ("untrusted-worker-output", "untrusted-task-message", "task_event=")
# What only a role told in full names: the fence for a worker's words.
_TOLD_IN_FULL: Final = "<untrusted-worker-output>"
# Starts the id of the message holding what the backend worked out for this run.
_RUN_CONTEXT: Final = "run-context:"
# The trace key for why Robin ended a run. Not ``end_reason``: the SDK's turn tracer
# writes that one as the root run ends, over anything set before.
_END_REASON: Final = "robin_end_reason"
# How a run that ended on the runtime's own answer ended, by that answer's kind.
_END_REASONS: Final = {
    "model_access": "model_access",
    "outage": "model_outage",
    "refusal": "model_refusal",
}
# The runtime's answers a later run may get past, once the gateway or provider lets it.
_RETRIED_FAILURES: Final = frozenset({"model_access", "outage"})


def content_text(content: object) -> str:
    """A message's content as text, its blocks' text joined."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content)
    return " ".join(
        str(block.get("text", "")) if isinstance(block, Mapping) else str(block)
        for block in content
    )


def _texts(content: object) -> list[str]:
    values = content if isinstance(content, list) else [content]
    texts = (value.get("text") if isinstance(value, Mapping) else value for value in values)
    return [text for text in texts if isinstance(text, str)]


def _root(text: str, tag: str) -> ElementTree.Element | None:
    if f"<{tag}" not in text:
        return None
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError:
        return None
    return root if root.tag == tag else None


def _reported_failure(message: ToolMessage) -> bool:
    if message.status == "error":
        return True
    payload = _json_payload(message)
    return isinstance(payload, dict) and payload.get("success") is False


def _json_payload(message: ToolMessage) -> object:
    try:
        return json.loads(content_text(message.content))
    except ValueError:
        return None


def _messages(state: Mapping[str, object]) -> list[AnyMessage]:
    messages = state.get("messages")
    return list(messages) if isinstance(messages, list) else []


def visible_messages(state: Mapping[str, object]) -> list[AnyMessage]:
    """The messages the model still sees: summarization drops those before its cutoff."""
    listed = _messages(state)
    event = state.get(_SUMMARIZATION_EVENT)
    cutoff = event.get("cutoff_index") if isinstance(event, Mapping) else None
    return listed[cutoff:] if isinstance(cutoff, int) and cutoff >= 0 else listed


def latest_with_id(messages: Sequence[BaseMessage], prefix: str) -> str | None:
    """The text of the last of ``messages`` whose id starts with ``prefix``."""
    for message in reversed(messages):
        if isinstance(message.id, str) and message.id.startswith(prefix):
            return content_text(message.content)
    return None


class _RunGuidance:
    """A run's bounded cache of guidance ids, keyed by the exact current text."""

    def __init__(self) -> None:
        self._keys: dict[str, str | None] = {}

    def _key(self, text: str) -> str | None:
        if "<dynamic-context" not in text:
            return None
        if text in self._keys:
            return self._keys[text]
        root = _root(text, "dynamic-context")
        key = root.get("id") if root is not None and root.get("kind") == "run" else None
        if len(text) <= 16_384:
            if len(self._keys) >= 512:
                self._keys.clear()
            self._keys[text] = key
        return key

    def latest(self, messages: Sequence[BaseMessage]) -> dict[str, str]:
        """The latest run guidance for each block id in the current conversation."""
        latest: dict[str, str] = {}
        for message in messages:
            if isinstance(message, HumanMessage):
                for text in _texts(message.content):
                    if key := self._key(text):
                        latest[key] = text
        return latest


def _held(state: Mapping[str, object]) -> Mapping[str, object]:
    held = state.get(STATE_KEY)
    return held if isinstance(held, Mapping) else {}


class _Turn:
    """What happened since the last thing a person said."""

    def __init__(self, messages: Sequence[AnyMessage], guards: Collection[str]) -> None:
        self.messages = list(messages)
        # What the message that opened the turn is, when the loop can tell.
        self.opened_by: Provenance | None = None
        for index in range(len(self.messages) - 1, -1, -1):
            message = self.messages[index]
            provenance = Provenance.of(message)
            if isinstance(message, HumanMessage) and (
                provenance is None
                or provenance.human
                or (provenance.kind == "system" and provenance.sender not in guards)
            ):
                self.opened_by = provenance
                self.messages = self.messages[index + 1 :]
                break

    @property
    def asked_on_web(self) -> bool:
        """Whether a person opened the turn from the web, where its answer goes."""
        return (
            self.opened_by is not None and self.opened_by.human and self.opened_by.surface == "web"
        )

    def calls(self) -> list[Mapping[str, object]]:
        return [
            tool_call
            for message in self.messages
            if isinstance(message, AIMessage)
            for tool_call in message.tool_calls
        ]

    def call_batches(self) -> list[list[Mapping[str, object]]]:
        return [
            list(message.tool_calls)
            for message in self.messages
            if isinstance(message, AIMessage) and message.tool_calls
        ]

    def succeeded(self, call_ids: set[str]) -> bool:
        return any(
            isinstance(message, ToolMessage)
            and message.tool_call_id in call_ids
            and not _reported_failure(message)
            for message in self.messages
        )

    def waiting_for_followup(self, tools: Collection[str]) -> bool:
        if not tools:
            return False
        return self.succeeded(
            {str(call.get("id")) for call in self.calls() if call.get("name") in tools}
        )

    def results(self) -> list[ToolMessage]:
        return [message for message in self.messages if isinstance(message, ToolMessage)]

    def owes_completion(self) -> bool:
        return any(
            isinstance(payload := _json_payload(result), dict)
            and payload.get("success") is True
            and payload.get("completion_reply_required") is True
            for result in self.results()
        )

    def closed_without_reply(self, tool: str) -> bool:
        ids = {call.get("id") for call in self.calls() if call.get("name") == tool}
        if not ids or self.owes_completion():
            return False
        return any(
            result.tool_call_id in ids
            and result.status == "success"
            and isinstance(payload := _json_payload(result), dict)
            and payload.get("success") is True
            and payload.get("turn_closed") is True
            for result in self.results()
        )

    def last_answer(self) -> str:
        for message in reversed(self.messages):
            if isinstance(message, AIMessage) and (text := content_text(message.content).strip()):
                return text
        return ""


class RunLoop:
    """What happens around each of the run's model calls, as its ``LoopRules`` say."""

    def __init__(self, backend: OpenSweBackend) -> None:
        self._backend = backend
        self._guidance = RunLocal(_RunGuidance)
        self._classifier = RouteClassifier()

    @property
    def rules(self) -> LoopRules:
        """The run's rules; a launched worker's own once it adopted its run, not its coordinator's."""
        return self._backend.run.catalog.loop

    @property
    def _models(self) -> RunModels | None:
        """The run's models; None calls the graph's own."""
        return self._backend.run.catalog.models

    def starting(self) -> dict[str, JsonValue]:
        """The held state a turn starts from: nothing asked again yet, and answers going
        where the turn was asked from."""
        # A task joined in an earlier run is in this run's catalog.
        update: dict[str, JsonValue] = {JOINED_TASK_CONTEXT: None}
        if self.rules.reply is not None:
            update.update(reply_surface=self.rules.reply.surface, reply_nudges=0)
        return update

    @property
    def looks_at_answers(self) -> bool:
        return self.rules.reply is not None

    def _stops(self, held: Mapping[str, object]) -> bool:
        return any(held.get(key) for key in self.rules.stop_when)

    async def before_model(self, state: Mapping[str, object]) -> BeforeModel:
        held = _held(state)
        if self._stops(held) or self._awaits_client(state):
            return BeforeModel(jump_to="end")
        messages = _messages(state)
        reply = self.rules.reply
        if reply is not None:
            turn = _Turn(messages, self._guards)
            if turn.waiting_for_followup(reply.wait_for_followup) or (
                held.get("reply_surface") == "slack"
                and turn.closed_without_reply(reply.no_reply_tool)
            ):
                return BeforeModel(jump_to="end")
        if seen := self._seen_notices(messages):
            task_ids: list[JsonValue] = [notice.task_id for notice in seen]
            self._backend.run.trace.update(
                {_END_REASON: "background_notices_seen", "seen_background_tasks": task_ids}
            )
            logger.info(
                "Ended a run whose background notices the agent already read",
                extra={"task_ids": task_ids},
            )
            return BeforeModel(jump_to="end")
        update: dict[str, JsonValue] = {}
        visible = visible_messages(state)
        context = self._task_context(held, messages, latest_with_id(visible, _ROLE))
        guidance = self._guidance.get(self._backend.run)
        visible_guidance = guidance.latest(visible)
        added: list[BaseMessage] = [
            harness_message(
                text,
                message_id=f"run-guidance:{uuid.uuid4()}",
                source="run_guidance",
                provenance=Provenance(kind="context", sender=f"run:{key}"),
            )
            for key, text in guidance.latest(messages).items()
            if key not in {"task-role", "code-tools"} and text != visible_guidance.get(key)
        ]
        if context.instructions and context.instructions != latest_with_id(visible, _ROLE):
            added.append(
                harness_message(
                    context.instructions,
                    message_id=f"{_ROLE}{uuid.uuid4()}",
                    source="task_context",
                    provenance=Provenance(kind="context", sender="run:task-role"),
                )
            )
        run_context = latest_with_id(messages, _RUN_CONTEXT)
        if run_context is not None and run_context != latest_with_id(visible, _RUN_CONTEXT):
            added.append(
                harness_message(
                    run_context, message_id=f"{_RUN_CONTEXT}{uuid.uuid4()}", source="run_context"
                )
            )
        if context.message is not None and not any(
            content_text(message.content) == context.message for message in visible
        ):
            added.append(
                harness_message(
                    context.message,
                    message_id=f"task-context:{uuid.uuid4()}",
                    source="task_context",
                )
            )
        route = await self._route(held, [*visible, *added])
        if route is not None:
            self._backend.run.route, self._backend.run.route_kept = route.route, route.persist
            update.update(self._kept(route))
        elif (
            self._backend.run.route is None
            and (kept := kept_route(held.get("model_route"))) is not None
        ):
            self._backend.run.route = kept
        current = {**held, **update}
        requested = current.get("requested_model")
        self._backend.run.requested = isinstance(requested, str) and bool(requested)
        model = (
            None
            if self._models is None
            else model_for(self._models, {**current, "model_route": self._backend.run.route})
        )
        self._backend.run.requested_model = model if self._backend.run.requested else None
        system_prompt, execution_prompt, thread_prompt = self._system_prompt(current)
        if self.rules.client_prompt:
            system_prompt = f"{system_prompt}\n\n{self.rules.client_prompt}"
        return BeforeModel(
            update=update,
            messages=_json_dicts.validate_python(messages_to_dict(added)),
            call=ModelCall(
                system_prompt=system_prompt,
                execution_prompt=execution_prompt,
                thread_prompt=thread_prompt,
                hidden_tools=self._hidden(current),
                model=model,
                vision=None
                if self._models is None or (model is not None and model.reads_images)
                else self._models.vision,
                fallback=None if model is None else model.fallback,
            ),
        )

    def _awaits_client(self, state: Mapping[str, object]) -> bool:
        """Whether the run waits on a call its client runs: its result is still the placeholder."""
        if not self.rules.client_tools:
            return False
        messages = state.get("messages")
        for message in reversed(messages if isinstance(messages, list) else []):
            if not isinstance(message, ToolMessage):
                return False
            if isinstance(message.artifact, dict) and message.artifact.get(CLIENT_CALL_PENDING):
                return True
        return False

    @staticmethod
    def _seen_notices(messages: Sequence[AnyMessage]) -> list[BackgroundNotice]:
        """The background-command completion notices the model has yet to answer, when
        they are all it has to answer and it already read each command's status record in
        the same final state, then answered; empty otherwise.

        Everything since the model's last real answer counts as unanswered: an AI message
        the runtime wrote itself, such as a failure reply, the step-limit marker or a
        Slack move's notice, answers nothing, so a notice before it was never shown to a
        model. A real answer is one a model call produced, which carries its usage; with
        none, nothing is skipped. The record must be in a tool result before that answer:
        one a run never got to answer, as when it was stopped or its model failed, was
        never read.
        """
        answered = max(
            (
                index
                for index, message in enumerate(messages)
                if isinstance(message, AIMessage)
                and message.usage_metadata
                and not is_model_failure_reply(message)
                and _LIMIT_MARKER not in content_text(message.content)
            ),
            default=-1,
        )
        if answered < 0:
            return []
        notices: list[BackgroundNotice] = []
        for message in messages[answered + 1 :]:
            provenance = Provenance.of(message)
            if provenance is not None and provenance.kind == "context":
                continue
            # A reply, a tool result or the runtime's own AI message is no notice.
            if provenance is None or provenance.kind != "system" or provenance.sender != SENDER:
                return []
            body = input_message_text(message.content)
            notice = None if body is None else BackgroundNotice.parse(body)
            if notice is None:
                return []
            notices.append(notice)
        if not notices:
            return []
        read = [
            content_text(message.content)
            for message in messages[:answered]
            if isinstance(message, ToolMessage)
            and message.name in RECORD_TOOLS
            and message.status != "error"
        ]
        if all(any(notice.shown_in(text) for text in read) for notice in notices):
            return notices
        return []

    def _task_context(
        self, held: Mapping[str, object], messages: Sequence[AnyMessage], told: str | None
    ) -> TaskContext:
        """The thread's role and task: the catalog's, or the task it joined since.

        A thread planned outside any task is told its role in full, with the rules for
        content from other task threads, once it joins one or a task's message reaches it.
        One the model already sees told in full (``told``) keeps that role rather than have
        the shorter one added beside it.
        """
        context = self.rules.task_context or TaskContext()
        update: dict[str, str] = {}
        joined = held.get(JOINED_TASK_CONTEXT)
        if isinstance(joined, str) and joined:
            update["message"] = joined
        if context.joined_instructions:
            if update or any(self._from_task(message) for message in messages):
                update["instructions"] = context.joined_instructions
            elif told is not None and _TOLD_IN_FULL in told:
                update["instructions"] = told
        return context.model_copy(update=update) if update else context

    @staticmethod
    def _from_task(message: AnyMessage) -> bool:
        """Whether ``message`` is a system input delivering what another task thread wrote.
        The role this loop adds names the same fences, but as context, never system input."""
        provenance = Provenance.of(message)
        if provenance is None or provenance.kind != "system":
            return False
        text = content_text(message.content)
        return any(marker in text for marker in _TASK_CONTENT_MARKERS)

    def classify_ahead(self, state: Mapping[str, object]) -> asyncio.Task[Route] | None:
        """Start classifying the turn's route while the run prepares, where the thread's
        held state leaves its route to the classifier or its trace awaits a shadow answer."""
        held = _held(state)
        rules = self.rules.routing
        if rules is not None and rules.preclassified_route is not None:
            return None
        if not (self._classifies(held) or self._shadows(held)):
            return None
        return asyncio.ensure_future(self._classifier.classify(_messages(state)))

    def _classifies(self, held: Mapping[str, object]) -> bool:
        rules = self.rules.routing
        requested = held.get("requested_model")
        return (
            rules is not None
            and rules.mode == "auto"
            and not (isinstance(requested, str) and requested)
            and kept_route(held.get("model_route")) in (None, "default")
            and held.get("model_route_attempted_for") != run_id()
        )

    def _shadows(self, held: Mapping[str, object]) -> bool:
        """Whether the turn classifies the thread's request for its trace alone."""
        rules = self.rules.routing
        return (
            rules is not None and rules.shadow and rules.mode != "auto" and not held.get(_SHADOWED)
        )

    async def routed(
        self,
        held: Mapping[str, object],
        messages: Sequence[BaseMessage],
        classifying: asyncio.Future[Route] | None,
    ) -> dict[str, JsonValue]:
        """The held state the turn's route sets as the run starts, the routed model's id and
        effort with it: the turn's start reports them, and its replies are signed with them.

        ``held`` is the state the run's preparation left, which may have changed what
        ``classify_ahead`` saw: a classification it no longer needs is stopped.
        """
        shadowed: dict[str, JsonValue] = {}
        if self._shadows(held):
            # The classification is for the trace alone; finish in the background if still
            # in flight so it never blocks the first model call.
            shadowed = await self._shadowed(messages, classifying)
            classifying = None
        try:
            route = await self._route(held, messages, classifying)
        finally:
            if classifying is not None:
                classifying.cancel()
        if route is None:
            return shadowed
        self._backend.run.route, self._backend.run.route_kept = route.route, route.persist
        update = {**shadowed, **self._kept(route)}
        rules = self.rules.routing
        model_id = rules.route_model_ids.get(route.route) if rules is not None else None
        if rules is not None and route.route != "default" and model_id:
            update.update(
                selected_model_id=model_id, selected_effort=rules.route_efforts.get(route.route)
            )
        return update

    async def _shadowed(
        self, messages: Sequence[BaseMessage], classifying: asyncio.Future[Route] | None
    ) -> dict[str, JsonValue]:
        """What the classifier says about the thread's first request, for the trace; the
        run's model is untouched. A failure, no task type from Jev, or a message that asks
        for nothing leaves it for a later turn."""
        rules = self.rules.routing
        if rules is not None and rules.preclassified_route is not None:
            pre = Route(
                rules.preclassified_route,
                persist=rules.preclassified_persist,
                answers=dict(rules.preclassified_answers),
            )
            self._backend.run.classified = pre.trace_metadata
            return {_SHADOWED: True} if pre.task_type not in (None, TaskRoute.NO_TASK) else {}
        try:
            classified = await (classifying or self._classifier.classify(messages))
        except Exception:
            logger.warning("Could not classify the thread's request", exc_info=True)
            return {}
        self._backend.run.classified = classified.trace_metadata
        return {_SHADOWED: True} if classified.task_type not in (None, TaskRoute.NO_TASK) else {}

    @staticmethod
    def _kept(route: Route) -> dict[str, JsonValue]:
        """The route for the thread's later runs, or else for this run alone."""
        if route.persist:
            return {"model_route": route.route}
        return {"model_route_attempted_for": run_id()}

    async def _route(
        self,
        held: Mapping[str, object],
        messages: Sequence[BaseMessage],
        classifying: Awaitable[Route] | None = None,
    ) -> Route | None:
        """The route and whether it should be kept beyond this run."""
        rules = self.rules.routing
        if rules is None:
            return None
        requested = held.get("requested_model")
        stored = kept_route(held.get("model_route"))
        persist = True
        if isinstance(requested, str) and requested:
            route = "default"
        elif rules.mode is None:
            route = "default"
        elif stored is not None and not (rules.mode == "auto" and stored == "default"):
            # A thread that ran before routing kept `default`; once routed, it is classified.
            route = stored
        elif rules.mode == "fast":
            route = "fast"
        elif held.get("model_route_attempted_for") == run_id():
            return None
        elif rules.preclassified_route is not None:
            pre = Route(
                rules.preclassified_route,
                persist=rules.preclassified_persist,
                answers=dict(rules.preclassified_answers),
            )
            route, persist = pre.route, pre.persist
            self._backend.run.classified = pre.trace_metadata
        else:
            classified = await (classifying or self._classifier.classify(messages))
            route, persist = classified.route, classified.persist
            self._backend.run.classified = classified.trace_metadata
        if rules.mode == "auto" or requested:
            model_id = requested if requested else rules.route_model_ids.get(route)
            if isinstance(model_id, str) and model_id:
                get_stream_writer()({"type": "model_routed", "route": route, "model_id": model_id})
        return Route(route=route, persist=persist)

    def _system_prompt(self, held: Mapping[str, object]) -> tuple[str, str, str]:
        """The shared, execution and thread partitions of the cached prompt."""
        rendered = held.get("rendered_system_prompt")
        rest = rendered if isinstance(rendered, str) else ""
        parts: list[str] = []
        for keys in (
            ("rendered_thread_prompt",),
            ("rendered_execution_prompt", "rendered_workspace_prompt"),
        ):
            part = next((held[key] for key in keys if key in held), None)
            part = part if isinstance(part, str) and rest.endswith(part) else ""
            rest = rest.removesuffix(part).rstrip()
            parts.append(part)
        thread, execution = parts
        sections = [self.rules.deployment_prompt, rest]
        return "\n\n".join(section for section in sections if section), execution, thread

    def _hidden(self, held: Mapping[str, object]) -> list[str]:
        hidden = set(self.rules.hidden_tools)
        for key, tools in self.rules.hidden_unless.items():
            if not held.get(key):
                hidden.update(tools)
        return sorted(hidden)

    @property
    def _guards(self) -> set[str]:
        """The senders of the loop's own nudges, which do not start a new turn."""
        reply = self.rules.reply
        return {reply.nudge_sender} if reply is not None and reply.nudge_sender else set()

    async def after_model(self, state: Mapping[str, object]) -> PhaseResult:
        """Ask again for the reply an answer owes."""
        messages = state.get("messages")
        last = messages[-1] if isinstance(messages, list) and messages else None
        if not isinstance(last, AIMessage) or last.tool_calls:
            return PhaseResult()
        held = _held(state)
        update: dict[str, JsonValue] = {}
        if is_model_failure_reply(last):
            # Asking the model again would wait out the same outage or refusal: what was
            # written for it is the run's answer.
            if self.rules.reply is not None and held.get("reply_surface") == "slack":
                await self._reply_on_behalf(state, content_text(last.content))
            return PhaseResult(update={"reply_nudges": 0})
        if self.rules.reply is not None:
            return await self._reply(self.rules.reply, state, held, update)
        return PhaseResult(update=update)

    def _nudge(self, rules: Nudging, state: Mapping[str, object]) -> list[dict[str, JsonValue]]:
        seen = {content_text(message.content) for message in visible_messages(state)}
        added = [
            harness_message(
                text, message_id=str(uuid.uuid4()), source="run_nudge", provenance=provenance
            )
            for text, provenance in rules.asked
            # An introduction the model still sees is not made twice.
            if not (
                text in seen
                and (stamped := provenance or Provenance.of(HumanMessage(content=text)))
                and stamped.kind == "context"
            )
        ]
        return _json_dicts.validate_python(messages_to_dict(added))

    def moved_to_web(self, state: Mapping[str, object]) -> dict[str, JsonValue] | None:
        """The held state that sends a Slack run's answers to the web once a person asked
        there: a follow-up the run took while it ran (MDA's steering), as the handoff notice
        sent with it says. ``None`` when they stay where they are."""
        if self.rules.reply is None or _held(state).get("reply_surface") != "slack":
            return None
        if not _Turn(_messages(state), self._guards).asked_on_web:
            return None
        return {"reply_surface": "web", "reply_nudges": 0}

    async def _reply(
        self,
        rules: ReplyRules,
        state: Mapping[str, object],
        held: Mapping[str, object],
        update: dict[str, JsonValue],
    ) -> PhaseResult:
        if held.get("reply_surface") != "slack":
            return PhaseResult(update=update)
        if (moved := self.moved_to_web(state)) is not None:
            return PhaseResult(update={**update, **moved})
        turn = _Turn(_messages(state), self._guards)
        if self._replied(rules, turn, self._backend.run.wakeup_calls):
            return PhaseResult(update={**update, "reply_nudges": 0})
        nudges = held.get("reply_nudges")
        asked = nudges if isinstance(nudges, int) else 0
        if asked < rules.max_nudges:
            return PhaseResult(
                update={**update, "reply_nudges": asked + 1},
                messages=self._nudge(rules, state),
                jump_to="model",
            )
        # Silence is the one outcome the person cannot recover from.
        await self._reply_on_behalf(state, turn.last_answer())
        return PhaseResult(update={**update, "reply_nudges": 0})

    async def _reply_on_behalf(self, state: Mapping[str, object], text: str) -> None:
        if not text:
            logger.warning("Nothing to post on the model's behalf: it wrote no text this turn")
            return
        reply = run_call(ReplyOnBehalf, run_id(), state, text=text)
        await call(self._backend, REPLY_ON_BEHALF, reply)

    @staticmethod
    def _replied(rules: ReplyRules, turn: _Turn, wakeup_calls: Collection[str] = ()) -> bool:
        """Whether this turn answered the person, said no reply is needed, or yielded to a wakeup."""
        # A result that says a completion reply is owed still needs one: no "no reply".
        owed = turn.owes_completion()
        answered = {rules.no_reply_tool, *rules.replies} - (
            {rules.no_reply_tool} if owed else set()
        )
        call_ids = {
            str(tool_call.get("id"))
            for tool_call in turn.calls()
            if tool_call.get("name") in answered
            or (
                tool_call.get("name") == rules.tool
                and isinstance(args := tool_call.get("args"), Mapping)
                # An acknowledgement is not an answer.
                and args.get("response_type") == "final"
            )
        }
        if turn.succeeded(call_ids):
            return True
        return not owed and RunLoop._has_trailing_wakeup(rules, turn, wakeup_calls)

    @staticmethod
    def _has_trailing_wakeup(rules: ReplyRules, turn: _Turn, wakeup_calls: Collection[str]) -> bool:
        """Whether the turn's last non-progress tool step scheduled a wakeup."""
        for batch in reversed(turn.call_batches()):
            non_progress = [
                tool_call
                for tool_call in batch
                if not (
                    tool_call.get("name") == rules.tool
                    and isinstance(args := tool_call.get("args"), Mapping)
                    and args.get("response_type") == "progress"
                )
            ]
            if not non_progress:
                continue
            return any(
                str(tool_call.get("id")) in wakeup_calls
                or (
                    rules.is_wakeup(tool_call.get("name"), tool_call.get("args"))
                    and turn.succeeded({str(tool_call.get("id"))})
                )
                for tool_call in non_progress
            )
        return False

    def after_agent(self, state: Mapping[str, object]) -> None:
        """Ask for the graph's own end-of-run work, then report the run's end.

        Both go out behind the run's reports, so the transcript has every reply and tool
        call before the end; one the backend cannot do takes none of the rest with it.
        """
        messages = _messages(state)
        current = run_id()
        outbox = self._backend.outbox
        failure = model_failure_kind(messages[-1]) if messages else None
        if messages and _LIMIT_MARKER in content_text(messages[-1].content):
            outbox.notify(STEP_LIMIT_REACHED, RunRequest(run_id=current))
        for work in self.rules.at_end:
            if work == "finish_scout_plan" and failure in _RETRIED_FAILURES:
                # Its retry plans this head once the model can be called again.
                continue
            if work == "settle_review_check":
                outbox.notify(SETTLE_REVIEW_CHECK, RunRequest(run_id=current))
            else:
                summary = _held(state).get("human_input_summary")
                finished = ScoutPlanEnd(
                    run_id=current,
                    human_input_summary=summary if isinstance(summary, str) else "",
                )
                outbox.notify(FINISH_SCOUT_PLAN, finished)
        replies = [
            # Usage reads only each reply's id, model and token counts.
            AIMessage(
                content="",
                id=message.id,
                usage_metadata=message.usage_metadata,
                response_metadata=message.response_metadata,
            )
            for message in messages
            if isinstance(message, AIMessage) and message.usage_metadata
        ]
        if failure is not None:
            self._backend.run.trace.update(
                {_END_REASON: _END_REASONS.get(failure, failure), "model_failure": failure}
            )
        ended = RunEnded(
            run_id=current,
            replies=_json_dicts.validate_python(messages_to_dict(replies)),
            invocation_id=self._backend.invocation_id,
            model_failure=failure,
        )
        outbox.notify(RUN_ENDED, ended)


def _messages(state: Mapping[str, object]) -> list[AnyMessage]:
    messages = state.get("messages")
    return list(messages) if isinstance(messages, list) else []
