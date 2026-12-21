"""What every model call here sends the provider, how long it may take, and what
happens when the provider fails it.

A thread's history is replayed to the provider on every call, and to whichever
provider routing or the fallback picks, so a block one provider wrote can break
every later call on another. A provider stall that never raises would park the
run with nothing for the retry or the fallback to react to. langchain-openai and
langchain-anthropic's ``stream_chunk_timeout`` ends only a stream that sends no events at
all: any provider event restarts it, even one the integration drops without output. A
main-agent OpenAI attempt is also cut once its stream stops delivering output.
Anthropic's prompt cache is marked here too, where the call's real model is known.

A call the provider fails transiently goes again, alternating between the call's
model and its fallback with a growing wait between attempts. Both providers can be
routed through the same LLM Gateway, so a gateway outage takes out the
"cross-provider" fallback too, and a single immediate failover cannot ride out even
a short shared outage (the gateway's 502 page says "try again in 30 seconds"). Once
every attempt failed, the run ends with a message saying so instead of a crash: its
progress is checkpointed, so the person can start it again.

A provider can also refuse a reply or cut it off at its output limit, both as an
answer rather than an error, or block the request by policy with an error (OpenAI's
cybersecurity flag is a 400). A refusal or block is not sent to the other provider: the
person picked this model, so they hear that its provider declined rather than getting
another model's answer. The run ends with a reply saying so that keeps what the model
wrote; a reply cut off at
the output limit is logged, a subagent's says so to the agent that delegated, and a
main-agent reply cut off without tool calls nudges the model to continue. A reply the
provider ended at a tool call it could not complete goes once more to the model, then
fails the attempt, so the fallback takes the turn or the run ends saying why instead of
silently.
"""

import asyncio
import logging
import random
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from typing import Any, Final

import anthropic
import httpx2
import openai
from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain.agents.middleware.types import (
    AgentState,
    ModelCallResult,
    ModelRequest,
    ModelResponse,
)
from langchain_anthropic import ChatAnthropic
from langchain_anthropic.middleware import AnthropicPromptCachingMiddleware
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.exceptions import ModelError, ModelRefusalError
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    AnyMessage,
    BaseMessage,
    HumanMessage,
    InvalidToolCall,
    ToolCall,
    ToolMessage,
)
from langchain_core.tools import BaseTool, Tool
from langchain_fireworks import ChatFireworks
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_openai import ChatOpenAI
from langgraph.runtime import Runtime
from pydantic import BaseModel, Field, ValidationError
from runtime_api.gateway_auth import GatewayFailure
from runtime_api.model_errors import (
    MODEL_FAILURE_REPLY_KEY,
    classify_exception,
    custom_model_failure_reply,
    exception_fields,
)
from runtime_api.models import MODEL_CALL_BUDGET, GatewayModelRoute
from runtime_api.provenance import Provenance

from rt.backend import harness_message
from rt.gateway import RUN_GATEWAY, GatewaySignInRequired
from rt.input_messages import Fields
from rt.message_times import MessageTimesMiddleware
from rt.model_retries import (
    ModelCallTimeoutError,
    ModelOutput,
    ModelProgress,
    ModelRetriesMiddleware,
    watching,
)
from rt.models import calls_openai
from rt.prompts import prompt
from rt.tracing import MIDDLEWARE_TRACE_POLICY, TurnTrace

logger = logging.getLogger(__name__)

# One attempt on one model, its own retries and reasoning included.
MODEL_CALL_TIMEOUT_SECONDS: Final = 900.0
# Each main-agent attempt on OpenAI within that. Its replies finish well inside it; one
# still streaming past it has run away (the same request, retried, answers in seconds).
# Its output keeps arriving, so ``stream_chunk_timeout`` never ends it; this does.
# Other providers' long replies are real, so their attempts have no deadline of their own.
OPENAI_ATTEMPT_TIMEOUT_SECONDS: Final = 150.0
# How long such an attempt's stream may go without text, a reasoning summary or a tool
# call before it is cut, within that deadline. A stream can keep sending events that
# carry none (Responses ``in_progress``, raw reasoning deltas langchain-openai drops),
# which keeps ``stream_chunk_timeout`` from firing while nothing reaches the run. A
# healthy reply streams its reasoning summary, then text or tool calls; the window
# leaves room for the silent stretches between summary parts at high effort.
OPENAI_ATTEMPT_NO_OUTPUT_SECONDS: Final = 90.0
# How long the stream may take from its first chunk to its first output. That chunk is
# usually Responses ``created``, sent before prefill and hidden reasoning, which on a
# long thread at high effort can outlast the window between outputs.
OPENAI_ATTEMPT_FIRST_OUTPUT_SECONDS: Final = 180.0
# A tool call whose streamed arguments end in this much unbroken whitespace has run away.
# A JSON string carries a newline as the escape ``\n``, so indented code stays far below
# it (under 60 in production calls); a model that ended its string early with a bare ``"``
# streams spaces and tabs between JSON tokens, about 220 a second, until something stops it.
RUNAWAY_WHITESPACE_CHARS: Final = 1_000
# How much of a cut tool call's arguments its shape is measured over.
_ARGS_TAIL_CHARS: Final = 1_000
_ESCAPED_WHITESPACE: Final = re.compile(r"\\[ntr]")
_EVAL_TOOL: Final = "eval"
_EVAL_CODE_ARG: Final = "code"
_EVAL_LABEL_ARG: Final = "display_description"
_CUSTOM_TOOL_ARG: Final = "__arg1"
_CUSTOM_TOOL_TYPE: Final = "custom_tool"
_CUSTOM_TOOL_CALL_TYPE: Final = "custom_tool_call"
_CUSTOM_TOOL_OUTPUT_TYPE: Final = "custom_tool_call_output"
# As the in-process graphs': a tool call can outlast the 5m default between model calls.
PROMPT_CACHE_TTL: Final = "1h"
# Bindings nest a few deep at most; the bound stops a self-referencing chain.
_MAX_BINDINGS: Final = 10
_SUBAGENT_TIMED_OUT: Final = "This subagent could not finish: its model call timed out."
_SUBAGENT_CUT_OFF: Final = (
    "This subagent's reply was cut off at the model's output limit ({stop_reason})"
)
# A reply the provider stopped at its output limit, by where each provider says so:
# Anthropic's ``stop_reason``, Chat Completions' (and Fireworks') ``finish_reason``,
# and Gemini's ``finish_reason`` (``MAX_TOKENS``).
# The Responses API marks it ``incomplete`` instead.
_OUTPUT_LIMIT_STOPS: Final[dict[str, frozenset[str]]] = {
    "stop_reason": frozenset({"max_tokens"}),
    "finish_reason": frozenset({"length", "MAX_TOKENS"}),
}
_SUBAGENT_MALFORMED_CALL: Final = (
    "This subagent's reply ended at a tool call the provider could not complete"
    " ({finish_reason}), so the call never ran"
)
_OUTPUT_LIMIT_SOURCE: Final = "output_limit"
_OUTPUT_LIMIT_SENDER: Final = Provenance.harness(_OUTPUT_LIMIT_SOURCE).sender
_OUTPUT_LIMIT_CONTINUE: Final = "output-limit-continue:"
_MAX_OUTPUT_LIMIT_CONTINUATIONS: Final = 2

# Seconds waited before each attempt after the first; one more attempt than delays.
# The first failover is immediate: one provider's outage should not delay the other.
# Later waits grow past the ~30s the gateway's 502 page asks for. Each attempt also
# gets the model's own retries (``rt.model_retries``), and all of them
# together end within ``MODEL_CALL_BUDGET``, well before the backend takes the run
# for stalled.
BACKOFF_SCHEDULE: Sequence[float] = (0.0, 5.0, 15.0, 30.0, 45.0)
MODEL_OUTAGE_MESSAGE: Final = (
    "I wasn't able to reach the language model providers after several retries "
    "(both the primary and fallback models returned transient errors, e.g. "
    "502/503/overloaded). This is a temporary provider or gateway outage, not a "
    "problem with your task. My progress so far has been saved — please retrigger "
    "the run in a few minutes to continue."
)
MODEL_REFUSAL_MESSAGE: Final = (
    "{provider} blocked {reply}. Asking the same thing again will likely be "
    "blocked too: rephrase the request or pick a different model, then retry."
)


def _provider_name(model: object) -> str:
    """Who to name as having declined a reply."""
    model = _chat_model(model)
    if calls_openai(model):
        name = "OpenAI"
    elif isinstance(model, ChatAnthropic):
        name = "Anthropic"
    elif isinstance(model, ChatFireworks):
        name = "Fireworks"
    else:
        return "The model provider"
    return f"The model provider ({name})"


RETRYABLE_STATUS_CODES: Final = frozenset({408, 409, 425, 429, 500, 502, 503, 504, 529})
_TRANSIENT_EXCEPTIONS: Final[tuple[type[BaseException], ...]] = (
    anthropic.APIConnectionError,
    anthropic.APITimeoutError,
    anthropic.RateLimitError,
    anthropic.InternalServerError,
    openai.APIConnectionError,
    openai.APITimeoutError,
    openai.RateLimitError,
    openai.InternalServerError,
    httpx2.TransportError,
    # A model call's deadline too: a wedged call is where the other provider helps most.
    TimeoutError,
)


_GATEWAY_POLICY_BLOCK: Final = "request blocked by gateway policies:"


class _BlockingPolicy(BaseModel):
    id: str
    name: str
    policy_type: str = ""

    def label(self) -> str:
        """How the reply names the policy.

        A policy the gateway creates for each person, such as a per-person Robin
        budget, is named after that person's id, which tells nobody anything, so it
        goes by its own ID alone.
        """
        try:
            uuid.UUID(self.name)
        except ValueError:
            return f"`{self.name}` (ID {self.id})" if self.id else f"`{self.name}`"
        return f"ID {self.id}" if self.id else "unnamed"


class GatewayPolicyBlock(BaseModel):
    """Which gateway spend caps blocked a call, as the gateway's 402 names them."""

    blocking_policies: list[_BlockingPolicy] = []
    limit_windows: list[str] = []
    scopes: list[str] = []
    # How many policies of any kind blocked the call; ``blocking_policies`` keeps only
    # the spend caps.
    blocked_by: int = Field(default=0, exclude=True)

    @classmethod
    def of(cls, exc: BaseException) -> GatewayPolicyBlock | None:
        """The block a gateway spend-cap 402 anywhere in the error's causes reports.

        Gemini's SDK error wraps it; OpenAI's and Anthropic's are it.
        """
        seen: set[int] = set()
        error: BaseException | None = exc
        while error is not None and id(error) not in seen:
            seen.add(id(error))
            status = getattr(error, "status_code", None)
            if not isinstance(status, int):
                status = getattr(error, "code", None)
            reason = _provider_message(error) if status == 402 else ""
            if _GATEWAY_POLICY_BLOCK in reason.lower():
                headers = getattr(getattr(error, "response", None), "headers", None)
                header = headers.get("x-langsmith-gateway-metadata") if headers else None
                return cls._read(header if isinstance(header, str) else None, reason)
            error = error.__cause__ or error.__context__
        return None

    @classmethod
    def _read(cls, header: str | None, reason: str) -> GatewayPolicyBlock:
        try:
            block = cls.model_validate_json(header) if header else cls()
        except ValidationError:
            logger.warning("Unreadable gateway metadata on a policy block")
            block = cls()
        spend_caps = [p for p in block.blocking_policies if p.policy_type in {"", "spend_cap"}]
        if not spend_caps:
            start = reason.lower().find(_GATEWAY_POLICY_BLOCK)
            names = reason[start + len(_GATEWAY_POLICY_BLOCK) :] if start >= 0 else ""
            spend_caps = [
                _BlockingPolicy(id="", name=name.strip())
                for name in names.split(",")
                if name.strip()
            ]
        return block.model_copy(
            update={
                "blocking_policies": spend_caps,
                "blocked_by": len(block.blocking_policies),
            }
        )

    def robin_budget(self) -> bool:
        """Whether the person's Robin budget alone blocked the call.

        Its per-person policy matches Robin's agent, the person it acts for, and the
        Auto route header (``X-Gateway-Model-Route: auto``), and may also match the
        agent's environment. Any other policy blocking too, such as an organization's
        cap or a model restriction, means picking a model may not get past it, so that
        is not this case.

        A gateway that names the route-header matcher reports it as ``model_route``;
        otherwise it is ``custom_header``, as any custom-header matcher is. Then a
        per-person cap on Robin's ``X-Gateway-Service`` header would look the same, a
        policy nobody has set up.
        """
        scopes = set(self.scopes) - {"agent_environment"}
        return self.blocked_by == len(self.blocking_policies) == 1 and scopes in (
            {"agent", "user", "model_route"},
            {"agent", "user", "custom_header"},
        )

    def own_limit(self) -> bool:
        """Whether the gateway reports only user-scoped spend caps."""
        return bool(self.blocking_policies) and set(self.scopes) == {"user"}

    def message(self, route: GatewayModelRoute) -> str:
        window = ", ".join(self.limit_windows)
        if route == "auto" and self.robin_budget():
            return (
                "You've reached your Robin budget"
                + (f" for the {window} window" if window else "")
                + ", which covers threads on Auto. To keep going now, pick a specific "
                "model for this thread: that bills your own LangSmith model limit "
                "instead. Or ask a LangSmith organization admin to raise your Robin "
                "budget. Sending the same request again will not resolve the limit."
            )
        if route == "default" and self.own_limit():
            return (
                "You've reached your own LangSmith model limit"
                + (f" for the {window} window" if window else "")
                + ", which covers threads where you pick a specific model. To keep "
                "going now, switch this thread to Auto: that bills your separate Robin "
                "budget instead. Or ask a LangSmith organization admin to raise your "
                "limit. Sending the same request again will not resolve the limit."
            )
        details = (
            ["policy " + ", ".join(p.label() for p in self.blocking_policies)]
            if self.blocking_policies
            else []
        )
        if self.limit_windows:
            details.append(", ".join(self.limit_windows) + " window")
        if self.scopes:
            details.append(", ".join(self.scopes) + " scope")
        return (
            "The model gateway blocked this request because a spending limit was reached"
            + (": " + "; ".join(details) if details else "")
            + ". Ask a LangSmith organization admin to review "
            + {0: "the gateway's cost policies", 1: "that policy"}.get(
                len(self.blocking_policies), "those policies"
            )
            + " and usage before retrying. Sending the same request again will not "
            "resolve the limit."
        )


def _chat_model(model: object) -> object:
    """The chat model under any bindings around it."""
    for _ in range(_MAX_BINDINGS):
        bound = getattr(model, "bound", None)
        if bound is None or bound is model:
            break
        model = bound
    return model


def _replayable(
    block: object, model: object, *, drop_reasoning: bool = False, drop_thinking: bool = False
) -> bool:
    if not isinstance(block, dict):
        return True
    if drop_reasoning and block.get("type") == "reasoning":
        return False
    if isinstance(model, ChatAnthropic) and block.get("type") == "thinking":
        # Anthropic rejects an empty thinking block, one without a signature, and
        # another provider's, such as Gemini's thoughts.
        return not drop_thinking and bool(block.get("thinking") and block.get("signature"))
    if block.get("type") == _CUSTOM_TOOL_CALL_TYPE:
        # Elsewhere the call replays from the message's tool calls.
        return FreeformEvalMiddleware.applies_to(model)
    return True


def _for_provider(message: AnyMessage, model: object) -> AnyMessage:
    if not isinstance(message, AIMessage):
        return message
    update: dict[str, object] = {}
    if isinstance(message.content, list):
        drop_reasoning = False
        if isinstance(model, ChatOpenAI):
            source_model = message.response_metadata.get(
                "model_name"
            ) or message.response_metadata.get("model")
            if isinstance(source_model, str):
                target_is_xai = model.model_name.startswith("grok-") or (
                    model.openai_api_base or ""
                ).rstrip("/").endswith("/xai/v1")
                # OpenAI and xAI both use ChatOpenAI Responses API, but each rejects the other's encrypted reasoning.
                drop_reasoning = source_model.startswith("grok-") != target_is_xai
        source_provider = message.response_metadata.get("model_provider")
        drop_thinking = source_provider not in (None, "anthropic")
        content = [
            block
            for block in message.content
            if _replayable(block, model, drop_reasoning=drop_reasoning, drop_thinking=drop_thinking)
        ]
        if len(content) != len(message.content):
            update["content"] = content
    if isinstance(model, ChatFireworks) and "function_call" in message.additional_kwargs:
        # The gateway rejects the legacy field, which ChatFireworks forwards even
        # beside `tool_calls`.
        update["additional_kwargs"] = {
            k: v for k, v in message.additional_kwargs.items() if k != "function_call"
        }
    return message.model_copy(update=update) if update else message


def _in_call_order(messages: Sequence[AnyMessage]) -> list[AnyMessage]:
    """Each parallel batch's results in the order of its tool calls.

    They land in completion order, and the provider's prompt cache is a byte-prefix
    match: one swapped pair re-prefills everything after it on a later run.
    """
    ordered: list[AnyMessage] = []
    index = 0
    while index < len(messages):
        message = messages[index]
        ordered.append(message)
        index += 1
        if not isinstance(message, AIMessage) or len(message.tool_calls) < 2:
            continue
        positions: dict[str, int] = {}
        for position, call in enumerate(message.tool_calls):
            if call["id"]:
                positions.setdefault(call["id"], position)
        start = index
        while index < len(messages) and isinstance(messages[index], ToolMessage):
            index += 1
        ordered.extend(
            sorted(
                messages[start:index],
                key=lambda result: positions.get(
                    getattr(result, "tool_call_id", ""), len(positions)
                ),
            )
        )
    return ordered


def _is_legacy_httpx_transport_error(exc: BaseException) -> bool:
    return exc.__class__.__module__.partition(".")[0] == "httpx" and any(
        cls.__name__ == "TransportError" and cls.__module__.partition(".")[0] == "httpx"
        for cls in exc.__class__.__mro__
    )


def is_transient(exc: BaseException) -> bool:
    """Whether another attempt, on this provider or the other, may succeed."""
    if GatewayFailure.of(exc) is not None:
        return False
    if isinstance(exc, _TRANSIENT_EXCEPTIONS) or _is_legacy_httpx_transport_error(exc):
        return True
    if isinstance(exc, ModelError):
        return exc.is_retryable
    # Catches OverloadedError (529) and other 5xx/429 surfaced as APIStatusError.
    if isinstance(exc, (anthropic.APIStatusError, openai.APIStatusError)):
        status = getattr(exc, "status_code", None)
        if isinstance(status, int) and status in RETRYABLE_STATUS_CODES:
            return True
    if type(exc) is openai.APIError:
        return classify_exception(exc) == "provider_overloaded"
    return False


def _error_body(exc: BaseException) -> dict[str, Any]:
    body = getattr(exc, "body", None)
    return body if isinstance(body, dict) else {}


def _nested_str(data: dict[str, Any], *keys: str) -> str | None:
    current: Any = data
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current if isinstance(current, str) and current else None


def _provider_message(exc: BaseException) -> str:
    """The provider's own error message, whichever SDK raised it."""
    if isinstance(exc, (anthropic.APIStatusError, openai.APIStatusError)):
        body = _error_body(exc)
        # Anthropic keeps the {"error": {...}} wrapper in `body`; OpenAI unwraps it.
        return _nested_str(body, "error", "message") or _nested_str(body, "message") or str(exc)
    # Gemini's errors keep it in `message`.
    message = getattr(exc, "message", None)
    return message if isinstance(message, str) and message else str(exc)


def model_access_message(exc: BaseException, *, route: GatewayModelRoute) -> str | None:
    """What to tell the person when the workspace may not use the call's model."""
    # The login lapsed between the call's check and a request's own auth, which raises
    # inside the provider's client.
    seen: BaseException | None = exc
    visited: set[int] = set()
    while seen is not None and id(seen) not in visited:
        if isinstance(seen, GatewaySignInRequired):
            return str(seen)
        visited.add(id(seen))
        seen = seen.__cause__ or seen.__context__
    if (block := GatewayPolicyBlock.of(exc)) is not None:
        return custom_model_failure_reply("spend_limit_reached") or block.message(route)
    if (failure := GatewayFailure.of(exc)) is not None:
        return failure.access_message
    if isinstance(exc, anthropic.BadRequestError):
        body = _error_body(exc)
        if _nested_str(body, "error", "details", "error_code") == "model_not_available":
            provider_message = _nested_str(body, "error", "message") or str(exc)
            return (
                "The selected Anthropic model is not available to this workspace. "
                f"Anthropic returned: {provider_message} "
                "Choose a different model or update the workspace's Anthropic access and retry."
            )
    if isinstance(exc, (openai.BadRequestError, openai.NotFoundError)):
        body = _error_body(exc)
        if _nested_str(body, "error", "code") in {"model_not_found", "model_not_available"}:
            provider_message = _nested_str(body, "error", "message") or str(exc)
            return (
                "The selected OpenAI model is not available to this workspace. "
                f"OpenAI returned: {provider_message} "
                "Choose a different model or update the workspace's OpenAI access and retry."
            )
    return None


def _ignore(_on_fallback: bool) -> None:
    return None


async def call_with_fallback(
    request: ModelRequest,
    handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    fallback: Callable[[], BaseChatModel] | None,
    *,
    attempting: Callable[[bool], None] = _ignore,
    backoff_schedule: Sequence[float] | None = None,
    budget: timedelta = MODEL_CALL_BUDGET,
) -> ModelResponse:
    """``request``, and again while it fails transiently, alternating with ``fallback``.

    Without a fallback the call is made once. ``attempting`` hears before each attempt
    after the first whether it goes to the fallback; a fallback that cannot be built
    leaves the retries to the call's own model. A provider that refuses the workspace
    the model answers with why; any other error that is not transient raises at once.
    A refused reply or a request the provider blocks by policy is not sent to the other
    model: it answers at once with what the model wrote and that its provider blocked the
    rest.
    Once the attempts or ``budget`` run out, the outage message answers instead.
    """
    if (unavailable := await RUN_GATEWAY.unavailable()) is not None:
        return _failure_reply(unavailable, "model_access")
    schedule = (
        tuple(BACKOFF_SCHEDULE if backoff_schedule is None else backoff_schedule)
        if fallback is not None
        else ()
    )
    clock = asyncio.get_running_loop()
    deadline = clock.time() + budget.total_seconds()
    fallback_request: ModelRequest | None = None
    fallback_unbuilt = True
    last: BaseException | None = None
    made = 0
    for attempt in range(len(schedule) + 1):
        output = ModelOutput()
        attempt_request = request
        delay = 0.0
        if last is not None:
            delay = schedule[attempt - 1]
            delay += random.uniform(0, delay * 0.25) if delay > 0 else 0.0
            if clock.time() + delay >= deadline:
                break
        try:
            if attempt % 2 == 1 and fallback_unbuilt and fallback is not None:
                fallback_unbuilt = False
                try:
                    fallback_request = request.override(model=fallback())
                except Exception:
                    logger.exception("Could not build the fallback model")
            on_fallback = attempt % 2 == 1 and fallback_request is not None
            attempt_request = fallback_request if on_fallback and fallback_request else request
            if last is not None:
                attempting(on_fallback)
                if delay > 0:
                    await asyncio.sleep(delay)
            made += 1
            with output.tracking():
                async with asyncio.timeout_at(deadline):
                    return await handler(attempt_request)
        except Exception as exc:
            if (message := model_access_message(exc, route=await RUN_GATEWAY.route())) is not None:
                logger.warning(
                    "Model access error surfaced to the person",
                    extra={"model_access_error": {"error_type": type(exc).__name__}},
                )
                return _failure_reply(message, "model_access")
            refusal = exc if isinstance(exc, ModelRefusalError) else None
            if refusal is None and classify_exception(exc) == "model_refused":
                # A policy block of the request is handled as a refusal of its reply.
                refusal = ModelRefusalError(str(exc))
                refusal.__cause__ = exc
            if refusal is not None:
                logger.warning(
                    "Model refused the reply",
                    extra={"model_refusal": {"attempt": made, **exception_fields(exc)}},
                )
                # The reply that answers instead keeps what the model wrote. The other
                # provider is not asked: the person hears that this one declined.
                output.supersede()
                return _refusal_reply(refusal, attempt_request.model)
            if fallback is None or not is_transient(exc):
                raise
            # The next attempt answers instead: what this one streamed is taken back.
            output.supersede()
            logger.warning(
                "Model call failed transiently",
                extra={"model_call_retry": {"attempt": made, **exception_fields(exc)}},
            )
            last = exc
    assert last is not None  # every attempt failed, or the budget ran out after one
    logger.error(
        "Model call failed after retries across primary and fallback",
        exc_info=last,
        extra={"model_call_failure": {"attempts": made, **exception_fields(last)}},
    )
    return _failure_reply(MODEL_OUTAGE_MESSAGE, "outage")


def _refusal_reply(refusal: ModelRefusalError, model: object) -> ModelResponse:
    """The answer for a reply ``model``'s provider refused: what it wrote, then that it
    declined the rest."""
    provider = _provider_name(model)
    written = refusal.raw_message.text.strip() if refusal.raw_message is not None else ""
    if not written:
        return _failure_reply(
            MODEL_REFUSAL_MESSAGE.format(provider=provider, reply="this reply"), "refusal"
        )
    blocked = MODEL_REFUSAL_MESSAGE.format(provider=provider, reply="the rest of this reply")
    return _failure_reply(f"{written}\n\n{blocked}", "refusal")


def _failure_reply(text: str, kind: str) -> ModelResponse:
    """The answer for a call that could not be made, marked so the loop posts it as it is.

    It has its id before it reaches state, as a model's own reply does, and its send time,
    since no model call it answers for passes the call that times a reply.
    """
    reply = AIMessage(
        content=text, id=str(uuid.uuid4()), response_metadata={MODEL_FAILURE_REPLY_KEY: kind}
    )
    MessageTimesMiddleware.stamp([reply])
    return ModelResponse(result=[reply])


class _ModelCallGuard(AgentMiddleware):
    # Its request carries the whole conversation, which the model call's own trace has.
    trace_policy = MIDDLEWARE_TRACE_POLICY


class ReplayableHistoryMiddleware(_ModelCallGuard):
    """Send each call a history the provider it goes to accepts, in a stable order."""

    # Marks a Gemini reply Vertex AI wrote. Vertex rejects the request outright
    # ("Invalid thought signature") when history replays a signature Google AI Studio
    # issued, which every Gemini reply from before the move to Vertex carries.
    VERTEX_KEY: Final = "google_backend"
    _GEMINI_SIGNATURES: Final = "__gemini_function_call_thought_signatures__"

    @staticmethod
    def _calls_vertex(model: object) -> bool:
        return isinstance(model, ChatGoogleGenerativeAI) and bool(model.vertexai)

    @classmethod
    def _without_foreign_signatures(cls, message: AnyMessage) -> AnyMessage:
        """``message`` without thought signatures Vertex did not issue.

        Gemini accepts a function call without one in history: langchain-google-genai
        sends the documented skip-validation sentinel in its place.
        """
        if (
            not isinstance(message, AIMessage)
            or message.response_metadata.get("model_provider") != "google_genai"
            or message.response_metadata.get(cls.VERTEX_KEY) == "vertex"
        ):
            return message
        update: dict[str, object] = {}
        if cls._GEMINI_SIGNATURES in message.additional_kwargs:
            update["additional_kwargs"] = {
                k: v for k, v in message.additional_kwargs.items() if k != cls._GEMINI_SIGNATURES
            }
        if isinstance(message.content, list) and any(
            isinstance(block, dict)
            and (
                {"signature", "thought_signature"} & block.keys()
                or "signature" in (block.get("extras") or {})
            )
            for block in message.content
        ):
            content: list[str | dict[str, object]] = []
            for block in message.content:
                if not isinstance(block, dict):
                    content.append(block)
                    continue
                if block.get("type") == "function_call_signature":
                    continue
                block = {
                    k: v for k, v in block.items() if k not in ("signature", "thought_signature")
                }
                if isinstance(extras := block.get("extras"), dict) and "signature" in extras:
                    block["extras"] = {k: v for k, v in extras.items() if k != "signature"}
                if block.get("type") in ("text", "thinking") and not (
                    block.get("text") or block.get("thinking")
                ):
                    continue
                content.append(block)
            update["content"] = content
        return message.model_copy(update=update) if update else message

    @staticmethod
    def _context_order(messages: Sequence[AnyMessage]) -> list[AnyMessage]:
        """Keep personal context last within each uninterrupted group of context messages."""
        ordered: list[AnyMessage] = []
        personal: list[AnyMessage] = []
        for message in messages:
            provenance = Provenance.of(message)
            if provenance is None or provenance.kind != "context":
                ordered.extend(personal)
                personal.clear()
            elif provenance.sender.startswith("user:") or provenance.sender == "run:recent-threads":
                personal.append(message)
                continue
            ordered.append(message)
        ordered.extend(personal)
        return ordered

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        model = _chat_model(request.model)
        vertex = self._calls_vertex(model)
        messages = [
            _for_provider(message, model)
            for message in _in_call_order(self._context_order(request.messages))
        ]
        if vertex:
            messages = [self._without_foreign_signatures(message) for message in messages]
        if any(a is not b for a, b in zip(messages, request.messages, strict=True)):
            request = request.override(messages=messages)
        response = await handler(request)
        if vertex:
            for reply in response.result:
                if (
                    isinstance(reply, AIMessage)
                    and reply.response_metadata.get("model_provider") == "google_genai"
                ):
                    reply.response_metadata[self.VERTEX_KEY] = "vertex"
        return response


class FreeformEvalMiddleware(_ModelCallGuard):
    """Offer ``eval`` to OpenAI's Responses API as a free-form tool, so its JavaScript is never JSON-escaped.

    A JSON string argument ends at the model's first unescaped quote, cutting the program short.
    Only the call to OpenAI sees the free-form tool and custom calls; replies come back in
    ``eval``'s own ``{display_description, code}`` shape, so the interpreter, transcript,
    dashboard labels and other providers see what they always have.
    """

    @staticmethod
    def applies_to(model: object) -> bool:
        """Whether ``model`` is OpenAI itself over the Responses API, the one API with custom tools."""
        return (
            isinstance(model, ChatOpenAI) and calls_openai(model) and bool(model.use_responses_api)
        )

    @staticmethod
    def _uninvoked(_input: str) -> str:
        raise NotImplementedError("Free-form eval is a wire-only tool definition.")

    @classmethod
    def _as_custom_tool(cls, tool: BaseTool) -> tuple[BaseTool, bool]:
        """``tool`` as a free-form tool, and whether its calls carry a label."""
        label = tool.args.get(_EVAL_LABEL_ARG)
        label_description = label.get("description") if isinstance(label, dict) else None
        note = prompt(
            "tools/freeform-eval-label",
            label_description=label_description if isinstance(label_description, str) else "",
        ).strip()
        description = f"{tool.description}\n\n{note}" if tool.description else note
        custom = Tool(
            name=tool.name,
            func=cls._uninvoked,
            description=description,
            metadata={"type": _CUSTOM_TOOL_TYPE},
        )
        return custom, isinstance(label, dict)

    @staticmethod
    def _raw_input(args: Mapping[str, object]) -> str:
        code = args.get(_EVAL_CODE_ARG)
        body = code if isinstance(code, str) else ""
        label = args.get(_EVAL_LABEL_ARG)
        if isinstance(label, str) and (
            header := label.splitlines()[0].strip() if label.strip() else ""
        ):
            return f"// {header}\n{body}" if body else f"// {header}"
        return body

    @staticmethod
    def _parse_raw_input(raw: str, *, described: bool) -> dict[str, object]:
        if described:
            stripped = raw.lstrip("\r\n")
            if stripped.startswith("//"):
                first, sep, rest = stripped.partition("\n")
                label = first[2:].strip()
                code = rest.lstrip("\r\n") if sep else ""
                if label and code.strip():
                    return {_EVAL_LABEL_ARG: label, _EVAL_CODE_ARG: code}
        return {_EVAL_CODE_ARG: raw}

    @staticmethod
    def _custom_calls(message: AIMessage) -> list[dict[str, object]]:
        if not isinstance(message.content, list):
            return []
        return [
            block
            for block in message.content
            if isinstance(block, dict) and block.get("type") == _CUSTOM_TOOL_CALL_TYPE
        ]

    @classmethod
    def _with_custom_calls(cls, message: AIMessage) -> AIMessage:
        """``message`` with its structured ``eval`` calls, such as another provider's, as custom calls."""
        present = {block.get("call_id") for block in cls._custom_calls(message)}
        missing = {
            call_id: call
            for call in message.tool_calls
            if call["name"] == _EVAL_TOOL and (call_id := call["id"]) and call_id not in present
        }
        if not missing:
            return message
        content: list[str | dict[str, object]] = (
            list(message.content)
            if isinstance(message.content, list)
            else [{"type": "text", "text": message.content}]
            if message.content
            else []
        )
        kept = [
            block
            for block in content
            if not (
                isinstance(block, dict)
                and block.get("type") == "function_call"
                and block.get("call_id") in missing
            )
        ]
        added: list[str | dict[str, object]] = [
            {
                "type": _CUSTOM_TOOL_CALL_TYPE,
                "call_id": call_id,
                "name": _EVAL_TOOL,
                "input": cls._raw_input(call["args"]),
            }
            for call_id, call in missing.items()
        ]
        return message.model_copy(update={"content": [*kept, *added]})

    @classmethod
    def _for_openai(cls, request: ModelRequest, *, offered: bool) -> list[AnyMessage]:
        """MDA counts markers on outer blocks; OpenAI reads them on nested output text."""
        messages = request.messages
        system = request.system_message
        markers = [
            block["prompt_cache_breakpoint"]
            for block in (system.content if system and isinstance(system.content, list) else [])
            if isinstance(block, dict) and "prompt_cache_breakpoint" in block
        ]
        rewritten: list[AnyMessage] = []
        custom_ids: set[object] = set()
        for message in messages:
            if isinstance(message, AIMessage):
                if offered:
                    message = cls._with_custom_calls(message)
                custom_ids.update(block.get("call_id") for block in cls._custom_calls(message))
            elif isinstance(message, ToolMessage) and message.tool_call_id in custom_ids:
                text = message.text
                output: dict[str, object] = {"type": _CUSTOM_TOOL_OUTPUT_TYPE, "output": text}
                if markers and text:
                    part = {"type": "input_text", "text": text}
                    if message is messages[-1] and len(markers) < 3:
                        marker = {"prompt_cache_breakpoint": markers[-1]}
                        output.update(marker)
                        part.update(marker)
                    output["output"] = [part]
                message = message.model_copy(update={"content": [output]})
            rewritten.append(message)
        return rewritten

    @classmethod
    def _normalize_response(cls, response: ModelResponse, *, described: bool) -> ModelResponse:
        """``response`` with custom ``eval`` calls in ``eval``'s shape; a cut-off reply's unfinished ones invalid."""
        changed = False
        result: list[BaseMessage] = []
        for message in response.result:
            if not isinstance(message, AIMessage) or not message.tool_calls:
                result.append(message)
                continue
            incomplete = message.response_metadata.get("status") == "incomplete"
            completed = {
                block.get("call_id")
                for block in cls._custom_calls(message)
                if block.get("status") == "completed"
            }
            updated_calls: list[ToolCall] = []
            invalid_calls: list[InvalidToolCall] = list(message.invalid_tool_calls)
            message_changed = False
            for call in message.tool_calls:
                if call["name"] == _EVAL_TOOL and isinstance(
                    raw := call["args"].get(_CUSTOM_TOOL_ARG), str
                ):
                    if incomplete and call.get("id") not in completed:
                        invalid_calls.append(
                            InvalidToolCall(
                                name=call["name"],
                                args=raw,
                                id=call.get("id"),
                                error="Custom eval tool call was truncated before completion.",
                                type="invalid_tool_call",
                            )
                        )
                    else:
                        updated_calls.append(
                            ToolCall(
                                name=call["name"],
                                args=cls._parse_raw_input(raw, described=described),
                                id=call.get("id"),
                                type="tool_call",
                            )
                        )
                    message_changed = True
                else:
                    updated_calls.append(call)
            if message_changed:
                changed = True
                result.append(
                    message.model_copy(
                        update={
                            "tool_calls": updated_calls,
                            "invalid_tool_calls": invalid_calls,
                        }
                    )
                )
            else:
                result.append(message)
        if not changed:
            return response
        return ModelResponse(result=result, structured_response=response.structured_response)

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        if not self.applies_to(_chat_model(request.model)):
            return await handler(request)
        tools = list(request.tools)
        offered = described = False
        for index, entry in enumerate(tools):
            if isinstance(entry, BaseTool) and entry.name == _EVAL_TOOL:
                tools[index], described = self._as_custom_tool(entry)
                offered = True
        messages = self._for_openai(request, offered=offered)
        response = await handler(request.override(tools=tools, messages=messages))
        return self._normalize_response(response, described=described)


class ModelCallTimeoutMiddleware(_ModelCallGuard):
    """Fail a model call that outlives its deadline instead of letting it hang."""

    def __init__(self, timeout_seconds: float = MODEL_CALL_TIMEOUT_SECONDS) -> None:
        super().__init__()
        self._timeout_seconds = timeout_seconds

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        async with self.deadline():
            return await handler(request)

    @asynccontextmanager
    async def deadline(self) -> AsyncIterator[asyncio.Timeout]:
        """Bound model attempts together without reclassifying provider timeouts."""
        timeout = asyncio.timeout(self._timeout_seconds)
        try:
            async with timeout:
                yield timeout
        except TimeoutError as exc:
            if not timeout.expired():
                raise
            logger.warning(
                "Model call exceeded its deadline", extra={"timeout_seconds": self._timeout_seconds}
            )
            raise ModelCallTimeoutError(
                f"Model call exceeded the {self._timeout_seconds}s deadline"
            ) from exc


class SubagentTimeoutReplyMiddleware(_ModelCallGuard):
    """Answer with a subagent's timed-out model call instead of raising it.

    A subagent has no fallback model, and its ``task`` call does not catch what it
    raises, so a stall would end the run that delegated to it. As its answer, the
    timeout goes back to that agent, which can try again or carry on.
    """

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        try:
            return await handler(request)
        except TimeoutError as exc:
            logger.warning("A subagent's model call timed out", exc_info=True)
            return ModelResponse(
                result=[AIMessage(content=f"{_SUBAGENT_TIMED_OUT} ({type(exc).__name__}: {exc})")]
            )


class OutputLimitMiddleware(_ModelCallGuard):
    """Say when the provider cut a reply off at its output limit, and continue cut-off runs.

    The provider answers such a reply as a success. A subagent's reply without tool
    calls is its final answer, and the agent that delegated to it would take it, or its
    silence, as finished; it says it was cut off instead, so that agent can ask again
    in smaller steps. Main-agent replies are logged and tagged on the turn's trace;
    OutputLimitContinuationMiddleware handles their recovery.
    """

    def __init__(self, *, subagent: bool = False) -> None:
        super().__init__()
        self._subagent = subagent

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        response = await handler(request)
        reply = response.result[-1] if response.result else None
        if not isinstance(reply, AIMessage) or (stop := self.output_limit_stop(reply)) is None:
            return response
        logger.warning(
            "Model reply was cut off at its output limit",
            extra={
                "model_output_limit": {
                    "stop_reason": stop,
                    "subagent": self._subagent,
                    "tool_calls": len(reply.tool_calls),
                    "invalid_tool_calls": len(reply.invalid_tool_calls),
                    "text_chars": len(reply.text),
                }
            },
        )
        if not self._subagent:
            TurnTrace.record_output_limit(stop)
            return response
        if reply.tool_calls:
            return response
        notice = _SUBAGENT_CUT_OFF.format(stop_reason=stop)
        written = reply.text.strip()
        content = f"{written}\n\n[{notice}.]" if written else f"{notice}, before any answer."
        cut_off = reply.model_copy(update={"content": content, "invalid_tool_calls": []})
        return ModelResponse(
            result=[*response.result[:-1], cut_off],
            structured_response=response.structured_response,
        )

    @staticmethod
    def output_limit_stop(reply: AIMessage) -> str | None:
        """The provider's own stop reason, when it stopped ``reply`` at its output limit."""
        metadata = reply.response_metadata
        if metadata.get("status") == "incomplete":
            details = metadata.get("incomplete_details")
            if isinstance(details, dict) and details.get("reason") == "max_output_tokens":
                return "max_output_tokens"
        for key, stops in _OUTPUT_LIMIT_STOPS.items():
            value = metadata.get(key)
            if isinstance(value, str) and value in stops:
                return value
        return None


class MalformedToolCallError(ModelError):
    """The provider ended a reply mid tool call without one to run; another attempt can."""

    is_retryable = True


class MalformedToolCallMiddleware(_ModelCallGuard):
    """Fail a reply the provider ended because it could not complete the model's tool call.

    Gemini answers such a reply as a success (``MALFORMED_FUNCTION_CALL`` and its
    siblings), with no tool calls and often only the status line written before the call.
    The run would take it as finished and end silently. The call goes once more to the
    same model, taking back what the first attempt streamed; if that fails too, an
    agent's call fails, so ``call_with_fallback`` tries its fallback or the run ends
    saying why, and a subagent's says so to the agent that delegated. It sits inside
    the model call's deadline, which bounds both attempts together.
    """

    _ATTEMPTS: Final = 2
    # Gemini's finish reasons for a reply cut short at a tool call.
    _STOPS: Final = frozenset(
        {
            "MALFORMED_FUNCTION_CALL",
            "MALFORMED_RESPONSE",
            "UNEXPECTED_TOOL_CALL",
            "TOO_MANY_TOOL_CALLS",
        }
    )

    def __init__(self, *, subagent: bool = False) -> None:
        super().__init__()
        self._subagent = subagent

    @classmethod
    def _cut_short(cls, response: ModelResponse) -> AIMessage | None:
        reply = response.result[-1] if response.result else None
        if (
            not isinstance(reply, AIMessage)
            or reply.tool_calls
            or reply.response_metadata.get("finish_reason") not in cls._STOPS
        ):
            return None
        return reply

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        for attempt in range(1, self._ATTEMPTS + 1):
            output = ModelOutput()
            with output.tracking():
                response = await handler(request)
            if (reply := self._cut_short(response)) is None:
                return response
            finish_reason = str(reply.response_metadata.get("finish_reason"))
            logger.warning(
                "Provider ended the reply at a tool call it could not complete",
                extra={
                    "model_malformed_tool_call": {
                        "finish_reason": finish_reason,
                        "attempt": attempt,
                        "subagent": self._subagent,
                        "text_chars": len(reply.text),
                    }
                },
            )
            # A subagent's last attempt keeps what it wrote, in the notice below.
            if attempt < self._ATTEMPTS or not self._subagent:
                output.supersede()
        if not self._subagent:
            raise MalformedToolCallError(
                f"The provider could not complete the model's tool call ({finish_reason})"
            )
        notice = _SUBAGENT_MALFORMED_CALL.format(finish_reason=finish_reason)
        written = reply.text.strip()
        content = f"{written}\n\n[{notice}.]" if written else f"{notice}."
        return ModelResponse(
            result=[*response.result[:-1], reply.model_copy(update={"content": content})],
            structured_response=response.structured_response,
        )


class OutputLimitContinuationMiddleware(_ModelCallGuard):
    """Continue cutoffs after call counting, before the run treats the reply as final."""

    def __init__(self, *, max_continuations: int = _MAX_OUTPUT_LIMIT_CONTINUATIONS) -> None:
        super().__init__()
        self._max_continuations = max_continuations

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        messages: list[AnyMessage] = []
        dropped_call_ids: set[str] = set()
        for message in request.messages:
            if isinstance(message, ToolMessage) and message.tool_call_id in dropped_call_ids:
                continue
            if (
                isinstance(message, AIMessage)
                and not message.tool_calls
                and OutputLimitMiddleware.output_limit_stop(message) is not None
            ):
                invalid_ids = self._invalid_call_ids(message)
                if not message.text.strip():
                    dropped_call_ids.update(invalid_ids)
                    continue
                if message.invalid_tool_calls:
                    dropped_call_ids.update(invalid_ids)
                    message = self._strip_invalid_tool_calls(message, invalid_ids)
            messages.append(message)
        if len(messages) != len(request.messages) or any(
            a is not b for a, b in zip(messages, request.messages, strict=True)
        ):
            request = request.override(messages=messages)
        return await handler(request)

    @staticmethod
    def _strip_invalid_tool_calls(message: AIMessage, invalid_ids: set[str]) -> AIMessage:
        content = message.content
        if isinstance(content, list):
            content = [
                block
                for block in content
                if not (
                    isinstance(block, dict)
                    and block.get("type")
                    in {
                        "function_call",
                        "custom_tool_call",
                        "tool_use",
                        "tool_call",
                        "invalid_tool_call",
                    }
                    and (
                        (call_id := block.get("call_id") or block.get("id")) in invalid_ids
                        or call_id is None
                    )
                )
            ]
        return message.model_copy(
            update={
                "content": content,
                "invalid_tool_calls": [],
                "additional_kwargs": {
                    key: value
                    for key, value in message.additional_kwargs.items()
                    if key not in {"tool_calls", "function_call"}
                },
            }
        )

    @hook_config(can_jump_to=["model"])
    async def aafter_model(
        self,
        state: AgentState,
        runtime: Runtime,  # noqa: ARG002
    ) -> dict[str, object] | None:
        messages = state.get("messages")
        if not isinstance(messages, list) or not messages:
            return None
        last = messages[-1]
        if (
            not isinstance(last, AIMessage)
            or last.tool_calls
            or (stop := OutputLimitMiddleware.output_limit_stop(last)) is None
        ):
            return None
        continuations = self._continuations(messages)
        if continuations >= self._max_continuations:
            logger.warning(
                "Output-limit continuations exhausted",
                extra={"model_output_limit": {"stop_reason": stop, "continuations": continuations}},
            )
            return None
        empty = not last.text.strip()
        nudge = harness_message(
            Fields({"instructions": prompt("runs/output-limit-continue", empty=empty)}).element(
                "dynamic-context", {"kind": "run", "id": _OUTPUT_LIMIT_SENDER}
            ),
            message_id=f"{_OUTPUT_LIMIT_CONTINUE}{uuid.uuid4()}",
            source=_OUTPUT_LIMIT_SOURCE,
        )
        return {"messages": [nudge], "jump_to": "model"}

    @staticmethod
    def _invalid_call_ids(message: AIMessage) -> set[str]:
        return {
            call_id
            for call in message.invalid_tool_calls
            if isinstance(call_id := call.get("id"), str) and call_id
        }

    @staticmethod
    def is_nudge(message: AnyMessage) -> bool:
        provenance = Provenance.of(message)
        return provenance is not None and provenance.sender == _OUTPUT_LIMIT_SENDER

    @classmethod
    def _continuations(cls, messages: Sequence[AnyMessage]) -> int:
        """Consecutive output-limit nudges immediately preceding the latest reply."""
        count = 0
        pending_tool_ids: set[str] = set()
        for message in reversed(messages[:-1]):
            if isinstance(message, ToolMessage):
                pending_tool_ids.add(message.tool_call_id)
                continue
            if isinstance(message, HumanMessage):
                if pending_tool_ids or not cls.is_nudge(message):
                    break
                count += 1
                continue
            if (
                isinstance(message, AIMessage)
                and not message.tool_calls
                and OutputLimitMiddleware.output_limit_stop(message) is not None
            ):
                if pending_tool_ids:
                    if not pending_tool_ids <= cls._invalid_call_ids(message):
                        break
                    pending_tool_ids.clear()
                continue
            break
        return count


class _WhitespaceRunaway(AsyncCallbackHandler):
    """Fail a model call once one tool call's streamed arguments end in a long run of whitespace.

    It also keeps the longest tool call's arguments, so a cut can log their shape.
    """

    run_inline = True
    raise_error = True

    def __init__(self) -> None:
        # Per model call and tool call: the whitespace its arguments currently end in.
        self._trailing: dict[tuple[uuid.UUID, object], int] = {}
        # Per model call and tool call: its arguments' length, and their last characters.
        self._args: dict[tuple[uuid.UUID, object], tuple[int, str]] = {}
        self.cut_at: int | None = None

    def args_shape(self) -> dict[str, int]:
        """The longest tool call's argument length, and what the end of them is made of.

        Counts only, no content: the share of the last ``_ARGS_TAIL_CHARS`` characters that
        is whitespace, that is ``\\n``, ``\\t`` or ``\\r`` escapes, and how many distinct
        characters it uses. A model repeating itself shows up as a low distinct count.
        """
        if not self._args:
            return {}
        length, tail = max(self._args.values(), key=lambda entry: entry[0])
        if not tail:
            return {"chars": length}
        escaped = sum(len(match) for match in _ESCAPED_WHITESPACE.findall(tail))
        return {
            "chars": length,
            "tail_whitespace_pct": round(100 * sum(c.isspace() for c in tail) / len(tail)),
            "tail_escaped_whitespace_pct": round(100 * escaped / len(tail)),
            "tail_distinct": len(set(tail)),
        }

    def _observe_args(self, key: tuple[uuid.UUID, object], args: str) -> None:
        length, tail = self._args.get(key, (0, ""))
        self._args[key] = (length + len(args), (tail + args)[-_ARGS_TAIL_CHARS:])
        written = args.rstrip()
        trailing = len(args) - len(written) + (0 if written else self._trailing.get(key, 0))
        self._trailing[key] = trailing
        if trailing >= RUNAWAY_WHITESPACE_CHARS:
            self.cut_at = trailing
            raise ModelCallTimeoutError(
                f"A tool call's arguments ran away into {trailing} characters of whitespace"
            )

    async def on_llm_new_token(
        self,
        token: str | list[str | dict[str, object]],
        *,
        chunk: object = None,
        run_id: uuid.UUID,
        parent_run_id: uuid.UUID | None = None,
        tags: list[str] | None = None,
        **kwargs: object,
    ) -> None:
        message = getattr(chunk, "message", None)
        if not isinstance(message, AIMessageChunk):
            return
        for part in message.tool_call_chunks:
            args = part.get("args") or ""
            if not args:
                continue
            self._observe_args((run_id, part.get("index")), args)
        if isinstance(message.content, list):
            for block in message.content:
                if (
                    isinstance(block, dict)
                    and block.get("type") == _CUSTOM_TOOL_CALL_TYPE
                    and isinstance(raw := block.get("input"), str)
                    and raw
                ):
                    self._observe_args((run_id, (_CUSTOM_TOOL_CALL_TYPE, block.get("index"))), raw)


class OpenAIAttemptTimeoutMiddleware(ModelCallTimeoutMiddleware):
    """Fail an attempt on OpenAI past its deadline, or if its stream stops delivering
    output or its tool arguments run away into whitespace, so it retries on OpenAI.

    From the stream's first chunk, its first text, reasoning or tool call may take
    ``first_output_seconds``; after that, each next one ``no_output_seconds``. Either cut
    logs what the attempt's callbacks delivered.
    """

    def __init__(
        self,
        timeout_seconds: float = OPENAI_ATTEMPT_TIMEOUT_SECONDS,
        no_output_seconds: float = OPENAI_ATTEMPT_NO_OUTPUT_SECONDS,
        first_output_seconds: float = OPENAI_ATTEMPT_FIRST_OUTPUT_SECONDS,
    ) -> None:
        super().__init__(timeout_seconds)
        self._no_output_seconds = no_output_seconds
        self._first_output_seconds = first_output_seconds

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        if not calls_openai(_chat_model(request.model)):
            return await handler(request)
        loop = asyncio.get_running_loop()
        stall = asyncio.timeout(None)

        def window() -> float:
            return self._no_output_seconds if progress.delivered else self._first_output_seconds

        def restart() -> None:
            # A callback can land after the attempt's window closed.
            with suppress(RuntimeError):
                stall.reschedule(loop.time() + window())

        progress = ModelProgress(restart)
        whitespace = _WhitespaceRunaway()
        cut = "deadline"
        try:
            async with self.deadline():
                try:
                    async with stall:
                        with watching(progress), watching(whitespace):
                            return await handler(request)
                except TimeoutError as exc:
                    if not stall.expired():
                        raise
                    cut = "no_output"
                    raise ModelCallTimeoutError(
                        f"Model call sent no new output for {window()}s"
                    ) from exc
        except ModelCallTimeoutError:
            title, reason = "OpenAI model attempt cut", cut
            if whitespace.cut_at is not None:
                cut = "whitespace_runaway"
                title = "Model tool call arguments ran away into whitespace"
                reason = f"{cut} whitespace_chars={whitespace.cut_at}"
            model = getattr(_chat_model(request.model), "model_name", None)
            args = whitespace.args_shape()
            # Deployment logs keep only the message, so it carries the fields too.
            logger.warning(
                "%s: reason=%s %s model=%s windows=deadline:%ss,first_output:%ss,no_output:%ss%s",
                title,
                reason,
                progress.summary(),
                model,
                self._timeout_seconds,
                self._first_output_seconds,
                self._no_output_seconds,
                " tool_args=" + ",".join(f"{k}:{v}" for k, v in args.items()) if args else "",
                extra={
                    "whitespace_chars": whitespace.cut_at,
                    "model_attempt_cut": {
                        "reason": cut,
                        "model": model,
                        "timeout_seconds": self._timeout_seconds,
                        "no_output_seconds": self._no_output_seconds,
                        "first_output_seconds": self._first_output_seconds,
                        "tool_args": args,
                        **progress.report(),
                    },
                },
            )
            raise


class _RunPromptCaching(AnthropicPromptCachingMiddleware):
    """Anthropic's prompt cache, less its breakpoint on the last tool.

    The tools come before the system prompt, so ``RunPromptMiddleware``'s breakpoints
    already cache them; the request's four go to the system prompt and conversation.
    """

    @property
    def name(self) -> str:
        """deepagents replaces its own prompt cache with the one of the same name."""
        return AnthropicPromptCachingMiddleware.__name__

    @staticmethod
    def _breaks_conversation(request: ModelRequest) -> bool:
        """Whether a message of the conversation carries its own cache breakpoint."""
        return any(
            isinstance(block, dict) and "cache_control" in block
            for message in request.messages
            if isinstance(message.content, list)
            for block in message.content
        )

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelCallResult:
        async def untagged_tools(tagged: ModelRequest) -> ModelResponse:
            settings = tagged.model_settings
            if self._breaks_conversation(tagged):
                settings = {k: v for k, v in settings.items() if k != "cache_control"}
            return await handler(tagged.override(tools=request.tools, model_settings=settings))

        return await super().awrap_model_call(request, untagged_tools)


def model_call_guards(
    timeout_seconds: float = MODEL_CALL_TIMEOUT_SECONDS, *, subagent: bool = False
) -> list[AgentMiddleware]:
    """Innermost around every model call, inside the middleware that picks its model.

    They see the model the call really goes to, the fallback included. Middleware
    owns retries for providers whose SDK retries are disabled. An agent's call that
    still fails raises, so ``call_with_fallback`` tries again and the run-complete
    webhook sees why; a subagent's timeout becomes its answer, as does a reply cut off
    at the output limit. The prompt cache replaces deepagents' own 5m one by name, in
    place.
    """
    return [
        *([SubagentTimeoutReplyMiddleware()] if subagent else []),
        OutputLimitMiddleware(subagent=subagent),
        ReplayableHistoryMiddleware(),
        # Only the agent itself has code mode: a subagent is never offered ``eval``.
        *([] if subagent else [FreeformEvalMiddleware()]),
        ModelCallTimeoutMiddleware(timeout_seconds),
        MalformedToolCallMiddleware(subagent=subagent),
        ModelRetriesMiddleware(),
        *([] if subagent else [OpenAIAttemptTimeoutMiddleware()]),
        (AnthropicPromptCachingMiddleware if subagent else _RunPromptCaching)(
            ttl=PROMPT_CACHE_TTL, unsupported_model_behavior="ignore"
        ),
    ]
