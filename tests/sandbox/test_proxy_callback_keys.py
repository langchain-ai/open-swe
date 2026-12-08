"""Which keys the sandbox proxy callback verifies LangSmith's signature with."""

from unittest.mock import AsyncMock

import httpx2
import pytest
from fastapi import HTTPException

from openswe.sandboxes import proxy_callback
from openswe.sandboxes.proxy_callback import SandboxProxyCallback

_ROOT = "https://ls.invalid"
_CALLBACK_KEYS = f"{_ROOT}/v2/sandboxes/jwks.json"
_PLATFORM_JWKS = f"{_ROOT}/.well-known/jwks.json"


@pytest.fixture(autouse=True)
def _no_verifier_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANGSMITH_ENDPOINT", _ROOT)
    monkeypatch.setattr(SandboxProxyCallback, "_verifier", None)
    monkeypatch.setattr(SandboxProxyCallback, "_recheck_callback_keys_at", None)


async def test_reads_the_sandbox_callback_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    served = AsyncMock(return_value=True)
    monkeypatch.setattr(SandboxProxyCallback, "_jwks_served", served)

    verifier = await SandboxProxyCallback._callback_verifier()

    assert verifier._jwks_url == _CALLBACK_KEYS
    assert await SandboxProxyCallback._callback_verifier() is verifier
    served.assert_awaited_once_with(_CALLBACK_KEYS)


async def test_reads_the_callback_keys_of_the_sandbox_langsmith(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LANGSMITH_SANDBOX_ENDPOINT", "https://sandboxes.invalid")
    served = AsyncMock(return_value=True)
    monkeypatch.setattr(SandboxProxyCallback, "_jwks_served", served)

    verifier = await SandboxProxyCallback._callback_verifier()

    assert verifier._jwks_url == "https://sandboxes.invalid/v2/sandboxes/jwks.json"


async def test_reads_the_platform_jwks_until_langsmith_serves_the_callback_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served = AsyncMock(return_value=False)
    monkeypatch.setattr(SandboxProxyCallback, "_jwks_served", served)

    verifier = await SandboxProxyCallback._callback_verifier()
    assert verifier._jwks_url == _PLATFORM_JWKS
    assert await SandboxProxyCallback._callback_verifier() is verifier
    assert served.await_count == 1, "it does not look again before the recheck time"

    SandboxProxyCallback._recheck_callback_keys_at = 0.0
    assert await SandboxProxyCallback._callback_verifier() is verifier, "still not served"
    assert served.await_count == 2

    SandboxProxyCallback._recheck_callback_keys_at = 0.0
    served.return_value = True
    upgraded = await SandboxProxyCallback._callback_verifier()
    assert upgraded._jwks_url == _CALLBACK_KEYS
    assert SandboxProxyCallback._recheck_callback_keys_at is None


async def test_waits_for_a_definite_answer_before_reading_the_platform_jwks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served = AsyncMock(return_value=None)
    monkeypatch.setattr(SandboxProxyCallback, "_jwks_served", served)

    with pytest.raises(HTTPException) as refused:
        await SandboxProxyCallback._callback_verifier()
    assert refused.value.status_code == 503
    assert SandboxProxyCallback._verifier is None, "a failed lookup picks no verifier"

    served.return_value = True
    verifier = await SandboxProxyCallback._callback_verifier()
    assert verifier._jwks_url == _CALLBACK_KEYS
    assert served.await_count == 2


async def test_keeps_the_platform_jwks_when_a_recheck_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served = AsyncMock(return_value=False)
    monkeypatch.setattr(SandboxProxyCallback, "_jwks_served", served)
    verifier = await SandboxProxyCallback._callback_verifier()

    SandboxProxyCallback._recheck_callback_keys_at = 0.0
    served.return_value = None
    assert await SandboxProxyCallback._callback_verifier() is verifier
    assert SandboxProxyCallback._recheck_callback_keys_at, "it looks again later"


@pytest.mark.parametrize(
    ("status", "served"),
    [(200, True), (401, False), (403, False), (404, False), (500, None), (503, None)],
)
async def test_jwks_served(
    monkeypatch: pytest.MonkeyPatch, status: int, served: bool | None
) -> None:
    transport = httpx2.MockTransport(lambda request: httpx2.Response(status, json={"keys": []}))
    client = httpx2.AsyncClient
    monkeypatch.setattr(
        proxy_callback.httpx2, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs)
    )

    assert await SandboxProxyCallback._jwks_served(_CALLBACK_KEYS) is served


async def test_jwks_served_is_undecided_on_a_transport_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("unreachable", request=request)

    transport = httpx2.MockTransport(fail)
    client = httpx2.AsyncClient
    monkeypatch.setattr(
        proxy_callback.httpx2, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs)
    )

    assert await SandboxProxyCallback._jwks_served(_CALLBACK_KEYS) is None
