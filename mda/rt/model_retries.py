"""Model-only retries, bounded waits, and protection for already-streamed output."""

import asyncio
import logging
import math
import random
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from copy import copy
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Final

import httpx
import httpx2
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.callbacks import AsyncCallbackHandler, BaseCallbackHandler
from langchain_core.callbacks.manager import AsyncCallbackManager
from langchain_core.exceptions import ModelError
from langchain_core.messages import AIMessageChunk
from langchain_core.runnables.config import ensure_config, patch_config, var_child_runnable_config
from langgraph.config import get_stream_writer
from langgraph.errors import GraphBubbleUp
from langgraph.pregel._messages import StreamMessagesHandler  # noqa: PLC2701
from langgraph.pregel.protocol import StreamChunk
from runtime_api.gateway_auth import GatewayFailure

from rt.models import is_first_chunk_deadline, middleware_retries
from rt.tracing import MIDDLEWARE_TRACE_POLICY

logger = logging.getLogger(__name__)
MAX_RETRIES: Final = 5
MAX_RETRY_SLEEP_SECONDS: Final = 60.0


class ModelCallTimeoutError(TimeoutError):
    """A model call exceeded its wall-clock deadline.

    The backend's run-complete webhook reads this class name as a provider timeout.
    """


class ModelOutput(AsyncCallbackHandler):
    """Track output locally to a model call, never across runs or concurrent calls."""

    def __init__(self) -> None:
        self.streamed = False
        self._messages: dict[str, tuple[StreamMessagesHandler, StreamChunk]] = {}

    def _forward(self, source: StreamMessagesHandler, chunk: StreamChunk) -> None:
        namespace, mode, data = chunk
        if mode == "messages":
            message, _ = data
            if message.id and isinstance(message, AIMessageChunk):
                if message.response_metadata.get("open_swe_superseded"):
                    self._messages.pop(message.id, None)
                else:
                    self._messages[message.id] = (source, chunk)
        source.stream(chunk)

    def supersede(self) -> None:
        """Retract only this failed attempt's visible messages, never graph state."""
        for message_id, (source, chunk) in self._messages.items():
            namespace, mode, (_, metadata) = chunk
            source.stream(
                (
                    namespace,
                    mode,
                    (
                        AIMessageChunk(
                            content="",
                            id=message_id,
                            response_metadata={"open_swe_superseded": True},
                        ),
                        metadata,
                    ),
                )
            )
        self._messages.clear()

    async def on_llm_new_token(self, token: object, **kwargs: object) -> None:
        self.streamed = True

    async def on_llm_end(self, response: object, **kwargs: object) -> None:
        self.streamed = True

    @contextmanager
    def tracking(self) -> Iterator[None]:
        config = ensure_config()
        callbacks = AsyncCallbackManager.configure(config.get("callbacks"))
        replacements: dict[int, StreamMessagesHandler] = {}

        def tracked(handler: BaseCallbackHandler) -> BaseCallbackHandler:
            if not isinstance(handler, StreamMessagesHandler):
                return handler
            if id(handler) not in replacements:
                replacement = copy(handler)
                replacement.stream = lambda chunk, source=handler: self._forward(source, chunk)
                replacements[id(handler)] = replacement
            return replacements[id(handler)]

        callbacks.handlers = [tracked(handler) for handler in callbacks.handlers]
        callbacks.inheritable_handlers = [
            tracked(handler) for handler in callbacks.inheritable_handlers
        ]
        callbacks.add_handler(self, inherit=True)
        token = var_child_runnable_config.set(patch_config(config, callbacks=callbacks))
        try:
            yield
        finally:
            var_child_runnable_config.reset(token)


def _delivered(chunk: object) -> str:
    """What a streamed chunk carried: ``text``, ``reasoning``, ``tool_call`` or ``empty``.

    A Responses API event langchain-openai passes on without output (``created``,
    ``in_progress``, an empty content part or summary part) is ``empty``.
    """
    message = getattr(chunk, "message", None)
    if not isinstance(message, AIMessageChunk):
        return "empty"
    if message.tool_call_chunks:
        return "tool_call"
    if message.text:
        return "text"
    blocks = message.content if isinstance(message.content, list) else []
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != "reasoning":
            continue
        # A ``responses/v1`` summary delta, or a standard reasoning block.
        summary = block.get("summary")
        parts = summary if isinstance(summary, list) else []
        if block.get("reasoning") or any(isinstance(p, dict) and p.get("text") for p in parts):
            return "reasoning"
    return "empty"


class ModelProgress(AsyncCallbackHandler):
    """When a streaming model call last delivered output, and what its callbacks carried.

    Text, reasoning summaries and tool-call chunks are output; chunks without any are
    counted but are not. ``on_output`` runs at the first chunk of any kind, the stream's
    start, and after every chunk with output. The integration hands this only chunks it
    made something of: raw provider events it drops never reach a callback.
    """

    def __init__(self, on_output: Callable[[], None]) -> None:
        self._on_output = on_output
        self._clock = asyncio.get_running_loop().time
        self._started = self._clock()
        self._last_chunk: float | None = None
        self._last_output: float | None = None
        self.seen: Counter[str] = Counter()

    @property
    def delivered(self) -> bool:
        """Whether the call has streamed any output yet."""
        return self._last_output is not None

    async def on_chat_model_start(
        self, serialized: object, messages: object, **kwargs: object
    ) -> None:
        self.seen["start"] += 1

    async def on_llm_new_token(self, token: object, **kwargs: object) -> None:
        kind = _delivered(kwargs.get("chunk"))
        self.seen[kind] += 1
        now = self._clock()
        first = self._last_chunk is None
        self._last_chunk = now
        if kind != "empty":
            self._last_output = now
        if first or kind != "empty":
            self._on_output()

    async def on_llm_end(self, response: object, **kwargs: object) -> None:
        self.seen["end"] += 1

    async def on_llm_error(self, error: BaseException, **kwargs: object) -> None:
        self.seen["error"] += 1

    def report(self) -> dict[str, object]:
        """Callbacks seen by kind, and seconds since the attempt started, its last chunk and
        its last output (``None`` when there was none)."""
        now = self._clock()

        def since(moment: float | None) -> float | None:
            return None if moment is None else round(now - moment, 1)

        return {
            "callbacks": dict(self.seen),
            "seconds_elapsed": since(self._started),
            "seconds_since_chunk": since(self._last_chunk),
            "seconds_since_output": since(self._last_output),
        }

    def summary(self) -> str:
        """``report()`` as one line of counts and timings in a fixed order, e.g.
        ``elapsed=150.0s since_chunk=0.1s since_output=0.4s callbacks=empty:5,text:12``."""
        report = self.report()

        def seconds(key: str) -> str:
            value = report[key]
            return "none" if value is None else f"{value}s"

        callbacks = ",".join(f"{kind}:{self.seen[kind]}" for kind in sorted(self.seen))
        return (
            f"elapsed={seconds('seconds_elapsed')} since_chunk={seconds('seconds_since_chunk')}"
            f" since_output={seconds('seconds_since_output')} callbacks={callbacks or 'none'}"
        )


@contextmanager
def watching(handler: BaseCallbackHandler) -> Iterator[None]:
    """Hand ``handler`` the callbacks of the model calls made inside this block."""
    config = ensure_config()
    callbacks = AsyncCallbackManager.configure(config.get("callbacks"))
    callbacks.add_handler(handler, inherit=True)
    token = var_child_runnable_config.set(patch_config(config, callbacks=callbacks))
    try:
        yield
    finally:
        var_child_runnable_config.reset(token)


def _status(error: Exception) -> int | None:
    code = getattr(error, "status_code", None)
    if not isinstance(code, int):
        code = getattr(error, "code", None)
    return code if isinstance(code, int) else None


def _transient(error: Exception) -> bool:
    if GatewayFailure.of(error) is not None:
        return False
    if isinstance(error, GraphBubbleUp):
        return False
    if (status := _status(error)) is not None:
        return status in (408, 409, 429) or 500 <= status < 600
    # A ModelError carries no status when nothing failed at the HTTP layer, such as a
    # stream that ended without a finish signal; it says itself whether to retry.
    if isinstance(error, ModelError):
        return error.is_retryable
    # The integrations re-raise the SDK's error as a subclass of their own module.
    return isinstance(error, TimeoutError | httpx.TransportError | httpx2.TransportError) or any(
        cls.__module__.split(".")[0] in {"openai", "anthropic", "fireworks"}
        and cls.__name__ in {"APIConnectionError", "APITimeoutError"}
        for cls in type(error).__mro__
    )


def _retry_after(error: Exception) -> float | None:
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    raw = headers.get("retry-after")
    if not isinstance(raw, str):
        return None
    try:
        seconds = float(raw)
        return max(0.0, seconds) if math.isfinite(seconds) else None
    except ValueError:
        try:
            when = parsedate_to_datetime(raw)
            if when.tzinfo is None:
                when = when.replace(tzinfo=UTC)
            return max(0.0, (when - datetime.now(UTC)).total_seconds())
        except TypeError, ValueError, OverflowError:
            logger.debug("Ignoring invalid provider Retry-After header")
            return None


class ModelRetriesMiddleware(AgentMiddleware):
    """Retry transient model failures, superseding partial output without replaying tools."""

    trace_policy = MIDDLEWARE_TRACE_POLICY

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        retries = MAX_RETRIES if middleware_retries(request.model) else 0
        spent = 0.0
        timed_out = False
        for attempt in range(retries + 1):
            output = ModelOutput()
            try:
                with output.tracking():
                    return await handler(request)
            except GraphBubbleUp:
                raise
            except Exception as exc:
                # A second attempt that also outlives its deadline, or again hears nothing
                # back, goes to the fallback. A stream that stalls after its first chunk
                # retries as before.
                deadline = isinstance(exc, ModelCallTimeoutError) or is_first_chunk_deadline(
                    request.model, exc
                )
                if attempt == retries or not _transient(exc) or (timed_out and deadline):
                    raise
                timed_out = timed_out or deadline
                delay = _retry_after(exc)
                if delay is None:
                    delay = min(16.0, 2.0**attempt) * random.uniform(0.75, 1.0)
                if delay > MAX_RETRY_SLEEP_SECONDS - spent:
                    logger.warning("Model retry would exceed its sleep budget")
                    raise
                spent += delay
                output.supersede()
                logger.warning(
                    "Retrying model call",
                    extra={"attempt": attempt + 1, "max_retries": retries, "delay_seconds": delay},
                )
                get_stream_writer()(
                    {
                        "type": "model_retry",
                        "attempt": attempt + 1,
                        "max_retries": retries,
                        "delay_seconds": delay,
                        "output_may_have_started": output.streamed,
                    }
                )
                await asyncio.sleep(delay)
        raise RuntimeError("Model retry loop exhausted without a result")
