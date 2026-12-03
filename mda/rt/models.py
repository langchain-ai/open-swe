"""Chat models for the models Open SWE picked when it dispatched a run.

The backend sends model ids and provider settings, never keys. Every model calls
through the gateway as whoever its run acts for (``rt.gateway``). Both sides build
models with ``runtime_api.models``. The model middleware owns retries here.
"""

import json
import logging
from functools import lru_cache
from typing import Final
from urllib.parse import urlsplit

from langchain_anthropic import ChatAnthropic
from langchain_core.language_models import BaseChatModel
from langchain_fireworks import ChatFireworks
from langchain_openai import ChatOpenAI
from pydantic import JsonValue, TypeAdapter
from runtime_api.catalog import ModelSpec
from runtime_api.models import build_chat_model

from rt.gateway import GATEWAY_BEARER

_SDK_RETRY_DISABLE: Final = {
    "openai": 0,
    "anthropic": 0,
    "fireworks": 0,
    "google_genai": 1,
    "xai": 0,
}
_kwargs = TypeAdapter(dict[str, JsonValue])
logger = logging.getLogger(__name__)


@lru_cache(maxsize=32)
def _build(model_id: str, kwargs_json: str) -> BaseChatModel:
    kwargs = _kwargs.validate_python(json.loads(kwargs_json))
    provider = model_id.split(":", 1)[0]
    if provider in _SDK_RETRY_DISABLE:
        disabled = _SDK_RETRY_DISABLE[provider]
        if "max_retries" in kwargs and kwargs["max_retries"] != disabled:
            logger.warning(
                "Ignoring SDK retry override because model middleware owns retries",
                extra={"provider": provider},
            )
        kwargs["max_retries"] = disabled
    return build_chat_model(model_id, kwargs, gateway=GATEWAY_BEARER)


def _unbound(model: object) -> object:
    for _ in range(10):
        bound = getattr(model, "bound", None)
        if bound is None or bound is model:
            break
        model = bound
    return model


def middleware_retries(model: object) -> bool:
    """Whether this model's provider retry control is known and disabled."""
    model = _unbound(model)
    if isinstance(model, ChatOpenAI | ChatAnthropic | ChatFireworks):
        return model.max_retries == 0
    return (
        type(model).__module__.startswith("langchain_google_genai.")
        and getattr(model, "max_retries", None) == 1
    )


def calls_openai(model: object) -> bool:
    """Whether ``model`` calls OpenAI itself, directly or through the gateway.

    xAI and Baseten models are ``ChatOpenAI`` too, sent to other providers.
    """
    if not isinstance(model, ChatOpenAI):
        return False
    base = urlsplit(model.openai_api_base or "https://api.openai.com/v1")
    return base.hostname == "api.openai.com" or base.path.rstrip("/").endswith("/openai/v1")


def streams_promptly(model: object) -> bool:
    """Whether a healthy call to ``model`` streams something back within seconds.

    Only OpenAI and Anthropic are measured to. A model that does not stream sends
    nothing until its whole reply is written, and Gemini thinks before it streams, for
    minutes at times.
    """
    model = _unbound(model)
    return (
        (isinstance(model, ChatAnthropic) or calls_openai(model))
        and getattr(model, "streaming", False) is True
        and getattr(model, "disable_streaming", True) is False
    )


def build_model(spec: ModelSpec) -> BaseChatModel:
    """The chat model for ``spec``, built once per distinct model and settings."""
    return _build(spec.model_id, json.dumps(spec.kwargs, sort_keys=True))
