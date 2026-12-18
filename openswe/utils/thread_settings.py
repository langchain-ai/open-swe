"""Per-thread snapshot of the profile settings a conversation runs under.

Threads are multi-party and long-lived: anyone can reply, and any participant can
edit their dashboard profile at any time. Thread-level model and repository
settings are therefore resolved once on the first run and stored on the thread.
Sender identity, personal instructions, and PR preferences remain per-message
context.

Later changes reach a thread only when something explicitly rewrites the
snapshot, which today means a per-run model override.
"""

import logging
from collections.abc import Mapping
from typing import Any, Literal, TypedDict

from pydantic import TypeAdapter, ValidationError
from runtime_api.model_catalog import NEON_MODEL_ID

from openswe.dashboard.options import (
    SUPPORTED_MODEL_IDS,
    model_supports_effort,
    normalize_model_choice,
)
from openswe.utils import ttl_cache

logger = logging.getLogger(__name__)

THREAD_SETTINGS_KEY = "agent_settings"
_CACHE_TTL_SECONDS = 300


class ThreadModel(TypedDict):
    model_id: str
    effort: str | None


class ThreadSettings(TypedDict, total=False):
    model_id: str
    effort: str | None
    subagent_model_id: str
    subagent_effort: str | None
    model_routing_enabled: bool
    neon_routing_enabled: bool
    explicit_model: bool
    model_handoff_complete: bool
    requested_model: str | None
    routing_models: dict[str, ThreadModel]
    repo_instructions: str | None
    tool_mode: Literal["code", "default", "traditional"] | None


_THREAD_SETTINGS_ADAPTER = TypeAdapter(ThreadSettings)


def thread_model_choice(metadata: Mapping[str, object]) -> tuple[str | None, str | None]:
    """The saved thread setting (on a routed thread, the model its last run's route chose
    first), then the requested `model`/`effort`, then the resolved values."""
    stored = metadata.get(THREAD_SETTINGS_KEY)
    settings = stored if isinstance(stored, Mapping) else {}
    implicit_neon = not (
        settings.get("neon_routing_enabled") is True
        or settings.get("explicit_model") is True
        or settings.get("requested_model") == NEON_MODEL_ID
    )
    saved = (settings.get("model_id"), settings.get("effort"))
    recorded = (metadata.get("model"), metadata.get("effort"))
    for model, effort in (
        *((recorded, saved) if settings.get("model_routing_enabled") else (saved, recorded)),
        (metadata.get("resolved_model"), metadata.get("resolved_effort")),
    ):
        if (
            isinstance(model, str)
            and model in SUPPORTED_MODEL_IDS
            and not (implicit_neon and model == NEON_MODEL_ID)
        ):
            return model, normalize_model_choice(model, effort)[1]
    return None, None


def normalize_thread_settings(settings: Mapping[str, Any]) -> tuple[ThreadSettings, bool]:
    """Remove obsolete or invalid settings from stored thread metadata."""
    try:
        value = _THREAD_SETTINGS_ADAPTER.validate_python(settings, strict=True)
    except ValidationError:
        return {}, bool(settings)
    implicit_neon = not (
        value.get("neon_routing_enabled")
        or value.get("explicit_model")
        or value.get("requested_model") == NEON_MODEL_ID
    )
    if (model_id := value.get("model_id")) is not None:
        if model_id not in SUPPORTED_MODEL_IDS or (implicit_neon and model_id == NEON_MODEL_ID):
            value.pop("model_id", None)
            value.pop("effort", None)
        elif (effort := value.get("effort")) is not None and not model_supports_effort(
            model_id, effort
        ):
            value["effort"] = None
    if (subagent_model := value.get("subagent_model_id")) is not None:
        if subagent_model not in SUPPORTED_MODEL_IDS or (
            implicit_neon and subagent_model == NEON_MODEL_ID
        ):
            value.pop("subagent_model_id", None)
            value.pop("subagent_effort", None)
        elif (
            subagent_effort := value.get("subagent_effort")
        ) is not None and not model_supports_effort(subagent_model, subagent_effort):
            value["subagent_effort"] = None
    if (requested := value.get("requested_model")) is not None and (
        requested not in SUPPORTED_MODEL_IDS
    ):
        value["requested_model"] = None
    if (routing_models := value.get("routing_models")) is not None:
        value["routing_models"] = {
            route: {
                "model_id": entry["model_id"],
                "effort": (
                    entry["effort"]
                    if entry["effort"] is not None
                    and model_supports_effort(entry["model_id"], entry["effort"])
                    else None
                ),
            }
            for route, entry in routing_models.items()
            if entry["model_id"] in SUPPORTED_MODEL_IDS
            and (entry["model_id"] != NEON_MODEL_ID or value.get("neon_routing_enabled"))
        }
    return value, value != settings


def _cache_key(thread_id: str) -> str:
    return f"thread-settings:{thread_id}"


async def load_thread_settings(_client: Any, thread_id: str) -> ThreadSettings:
    """The thread's stored settings, or an empty mapping when it has none yet."""
    from openswe.utils.thread_reads import read_thread

    async def _load() -> ThreadSettings:
        thread = await read_thread(thread_id)
        metadata = thread.get("metadata") or {}
        stored = metadata.get(THREAD_SETTINGS_KEY)
        return normalize_thread_settings(stored)[0] if isinstance(stored, dict) else {}

    try:
        return await ttl_cache.cached(_cache_key(thread_id), _CACHE_TTL_SECONDS, _load)
    except Exception:
        logger.debug("Could not read settings for thread %s", thread_id, exc_info=True)
        return {}


async def store_thread_settings(
    _client: Any, thread_id: str, settings: ThreadSettings, *, strict: bool = False
) -> None:
    """Persist the thread's settings, replacing any previous snapshot."""
    from pydantic import JsonValue

    from openswe.threads.store import THREADS

    try:
        payload: dict[str, JsonValue] = {
            THREAD_SETTINGS_KEY: TypeAdapter(dict[str, JsonValue]).validate_python(dict(settings))
        }
        updated = await THREADS.update(thread_id, payload)
        if updated is None and strict:
            raise LookupError(f"Thread {thread_id} is not indexed")
    except Exception:
        if strict:
            raise
        logger.debug("Could not store settings for thread %s", thread_id, exc_info=True)
        return
    ttl_cache.set_cached(_cache_key(thread_id), settings, _CACHE_TTL_SECONDS)
