"""Single source of truth for Robin's supported models and default roles.

Kept free of third-party imports so CI workflows and lightweight scripts can
read the catalog and defaults directly without installing runtime dependencies.
"""

from collections.abc import Mapping
from typing import Final, NotRequired, TypedDict


class ModelOption(TypedDict):
    id: str
    label: str
    efforts: list[str]
    default_effort: str
    supports_images: bool
    context_window: int
    can_be_default: NotRequired[bool]
    hidden: NotRequired[bool]


SUPPORTED_MODELS: list[ModelOption] = [
    {
        "id": "anthropic:claude-opus-5-5",
        "label": "Opus 5.5",
        "efforts": ["low", "medium", "high", "xhigh", "max"],
        "default_effort": "high",
        "supports_images": True,
        "context_window": 1_000_000,
    },
    {
        "id": "anthropic:claude-sonnet-5-5",
        "label": "Sonnet 5.5",
        "efforts": ["low", "medium", "high", "xhigh", "max"],
        "default_effort": "high",
        "supports_images": True,
        "context_window": 1_000_000,
    },
    {
        "id": "anthropic:claude-haiku-5-5",
        "label": "Haiku 5.5",
        "efforts": ["low", "medium", "high", "xhigh", "max"],
        "default_effort": "medium",
        "supports_images": True,
        "context_window": 1_000_000,
    },
    {
        "id": "anthropic:claude-fable-5-2",
        "label": "Fable 5.2",
        "efforts": ["low", "medium", "high", "xhigh", "max"],
        "default_effort": "high",
        "supports_images": True,
        "context_window": 1_000_000,
        "can_be_default": False,
    },
    {
        "id": "openai:gpt-6.2-astra",
        "label": "GPT-6.2 Astra",
        "efforts": ["low", "medium", "high", "xhigh", "max"],
        "default_effort": "low",
        "supports_images": True,
        # Codex serves OpenAI models with a smaller window than the public API.
        "context_window": 272_000,
    },
    {
        "id": "openai:gpt-6.2-sol",
        "label": "GPT-6.2 Sol",
        "efforts": ["none", "low", "medium", "high", "xhigh"],
        "default_effort": "xhigh",
        "supports_images": True,
        "context_window": 272_000,
    },
    {
        "id": "openai:gpt-6.1-terra",
        "label": "GPT-6.1 Terra",
        "efforts": ["none", "low", "medium", "high", "xhigh", "max"],
        "default_effort": "medium",
        "supports_images": True,
        "context_window": 272_000,
    },
    {
        "id": "openai:gpt-6-luna",
        "label": "GPT-6 Luna",
        "efforts": ["none", "low", "medium", "high", "xhigh", "max"],
        "default_effort": "xhigh",
        "supports_images": True,
        "context_window": 272_000,
    },
    {
        "id": "google_genai:gemini-4-carbon",
        "label": "Gemini 4 Carbon",
        "efforts": ["low", "medium", "high"],
        "default_effort": "medium",
        "supports_images": True,
        "context_window": 1_048_576,
    },
    {
        "id": "google_genai:gemini-4-neon",
        "label": "Gemini 4 Neon",
        "efforts": ["low", "medium", "high", "xhigh"],
        "default_effort": "high",
        "supports_images": True,
        "context_window": 1_048_576,
    },
    {
        "id": "google_genai:gemini-4-hydrogen",
        "label": "Gemini 4 Hydrogen",
        "efforts": ["low", "medium", "high", "xhigh"],
        "default_effort": "high",
        "supports_images": True,
        "context_window": 1_048_576,
    },
    {
        "id": "fireworks:accounts/fireworks/models/kimi-k3p1-pro",
        "label": "Kimi K3.1 Pro",
        "efforts": ["low", "high", "max"],
        "default_effort": "high",
        "supports_images": True,
        "context_window": 1_048_576,
    },
    {
        "id": "xai:grok-4.7",
        "label": "Grok 4.7",
        "efforts": ["low", "medium", "high", "xhigh"],
        "default_effort": "high",
        "supports_images": True,
        "context_window": 500_000,
    },
]

SUPPORTED_MODEL_IDS: frozenset[str] = frozenset(m["id"] for m in SUPPORTED_MODELS)
# Models the deployment's Fable switch (ZDR) gates.
FABLE_MODEL_IDS: frozenset[str] = frozenset(
    m["id"] for m in SUPPORTED_MODELS if m["id"].startswith("anthropic:claude-fable")
)

# Default model roles. Update here when rotating defaults or deprecating a model.
DEFAULT_ANTHROPIC_MODEL: Final[str] = "anthropic:claude-opus-5-5"
DEFAULT_MODEL_ID: Final[str] = "openai:gpt-6.2-sol"
DEFAULT_MODEL_EFFORT: Final[str] = "medium"

DEFAULT_ROUTING_FAST_MODEL: Final[tuple[str, str]] = (DEFAULT_MODEL_ID, DEFAULT_MODEL_EFFORT)
DEFAULT_ROUTING_BALANCED_MODEL: Final[tuple[str, str]] = (DEFAULT_MODEL_ID, DEFAULT_MODEL_EFFORT)
DEFAULT_ROUTING_PERFORMANCE_MODEL: Final[tuple[str, str]] = (DEFAULT_ANTHROPIC_MODEL, "high")

DEFAULT_REVIEW_SCOUT_MODEL: Final[tuple[str, str]] = (DEFAULT_MODEL_ID, DEFAULT_MODEL_EFFORT)
DEFAULT_THREAD_TITLE_MODEL: Final[tuple[str, str]] = ("openai:gpt-6-luna", "low")

# Cross-provider fallback used when a primary provider fails.
PROVIDER_FALLBACK_MODELS: Final[Mapping[str, str]] = {
    "anthropic": "openai:gpt-6.2-sol",
    "openai": DEFAULT_ANTHROPIC_MODEL,
}
assert all(
    target.partition(":")[0] != provider for provider, target in PROVIDER_FALLBACK_MODELS.items()
), "Cross-provider fallback must target a different provider"

# Models with verified prompt-cache retention windows for RoutingCache.
PROMPT_CACHE_1H_ANTHROPIC_MODELS: Final[frozenset[str]] = frozenset({DEFAULT_ANTHROPIC_MODEL})
PROMPT_CACHE_30M_OPENAI_MODELS: Final[frozenset[str]] = frozenset(
    {"openai:gpt-6.1-sol", "openai:gpt-6.2-sol"}
)


def _option(model_id: str) -> ModelOption | None:
    return next((m for m in SUPPORTED_MODELS if m["id"] == model_id), None)


def model_supports_effort(model_id: str, effort: str) -> bool:
    option = _option(model_id)
    return option is not None and effort in option["efforts"]


def model_supports_images(model_id: str) -> bool:
    option = _option(model_id)
    return option is not None and option["supports_images"]


def model_context_window(model_id: str) -> int | None:
    option = _option(model_id)
    return None if option is None else option["context_window"]


def fallback_model_id_for(primary_model_id: str) -> str | None:
    """Return the cross-provider fallback model id for a given primary, if any.

    Anthropic primaries fall back to OpenAI and vice versa. Returns ``None``
    when the provider has no configured cross-provider fallback (e.g. Google,
    local, or self-hosted providers we don't want to silently route off-host).
    """
    provider, sep, _ = primary_model_id.partition(":")
    if not sep:
        return None
    return PROVIDER_FALLBACK_MODELS.get(provider)
