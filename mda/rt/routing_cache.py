"""Predict whether the main agent's last observed prompt cache is still warm."""

import json
from collections.abc import Mapping, Sequence
from hashlib import sha256
from math import inf
from typing import Literal

from langchain_core.messages import AIMessage, BaseMessage
from pydantic import JsonValue
from runtime_api.catalog import ModelSpec
from runtime_api.model_errors import is_model_failure_reply
from runtime_api.models import PROMPT_CACHE_1H_ANTHROPIC_MODELS, PROMPT_CACHE_30M_OPENAI_MODELS

from rt.model_calls import PROMPT_CACHE_TTL


class RoutingCache:
    """Record usage evidence, not an assertion that the next compiled prefix matches."""

    @staticmethod
    async def observe(
        messages: Sequence[BaseMessage], model: ModelSpec, now: float
    ) -> dict[str, JsonValue] | None:
        """Record completion at ``now``, a conservative upper bound on request start."""
        last = messages[-1] if messages else None
        if not isinstance(last, AIMessage) or is_model_failure_reply(last) or not 0 <= now < inf:
            return None
        if not (await RoutingCache._matches(last, model)) or last.usage_metadata is None:
            return None
        usage = last.usage_metadata
        input_tokens = await RoutingCache._count(usage.get("input_tokens"))
        if input_tokens is None:
            return None
        details: Mapping[str, object] = usage.get("input_token_details") or {}
        read = max(
            [
                (await RoutingCache._count(details.get(key))) or 0
                for key in ("cache_read", "priority_cache_read", "flex_cache_read")
            ]
        )
        write = max(
            [
                (await RoutingCache._count(details.get(key))) or 0
                for key in (
                    "cache_creation",
                    "cache_write",
                    "ephemeral_1h_input_tokens",
                    "priority_cache_creation",
                    "flex_cache_creation",
                )
            ]
        )
        if read + write > input_tokens:
            return None
        return {
            "model_id": model.model_id,
            "model_kwargs_fingerprint": (await RoutingCache._fingerprint(model)),
            "observed_at": now,
            "input_tokens": input_tokens,
            "cache_read_tokens": read,
            "cache_write_tokens": write,
        }

    @staticmethod
    async def predict(
        record: object, model: ModelSpec, now: float
    ) -> Literal["warm", "cold", "unknown"]:
        """Predict by age; ``cold`` means the known window elapsed, not eviction."""
        ttl = await RoutingCache.retention(model)
        if (
            ttl is None
            or not isinstance(record, Mapping)
            or record.get("model_id") != model.model_id
        ):
            return "unknown"
        if record.get("model_kwargs_fingerprint") != (await RoutingCache._fingerprint(model)):
            return "unknown"
        observed_at = record.get("observed_at")
        if (
            not isinstance(observed_at, int | float)
            or isinstance(observed_at, bool)
            or not 0 <= observed_at <= now < inf
        ):
            return "unknown"
        read = await RoutingCache._count(record.get("cache_read_tokens"))
        write = await RoutingCache._count(record.get("cache_write_tokens"))
        if read is None or write is None or read + write == 0:
            return "unknown"
        return "cold" if observed_at <= now - ttl else "warm"

    @staticmethod
    async def _count(value: object) -> int | None:
        return value if type(value) is int and value >= 0 else None

    @staticmethod
    async def _fingerprint(model: ModelSpec) -> str:
        return sha256(json.dumps(model.kwargs, sort_keys=True).encode()).hexdigest()

    @staticmethod
    async def _matches(message: AIMessage, model: ModelSpec) -> bool:
        metadata = message.response_metadata
        if metadata.get("status") in ("incomplete", "failed", "cancelled"):
            return False
        provider, _, name = model.model_id.partition(":")
        if metadata.get("model_provider", provider) != provider:
            return False
        names = [metadata[key] for key in ("model_name", "model") if key in metadata]
        return bool(names) and all(value in (model.model_id, name) for value in names)

    @staticmethod
    async def retention(model: ModelSpec) -> int | None:
        locations = [model.kwargs]
        for key in ("model_kwargs", "extra_body"):
            nested = model.kwargs.get(key)
            if isinstance(nested, dict):
                locations.append(nested)
        if model.model_id in PROMPT_CACHE_1H_ANTHROPIC_MODELS:
            if PROMPT_CACHE_TTL == "1h" and not any("cache_control" in obj for obj in locations):
                return 3600
            return None
        if model.model_id not in PROMPT_CACHE_30M_OPENAI_MODELS or any(
            "prompt_cache_retention" in obj or "prompt_cache_breakpoint" in obj for obj in locations
        ):
            return None
        options = [
            obj["prompt_cache_options"] for obj in locations if "prompt_cache_options" in obj
        ]
        if not options:
            return 1800
        if len(options) != 1:
            return None
        option = options[0]
        if (
            isinstance(option, dict)
            and option.keys() <= {"mode", "ttl"}
            and option.get("mode", "implicit") in ("implicit", "explicit")
            and option.get("ttl", "30m") == "30m"
        ):
            return 1800
        return None
