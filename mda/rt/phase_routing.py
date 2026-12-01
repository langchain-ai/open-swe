"""Cache-preserving model changes at human requests and execution checkpoints."""

import hashlib
import json
import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import Literal

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_typesafe import Choice
from langsmith import trace
from pydantic import JsonValue
from runtime_api.catalog import ModelSpec, RunModels
from runtime_api.classifier import Jev, JevDecision
from runtime_api.provenance import Provenance
from runtime_api.route_questions import TaskRoute

from rt.gateway import RUN_GATEWAY
from rt.input_messages import input_message_text
from rt.prompts import prompt
from rt.routing_cache import RoutingCache

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PhaseDecision:
    route: str | None = None
    update: dict[str, JsonValue] = field(default_factory=dict)
    metadata: dict[str, JsonValue] = field(default_factory=dict)


class PhaseRouter:
    """Reconsiders an adaptive route without sacrificing a warm conversation prefix."""

    def __init__(self, jev: Jev | None = None) -> None:
        self._jev = jev or Jev(token=partial(RUN_GATEWAY.token, strict=True), model="jev-1.13.0")

    @staticmethod
    async def human_key(messages: Sequence[BaseMessage]) -> str | None:
        for message in reversed(messages):
            if not isinstance(message, HumanMessage):
                continue
            provenance = Provenance.of(message)
            if provenance is not None and provenance.human:
                return message.id or hashlib.sha256(message.text.encode()).hexdigest()
        return None

    @classmethod
    async def checkpoint(cls, messages: Sequence[BaseMessage]) -> str | None:
        human = await cls.human_key(messages)
        if human is None:
            return None
        for message in reversed(messages):
            if (
                isinstance(message, HumanMessage)
                and (provenance := Provenance.of(message)) is not None
                and provenance.human
            ):
                break
            if isinstance(message, ToolMessage) and message.name == "write_todos":
                if message.status != "error":
                    return f"{human}:plan:{message.tool_call_id}"
        return human

    @staticmethod
    async def context(messages: Sequence[BaseMessage], incumbent: str) -> str:
        conversation: list[dict[str, str]] = []
        requests: list[str] = []
        for message in reversed(messages):
            if isinstance(message, HumanMessage):
                provenance = Provenance.of(message)
                if provenance is not None and provenance.human:
                    limit = 1000 if requests else 4000
                    requests.append((input_message_text(message.content) or message.text)[:limit])
                    if len(requests) == 4:
                        break
        for message in messages[-32:]:
            if isinstance(message, HumanMessage):
                provenance = Provenance.of(message)
                if provenance is None or not provenance.human:
                    continue
                text = input_message_text(message.content) or message.text
            elif isinstance(message, AIMessage | ToolMessage):
                text = message.text
                if isinstance(message, AIMessage) and message.tool_calls:
                    text += json.dumps(message.tool_calls, default=str)
            else:
                continue
            conversation.append(
                {
                    "role": message.type,
                    "text": text[:1500] + text[-1500:] if len(text) > 3000 else text,
                }
            )
        return json.dumps(
            {
                "incumbent_route": incumbent,
                "request": requests[0] if requests else "",
                "previous_requests": requests[1:][::-1],
                "conversation": conversation[-16:],
            }
        )

    async def classify(self, messages: Sequence[BaseMessage], incumbent: str) -> str | None:
        questions = {
            **{
                name: Choice(
                    instructions=(
                        f"{prompt('phase-routing', section='instructions')}\n"
                        f"{question.instructions}"
                    ),
                    criteria=question.criteria,
                )
                for name, question in TaskRoute.questions(prompt).items()
            },
            "task_changed": Choice(
                instructions=prompt("phase-routing", section="instructions"),
                criteria={name: prompt("phase-routing", section=name) for name in ("yes", "no")},
            ),
        }
        decisions = {name: JevDecision() for name in questions}
        answers = await self._jev.choose(
            await self.context(messages, incumbent),
            questions=questions,
            decisions=decisions,
            min_confidence=0.60,
        )
        route = TaskRoute.route_for(answers["investigate"], answers["carve_out"])
        changed = answers["task_changed"]
        if route is None or changed not in {"yes", "no"}:
            return None
        if (
            changed == "no"
            and min(decisions[name].confidence or 0.0 for name in ("investigate", "carve_out"))
            < 0.70
        ):
            return incumbent
        return route

    @staticmethod
    async def supported(models: RunModels, incumbent: str) -> ModelSpec | None:
        balanced = models.routes.get("balanced")
        performance = models.routes.get("performance")
        if balanced is None or performance is None:
            return None
        if (await RoutingCache.retention(balanced)) is None or (
            await RoutingCache.retention(performance)
        ) is None:
            return None
        return balanced if incumbent == "balanced" else performance

    async def consider(
        self,
        held: Mapping[str, object],
        messages: Sequence[BaseMessage],
        models: RunModels,
        incumbent: Literal["balanced", "performance"],
    ) -> PhaseDecision:
        model = await self.supported(models, incumbent)
        checkpoint = await self.checkpoint(messages)
        if model is None or checkpoint is None:
            return PhaseDecision()
        previous = held.get("routing_phase")
        previous = previous if isinstance(previous, Mapping) else {}
        cache = await RoutingCache.predict(
            None if held.get("routing_cache_inflight") else held.get("routing_cache"),
            model,
            time.time(),
        )
        retry = (
            previous.get("decision") in {"deferred_warm_cache", "deferred_unknown_cache"}
            and cache == "cold"
        )
        if previous.get("checkpoint") == checkpoint and not retry:
            return PhaseDecision()
        human = await self.human_key(messages)
        if held.get("routing_switched_for") == human:
            return PhaseDecision()
        checks = previous.get("checks", 0) if previous.get("human") == human else 0
        checks = checks if isinstance(checks, int) and not isinstance(checks, bool) else 0
        if checks >= 3:
            return PhaseDecision(
                update={
                    "routing_phase": {
                        "checkpoint": checkpoint,
                        "human": human,
                        "checks": checks,
                        "decision": "classifier_budget_exhausted",
                    }
                },
                metadata={
                    "routing_decision": "classifier_budget_exhausted",
                    "routing_candidate_direction": "none",
                    "routing_cache_state": cache,
                },
            )
        try:
            classified = await self.classify(messages, incumbent)
        except Exception:
            logger.warning("Could not classify the routing phase", exc_info=True)
            classified = None
        candidate = classified in {"balanced", "performance"} and classified != incumbent
        direction = (
            ("upgrade" if classified == "performance" else "downgrade") if candidate else "none"
        )
        decision = "stay" if classified is not None else "classifier_unavailable"
        target: str | None = None
        metadata: dict[str, JsonValue] = {
            "routing_candidate_direction": direction,
            "routing_cache_state": cache,
        }
        if candidate:
            if cache != "cold":
                decision = "deferred_warm_cache" if cache == "warm" else "deferred_unknown_cache"
            else:
                decision, target = "switched", classified
        metadata["routing_decision"] = decision
        update: dict[str, JsonValue] = {
            "routing_phase": {
                "checkpoint": checkpoint,
                "human": human,
                "checks": checks + 1,
                "decision": decision,
            },
        }
        if target is not None:
            update["routing_switched_for"] = human
        async with trace(
            "phase_routing_decision", inputs={"incumbent_route": incumbent}, metadata=metadata
        ) as classified:
            classified.end(outputs={"route": target or incumbent})
        return PhaseDecision(target, update, metadata)
