from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from fastapi import HTTPException

from openswe.agent_api import client, hosted
from openswe.agent_api.run_catalog import RunCatalog
from openswe.agent_api.tokens import (
    RemoteRun,
    RunSettings,
    WorkerGrant,
    sign_runtime_token,
    sign_worker_grant,
    verify_runtime_token,
    verify_worker_grant,
)
from openswe.run_auth import RunAuth, RunOwner, RunPerson
from openswe.run_config import RunConfig
from openswe.threads.identity import ThreadIdentity
from openswe.users import User
from tests.conftest import serve_threads_from

OWNER_ID = UUID("01a0ac0d-35b2-74be-bf3c-94de8522386a")


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["dashboard", "slack", "web", "schedule"])
async def test_human_github_runs_require_langsmith_before_catalog_resolution(
    monkeypatch: pytest.MonkeyPatch,
    source: str,
) -> None:
    authorize = AsyncMock(side_effect=HTTPException(401, "Sign in with LangSmith"))
    monkeypatch.setattr(ThreadIdentity, "authorize", authorize)
    catalog = AsyncMock()
    monkeypatch.setattr(RunCatalog, "of", catalog)

    with pytest.raises(HTTPException) as exc:
        await client.start_remote_run(
            {"github_login": "alice", "source": source},
            metadata={},
            thread_id="thread-1",
            assistant_id="agent",
        )

    assert exc.value.status_code == 401
    authorize.assert_awaited_once()
    catalog.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["github", "linear", None])
async def test_external_runs_keep_their_existing_authorization_policy(
    monkeypatch: pytest.MonkeyPatch,
    source: str | None,
) -> None:
    authorize = AsyncMock(side_effect=AssertionError("System runs are not human sign-ins"))
    monkeypatch.setattr(ThreadIdentity, "authorize", authorize)
    resolved = SimpleNamespace(settings=RunSettings(), catalog=Mock())
    catalog = AsyncMock(return_value=SimpleNamespace(start=AsyncMock(return_value=resolved)))
    monkeypatch.setattr(RunCatalog, "of", catalog)
    monkeypatch.setattr(hosted, "run_kinds", lambda: {"agent": Mock()})
    monkeypatch.setattr(client, "sign_runtime_token", Mock(return_value="signed-runtime-token"))

    started = await client.start_remote_run(
        {"github_login": "alice", "source": source},
        metadata={},
        thread_id="thread-1",
        assistant_id="agent",
    )

    assert started.token == "signed-runtime-token"
    assert started.catalog is resolved.catalog
    authorize.assert_not_awaited()
    catalog.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_run_token_signs_the_person_and_owner_the_catalog_saw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The person is signed by ``users.id``, resolved from their GitHub login when the run
    config has none, and is bound while the catalog's credential checks run."""
    monkeypatch.setenv("REMOTE_RUNTIME_TOKEN_SECRET", "signing-key-0123456789abcdef0123")
    configurable = {"thread_id": "thread-1", "github_login": "alice", "source": "github"}
    serve_threads_from(
        monkeypatch,
        AsyncMock(
            return_value={
                "metadata": {
                    "owner_type": "user",
                    "owner_login": "alice",
                    "owner_user_id": str(OWNER_ID),
                    "tenant_id": "tenant-1",
                }
            }
        ),
    )
    monkeypatch.setattr(User, "for_login", AsyncMock(return_value=SimpleNamespace(id=OWNER_ID)))
    seen: list[RunAuth | None] = []

    async def resolve(_kind: object, _run: object) -> SimpleNamespace:
        seen.append(RunAuth.current(RunConfig.parse(configurable)))
        resolved = SimpleNamespace(settings=RunSettings(source="github"), catalog=Mock())
        return SimpleNamespace(start=AsyncMock(return_value=resolved))

    monkeypatch.setattr(RunCatalog, "of", resolve)
    monkeypatch.setattr(hosted, "run_kinds", lambda: {"agent": Mock()})

    started = await client.start_remote_run(
        configurable, metadata={}, thread_id="thread-1", assistant_id="agent"
    )

    auth = verify_runtime_token(started.token).settings.auth
    assert auth is not None
    assert auth.person == RunPerson(user_id=str(OWNER_ID), github_login="alice")
    assert auth.owner == RunOwner(type="user", user_id=OWNER_ID)
    assert auth.tenant_id == "tenant-1"
    assert seen == [auth]
    assert RunAuth.current(RunConfig.parse(configurable)) is None


def test_a_worker_grant_keeps_its_coordinators_auth_and_an_old_token_has_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("REMOTE_RUNTIME_TOKEN_SECRET", "signing-key-0123456789abcdef0123")
    auth = RunAuth(
        thread_id="thread-1",
        person=RunPerson(user_id=str(OWNER_ID), github_login="alice"),
        owner=RunOwner(type="user", user_id=OWNER_ID),
    )
    old = RemoteRun(thread_id="thread-1", assistant_id="agent", configurable={})
    run = old.model_copy(update={"settings": RunSettings(auth=auth)})

    assert verify_runtime_token(sign_runtime_token(old)).settings.auth is None
    grant = verify_worker_grant(sign_worker_grant(WorkerGrant(coordinator=run, request_id="c")))
    assert grant.coordinator.settings.auth == auth
