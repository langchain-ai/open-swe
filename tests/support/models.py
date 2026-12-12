"""Catalog-derived test models so model rotations do not break unrelated tests."""

from typing import ClassVar

import pytest
from runtime_api.model_catalog import (
    DEFAULT_MODEL_EFFORT,
    DEFAULT_MODEL_ID,
    DEFAULT_ROUTING_PERFORMANCE_MODEL,
    DEFAULT_THREAD_TITLE_MODEL,
    FABLE_MODEL_IDS,
    SUPPORTED_MODELS,
    ModelOption,
)


class TestModels:
    """Stable model roles resolved from ``SUPPORTED_MODELS`` for tests."""

    DEFAULT: ClassVar[str] = DEFAULT_MODEL_ID
    DEFAULT_EFFORT: ClassVar[str] = DEFAULT_MODEL_EFFORT
    PERFORMANCE: ClassVar[str] = DEFAULT_ROUTING_PERFORMANCE_MODEL[0]
    PERFORMANCE_EFFORT: ClassVar[str] = DEFAULT_ROUTING_PERFORMANCE_MODEL[1]
    TITLE: ClassVar[str] = DEFAULT_THREAD_TITLE_MODEL[0]
    TITLE_EFFORT: ClassVar[str] = DEFAULT_THREAD_TITLE_MODEL[1]
    FABLE: ClassVar[str] = next(m["id"] for m in SUPPORTED_MODELS if m["id"] in FABLE_MODEL_IDS)
    OPENAI: ClassVar[str]
    ANTHROPIC: ClassVar[str]
    ANTHROPIC_ALT: ClassVar[str]
    FIREWORKS: ClassVar[str]
    ALT: ClassVar[str]

    @classmethod
    def option(cls, model_id: str) -> ModelOption:
        return next(m for m in SUPPORTED_MODELS if m["id"] == model_id)

    @classmethod
    def pick(
        cls,
        *,
        provider: str | None = None,
        exclude: frozenset[str] = frozenset(),
        effort: str | None = None,
        without_effort: str | None = None,
        visible: bool = True,
        allow_non_default: bool = False,
    ) -> str:
        for model in SUPPORTED_MODELS:
            model_id = model["id"]
            if model_id in exclude or model_id in FABLE_MODEL_IDS:
                continue
            if provider is not None and not model_id.startswith(f"{provider}:"):
                continue
            if visible and model.get("hidden", False):
                continue
            if not allow_non_default and not model.get("can_be_default", True):
                continue
            if effort is not None and effort not in model["efforts"]:
                continue
            if without_effort is not None and without_effort in model["efforts"]:
                continue
            return model_id
        raise LookupError(
            f"No supported model matches provider={provider!r} "
            f"effort={effort!r} without_effort={without_effort!r}"
        )

    @classmethod
    def make_text_only(cls, monkeypatch: pytest.MonkeyPatch, model_id: str) -> str:
        monkeypatch.setitem(cls.option(model_id), "supports_images", False)
        return model_id

    @classmethod
    def make_hidden(cls, monkeypatch: pytest.MonkeyPatch, model_id: str) -> str:
        monkeypatch.setitem(cls.option(model_id), "hidden", True)
        return model_id


TestModels.OPENAI = (
    TestModels.DEFAULT
    if TestModels.DEFAULT.startswith("openai:")
    else TestModels.pick(provider="openai")
)
TestModels.ANTHROPIC = (
    TestModels.PERFORMANCE
    if TestModels.PERFORMANCE.startswith("anthropic:")
    else TestModels.pick(provider="anthropic")
)
TestModels.ANTHROPIC_ALT = TestModels.pick(
    provider="anthropic", exclude=frozenset({TestModels.ANTHROPIC})
)
TestModels.FIREWORKS = TestModels.pick(provider="fireworks", effort="high")
TestModels.ALT = TestModels.pick(
    exclude=frozenset({TestModels.DEFAULT, TestModels.PERFORMANCE, TestModels.FIREWORKS}),
    effort="high",
)
