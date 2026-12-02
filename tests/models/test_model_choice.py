"""The model each call goes to, as both the backend and the MDA runtime pick it."""

import pytest
from runtime_api.catalog import ModelSpec, RunModels
from runtime_api.models import (
    chosen_model,
    fallback_model_id_for,
    fallback_spec,
    model_for,
    model_spec,
)

from tests.support.models import TestModels

_FALLBACK = TestModels.ANTHROPIC_ALT
_MAIN = model_spec(TestModels.ANTHROPIC, {"max_tokens": 64_000})
_FAST = model_spec(TestModels.TITLE, {"max_tokens": 64_000})


def _models() -> RunModels:
    return RunModels(
        model=_MAIN,
        subagent_model=_MAIN,
        routes={"fast": _FAST},
        fallback_model_id=_FALLBACK,
    )


def test_a_model_falls_back_to_the_other_provider_reading_images_as_it_does() -> None:
    fallback = fallback_spec(TestModels.ANTHROPIC)

    assert fallback is not None and fallback.model_id == fallback_model_id_for(TestModels.ANTHROPIC)
    assert fallback.reads_images is True
    assert fallback.kwargs["reasoning"] == {"effort": "medium", "summary": "auto"}
    assert fallback_spec(TestModels.GOOGLE) is None


def test_the_deployments_fallback_wins_but_never_the_model_itself() -> None:
    chosen = chosen_model(TestModels.OPENAI, "high", fallback_model_id=_FALLBACK)

    assert chosen.fallback is not None and chosen.fallback.model_id == _FALLBACK
    assert fallback_spec(TestModels.OPENAI, fallback_model_id=TestModels.OPENAI) is None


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
            chosen_model(TestModels.OPENAI, "low", fallback_model_id=_FALLBACK),
        ),
        (
            {"requested_model": TestModels.TITLE, "model_route": "fast"},
            chosen_model(TestModels.TITLE, None, fallback_model_id=_FALLBACK),
        ),
    ],
)
def test_the_next_call_goes_to_the_model_asked_for_then_the_route_then_the_runs(
    held: dict[str, object], expected: ModelSpec
) -> None:
    assert model_for(_models(), held) == expected
