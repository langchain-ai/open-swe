"""The model each call goes to, as both the backend and the MDA runtime pick it."""

import pytest
from runtime_api.catalog import ModelSpec, RunModels
from runtime_api.models import (
    PROVIDER_FALLBACK_MODELS,
    FallbackModels,
    chosen_model,
    model_for,
    model_spec,
)

from tests.support.models import TestModels

_FALLBACK = TestModels.ANTHROPIC_ALT
_MAIN = model_spec(TestModels.ANTHROPIC, {"max_tokens": 64_000})
_FAST = model_spec(TestModels.TITLE, {"max_tokens": 64_000})
_DEPLOYMENT = FallbackModels(deployment=_FALLBACK)


def _models() -> RunModels:
    return RunModels(
        model=_MAIN,
        subagent_model=_MAIN,
        routes={"fast": _FAST},
        fallback_models={"fireworks": TestModels.OPENAI},
        fallback_model_id=_FALLBACK,
    )


def test_a_model_falls_back_to_the_other_provider_reading_images_as_it_does() -> None:
    fallback = FallbackModels().spec(TestModels.ANTHROPIC)

    assert fallback is not None and fallback.model_id == PROVIDER_FALLBACK_MODELS["anthropic"]
    assert fallback.reads_images is True
    assert fallback.kwargs["reasoning"] == {"effort": "medium", "summary": "auto"}
    assert fallback.reasoning_effort == "medium"
    assert FallbackModels().spec(TestModels.FIREWORKS) is None


@pytest.mark.parametrize(
    ("model_id", "effort", "recorded"),
    [
        (TestModels.OPENAI, None, "medium"),
        (TestModels.ANTHROPIC, None, None),
        ("google_genai:gemini-3.8-flash", "max", "high"),
        (TestModels.FIREWORKS, "none", "none"),
        ("xai:grok", "max", None),
        ("baseten:moonshot/kimi", "high", "high"),
    ],
)
def test_reply_effort_records_the_provider_setting(
    model_id: str, effort: str | None, recorded: str | None
) -> None:
    assert chosen_model(model_id, effort).reasoning_effort == recorded


@pytest.mark.parametrize(
    ("fallbacks", "expected", "source"),
    [
        (FallbackModels(), PROVIDER_FALLBACK_MODELS["openai"], "default"),
        (_DEPLOYMENT, _FALLBACK, "env"),
        (
            FallbackModels({"openai": TestModels.FIREWORKS}, _FALLBACK),
            TestModels.FIREWORKS,
            "setting",
        ),
        (FallbackModels({"openai": None}, _FALLBACK), None, "setting"),
        # Another provider's choice leaves this one's to the deployment.
        (FallbackModels({"anthropic": None}, _FALLBACK), _FALLBACK, "env"),
    ],
)
def test_an_admins_choice_wins_over_the_deployments_over_the_default(
    fallbacks: FallbackModels, expected: str | None, source: str
) -> None:
    fallback = chosen_model(TestModels.OPENAI, "high", fallbacks=fallbacks).fallback

    assert (fallback.model_id if fallback else None, fallbacks.source("openai")) == (
        expected,
        source,
    )


def test_a_fallback_is_never_the_model_itself() -> None:
    assert FallbackModels(deployment=TestModels.OPENAI).spec(TestModels.OPENAI) is None


@pytest.mark.parametrize(
    ("held", "expected"),
    [
        ({}, _MAIN),
        ({"model_route": "fast"}, _FAST),
        ({"model_route": "fast_alt"}, _FAST),
        ({"model_route": "default"}, _MAIN),
        ({"selected_model_id": TestModels.ANTHROPIC}, _MAIN),
        (
            {"selected_model_id": TestModels.OPENAI, "selected_effort": "low"},
            chosen_model(TestModels.OPENAI, "low", fallbacks=_DEPLOYMENT),
        ),
        (
            {"requested_model": TestModels.TITLE, "model_route": "fast"},
            chosen_model(TestModels.TITLE, None, fallbacks=_DEPLOYMENT),
        ),
        # A model the runtime picks itself falls back to its provider's chosen backup too.
        (
            {"requested_model": TestModels.FIREWORKS},
            chosen_model(
                TestModels.FIREWORKS,
                None,
                fallbacks=FallbackModels({"fireworks": TestModels.OPENAI}),
            ),
        ),
    ],
)
def test_the_next_call_goes_to_the_model_asked_for_then_the_route_then_the_runs(
    held: dict[str, object], expected: ModelSpec
) -> None:
    assert model_for(_models(), held) == expected
