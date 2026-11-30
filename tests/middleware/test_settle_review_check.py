from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openswe.middleware import settle_review_check as settle


@pytest.mark.parametrize("blocked", [None, "Robin bills this run to octocat's LangSmith login."])
async def test_a_review_that_could_not_call_models_says_who_must_sign_in(
    monkeypatch: pytest.MonkeyPatch, blocked: str | None
) -> None:
    """A review run that stopped because its person's LangSmith login lapsed settles its
    check with that reason, so the pull request's author sees what to fix; any other
    unfinished run keeps the generic message."""
    monkeypatch.setattr(
        settle.RunConfig,
        "from_runtime",
        lambda: SimpleNamespace(thread_id="t", repo=SimpleNamespace(owner="acme", name="api")),
    )
    monkeypatch.setattr(
        settle, "get_thread_metadata", AsyncMock(return_value={"review_check_run_id": 1})
    )
    monkeypatch.setattr(settle, "resolve_thread_github_token", AsyncMock(return_value="tok"))
    settled = AsyncMock()
    monkeypatch.setattr(settle, "settle_review_check_run", settled)

    await settle.settle_review_check(AsyncMock(return_value=blocked))

    kwargs = settled.await_args.kwargs
    assert kwargs["conclusion"] == "neutral"
    if blocked:
        assert kwargs["title"] == "Review needs a LangSmith sign-in"
        assert kwargs["summary"].startswith(blocked)
    else:
        assert kwargs["title"] == "Review did not complete"
