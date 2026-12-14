"""The route a thread's model calls take, as the classifier reads the person's request.

The backend's ``classify_route`` (``openswe/middleware/model_selection.py``), moved here
so a turn's route costs no call to the backend. Jev (``runtime_api.classifier``) calls the
gateway with the run's own credential (``rt.gateway``), so routing a person's turn bills
the same budget as the turn's model calls. The backend
keeps its own for the runs it answers from their plan. Both ask the questions in
``runtime_api.route_questions``, worded by ``prompts/model-selection``, which
``tests/agent/test_mda_routing_prompts.py`` checks against the backend's.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from time import perf_counter

from langchain_core.messages import HumanMessage
from pydantic import JsonValue
from runtime_api.classifier import Jev
from runtime_api.provenance import Provenance
from runtime_api.route_questions import TaskDecision, TaskRoute

from rt.gateway import RUN_GATEWAY
from rt.input_messages import input_message_text
from rt.prompts import prompt


@dataclass(frozen=True)
class Route:
    # One of ``ROUTES``, or ``default``.
    route: str
    # False when the classifier could not decide; the run uses the route for this run
    # only, so a later turn classifies again instead of keeping a fallback.
    persist: bool = True
    # What Jev said the request is, by question, which the trace records. Not part of the
    # route itself, so two routes compare equal without them.
    answers: dict[str, str] = field(default_factory=dict, compare=False)
    # How Jev reached its answers and how long it took, when this run asked it.
    decision: TaskDecision | None = field(default=None, compare=False)
    latency_ms: float | None = field(default=None, compare=False)

    @property
    def task_type(self) -> str | None:
        """What kind of task Jev said the request is; None where it was not asked or gave none."""
        return self.answers.get("task_type")

    @property
    def trace_metadata(self) -> dict[str, JsonValue]:
        """Jev's answers for the turn's trace, with how sure it was and how long it took."""
        metadata: dict[str, JsonValue] = {
            f"jev_{question}": choice for question, choice in self.answers.items()
        }
        if self.decision is not None:
            for question, confidence in self.decision.confidence.items():
                metadata[f"jev_{question}_confidence"] = round(confidence, 3)
            for question, outcome in self.decision.outcomes.items():
                metadata[f"jev_{question}_outcome"] = outcome
            if self.decision.error is not None:
                metadata["jev_error"] = self.decision.error
        if self.latency_ms is not None:
            metadata["jev_latency_ms"] = self.latency_ms
        return metadata


# Jev as the run in progress: the person's login when its model calls use it, else this
# deployment's key, which ``RunGateway.token`` falls back to itself.
RUN_JEV = Jev(token=RUN_GATEWAY.token)


class RouteClassifier:
    """Routes the person's latest request by how open-ended it is."""

    @staticmethod
    def latest_task(messages: Sequence[object]) -> str:
        """The person's own request, skipping injected context envelopes.

        Context blocks (sender metadata, dynamic context) are appended as
        ``HumanMessage``s after the real input, so the newest ``HumanMessage`` is
        usually machine-authored. Only a message whose provenance says a person wrote it
        carries a request. A run no person started (a schedule, a merged pull request's
        rollout check, a background event) has none; its task is the latest event sent
        to it.
        """
        plain = ""
        event = ""
        for message in reversed(messages):
            if not isinstance(message, HumanMessage):
                continue
            content = message.content
            if (provenance := Provenance.of(message)) is not None:
                if provenance.human:
                    return input_message_text(content) or ""
                if not event and provenance.kind == "system":
                    event = input_message_text(content) or ""
                continue
            text = message.text
            if plain or not isinstance(text, str) or "<dynamic-context" in text:
                continue
            if "<input-message" not in text:
                plain = text
        return plain or event

    async def classify(self, messages: Sequence[object]) -> Route:
        """The route the person's latest request takes; ``default`` for this run alone when
        the classifier cannot say."""
        started = perf_counter()
        decision = await TaskRoute.decide(self.latest_task(messages), prompt=prompt, jev=RUN_JEV)
        latency_ms = round((perf_counter() - started) * 1000, 1)
        route, persist = (
            ("default", False) if decision.route is None else (decision.route, decision.persist)
        )
        return Route(
            route,
            persist=persist,
            answers=decision.answers,
            decision=decision,
            latency_ms=latency_ms,
        )
