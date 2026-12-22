"""The models Open SWE offers, and the chat model each side builds for one.

The backend picks a run's models and their settings; the runtime builds and calls
them. Both build them here, so a model the runtime calls is the one the backend
picked: the same provider settings, gateway routing and context window, which
decides when the conversation is summarized.

Credentials and routing come from the environment of the process that builds the
model, never from what the other side sends.
"""

import os
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final, Literal, Self, TypedDict, Unpack, cast

from langchain.chat_models import init_chat_model
from langchain_core.language_models import BaseChatModel
from pydantic import JsonValue, TypeAdapter

from runtime_api.catalog import ModelSpec, RunModels, kept_route
from runtime_api.model_catalog import (
    DEFAULT_ANTHROPIC_MODEL as DEFAULT_ANTHROPIC_MODEL,
)
from runtime_api.model_catalog import (
    DEFAULT_MODEL_EFFORT as DEFAULT_MODEL_EFFORT,
)
from runtime_api.model_catalog import (
    DEFAULT_MODEL_ID as DEFAULT_MODEL_ID,
)
from runtime_api.model_catalog import (
    DEFAULT_REVIEW_SCOUT_MODEL as DEFAULT_REVIEW_SCOUT_MODEL,
)
from runtime_api.model_catalog import (
    DEFAULT_ROUTING_BALANCED_MODEL as DEFAULT_ROUTING_BALANCED_MODEL,
)
from runtime_api.model_catalog import (
    DEFAULT_ROUTING_FAST_MODEL as DEFAULT_ROUTING_FAST_MODEL,
)
from runtime_api.model_catalog import (
    DEFAULT_ROUTING_PERFORMANCE_MODEL as DEFAULT_ROUTING_PERFORMANCE_MODEL,
)
from runtime_api.model_catalog import (
    DEFAULT_THREAD_TITLE_MODEL as DEFAULT_THREAD_TITLE_MODEL,
)
from runtime_api.model_catalog import DISABLED_MODEL_PREFIXES, model_is_disabled
from runtime_api.model_catalog import (
    FABLE_MODEL_IDS as FABLE_MODEL_IDS,
)
from runtime_api.model_catalog import (
    MODEL_PROVIDERS as MODEL_PROVIDERS,
)
from runtime_api.model_catalog import (
    PROVIDER_FALLBACK_MODELS as PROVIDER_FALLBACK_MODELS,
)
from runtime_api.model_catalog import (
    SUPPORTED_MODEL_IDS as SUPPORTED_MODEL_IDS,
)
from runtime_api.model_catalog import (
    SUPPORTED_MODELS as SUPPORTED_MODELS,
)
from runtime_api.model_catalog import (
    ModelOption as ModelOption,
)
from runtime_api.model_catalog import (
    _option as _option,
)
from runtime_api.model_catalog import (
    model_context_window as model_context_window,
)
from runtime_api.model_catalog import (
    model_supports_effort as model_supports_effort,
)
from runtime_api.model_catalog import (
    model_supports_images as model_supports_images,
)

if TYPE_CHECKING:
    from runtime_api.gateway_auth import GatewayBearer


# The most a model call may take, its retries across the fallback included. The
# backend fails a run that went quiet for twice this (``openswe/threads/stalls.py``).
MODEL_CALL_BUDGET: Final = timedelta(minutes=45)
# Output tokens a call may produce, unless the run's settings say otherwise.
DEFAULT_LLM_MAX_TOKENS: Final = 64_000


# --- Provider settings ------------------------------------------------------------------------

OpenAIReasoningEffort = Literal["none", "low", "medium", "high", "xhigh", "max"]
# OpenAI's Responses API only returns human-readable reasoning text when a
# summary is requested; without it, reasoning happens silently (billed in
# output tokens) and the reasoning content block arrives empty.
OpenAIReasoningSummary = Literal["auto", "concise", "detailed"]
AnthropicThinkingType = Literal["adaptive"]
AnthropicThinkingDisplay = Literal["summarized", "omitted"]
AnthropicEffort = Literal["low", "medium", "high", "xhigh", "max"]
GoogleThinkingLevel = Literal["minimal", "low", "medium", "high", "xhigh"]
FireworksReasoningEffort = Literal["none", "low", "medium", "high", "xhigh", "max"]


class OpenAIReasoning(TypedDict, total=False):
    effort: OpenAIReasoningEffort
    summary: OpenAIReasoningSummary


DEFAULT_LLM_REASONING: OpenAIReasoning = {"effort": "medium", "summary": "auto"}


class AnthropicThinking(TypedDict, total=False):
    type: AnthropicThinkingType
    display: AnthropicThinkingDisplay


class ModelKwargs(TypedDict, total=False):
    max_tokens: int | None
    reasoning: OpenAIReasoning | None
    reasoning_effort: OpenAIReasoningEffort | None
    thinking: AnthropicThinking | None
    effort: AnthropicEffort | None
    thinking_level: GoogleThinkingLevel | None
    include_thoughts: bool | None
    temperature: float | None
    max_retries: int | None
    timeout: float | None
    store: bool | None
    include: list[str] | None
    output_version: Literal["responses/v1"] | None
    model_kwargs: dict[str, object] | None


_ANTHROPIC_EFFORTS: set[AnthropicEffort] = {"low", "medium", "high", "xhigh", "max"}


def model_request_defaults(model_id: str) -> ModelKwargs:
    if model_id.startswith("google_genai:gemini-4-"):
        return {"timeout": 900.0, "temperature": None}
    return {}


def supports_google_thinking_level(model_id: str) -> bool:
    return model_id.startswith(("google_genai:gemini-3", "google_genai:gemini-4-"))


def openai_reasoning_for(
    profile_effort: str | None,
    *,
    default_effort: OpenAIReasoningEffort | None = None,
) -> OpenAIReasoning | None:
    """Return an OpenAI reasoning kwarg from a profile effort string.

    Requests ``summary: "auto"`` for every reasoning effort so the Responses
    API emits visible reasoning text. ``effort: "none"`` disables reasoning
    entirely, so no summary is attached.
    """
    effort = profile_effort or default_effort or DEFAULT_LLM_REASONING.get("effort")
    if effort == "none":
        return {"effort": "none"}
    if effort == "low":
        return {"effort": "low", "summary": "auto"}
    if effort == "medium":
        return {"effort": "medium", "summary": "auto"}
    if effort == "high":
        return {"effort": "high", "summary": "auto"}
    if effort == "xhigh":
        return {"effort": "xhigh", "summary": "auto"}
    if effort == "max":
        return {"effort": "max", "summary": "auto"}
    return None


def anthropic_thinking_for(profile_effort: str | None) -> AnthropicThinking | None:
    if profile_effort in _ANTHROPIC_EFFORTS:
        # `display: "summarized"` makes Opus 4.7+ return the (summarized) reasoning
        # text in the response. The adaptive default is "omitted", which streams a
        # reasoning block carrying only a signature and no visible thinking — so the
        # dashboard never has any text to render.
        return {"type": "adaptive", "display": "summarized"}
    return None


def anthropic_effort_for(profile_effort: str | None) -> AnthropicEffort | None:
    if profile_effort in _ANTHROPIC_EFFORTS:
        return profile_effort
    return None


def fireworks_reasoning_effort_for(profile_effort: str | None) -> FireworksReasoningEffort | None:
    """Map profile effort to a Fireworks ``reasoning_effort`` value.

    Fireworks' OpenAI-compatible API accepts ``reasoning_effort`` on its reasoning
    models. ``none`` disables reasoning; ``xhigh``/``max`` are only honored by models
    that advertise them (e.g. DeepSeek V4 Pro). The per-model ``efforts`` lists in
    ``SUPPORTED_MODELS`` gate which values can actually reach this function.
    """
    if profile_effort == "none":
        return "none"
    if profile_effort == "low":
        return "low"
    if profile_effort == "medium":
        return "medium"
    if profile_effort == "high":
        return "high"
    if profile_effort == "xhigh":
        return "xhigh"
    if profile_effort == "max":
        return "max"
    return None


def google_thinking_level_for(
    profile_effort: str | None, *, model_id: str = ""
) -> GoogleThinkingLevel | None:
    """Map profile effort to the model's supported Gemini thinking level."""
    if profile_effort == "xhigh" and model_supports_effort(model_id, "xhigh"):
        return "xhigh"
    if profile_effort in ("minimal", "none"):
        return "minimal"
    if profile_effort == "low":
        return "low"
    if profile_effort == "medium":
        return "medium"
    if profile_effort in ("high", "xhigh", "max"):
        return "high"
    return None


def xai_reasoning_for(profile_effort: str | None) -> OpenAIReasoning | None:
    """Map profile effort to an xAI Responses API ``reasoning`` dict."""
    if profile_effort in ("low", "medium", "high", "xhigh"):
        return {"effort": profile_effort}
    return None


@dataclass(frozen=True)
class ProviderModelOptions:
    kwargs: ModelKwargs
    reasoning_effort: str | None

    @classmethod
    def build(
        cls,
        model_id: str,
        profile_effort: str | None,
        *,
        max_tokens: int = DEFAULT_LLM_MAX_TOKENS,
        openai_reasoning_default: OpenAIReasoning | None = None,
    ) -> Self:
        kwargs = model_request_defaults(model_id)
        kwargs["max_tokens"] = max_tokens
        reasoning_effort: str | None = None
        if model_id.startswith("openai:"):
            reasoning = openai_reasoning_for(profile_effort) or openai_reasoning_default
            if reasoning is not None:
                kwargs["reasoning"] = reasoning
                reasoning_effort = reasoning.get("effort")
        elif model_id.startswith("anthropic:"):
            thinking = anthropic_thinking_for(profile_effort)
            if thinking is not None:
                kwargs["thinking"] = thinking
            elif model_id in SUPPORTED_MODEL_IDS:
                # Claude 5 thinks by default even on fallback calls without an effort.
                kwargs["thinking"] = {"type": "adaptive"}
            effort = anthropic_effort_for(profile_effort)
            if effort is not None:
                kwargs["effort"] = effort
                reasoning_effort = effort
        elif supports_google_thinking_level(model_id):
            thinking_level = google_thinking_level_for(profile_effort, model_id=model_id)
            if thinking_level is not None:
                kwargs["thinking_level"] = thinking_level
                reasoning_effort = thinking_level
            # Without thought summaries Gemini streams nothing until it has finished
            # thinking, often a minute on high effort.
            kwargs["include_thoughts"] = True
        elif model_id.startswith("fireworks:"):
            effort = fireworks_reasoning_effort_for(profile_effort)
            if effort is not None:
                kwargs["model_kwargs"] = {"reasoning_effort": effort}
                reasoning_effort = effort
        elif model_id.startswith("baseten:") and profile_effort in ("low", "high", "max"):
            kwargs["reasoning_effort"] = profile_effort
            reasoning_effort = profile_effort
        elif model_id.startswith("xai:"):
            reasoning = xai_reasoning_for(profile_effort)
            if reasoning is not None:
                kwargs["reasoning"] = reasoning
                reasoning_effort = reasoning.get("effort")
        return cls(kwargs, reasoning_effort)


def provider_model_kwargs(
    model_id: str,
    profile_effort: str | None,
    *,
    max_tokens: int,
    openai_reasoning_default: OpenAIReasoning | None = None,
) -> ModelKwargs:
    """Build provider-specific kwargs for ``make_model`` from a model id and effort."""
    return ProviderModelOptions.build(
        model_id,
        profile_effort,
        max_tokens=max_tokens,
        openai_reasoning_default=openai_reasoning_default,
    ).kwargs


# --- LangSmith LLM Gateway --------------------------------------------------------------------
#
# The LLM Gateway (https://docs.langchain.com/langsmith/llm-gateway) proxies
# provider calls through LangSmith: the client authenticates with a LangSmith API
# key and the gateway resolves the real provider key from workspace Provider
# Secrets, enforcing spend/PII/secrets policies and tracing every call.

DEFAULT_GATEWAY_BASE_URL: Final = "https://gateway.smith.langchain.com"

# The gateway records every ``X-Gateway-*`` request header as metadata. Gateway
# usage can be broken down by it, and spend caps and rate limits can be scoped to
# it. ``X-Gateway-Service`` is the gateway's conventional header for the calling
# product, so Robin's model calls stay separable from the same person's other
# gateway traffic.
GATEWAY_SERVICE_HEADER: Final = "X-Gateway-Service"
GATEWAY_SERVICE_NAME: Final = "robin"
GATEWAY_MODEL_ROUTE_HEADER: Final = "X-Gateway-Model-Route"
GatewayModelRoute = Literal["auto", "default"]

# Provider prefix -> base-URL suffix appended to the gateway host. Each suffix
# matches the SDK's own path handling: the OpenAI SDK appends
# ``/chat/completions`` to a ``/v1`` base, Fireworks appends
# ``/v1/chat/completions`` to a bare provider host, Anthropic appends
# ``/v1/messages`` to a bare host, and google-genai (with ``vertexai=True``)
# appends ``/<api_version>/publishers/google/models/...`` to ``/vertex``. Any
# unlisted provider is rejected rather than called directly.
_GATEWAY_PROVIDER_PATHS: Final[Mapping[str, str]] = {
    "openai": "/openai/v1",
    "anthropic": "/anthropic",
    "baseten": "/baseten/v1",
    "fireworks": "/fireworks",
    "google_genai": "/vertex",
    "xai": "/xai/v1",
    "langsmith": "/langchain/v1",
}


def _env(*names: str) -> str | None:
    """The first of ``names`` set to something other than whitespace."""
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return None


def gateway_api_key() -> str | None:
    """LangSmith API key used to authenticate gateway calls.

    Prefer a gateway-specific key, then the standard LangSmith key. The key
    LangGraph Platform injects as ``LANGSMITH_API_KEY`` can lack the
    ``gateway:invoke`` permission, which is what ``LANGSMITH_GATEWAY_API_KEY`` is for.
    """
    return _env("LANGSMITH_GATEWAY_API_KEY") or _env("LANGSMITH_API_KEY")


def gateway_base_url() -> str:
    """Gateway host, overridable via ``LANGSMITH_GATEWAY_BASE_URL`` (regional/self-hosted)."""
    return (_env("LANGSMITH_GATEWAY_BASE_URL") or DEFAULT_GATEWAY_BASE_URL).rstrip("/")


_GOOGLE_ENV_LOCK: Final = threading.Lock()
_GOOGLE_AMBIENT_ENV: Final = (
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION",
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
)


def gateway_overrides(
    model_id: str, *, bearer: GatewayBearer | None = None, timeout: float | None = None
) -> dict[str, object]:
    """Route a model through the gateway, refusing missing credentials or unsupported providers."""
    provider = model_id.split(":", 1)[0]
    path = _GATEWAY_PROVIDER_PATHS.get(provider)
    if path is None:
        raise ValueError(f"Provider {provider!r} is not supported by the LangSmith gateway")
    base_url = f"{gateway_base_url()}{path}"
    if bearer is not None:
        overrides = bearer.sdk_overrides(provider, base_url, timeout=timeout)
    elif api_key := gateway_api_key():
        if provider == "google_genai":
            from runtime_api.gateway_auth import GatewayBearer

            overrides = GatewayBearer.static(api_key).sdk_overrides(
                provider, base_url, timeout=timeout
            )
        else:
            overrides = {"api_key": api_key}
    else:
        raise ValueError("LANGSMITH_GATEWAY_API_KEY or LANGSMITH_API_KEY is required")
    overrides["base_url"] = base_url
    headers = {GATEWAY_SERVICE_HEADER: GATEWAY_SERVICE_NAME, GATEWAY_MODEL_ROUTE_HEADER: "default"}
    if provider in ("openai", "xai"):
        # Use HTTPS Responses through the gateway; tool-calling OpenAI
        # reasoning models reject reasoning_effort on Chat Completions,
        # and xAI's Responses API returns encrypted reasoning for replay.
        overrides["use_responses_api"] = True
    if provider == "google_genai":
        overrides["vertexai"] = True
        overrides["api_version"] = "v1beta1"
        overrides["project"] = None
        overrides["location"] = None
        overrides["additional_headers"] = headers
    elif provider == "fireworks":
        # ChatFireworks has no client-level header option; it sends
        # ``model_kwargs["extra_headers"]`` with every request.
        overrides["model_kwargs"] = {"extra_headers": headers}
    else:
        overrides["default_headers"] = headers
    return overrides


# --- Building the chat model ------------------------------------------------------------------

# Anthropic SDK default is 2; a 529 burst can outlive that. Bump to give the
# primary provider a fair chance before the fallback kicks in.
DEFAULT_MAX_RETRIES: Final = 6

# Per-request deadline. Without one a stalled provider connection can park a run
# for as long as the socket stays half-open (observed: a single call wedged for an
# hour). Every provider we ship accepts ``timeout``; keep it generous enough for
# max-effort reasoning on a long context, and let ``max_retries`` above turn a
# stall into a retry instead of a dead run.
DEFAULT_REQUEST_TIMEOUT_SECONDS: Final = 600.0
_TIMEOUT_PROVIDER_PREFIXES: Final = (
    "openai:",
    "anthropic:",
    "baseten:",
    "google_genai:",
    "fireworks:",
    "xai:",
    "langsmith:",
)


def _configure_openai_responses_kwargs(model_kwargs: dict[str, object]) -> None:
    model_kwargs.setdefault("store", False)
    model_kwargs.setdefault("output_version", "responses/v1")
    include = model_kwargs.get("include")
    if include is None:
        model_kwargs["include"] = ["reasoning.encrypted_content"]
    elif isinstance(include, list) and "reasoning.encrypted_content" not in include:
        model_kwargs["include"] = [*include, "reasoning.encrypted_content"]


def _openai_profile(model_id: str) -> dict[str, object] | None:
    """Model profile with the catalog's context window for OpenAI-SDK providers."""
    context_window = model_context_window(model_id)
    if not model_id.startswith(("openai:", "xai:")) or context_window is None:
        return None
    # The bundled profile has no public accessor; init_chat_model imports this module next anyway.
    from langchain_openai.chat_models.base import _get_default_model_profile  # noqa: PLC2701

    profile: dict[str, object] = dict(_get_default_model_profile(model_id.partition(":")[2]))
    profile["max_input_tokens"] = context_window
    return profile


def model_init_kwargs(
    model_id: str,
    kwargs: Mapping[str, object],
    *,
    gateway: GatewayBearer | None = None,
) -> tuple[str, dict[str, object]]:
    """Build provider SDK arguments with mandatory gateway routing."""
    model_kwargs: dict[str, object] = dict(model_request_defaults(model_id))
    model_kwargs.update(kwargs)
    model_kwargs.setdefault("max_retries", DEFAULT_MAX_RETRIES)
    if model_id.startswith(_TIMEOUT_PROVIDER_PREFIXES):
        model_kwargs.setdefault("timeout", DEFAULT_REQUEST_TIMEOUT_SECONDS)

    if model_id.startswith(_TIMEOUT_PROVIDER_PREFIXES):
        # Stream every call, not only those a person watches: Slack and GitHub runs
        # aren't streamed. Without a stream LangSmith has no time to first token, a
        # call that never answers can't be told from a slow one before the request
        # timeout, and a long answer is cut off by that timeout.
        model_kwargs.setdefault("streaming", True)
    timeout = model_kwargs.get("timeout")
    overrides = gateway_overrides(
        model_id,
        bearer=gateway,
        timeout=float(timeout) if isinstance(timeout, int | float) else None,
    )
    for key, value in overrides.items():
        existing = model_kwargs.get(key)
        if isinstance(existing, Mapping) and isinstance(value, Mapping):
            merged = dict(existing)
            for inner_key, inner_value in value.items():
                current = merged.get(inner_key)
                if isinstance(current, Mapping) and isinstance(inner_value, Mapping):
                    inner_value = {**current, **inner_value}
                merged[inner_key] = inner_value
            value = merged
        model_kwargs[key] = value

    if model_id.startswith(("openai:", "xai:")):
        _configure_openai_responses_kwargs(model_kwargs)
    elif model_id.startswith("anthropic:"):
        thinking = model_kwargs.get("thinking")
        if isinstance(thinking, Mapping) and thinking.get("type") == "adaptive":
            # Per-call memory and summarization can change the prefix Claude signed.
            model_kwargs["thinking"] = {
                "block_binding": {"prefix_mismatch_behavior": "drop_block"},
                **thinking,
            }
            beta = "thinking-binding-controls-2026-08-01"
            betas = model_kwargs.get("betas")
            if betas is None:
                model_kwargs["betas"] = [beta]
            elif isinstance(betas, list) and beta not in betas:
                model_kwargs["betas"] = [*betas, beta]

    init_model_id = model_id
    if model_id.startswith(("baseten:", "xai:", "langsmith:")):
        init_model_id = model_id.split(":", 1)[1]
        model_kwargs["model_provider"] = "openai"

    openai_profile = _openai_profile(model_id)
    if openai_profile is not None:
        model_kwargs["profile"] = openai_profile
    return init_model_id, model_kwargs


def build_chat_model(
    model_id: str,
    kwargs: Mapping[str, object],
    *,
    gateway: GatewayBearer | None = None,
) -> BaseChatModel:
    """The chat model for ``model_id`` with ``kwargs``, as ``model_init_kwargs`` sets it up.

    ``gateway`` authenticates a gateway-routed model's every request as whoever the run
    acts for; without it the deployment's LangSmith API key does.
    """
    if model_is_disabled(model_id):
        raise ValueError(f"{model_id!r} is temporarily disabled")
    init_model_id, model_kwargs = model_init_kwargs(model_id, kwargs, gateway=gateway)
    if not model_id.startswith("google_genai:"):
        return init_chat_model(model=init_model_id, **cast(dict[str, Any], model_kwargs))
    # ChatGoogleGenerativeAI's Vertex initializer hands off api_key through os.environ and
    # lets ambient GOOGLE_CLOUD_* / GOOGLE_API_KEY / GEMINI_API_KEY override client auth and URLs.
    with _GOOGLE_ENV_LOCK:
        saved = {name: os.environ.pop(name) for name in _GOOGLE_AMBIENT_ENV if name in os.environ}
        try:
            return init_chat_model(model=init_model_id, **cast(dict[str, Any], model_kwargs))
        finally:
            os.environ.update(saved)


def make_model(
    model_id: str,
    *,
    gateway: GatewayBearer | None = None,
    **kwargs: Unpack[ModelKwargs],
) -> BaseChatModel:
    """Build a chat model, routed through the LangSmith LLM Gateway."""
    return build_chat_model(model_id, kwargs, gateway=gateway)


# --- The model each call goes to ----------------------------------------------------------------

_json_object = TypeAdapter(dict[str, JsonValue])


FallbackSource = Literal["setting", "env", "default"]


@dataclass(frozen=True)
class FallbackModels:
    """The model a call on each provider's models falls back to while it fails transiently.

    An admin's choice for the provider wins (``None``: no fallback), then the deployment's
    one fallback model for every provider (``LLM_FALLBACK_MODEL_ID``), then the other
    provider's default (``PROVIDER_FALLBACK_MODELS``). A provider with none of them, such as
    Google, has no fallback.
    """

    chosen: Mapping[str, str | None] = field(default_factory=dict)
    deployment: str | None = None
    reasoning_efforts: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def of(cls, models: RunModels) -> Self:
        return cls(
            models.fallback_models, models.fallback_model_id, models.fallback_reasoning_efforts
        )

    @classmethod
    def none(cls) -> Self:
        """No provider's models fall back."""
        return cls(dict.fromkeys(MODEL_PROVIDERS))

    @staticmethod
    def refusal(provider: str, model_id: str | None) -> str | None:
        """Why an admin may not make ``model_id`` (None: no fallback) the fallback of
        ``provider``'s models.

        Only another provider's model the catalog offers as a default, and one the gateway
        routes: a fallback never takes a call off the gateway to a provider it doesn't
        govern, such as a local or self-hosted one.
        """
        if provider not in MODEL_PROVIDERS:
            return f"{provider!r} isn't a model provider; use one of {', '.join(MODEL_PROVIDERS)}"
        if model_id is None:
            return None
        option = _option(model_id)
        if option is None or option.get("hidden", False):
            return f"{model_id!r} isn't a supported model"
        if not option.get("can_be_default", True):
            return f"{model_id!r} cannot be a backup model"
        target = model_id.partition(":")[0]
        if target == provider:
            return f"{provider}'s backup model must come from another provider"
        if target not in _GATEWAY_PROVIDER_PATHS:
            return f"{model_id!r} isn't served through the LangSmith gateway"
        return None

    def source(self, provider: str) -> FallbackSource:
        """Where ``provider``'s fallback comes from."""
        if provider in self.chosen:
            return "setting"
        return "env" if self.deployment else "default"

    def for_provider(self, provider: str) -> str | None:
        """The fallback of ``provider``'s models, None for none."""
        if provider in self.chosen:
            return self.chosen[provider]
        return self.deployment or PROVIDER_FALLBACK_MODELS.get(provider)

    def defaults(self) -> dict[str, str | None]:
        """Each provider's fallback without an admin's choice."""
        unchosen = FallbackModels(deployment=self.deployment)
        return {provider: unchosen.for_provider(provider) for provider in MODEL_PROVIDERS}

    def spec(self, primary_model_id: str) -> ModelSpec | None:
        """The model a call on ``primary_model_id`` falls back to, if any."""
        provider, sep, _ = primary_model_id.partition(":")
        model_id = self.for_provider(provider) if sep else None
        if (
            not model_id
            or model_id == primary_model_id
            or model_id.startswith(DISABLED_MODEL_PREFIXES)
        ):
            return None
        effort = self.reasoning_efforts.get(provider)
        if provider not in self.chosen or (effort and not model_supports_effort(model_id, effort)):
            effort = None
        options = ProviderModelOptions.build(model_id, effort)
        return ModelSpec(
            model_id=model_id,
            kwargs=_json_object.validate_python(dict(options.kwargs)),
            reads_images=model_supports_images(model_id),
            reasoning_effort=options.reasoning_effort,
        )


def model_spec(
    model_id: str,
    kwargs: Mapping[str, object],
    *,
    fallbacks: FallbackModels | None = None,
    reasoning_effort: str | None = None,
) -> ModelSpec:
    """``model_id`` as the runtime calls it: whether it reads images, and its fallback."""
    return ModelSpec(
        model_id=model_id,
        kwargs=_json_object.validate_python(dict(kwargs)),
        reads_images=model_supports_images(model_id),
        fallback=(fallbacks or FallbackModels()).spec(model_id),
        reasoning_effort=reasoning_effort,
    )


def chosen_model(
    model_id: str, effort: object, *, fallbacks: FallbackModels | None = None
) -> ModelSpec:
    """A model the run calls by id, such as one a person asked for, at ``effort``."""
    options = ProviderModelOptions.build(model_id, effort if isinstance(effort, str) else None)
    return model_spec(
        model_id,
        dict(options.kwargs),
        fallbacks=fallbacks,
        reasoning_effort=options.reasoning_effort,
    )


def model_for(models: RunModels, held: Mapping[str, object]) -> ModelSpec:
    """The model the next call goes to: one a person asked for, a route's, or the run's own.

    ``held`` is the run's held state: what a person asked for (``requested_model``),
    the route the run took (``model_route``) and the thread's model
    (``selected_model_id``), each with its effort.
    """
    requested = held.get("requested_model")
    if isinstance(requested, str) and requested in SUPPORTED_MODEL_IDS:
        return chosen_model(
            requested,
            held.get("requested_effort"),
            fallbacks=FallbackModels.of(models)
            if models.requested_falls_back
            else FallbackModels.none(),
        )
    route = kept_route(held.get("model_route"))
    routed = models.routes.get(route) if route not in (None, "default") else None
    if routed is not None:
        return routed
    selected = held.get("selected_model_id")
    if (
        isinstance(selected, str)
        and selected in SUPPORTED_MODEL_IDS
        and selected != models.model.model_id
    ):
        return chosen_model(
            selected, held.get("selected_effort"), fallbacks=FallbackModels.of(models)
        )
    return models.model
