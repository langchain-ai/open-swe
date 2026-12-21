"""Who the sandbox proxy callback answers, and with what."""

import base64
import hashlib
import json
import logging
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, HTTPException
from jwt.algorithms import OKPAlgorithm
from langsmith.sandbox import SandboxTokenVerifier
from langsmith.sandbox import _verify as langsmith_verify

from openswe.connections.sandbox_use import BotSandboxUse, PersonSandboxUse, ThreadConnections
from openswe.connections.tokens import ConnectionTokens, Token
from openswe.dashboard.settings import Settings
from openswe.database import postgres
from openswe.github import sandbox_budget
from openswe.github.repositories import Repository
from openswe.github.sandbox_access import SandboxGitHubAccess
from openswe.github.sandbox_budget import (
    WINDOW,
    ProxiedCall,
    SandboxGitHubBudget,
    SandboxGitHubCalls,
)
from openswe.mcp import managed
from openswe.mcp.managed import ManagedServer
from openswe.message_queue import QueuedMessage
from openswe.sandboxes import lifecycle, proxy_callback, state
from openswe.sandboxes.managed import ManagedSandbox
from openswe.sandboxes.providers.langsmith import AdoptedSandbox, LiveSandboxProxy
from openswe.sandboxes.proxy_callback import SandboxProxyCallback
from openswe.sandboxes.proxy_callback_routes import ProxyCallbackAnswer, ProxyCallbackDenial, router
from openswe.sandboxes.tool_access import PROXY_CALLBACK_PATH, SANDBOX_FEDERATED_RULES_KEY
from openswe.threads import index
from openswe.users.models import User, UserIdentity
from tests.conftest import LangSmithUsers

pytestmark = pytest.mark.usefixtures("registry_db")

_URL = "https://robin.invalid/dashboard/api/sandbox-proxy-callback"
_ISSUER = "https://api.smith.langchain.com"
_TENANT = str(uuid.uuid4())
_BOX_ID = str(uuid.uuid4())
_OTHER_BOX_ID = str(uuid.uuid4())
_KID = "sandbox-callback-key"


class _Signer:
    """LangSmith's callback signing key, and the JWKS that publishes it."""

    def __init__(self) -> None:
        self.key = Ed25519PrivateKey.generate()

    def jwks(self) -> dict[str, object]:
        public = json.loads(OKPAlgorithm.to_jwk(self.key.public_key()))
        return {"keys": [{**public, "kid": _KID, "alg": "EdDSA", "use": "sig"}]}

    def sign(self, body: bytes, *, aud: str = _URL, key: Ed25519PrivateKey | None = None) -> str:
        now = int(time.time())
        claims = {
            "iss": _ISSUER,
            "sub": "langsmith-sandbox-callback",
            "aud": [aud],
            "iat": now,
            "nbf": now,
            "exp": now + 300,
            "jti": str(uuid.uuid4()),
            "body_sha256": hashlib.sha256(body).hexdigest(),
        }
        return jwt.encode(claims, key or self.key, algorithm="EdDSA", headers={"kid": _KID})


def _body(
    host: str = "github.com",
    *,
    tenant_id: str = _TENANT,
    sandbox_id: str = _BOX_ID,
    path: str | None = None,
    port: int = 443,
) -> bytes:
    identity = {
        "tenant_id": tenant_id,
        "sandbox_id": sandbox_id,
        "organization_id": str(uuid.uuid4()),
    }
    payload: dict[str, object] = {"host": host, "port": port, "identity": identity}
    if path is not None:
        payload["request"] = {
            "method": "GET",
            "url": f"https://{host}{path}",
            "scheme": "https",
            "host": host,
            "path": path,
            "headers": {},
        }
    return json.dumps(payload).encode()


@pytest.fixture
def signer(monkeypatch: pytest.MonkeyPatch) -> _Signer:
    """A deployment whose public origin LangSmith calls back, in workspace ``_TENANT``, whose
    sandboxes ``_BOX_ID`` and ``_OTHER_BOX_ID`` are named ``box-1`` and ``box-2``."""
    signer = _Signer()

    def jwks(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=signer.jwks())

    monkeypatch.setattr(
        langsmith_verify,
        "httpx",
        SimpleNamespace(
            AsyncClient=lambda **kwargs: httpx2.AsyncClient(transport=httpx2.MockTransport(jwks)),
            HTTPError=httpx2.HTTPError,
        ),
    )
    monkeypatch.setattr(
        SandboxProxyCallback,
        "_verifier",
        SandboxTokenVerifier(jwks_url="https://ls.invalid/.well-known/jwks.json"),
    )
    monkeypatch.setenv("DASHBOARD_API_BASE_URL", "https://robin.invalid")
    monkeypatch.setattr(proxy_callback, "resolve_tenant_id", AsyncMock(return_value=_TENANT))
    monkeypatch.setattr(
        SandboxProxyCallback,
        "sandbox_name",
        AsyncMock(side_effect={_BOX_ID: "box-1", _OTHER_BOX_ID: "box-2"}.get),
    )
    return signer


@pytest.fixture
def minted(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """GitHub's App, which mints a token for the repositories asked for, scoped as each
    thread records."""
    monkeypatch.setattr(lifecycle, "thread_token_repositories", state.thread_token_repositories)
    expires_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    mint = AsyncMock(return_value=SandboxGitHubAccess("scoped-token", expires_at))
    monkeypatch.setattr(lifecycle, "sandbox_token", mint)
    return mint


async def _thread(sandbox_id: str, **metadata: object) -> str:
    thread_id = str(uuid.uuid4())
    await index.create(
        thread_id,
        runtime="mda",
        metadata={
            "owner_type": "system",
            "visibility": "public",
            "sandbox_owner": "mda",
            "sandbox_id": sandbox_id,
            **metadata,
        },
    )
    return thread_id


@pytest.mark.parametrize("signature", ["missing", "forged", "wrong-audience", "other-body"])
async def test_a_callback_langsmith_did_not_sign_for_this_url_is_refused(
    signer: _Signer, minted: AsyncMock, signature: str
) -> None:
    await _thread("box-1", github_token_repositories=["acme/api"])
    body = _body()
    signed = {
        "missing": None,
        "forged": signer.sign(body, key=Ed25519PrivateKey.generate()),
        "wrong-audience": signer.sign(body, aud="https://elsewhere.invalid/callback"),
        "other-body": signer.sign(_body("api.github.com")),
    }[signature]

    with pytest.raises(HTTPException) as refused:
        await SandboxProxyCallback.answer(body, signed)

    assert refused.value.status_code == 401
    minted.assert_not_awaited()


@pytest.mark.parametrize("binding", ["other-workspace", "unbound", "moved", "external"])
async def test_a_sandbox_no_thread_of_this_workspace_is_bound_to_gets_nothing(
    signer: _Signer, minted: AsyncMock, binding: str
) -> None:
    """Moving a thread to another sandbox takes its credentials from the one it left."""
    if binding in {"other-workspace", "moved"}:
        await _thread("box-2" if binding == "moved" else "box-1")
    if binding == "external":
        await _thread("box-1", sandbox_owner="external")
    body = _body(tenant_id=str(uuid.uuid4()) if binding == "other-workspace" else _TENANT)

    with pytest.raises(HTTPException) as refused:
        await SandboxProxyCallback.answer(body, signer.sign(body))

    assert refused.value.status_code == 403
    minted.assert_not_awaited()


@pytest.mark.parametrize(
    ("host", "scheme"), [("github.com", "Basic"), ("api.github.com", "Bearer")]
)
async def test_a_sandbox_gets_a_token_scoped_to_the_thread_that_owns_it(
    signer: _Signer, minted: AsyncMock, host: str, scheme: str
) -> None:
    """A task worker shares its coordinator's sandbox, and the token is the coordinator's."""
    coordinator = await _thread("box-1", github_token_repositories=["acme/api"])
    await _thread(
        "box-1",
        task_id=str(uuid.uuid4()),
        sandbox_host_thread_id=coordinator,
        github_token_repositories=["acme/api", "acme/internal"],
    )
    body = _body(host)

    app = FastAPI()
    app.include_router(router)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="https://robin.invalid"
    ) as client:
        response = await client.post(
            PROXY_CALLBACK_PATH,
            content=body,
            headers={"X-LangSmith-Signature-JWT": signer.sign(body)},
        )

    assert response.status_code == 200
    answer = ProxyCallbackAnswer.model_validate(response.json())
    authorization = answer.headers["Authorization"]
    assert authorization.startswith(f"{scheme} ")
    credential = authorization.removeprefix(f"{scheme} ")
    if scheme == "Basic":
        credential = base64.b64decode(credential).decode().removeprefix("x-access-token:")
    assert credential == "scoped-token"
    assert answer.expires_at is not None
    assert minted.await_args is not None
    assert minted.await_args.kwargs["repositories"] == ["acme/api"]


async def test_a_copied_threads_sandbox_keeps_the_originals_credentials(
    signer: _Signer, minted: AsyncMock
) -> None:
    """A copy of a thread keeps its sandbox binding, as ``ThreadRouter._copy`` indexes it,
    and the sandbox stays the original's: its requests get the original's token."""
    await _thread("box-1", github_token_repositories=["acme/api"])
    # The copy's own settings since it was made, so whose token it is shows.
    await _thread("box-1", github_token_repositories=["acme/api", "acme/web"])
    body = _body()

    answer = await SandboxProxyCallback.answer(body, signer.sign(body))

    assert answer.headers["Authorization"].startswith("Basic ")
    assert minted.await_args is not None
    assert minted.await_args.kwargs["repositories"] == ["acme/api"]


def _budget(
    monkeypatch: pytest.MonkeyPatch, mode: str, per_hour: int = 2, brake_percent: int = 20
) -> None:
    settings = Settings(
        {
            "sandbox_github_budget_mode": mode,
            "sandbox_github_budget_per_hour": per_hour,
            "sandbox_github_brake_percent": brake_percent,
        }
    )
    monkeypatch.setattr(
        sandbox_budget, "cached_instance_settings", AsyncMock(return_value=settings)
    )


async def _call(signer: _Signer, path: str = "/repos/acme/api/pulls") -> int:
    body = _body("api.github.com", path=path)
    try:
        await SandboxProxyCallback.answer(body, signer.sign(body))
    except HTTPException as refused:
        return refused.status_code
    except ProxyCallbackDenial as denied:
        return denied.status
    return 200


async def _notes(thread_id: str) -> list[str]:
    return [str(queued.content) for queued in await QueuedMessage.for_thread(thread_id)]


async def test_a_private_threads_sandbox_uses_only_its_owners_own_github(
    signer: _Signer,
    minted: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    langsmith_users: LangSmithUsers,
) -> None:
    """On GitHub, a private thread's sandbox is always its owner's own account, the one they
    linked in Robin, outside Robin's app and its budget. Without a working sign-in its calls
    go without credentials, never Robin's token, and the thread is told once to have its
    owner reconnect."""
    _budget(monkeypatch, "enforce", per_hour=1)
    linked: dict[str, str | None] = {"value": "ghu_linked"}
    own = AsyncMock(side_effect=lambda _person: linked["value"])
    monkeypatch.setattr(proxy_callback, "own_github_token", own)
    owner = langsmith_users.add("octocat")
    thread_id = await _thread(
        "box-1",
        owner_type="user",
        owner_user_id=str(owner.id),
        visibility="private",
        github_token_repositories=["elsewhere/repo"],
    )
    api = _body("api.github.com", path="/repos/elsewhere/repo/pulls")
    git = _body("github.com", path="/elsewhere/repo.git/info/refs")

    async def headers(body: bytes) -> dict[str, str]:
        return (await SandboxProxyCallback.answer(body, signer.sign(body))).headers

    for _ in range(3):
        assert await headers(api) == {"Authorization": "Bearer ghu_linked"}
    assert (await headers(git))["Authorization"].startswith("Basic ")
    assert own.await_args is not None and own.await_args.args[0].id == owner.id
    assert (await SandboxGitHubCalls.window(thread_id)).total == 0

    linked["value"] = None
    assert await headers(api) == {}
    assert await headers(git) == {}
    minted.assert_not_awaited()
    notes = await _notes(thread_id)
    assert len(notes) == 1
    assert "connect GitHub under Connections" in notes[0]


async def test_a_personal_automation_keeps_robins_scoped_app_token(
    signer: _Signer,
    minted: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A personal automation is private to its creator but runs on what others write (an
    issue's author, a commenter), so its sandbox keeps Robin's app token, narrowed to the
    repository its trigger recorded, and never gets its creator's own."""
    own = AsyncMock(return_value="ghu_creator")
    monkeypatch.setattr(proxy_callback, "own_github_token", own)
    async with postgres.session() as session:
        creator = User(
            identities=[UserIdentity(provider="github", external_id="1", login="octocat")]
        )
        session.add(creator)
    await _thread(
        "box-1",
        owner_type="user",
        owner_user_id=str(creator.id),
        automation_creator_user_id=str(creator.id),
        thread_category="automation",
        source="schedule",
        visibility="private",
        github_token_repositories=["acme/public-issues"],
    )
    body = _body("api.github.com", path="/repos/acme/public-issues/issues")

    answer = await SandboxProxyCallback.answer(body, signer.sign(body))

    assert answer.headers == {"Authorization": "Bearer scoped-token"}
    own.assert_not_awaited()
    assert minted.await_args is not None
    assert minted.await_args.kwargs["repositories"] == ["acme/public-issues"]


async def test_an_owner_who_links_github_after_starting_a_private_thread_gets_it_there(
    minted: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    langsmith_users: LangSmithUsers,
) -> None:
    """A thread started before its owner linked GitHub records them as ``user:<id>``. Its
    sandbox uses the account they have linked now, and until they link one the thread is
    told to connect GitHub."""
    own = AsyncMock()
    monkeypatch.setattr(proxy_callback, "own_github_token", own)
    linked = langsmith_users.add("octocat")
    unlinked = langsmith_users.add("user:nobody")
    for person, token in ((linked, "ghu_linked_later"), (unlinked, None)):
        thread_id = await _thread(
            f"box-{person.id}",
            owner_type="user",
            owner_user_id=str(person.id),
            owner_login=f"user:{person.id}",
            visibility="private",
        )
        stored = await index.get(thread_id)
        assert stored is not None
        reaches = await lifecycle.SandboxCredentialPolicy.reaches_github(thread_id, stored.metadata)
        sandbox = proxy_callback.CallingSandbox(
            name=f"box-{person.id}", thread_id=thread_id, metadata=stored.metadata
        )
        own.return_value = token
        answer = await sandbox.headers_for("api.github.com")
        if token:
            assert reaches
            assert answer.headers == {"Authorization": f"Bearer {token}"}
        else:
            assert not reaches
            assert answer.headers == {}
            notes = await _notes(thread_id)
            assert len(notes) == 1 and "connect GitHub under Connections" in notes[0]
    minted.assert_not_awaited()


async def test_a_private_threads_sandbox_reaches_github_where_robins_app_is_not_installed(
    minted: AsyncMock, langsmith_users: LangSmithUsers
) -> None:
    """``gh`` in a private thread's sandbox finds its token placeholder for repositories a
    recent lookup didn't find Robin's app installed on: its owner's token still reads public
    ones as them. A shared thread's reads those anonymously, and an owner with no linked
    GitHub account gets none."""
    await Repository.record_github_ids({"samples/demo": None}, checked_at=datetime.now(UTC))
    owner = langsmith_users.add("octocat")
    unlinked = langsmith_users.add("user:nobody")
    private: dict[str, object] = {
        "owner_type": "user",
        "owner_user_id": str(owner.id),
        "visibility": "private",
        "github_token_repositories": ["samples/demo"],
    }

    async def reaches(**metadata: object) -> bool:
        thread_id = await _thread(f"box-{uuid.uuid4()}", **metadata)
        stored = await index.get(thread_id)
        assert stored is not None
        return await lifecycle.SandboxCredentialPolicy.reaches_github(thread_id, stored.metadata)

    assert await reaches(**private)
    assert not await reaches(**{**private, "visibility": "public"})
    assert not await reaches(**{**private, "owner_user_id": str(unlinked.id)})


def test_metering_gives_api_calls_a_callback_the_proxy_calls_every_time(
    signer: _Signer,
) -> None:
    metered = SandboxProxyCallback.proxy_config(None, metered=True)["callbacks"]
    assert isinstance(metered, list) and isinstance(metered[0], dict)
    assert metered[0]["match_hosts"] == ["api.github.com"]
    assert metered[0]["full_request"] is True
    assert len(metered) == 2

    unmetered = SandboxProxyCallback.proxy_config({"callbacks": metered})["callbacks"]
    assert isinstance(unmetered, list) and len(unmetered) == 1
    assert isinstance(unmetered[0], dict) and "full_request" not in unmetered[0]


async def test_enforce_caps_each_thread_and_tells_it_once(
    signer: _Signer, minted: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _budget(monkeypatch, "enforce")
    thread_id = await _thread("box-1", github_token_repositories=["acme/api"])

    assert [await _call(signer) for _ in range(4)] == [200, 200, 429, 429]
    body = _body("api.github.com", path="/repos/acme/api/pulls")
    app = FastAPI()
    app.include_router(router)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="https://robin.invalid"
    ) as client:
        response = await client.post(
            PROXY_CALLBACK_PATH,
            content=body,
            headers={"X-LangSmith-Signature-JWT": signer.sign(body)},
        )
    # The proxy answers the sandbox with this deny: a 429 its client can wait out, and why.
    # It honours one only with the same 4xx status and nothing beside ``deny``.
    assert response.status_code == 429
    assert set(response.json()) == {"deny"}
    deny = response.json()["deny"]
    assert deny["status"] == 429
    assert deny["headers"]["Content-Type"] == "application/json"
    assert 0 < int(deny["headers"]["Retry-After"]) <= WINDOW.total_seconds() + 60
    assert "budget of 2 GitHub API calls an hour" in json.loads(deny["body"])["message"]

    # The call that spends the last of the budget warns first; the refusal is told once.
    low, capped = await _notes(thread_id)
    assert "0 of its 2 GitHub API calls" in low
    assert "budget of 2 GitHub API calls an hour" in capped
    # Refused calls never reached GitHub, so they leave the window as it was.
    assert (await SandboxGitHubCalls.window(thread_id)).total == 2
    # git spends no API quota and is never metered.
    git = _body("github.com", path="/acme/api.git/info/refs")
    assert (await SandboxProxyCallback.answer(git, signer.sign(git))).headers


async def test_observe_counts_without_refusing(
    signer: _Signer, minted: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _budget(monkeypatch, "observe")
    thread_id = await _thread("box-1", github_token_repositories=["acme/api"])

    assert [await _call(signer) for _ in range(3)] == [200, 200, 200]
    assert (await SandboxGitHubCalls.window(thread_id)).total == 3
    assert await _notes(thread_id) == []


async def test_brake_refuses_the_low_quota_until_it_resets(
    signer: _Signer, minted: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _budget(monkeypatch, "enforce", per_hour=100)
    thread_id = await _thread("box-1", github_token_repositories=["acme/api"])
    budget = await SandboxGitHubBudget.configured()
    reset_at = datetime.now(UTC) + timedelta(minutes=30)
    await budget.sampled("core", limit=15_000, remaining=2_999, reset_at=reset_at)
    await budget.sampled("graphql", limit=5_000, remaining=1_000, reset_at=reset_at)

    minted.reset_mock()
    assert await _call(signer) == 429
    # A refused call resolves no token, which can itself spend quota.
    minted.assert_not_awaited()
    assert await _call(signer, path="/graphql") == 200
    assert "close to its hourly GitHub API limit" in (await _notes(thread_id))[0]


async def test_a_cap_outlasting_the_brake_sets_when_calls_work_again(
    signer: _Signer, minted: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _budget(monkeypatch, "enforce", per_hour=1)
    thread_id = await _thread("box-1", github_token_repositories=["acme/api"])
    assert await _call(signer) == 200
    budget = await SandboxGitHubBudget.configured()
    await budget.sampled(
        "core", limit=15_000, remaining=0, reset_at=datetime.now(UTC) + timedelta(minutes=5)
    )

    refusal = await budget.admit(thread_id, ProxiedCall(method="GET", path="/repos/acme/api"))
    # The brake lifts in 5 minutes, but the thread's cap holds for most of an hour.
    assert refusal is not None and refusal.reason == "cap"
    assert refusal.retry_after() > 50 * 60


async def test_turning_the_brake_off_lifts_one_already_engaged(
    signer: _Signer, minted: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _budget(monkeypatch, "enforce", per_hour=100)
    await _thread("box-1", github_token_repositories=["acme/api"])
    budget = await SandboxGitHubBudget.configured()
    reset_at = datetime.now(UTC) + timedelta(minutes=30)
    await budget.sampled("core", limit=15_000, remaining=2_999, reset_at=reset_at)
    assert await _call(signer) == 429

    _budget(monkeypatch, "enforce", per_hour=100, brake_percent=0)
    assert await _call(signer) == 200


async def test_a_thread_whose_repositories_are_not_installed_reads_anonymously(
    signer: _Signer, minted: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its calls carry no token and spend no installation quota, so the budget leaves them be."""
    _budget(monkeypatch, "enforce", per_hour=1)
    thread_id = await _thread("box-1", github_token_repositories=["acme/public-docs"])
    await Repository.record_github_ids({"acme/public-docs": None}, checked_at=datetime.now(UTC))

    assert [await _call(signer) for _ in range(3)] == [200, 200, 200]
    assert (await SandboxGitHubCalls.window(thread_id)).total == 0


async def test_a_call_metering_cannot_count_goes_through(
    signer: _Signer, minted: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _budget(monkeypatch, "enforce")
    await _thread("box-1", github_token_repositories=["acme/api"])
    monkeypatch.setattr(SandboxGitHubBudget, "admit", AsyncMock(side_effect=RuntimeError("down")))

    assert await _call(signer) == 200


_APP_TOKEN = {"Authorization": "Bearer scoped-token"}


async def _api(signer: _Signer, sandbox_id: str = _BOX_ID) -> dict[str, str]:
    """What an API call from ``sandbox_id`` is answered with, asked about as the proxy asks
    about every one while they are metered."""
    body = _body("api.github.com", sandbox_id=sandbox_id, path="/repos/acme/api/pulls")
    return (await SandboxProxyCallback.answer(body, signer.sign(body))).headers


@pytest.mark.parametrize("change", ["moved", "unlinked"])
async def test_the_next_metered_callback_sees_revocation(
    signer: _Signer,
    minted: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    _budget(monkeypatch, "observe")
    async with postgres.session() as session:
        owner = User(identities=[UserIdentity(provider="github", external_id="1", login="octocat")])
        session.add(owner)
    thread_id = await _thread(
        "box-1",
        owner_type="user",
        owner_user_id=str(owner.id),
        github_token_repositories=["acme/api"],
    )
    assert await _api(signer) == _APP_TOKEN

    if change == "moved":
        await index.update(thread_id, {"sandbox_id": "box-2"})
        assert await _call(signer) == 403
    else:
        async with postgres.session() as session:
            current = await User.get(owner.id, session=session)
            assert current is not None
            current.identities.clear()
        assert await _api(signer) == {}
    assert (await SandboxGitHubCalls.window(thread_id)).total == 1


@pytest.mark.parametrize("refused", ["unbound", "no-github", "private"])
async def test_the_next_metered_callback_sees_an_access_grant(
    signer: _Signer,
    minted: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    refused: str,
) -> None:
    _budget(monkeypatch, "observe")
    monkeypatch.setattr(proxy_callback, "own_github_token", AsyncMock(return_value="ghu_own"))
    owner = User()
    if refused != "no-github":
        owner.identities.append(UserIdentity(provider="github", external_id="1", login="octocat"))
    async with postgres.session() as session:
        session.add(owner)
    metadata: dict[str, object] = {
        "owner_type": "user",
        "owner_user_id": str(owner.id),
        "github_token_repositories": ["acme/api"],
    }
    if refused == "unbound":
        assert await _call(signer) == 403
        await _thread("box-1", **metadata)
    elif refused == "no-github":
        await _thread("box-1", **metadata)
        assert await _api(signer) == {}
        async with postgres.session() as session:
            current = await User.get(owner.id, session=session)
            assert current is not None
            current.identities.append(
                UserIdentity(provider="github", external_id="1", login="octocat")
            )
    else:
        thread_id = await _thread("box-1", **{**metadata, "visibility": "private"})
        assert await _api(signer) == {"Authorization": "Bearer ghu_own"}
        await index.update(thread_id, {"visibility": "public"})

    assert await _api(signer) == _APP_TOKEN


async def test_metered_callbacks_use_only_their_bound_thread(
    signer: _Signer,
    minted: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _budget(monkeypatch, "observe")
    alice = User(identities=[UserIdentity(provider="github", external_id="1", login="alice")])
    bob = User(identities=[UserIdentity(provider="github", external_id="2", login="bob")])
    async with postgres.session() as session:
        session.add_all([alice, bob])
    await _thread("box-1", task_id=str(uuid.uuid4()), github_token_repositories=["acme/worker"])
    api = await _thread(
        "box-1",
        owner_type="user",
        owner_user_id=str(alice.id),
        github_token_repositories=["acme/api"],
    )
    web = await _thread(
        "box-2",
        owner_type="user",
        owner_user_id=str(bob.id),
        github_token_repositories=["acme/web"],
    )

    async def reached(sandbox_id: str) -> list[str]:
        """The repositories the token an API call from ``sandbox_id`` gets is minted for."""
        minted.reset_mock()
        await _api(signer, sandbox_id)
        return [repo for mint in minted.await_args_list for repo in mint.kwargs["repositories"]]

    assert await reached(_BOX_ID) == ["acme/api"]
    assert await reached(_OTHER_BOX_ID) == ["acme/web"]
    assert (await SandboxGitHubCalls.window(api)).total == 1
    assert (await SandboxGitHubCalls.window(web)).total == 1

    elsewhere = _body("api.github.com", tenant_id=str(uuid.uuid4()), path="/repos/acme/api/pulls")
    with pytest.raises(HTTPException) as refused:
        await SandboxProxyCallback.answer(elsewhere, signer.sign(elsewhere))
    assert refused.value.status_code == 403


async def test_window_keeps_a_minute_until_its_last_call_is_an_hour_old() -> None:
    oldest = (datetime.now(UTC) - WINDOW).replace(second=0, microsecond=0)
    async with postgres.session() as session:
        session.add(SandboxGitHubCalls(thread_id="thread-a", minute=oldest, calls=3))

    assert (await SandboxGitHubCalls.window("thread-a")).total == 3


_EXPIRES = datetime(2030, 1, 1, tzinfo=UTC)
_PRIVATE = {"owner_type": "user", "visibility": "private", "owner_login": "alice"}


def _kit() -> list[ManagedServer]:
    """A kit listing the connections these tests turn on."""
    return [
        ManagedServer(id="linear", name="Linear", kind="oauth", connection_slug="langsmith-linear"),
        ManagedServer(id="gmail", name="Gmail", kind="oauth", connection_slug="langsmith-google"),
        ManagedServer(
            id="notion",
            name="Notion",
            kind="oauth",
            connection_slug="notion-oauth",
            upstream_url="https://mcp.notion.com/mcp",
        ),
    ]


@pytest.fixture
def kits(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[ManagedServer]]:
    """The runs' cached copy of each LMT kit's servers: the person's and the bot's."""
    servers: dict[str, list[ManagedServer]] = {"person": _kit(), "bot": _kit()}
    for tools, caller in ((managed.PersonalTools, "person"), (managed.BotTools, "bot")):
        monkeypatch.setattr(tools, "configured", lambda self: True)
        monkeypatch.setattr(
            tools,
            "kit_servers",
            AsyncMock(side_effect=lambda caller=caller, **_: servers[caller]),
        )
    return servers


@pytest.fixture
def tokens(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Agent Auth's tokens: the person's own, and the bot's."""
    person = AsyncMock(return_value=Token(value="fake-person-token", expires_at=_EXPIRES))
    bot = AsyncMock(return_value=Token(value="fake-bot-token"))
    monkeypatch.setattr(ConnectionTokens, "for_person", person)
    monkeypatch.setattr(ConnectionTokens, "for_bot", bot)
    return SimpleNamespace(person=person, bot=bot)


async def _headers(signer: _Signer, host: str, *, port: int = 443) -> dict[str, str]:
    body = _body(host, port=port)
    return (await SandboxProxyCallback.answer(body, signer.sign(body))).headers


@pytest.mark.usefixtures("kits", "user_records")
async def test_personal_thread_gets_owner_token_on_connection_host(
    signer: _Signer, minted: AsyncMock, tokens: SimpleNamespace, langsmith_users: LangSmithUsers
) -> None:
    """A private thread's sandbox gets its owner's own token, read as the LangSmith user
    linked by the owner it pins, whose opt-ins it follows, on a host they turned the
    connection on for; never the bot's, nor a LangSmith user the thread recorded otherwise.
    One pinning no owner gets none, and a plain-HTTP request (port 80) gets no token."""
    pinned = langsmith_users.add("alice")
    await PersonSandboxUse(pinned.id).set("notion-oauth", enabled=True, hosts=["api.notion.com"])
    await BotSandboxUse().set("notion-oauth", enabled=True, hosts=["api.notion.com"])
    await _thread("box-1", **_PRIVATE, owner_user_id=str(pinned.id), owner_ls_user_id="ls-bob")
    body = _body("api.notion.com")

    answer = await SandboxProxyCallback.answer(body, signer.sign(body))

    assert answer.headers == {"Authorization": "Bearer fake-person-token"}
    assert answer.expires_at == _EXPIRES
    tokens.person.assert_awaited_once_with("ls-alice", "notion-oauth", "api.notion.com")
    tokens.bot.assert_not_awaited()
    assert await _headers(signer, "api.notion.com", port=80) == {}
    assert tokens.person.await_count == 1

    async def unpinned() -> dict[str, str]:
        thread_id = await _thread("box-2", **_PRIVATE, owner_ls_user_id="ls-alice")
        stored = await index.get(thread_id)
        assert stored is not None
        sandbox = proxy_callback.CallingSandbox(
            name="box-2", thread_id=thread_id, metadata=stored.metadata
        )
        return (await sandbox.headers_for("api.notion.com")).headers

    assert await unpinned() == {}
    assert tokens.person.await_count == 1


@pytest.mark.usefixtures("user_records")
async def test_shared_thread_uses_bot_connections(
    signer: _Signer,
    minted: AsyncMock,
    kits: dict[str, list[ManagedServer]],
    tokens: SimpleNamespace,
) -> None:
    """A shared thread's sandbox gets the bot's tokens, never its owner's, and a connection
    never answers its own MCP server's host, even where its wildcard covers it."""
    await BotSandboxUse().set("langsmith-linear", enabled=True, hosts=None)
    await BotSandboxUse().set("docs-oauth", enabled=True, hosts=["*.docs.example.com"])
    kits["bot"].append(
        ManagedServer(
            id="docs",
            name="Docs",
            kind="oauth",
            connection_slug="docs-oauth",
            upstream_url="https://mcp.docs.example.com/mcp",
        )
    )
    await _thread("box-1", owner_login="alice")

    assert await _headers(signer, "api.linear.app") == {"Authorization": "Bearer fake-bot-token"}
    assert await _headers(signer, "api.docs.example.com") == {
        "Authorization": "Bearer fake-bot-token"
    }
    assert await _headers(signer, "mcp.docs.example.com") == {}
    assert [call.args for call in tokens.bot.await_args_list] == [
        ("langsmith-linear", "api.linear.app"),
        ("docs-oauth", "api.docs.example.com"),
    ]
    tokens.person.assert_not_awaited()


@pytest.mark.usefixtures("kits", "user_records")
@pytest.mark.parametrize(
    "failure", ["bot-no-credential", "person-no-credential", "opt-ins-unreadable", "kit-unreadable"]
)
async def test_disconnected_credential_answers_nothing(
    signer: _Signer,
    minted: AsyncMock,
    tokens: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    langsmith_users: LangSmithUsers,
    failure: str,
) -> None:
    """A connection without a credential sends the request without headers rather than fail
    the proxy's callback, and so does one whose opt-ins or kit Robin can't read: without the
    kit's MCP hosts it can't tell which hosts the connection must never answer."""
    alice = langsmith_users.add("alice")
    await BotSandboxUse().set("langsmith-linear", enabled=True, hosts=None)
    await PersonSandboxUse(alice.id).set("langsmith-linear", enabled=True, hosts=None)
    personal = failure.startswith("person")
    owner = {**_PRIVATE, "owner_user_id": str(alice.id)} if personal else {}
    await _thread("box-1", **owner, owner_ls_user_id="ls-alice")
    if failure.endswith("no-credential"):
        (tokens.person if personal else tokens.bot).return_value = None
    elif failure == "opt-ins-unreadable":
        monkeypatch.setattr(BotSandboxUse, "enabled", AsyncMock(side_effect=RuntimeError("down")))
    else:
        monkeypatch.setattr(
            managed.BotTools,
            "kit_servers",
            AsyncMock(side_effect=managed.ManagedToolsError("LangSmith is down")),
        )

    assert await _headers(signer, "api.linear.app") == {}
    if not failure.endswith("no-credential"):
        tokens.bot.assert_not_awaited()


@pytest.mark.usefixtures("kits", "user_records")
@pytest.mark.parametrize("owner", ["person", "bot"])
async def test_a_failed_token_read_never_logs_the_token(
    signer: _Signer,
    minted: AsyncMock,
    tokens: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
    langsmith_users: LangSmithUsers,
    owner: str,
) -> None:
    alice = langsmith_users.add("alice")
    await PersonSandboxUse(alice.id).set("langsmith-linear", enabled=True, hosts=None)
    await BotSandboxUse().set("langsmith-linear", enabled=True, hosts=None)
    pinned = {**_PRIVATE, "owner_user_id": str(alice.id)} if owner == "person" else {}
    await _thread("box-1", **pinned, owner_ls_user_id="ls-alice")
    read = tokens.person if owner == "person" else tokens.bot
    read.side_effect = RuntimeError("Bearer fake-leaked-token")
    caplog.set_level(logging.DEBUG)

    assert await _headers(signer, "api.linear.app") == {}

    read.assert_awaited_once()
    formatter = logging.Formatter()
    assert caplog.records
    for record in caplog.records:
        assert "fake-leaked-token" not in formatter.format(record)
        assert "fake-leaked-token" not in repr(record.__dict__)


def _gcp_rule(*match_hosts: str) -> dict[str, object]:
    return {
        "name": "gcp",
        "type": "gcp",
        **({"match_hosts": list(match_hosts)} if match_hosts else {}),
        "gcp": {
            "workload_identity_provider": "//iam.googleapis.com/projects/1/locations/global/"
            "workloadIdentityPools/robin/providers/langsmith"
        },
    }


@pytest.mark.usefixtures("kits", "user_records")
async def test_gcp_identity_host_is_not_answered_by_a_connection(
    signer: _Signer, minted: AsyncMock, tokens: SimpleNamespace
) -> None:
    """Where the sandbox federates with GCP for every googleapis.com host, Google's
    connection neither lists those hosts on its callback nor answers them."""
    gcp = _gcp_rule("*.googleapis.com")
    await BotSandboxUse().set("langsmith-google", enabled=True, hosts=None)
    await _thread("box-1", **{SANDBOX_FEDERATED_RULES_KEY: {"sandbox_id": "box-1", "rules": [gcp]}})

    assert await _headers(signer, "gmail.googleapis.com") == {}
    tokens.bot.assert_not_awaited()
    connections = await ThreadConnections.for_sandbox({})
    callbacks = SandboxProxyCallback.proxy_config({"rules": [gcp]}, connections=connections)[
        "callbacks"
    ]
    assert isinstance(callbacks, list) and len(callbacks) == 1


@pytest.mark.usefixtures("kits", "user_records")
async def test_storage_only_gcp_identity_leaves_gmail_to_the_connection(
    signer: _Signer, minted: AsyncMock, tokens: SimpleNamespace
) -> None:
    """A GCP rule narrowed to Cloud Storage answers only that host, so Google's connection
    still lists and answers Gmail and the rest; a wildcard the rule covers only in part
    stays on the callback, which refuses the host the rule does cover."""
    gcp = _gcp_rule("storage.googleapis.com")
    await BotSandboxUse().set("langsmith-google", enabled=True, hosts=None)
    await BotSandboxUse().set("notion-oauth", enabled=True, hosts=["*.googleapis.com"])
    await _thread("box-1", **{SANDBOX_FEDERATED_RULES_KEY: {"sandbox_id": "box-1", "rules": [gcp]}})

    assert await _headers(signer, "gmail.googleapis.com") == {
        "Authorization": "Bearer fake-bot-token"
    }
    assert await _headers(signer, "storage.googleapis.com") == {}
    assert [call.args for call in tokens.bot.await_args_list] == [
        ("langsmith-google", "gmail.googleapis.com")
    ]
    connections = await ThreadConnections.for_sandbox({})
    callbacks = SandboxProxyCallback.proxy_config({"rules": [gcp]}, connections=connections)[
        "callbacks"
    ]
    assert isinstance(callbacks, list) and isinstance(answering := callbacks[-1], dict)
    hosts = answering["match_hosts"]
    assert isinstance(hosts, list)
    assert {"gmail.googleapis.com", "*.googleapis.com"} <= set(hosts)
    assert SandboxProxyCallback.cloud_identity_host([gcp], "*.googleapis.com") is False
    assert SandboxProxyCallback.cloud_identity_host([_gcp_rule()], "*.googleapis.com") is True


@pytest.mark.usefixtures("kits", "user_records")
async def test_env_vars_carry_placeholder_not_token(
    signer: _Signer, minted: AsyncMock, tokens: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A thread's sandbox config names each enabled connection's placeholder and lists its
    hosts on a callback after GitHub's, leaving out those GitHub's covers; writing it reads
    no token."""
    await BotSandboxUse().set("langsmith-linear", enabled=True, hosts=None)
    await BotSandboxUse().set(
        "notion-oauth", enabled=True, hosts=["api.notion.com", "*.notion.so", "uploads.github.com"]
    )
    thread_id = await _thread("box-1")
    adopt = AsyncMock(return_value=AdoptedSandbox(rules=[], env_vars={}))
    monkeypatch.setattr(LiveSandboxProxy, "adopt", adopt)

    sandbox = await ManagedSandbox.for_thread(thread_id)

    assert sandbox.env_vars["LINEAR_API_KEY"] == "proxy-injected"
    assert sandbox.env_vars["NOTION_API_TOKEN"] == "proxy-injected"
    assert adopt.await_args is not None and adopt.await_args.kwargs["env_vars"] == sandbox.env_vars
    assert sandbox.proxy_config is not None
    callbacks = sandbox.proxy_config["callbacks"]
    assert isinstance(callbacks, list)
    # Metered or not, GitHub's callback comes first: the first one matching a host answers it.
    *_, github, connections = callbacks
    assert isinstance(github, dict) and isinstance(hosts := github["match_hosts"], list)
    assert "github.com" in hosts
    assert connections == {
        "match_hosts": ["api.linear.app", "api.notion.com", "*.notion.so"],
        "url": _URL,
        "ttl_seconds": proxy_callback.CONNECTION_CALLBACK_TTL_SECONDS,
    }
    assert github["ttl_seconds"] == proxy_callback.CALLBACK_TTL_SECONDS
    tokens.bot.assert_not_awaited()
    tokens.person.assert_not_awaited()


@pytest.mark.usefixtures("signer")
async def test_a_private_threads_api_calls_get_no_callback_the_proxy_calls_every_time(
    monkeypatch: pytest.MonkeyPatch, langsmith_users: LangSmithUsers
) -> None:
    """The budget counts only the calls made with Robin's app token, so the proxy asks about
    every call only in a sandbox whose thread makes them with it. A private thread's go out
    as its owner, and its proxy keeps the answer as it does any other host's. A personal
    automation an event started is private too, but keeps Robin's token."""
    _budget(monkeypatch, "enforce")
    adopt = AsyncMock(return_value=AdoptedSandbox(rules=[], env_vars={}))
    monkeypatch.setattr(LiveSandboxProxy, "adopt", adopt)
    owner = langsmith_users.add("octocat")
    private = {"owner_type": "user", "owner_user_id": str(owner.id), "visibility": "private"}

    async def asked_every_time(**metadata: object) -> bool:
        thread_id = await _thread(f"box-{uuid.uuid4()}", **metadata)
        config = (await ManagedSandbox.for_thread(thread_id)).proxy_config
        assert config is not None and isinstance(callbacks := config["callbacks"], list)
        return any(isinstance(each, dict) and "full_request" in each for each in callbacks)

    assert await asked_every_time()
    assert not await asked_every_time(**private)
    assert await asked_every_time(**private, automation_creator_user_id=str(owner.id))
