"""Run the real GitHub SDK against a deterministic HTTP transport."""

from collections.abc import Awaitable, Callable

import httpx2
import pytest

from openswe.github import sdk
from openswe.github.metering import MeteredTransport
from openswe.github.quota_gate import QuotaGate
from openswe.github.revalidation import RevalidatingTransport


def mock_github_sdk(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx2.Request], httpx2.Response | Awaitable[httpx2.Response]],
) -> None:
    # Under the layers every GitHub request passes in production, with a fresh ETag store.
    transport = RevalidatingTransport(httpx2.MockTransport(handler))
    monkeypatch.setattr(sdk, "GITHUB_TRANSPORT", MeteredTransport(QuotaGate(transport)))

    def sign(*args: object, **kwargs: object) -> str:
        return "test-app-jwt"

    monkeypatch.setattr("githubkit.auth.app.jwt.encode", sign)
