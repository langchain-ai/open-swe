"""smith-go asks Robin for a run's body with signed assertions about the sender and thread,
then reports the run it started."""

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from pydantic import JsonValue
from standardwebhooks import Webhook

from openswe.agent_api.tokens import verify_runtime_token
from openswe.langsmith.channel import langsmith_channel_router
from openswe.threads import index, runtimes
from openswe.threads.store import THREADS
from tests.conftest import LangSmithUsers, patch_thread_module
from tests.mda_helpers import stub_mda_runtime

_MDA_SECRET = "bc" * 32  # noqa: S105 - test value
_WRONG_SECRET = "ef" * 32  # noqa: S105 - test value
_THREAD_ID = str(uuid.uuid4())
_WORKSPACE_ID = str(uuid.uuid4())
_USER_ID = str(uuid.uuid4())
_RUN_ID = str(uuid.uuid4())


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    monkeypatch.setenv("MDA_SERVICE_SECRET", _MDA_SECRET)
    monkeypatch.setenv("REMOTE_RUNTIME_TOKEN_SECRET", "de" * 32)
    stub_mda_runtime(monkeypatch)
    app = FastAPI()
    app.include_router(langsmith_channel_router)
    return app


async def _post(
    app: FastAPI,
    *,
    path: str = "/v1/langsmith/run-payloads",
    secret: str | None = _MDA_SECRET,
    tamper: bool = False,
    tenant_id: str | None = _WORKSPACE_ID,
    owner: str = _USER_ID,
    visibility: str = "private",
    extra: dict[str, JsonValue] | None = None,
) -> httpx.Response:
    # The metadata smith-go stamps on the threads it creates.
    metadata: dict[str, JsonValue] = {
        "source": "dashboard",
        "visibility": visibility,
        "owner_ls_user_id": owner,
        "project_id": "none",
        "model_selection": "explicit",
    }
    if tenant_id is not None:
        metadata["tenant_id"] = tenant_id
    body: dict[str, JsonValue] = {
        "thread_id": _THREAD_ID,
        "thread_metadata": metadata,
        "tenant_id": _WORKSPACE_ID,
        "ls_user_id": _USER_ID,
        "input": {"messages": [{"type": "human", "content": "Summarize the project"}]},
        "context": {"__run_token": "caller-supplied"},
        **(extra or {}),
    }
    content = json.dumps(body)
    headers = {"Content-Type": "application/json"}
    if secret is not None:
        timestamp = datetime.now(UTC)
        headers.update(
            {
                "webhook-id": "msg_langsmith",
                "webhook-timestamp": str(int(timestamp.timestamp())),
                "webhook-signature": Webhook(secret).sign("msg_langsmith", timestamp, content),
            }
        )
    if tamper:
        metadata["visibility"] = "public"
        content = json.dumps(body)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.post(path, content=content, headers=headers)


@pytest.mark.parametrize(
    ("secret", "tamper"),
    [(None, False), (_WRONG_SECRET, False), (_MDA_SECRET, True)],
    ids=["unsigned", "wrong-secret", "tampered"],
)
async def test_actor_assertion_requires_valid_service_signature(
    app: FastAPI, secret: str | None, tamper: bool
) -> None:
    response = await _post(app, secret=secret, tamper=tamper)

    assert response.status_code == 401


@pytest.mark.parametrize(
    ("tenant_id", "owner", "visibility", "expected_status"),
    [
        (_WORKSPACE_ID, _USER_ID, "private", 200),
        (str(uuid.uuid4()), _USER_ID, "private", 404),
        (None, _USER_ID, "private", 404),
        # Robin's posting rule, stricter than smith-go's read rule: someone else's private
        # thread, and another person's shared web thread, take no runs from this user.
        (_WORKSPACE_ID, str(uuid.uuid4()), "private", 404),
        (_WORKSPACE_ID, str(uuid.uuid4()), "public", 404),
    ],
    ids=["owner", "other-tenant", "no-tenant", "others-private", "others-shared"],
)
async def test_prepares_a_run_using_signed_thread_metadata(
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    langsmith_users: LangSmithUsers,
    tenant_id: str | None,
    owner: str,
    visibility: str,
    expected_status: int,
) -> None:
    user = langsmith_users.add("user:ada")
    user.identities[0].external_id = _USER_ID

    thread = SimpleNamespace(metadata={"visibility": visibility, "model_selection": "auto"})
    monkeypatch.setattr(THREADS, "get", AsyncMock(return_value=thread))
    monkeypatch.setattr(THREADS, "state", AsyncMock(return_value={}))
    saved = AsyncMock()
    monkeypatch.setattr(THREADS, "update", saved)
    patch_thread_module(monkeypatch, "get_profile", AsyncMock(return_value={}))

    response = await _post(app, tenant_id=tenant_id, owner=owner, visibility=visibility)

    assert response.status_code == expected_status, response.text
    # The thread changes only once smith-go reports MDA took the run.
    saved.assert_not_awaited()
    if expected_status == 200:
        payload = response.json()["run"]
        assert response.headers["cache-control"] == "no-store"
        assert payload["assistant_id"] == "open-swe"
        assert payload["if_not_exists"] == "reject"
        assert payload["multitask_strategy"] == "reject"
        assert payload["context"]["visibility"] == "private"
        assert "Summarize the project" in payload["input"]["messages"][-1]["content"]
        run = verify_runtime_token(payload["context"]["__run_token"])
        assert run.thread_id == _THREAD_ID
        assert run.configurable["user_id"] == str(user.id)
        assert run.configurable["model_selection"] == "explicit"
        # The update names the run's message, which the next turn deduplicates against.
        assert response.json()["thread_metadata_update"]["recent_message_ids"] == [
            payload["input"]["messages"][-1]["id"]
        ]


@pytest.mark.usefixtures("registry_db")
async def test_a_reported_run_indexes_its_thread_and_saves_the_update(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    copied = AsyncMock()
    monkeypatch.setattr(runtimes._MdaThreads, "update", copied)
    update: dict[str, JsonValue] = {"injected_dynamic_context_hashes": ["h1"], "resolved": False}

    response = await _post(
        app,
        path="/v1/langsmith/runs-started",
        extra={"run_id": _RUN_ID, "thread_metadata_update": update},
    )
    await THREADS.copies.settled(_THREAD_ID)

    assert response.status_code == 204, response.text
    thread = await index.get(_THREAD_ID)
    assert thread is not None
    assert thread.runtime == "mda"
    assert thread.status == "busy"
    assert thread.metadata["owner_ls_user_id"] == _USER_ID
    assert thread.metadata["latest_run_id"] == _RUN_ID
    assert thread.metadata["injected_dynamic_context_hashes"] == ["h1"]
    # smith-go wrote the thread with Robin's key, so Robin's copies use it too.
    assert index.MDA_TENANT_KEY not in thread.metadata
    assert copied.await_args is not None
    assert copied.await_args.args[-2:] == (_THREAD_ID, {"resolved": False})

    elsewhere = await _post(
        app,
        path="/v1/langsmith/runs-started",
        tenant_id=str(uuid.uuid4()),
        extra={"run_id": _RUN_ID, "thread_metadata_update": update},
    )
    assert elsewhere.status_code == 404
