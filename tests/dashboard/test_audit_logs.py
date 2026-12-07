import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from fastapi import APIRouter, Depends, FastAPI, HTTPException
from pydantic import BaseModel

from openswe.audit_logs import middleware, store
from openswe.audit_logs.context import current_audit_log
from openswe.audit_logs.middleware import AuditLogMiddleware, audit_endpoint
from openswe.audit_logs.models import AuditLog, AuditLogEnrichments, AuditLogsCursor
from openswe.audit_logs.routes import router
from openswe.bridge import routes as bridge_routes
from openswe.bridge.store import BridgeStore
from openswe.dashboard import deps, oauth, profiles, settings
from openswe.dashboard.langsmith_api_keys import LangSmithApiKey
from openswe.dashboard.settings_records import INSTANCE_SETTINGS
from openswe.database import postgres
from openswe.threads import principals
from openswe.threads.principals import PrincipalDep
from openswe.users import User
from tests.conftest import LangSmithUsers


@pytest.fixture(autouse=True)
def authorized_people(langsmith_users: LangSmithUsers) -> None:
    for login in ("alice", "admin", "ordinary", "user-0", "user-1", "user-2"):
        langsmith_users.add(login)


class Settings(BaseModel):
    token: str


def app() -> FastAPI:
    application = FastAPI()
    application.add_middleware(AuditLogMiddleware)
    application.include_router(router, prefix="/dashboard/api")

    settings_router = APIRouter()

    @settings_router.put("/settings/{resource_id}", dependencies=[Depends(oauth.require_session)])
    @audit_endpoint
    async def save(resource_id: str, body: Settings) -> dict[str, bool]:
        await asyncio.sleep(0)
        if body.token == "fail":
            raise HTTPException(403, "forbidden")
        if body.token == "exception":
            raise RuntimeError("secret exception")
        return {"ok": True}

    @application.post("/dashboard/api/machine")
    @audit_endpoint
    async def machine(principal: PrincipalDep) -> dict[str, bool]:
        return {"machine": principal.machine}

    @application.post("/dashboard/api/untracked")
    async def untracked(principal: PrincipalDep) -> dict[str, bool]:
        return {"machine": principal.machine}

    application.include_router(settings_router, prefix="/dashboard/api")
    return application


def cookie(login: str, user_id: str) -> dict[str, str]:
    return {
        oauth.COOKIE_NAME: oauth.issue_session(
            login=login, email=None, avatar_url=None, user_id=user_id
        )
    }


async def test_authenticated_activity_is_isolated_and_secret_free_when_mounted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "audit-test-secret-that-is-at-least-32-bytes")
    entries: list[AuditLog] = []

    async def append(entry: AuditLog) -> None:
        entries.append(entry)

    monkeypatch.setattr(middleware, "append_safely", append)
    root = FastAPI()
    root.mount("/prefix", app())
    transport = httpx.ASGITransport(app=root, raise_app_exceptions=False)
    ids = [uuid4(), uuid4(), uuid4()]
    resource_id = uuid4()

    async def mutate(index: int, token: str) -> int:
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            cookies=cookie(f"user-{index}", str(ids[index])),
        ) as client:
            response = await client.put(
                f"/prefix/dashboard/api/settings/{resource_id}?token=query-secret",
                json={"token": token},
                headers={"X-User-ID": "forged-identity"},
            )
            return response.status_code

    assert await asyncio.gather(
        mutate(0, "payload-secret"), mutate(1, "fail"), mutate(2, "exception")
    ) == [200, 403, 500]
    by_user = {entry.user_id: entry for entry in entries}
    assert set(by_user) == set(ids)
    assert [by_user[user_id].operation_succeeded for user_id in ids] == [True, False, False]
    for index, user_id in enumerate(ids):
        entry = by_user[user_id]
        assert entry.enrichments.actor_login == f"user-{index}"
        assert entry.enrichments.request_path == "/dashboard/api/settings/{resource_id}"
        assert entry.enrichments.resource_ids == [str(resource_id)]
        assert "secret" not in entry.model_dump_json()
        assert "forged-identity" not in entry.model_dump_json()

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (
            await client.put(f"/prefix/dashboard/api/settings/{resource_id}", json={"token": "x"})
        ).status_code == 401
    assert len(entries) == 3


@pytest.mark.parametrize("prefix", ["", "/prefix"])
async def test_telemetry_keeps_its_effects_without_audit_entries(
    monkeypatch: pytest.MonkeyPatch, prefix: str
) -> None:
    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "audit-test-secret-that-is-at-least-32-bytes")
    entries: list[AuditLog] = []
    heartbeats: list[tuple[str, str]] = []

    async def append(entry: AuditLog) -> None:
        entries.append(entry)

    async def heartbeat(bridge_id: str, *, owner_id: str) -> bool:
        heartbeats.append((bridge_id, owner_id))
        return True

    monkeypatch.setattr(middleware, "append_safely", append)
    monkeypatch.setattr(BridgeStore, "heartbeat", heartbeat)
    application = app()
    application.include_router(bridge_routes.router, prefix="/dashboard/api")
    root = FastAPI()
    root.mount(prefix or "/", application)
    bridge_id = str(uuid4())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=root),
        base_url="http://test",
        cookies=cookie("alice", str(uuid4())),
    ) as client:
        assert (
            await client.post(f"{prefix}/dashboard/api/bridges/{bridge_id}/heartbeat")
        ).status_code == 204
        assert (await client.post(f"{prefix}/dashboard/api/untracked")).status_code == 200
        assert entries == []
        assert (
            await client.put(f"{prefix}/dashboard/api/settings/item", json={"token": "x"})
        ).status_code == 200
    assert heartbeats == [(bridge_id, "github:alice")]
    assert [entry.operation_name for entry in entries] == ["save"]


@pytest.mark.usefixtures("registry_db")
async def test_settings_audit_changes_are_redacted_and_track_resets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "audit-test-secret-that-is-at-least-32-bytes")
    monkeypatch.setattr(deps, "is_admin", lambda email, *, login: login == "admin")
    entries: list[AuditLog] = []

    async def append(entry: AuditLog) -> None:
        entries.append(entry)

    monkeypatch.setattr(middleware, "append_safely", append)
    application = app()
    application.include_router(settings.router, prefix="/dashboard/api")
    await INSTANCE_SETTINGS.put(
        "",
        {"model_routing_enabled": False, "org_guidelines": "old-secret", "unknown": "secret"},
    )
    user_id = uuid4()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application),
        base_url="http://test",
        cookies=cookie("admin", str(user_id)),
    ) as client:
        for payload in (
            {"model_routing_enabled": True, "org_guidelines": "new-secret"},
            {"model_routing_enabled": True, "org_guidelines": "new-secret"},
            {},
        ):
            assert (await client.put("/dashboard/api/settings", json=payload)).status_code == 200
    changed, noop, reset = entries
    assert changed.user_id == user_id
    assert changed.operation_succeeded is True
    assert changed.operation_name == "put_instance_settings"
    assert changed.enrichments.settings_scope == "instance"
    assert changed.enrichments.settings_changes == {
        "model_routing_enabled": {"before": False, "after": True},
        "org_guidelines": {"before": "[REDACTED]", "after": "[REDACTED]"},
    }
    assert noop.enrichments.settings_changes == {}
    assert reset.enrichments.model_dump(mode="json", exclude_none=True)["settings_changes"] == {
        "model_routing_enabled": {"before": True, "after": None},
        "org_guidelines": {"before": "[REDACTED]", "after": None},
    }
    assert all("secret" not in entry.model_dump_json() for entry in entries)
    assert current_audit_log.get() is None


@pytest.mark.parametrize(
    ("field", "value", "audited"),
    [
        ("default_agent_model", "openai:gpt-6.2-sol", "openai:gpt-6.2-sol"),
        ("default_agent_reasoning_effort", "high", "high"),
        ("review_shadow_model", "openai:gpt-6.2-sol", "openai:gpt-6.2-sol"),
        (
            "fallback_models",
            {"openai": None, "google_genai": "openai:gpt-6.2-sol"},
            "google_genai=openai:gpt-6.2-sol, openai=none",
        ),
        # Free text stays out of the log.
        ("org_guidelines", "secret", "[REDACTED]"),
        ("default_agent_model", ["not", "a", "model"], "[REDACTED]"),
    ],
    ids=["model", "effort", "shadow-model", "backup-models", "free-text", "malformed"],
)
def test_model_choices_are_audited_as_they_are(field: str, value: object, audited: str) -> None:
    assert settings._audit_setting_value(field, value) == audited  # noqa: SLF001


@pytest.mark.usefixtures("registry_db")
async def test_personal_flag_audit_combines_stores_without_private_profile_values(
    monkeypatch: pytest.MonkeyPatch, langsmith_users: LangSmithUsers
) -> None:
    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "audit-test-secret-that-is-at-least-32-bytes")
    monkeypatch.setenv("ALLOWED_GITHUB_USERS", "alice")
    monkeypatch.setenv("ALLOWED_GITHUB_ORGS", "")
    person = await User.sign_in("github", "alice", login="alice")
    langsmith_users.add("alice", user_id=person.id)
    entries: list[AuditLog] = []

    async def append(entry: AuditLog) -> None:
        entries.append(entry)

    monkeypatch.setattr(middleware, "append_safely", append)
    application = app()
    application.include_router(profiles.router, prefix="/dashboard/api")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application, raise_app_exceptions=False),
        base_url="http://test",
        cookies=cookie("alice", str(person.id)),
    ) as client:
        for enabled in (True, True, False):
            response = await client.put(
                "/dashboard/api/profile",
                json={
                    "concierge_mode": enabled,
                    "experimental_proactivity": enabled,
                    "experimental_background_callbacks": enabled,
                    "thread_title_instructions": "private-secret",
                    "default_repo": "private-secret",
                },
            )
            assert response.status_code == 200
        response = await client.put(
            "/dashboard/api/profile",
            json={"concierge_mode": True, "branch_prefix": "invalid\u0000prefix"},
        )
        assert response.status_code == 500
    changed, noop, disabled, failed = entries
    stored = await User.get(person.id)
    assert stored is not None and stored.typed_preferences.concierge_mode is False
    assert failed.operation_succeeded is False
    assert not failed.enrichments.settings_changes
    flags = ("concierge_mode", "experimental_proactivity", "experimental_background_callbacks")
    assert changed.enrichments.settings_changes == {
        field: {"before": None, "after": True} for field in flags
    }
    assert noop.enrichments.settings_changes == {}
    assert disabled.enrichments.settings_changes == {
        field: {"before": True, "after": False} for field in flags
    }
    for entry in (changed, noop, disabled):
        assert entry.user_id == person.id
        assert entry.enrichments.resource_ids == [str(person.id)]
        assert entry.enrichments.settings_scope == "personal"
        assert entry.operation_succeeded is True
        assert "private-secret" not in entry.model_dump_json()


@pytest.mark.usefixtures("registry_db")
async def test_personal_profile_audit_waits_for_borrowed_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALLOWED_GITHUB_USERS", "alice")
    monkeypatch.setenv("ALLOWED_GITHUB_ORGS", "")
    person = await User.sign_in("github", "alice", login="alice")
    entry = AuditLog(operation_name="profile")
    token = current_audit_log.set(entry)
    try:
        with pytest.raises(RuntimeError, match="abort"):
            async with postgres.session() as session:
                await profiles.PROFILES.put(
                    f"user:{person.id}",
                    {"experimental_background_callbacks": True},
                    session=session,
                )
                raise RuntimeError("abort")
    finally:
        current_audit_log.reset(token)
    assert await profiles.PROFILES.get(f"user:{person.id}") is None
    assert entry.enrichments.settings_changes is None


@pytest.mark.parametrize("failure", ["read", "write"])
@pytest.mark.usefixtures("registry_db")
async def test_settings_audit_does_not_invent_changes_on_store_failure(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "audit-test-secret-that-is-at-least-32-bytes")
    monkeypatch.setattr(deps, "is_admin", lambda email, *, login: True)
    entries: list[AuditLog] = []

    async def append(entry: AuditLog) -> None:
        entries.append(entry)

    async def fail(*args: object) -> None:
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(middleware, "append_safely", append)
    if failure == "read":
        monkeypatch.setattr(settings, "instance_record", fail)
    else:
        monkeypatch.setattr(INSTANCE_SETTINGS, "put", fail)
    application = app()
    application.include_router(settings.router, prefix="/dashboard/api")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application, raise_app_exceptions=False),
        base_url="http://test",
        cookies=cookie("admin", str(uuid4())),
    ) as client:
        response = await client.put("/dashboard/api/settings", json={"model_routing_enabled": True})
    assert response.status_code == (200 if failure == "read" else 500)
    (entry,) = entries
    assert entry.operation_succeeded is (failure == "read")
    assert entry.enrichments.settings_changes is None
    assert current_audit_log.get() is None
    stored = await INSTANCE_SETTINGS.get()
    if failure == "read":
        assert stored is not None and stored["model_routing_enabled"] is True
    else:
        assert stored is None


async def test_audit_failure_preserves_response(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "audit-test-secret-that-is-at-least-32-bytes")

    async def fail(entry: AuditLog) -> None:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(store, "append", fail)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app()),
        base_url="http://test",
        cookies=cookie("alice", str(uuid4())),
    ) as client:
        response = await client.put("/dashboard/api/settings/item", json={"token": "x"})
    assert response.status_code == 200
    assert "Could not persist audit log" in caplog.text


async def test_service_key_actor_wins_over_cookie(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "audit-test-secret-that-is-at-least-32-bytes")
    secret = "lsv2_sk_audit"
    key = LangSmithApiKey(
        kind="service",
        fingerprint="0123456789abcdef",
        organization_id="org",
        workspace_id="ws",
        audit_id="langsmith:key-1",
    )

    async def verify(token: str) -> LangSmithApiKey | None:
        return key if token == secret else None

    monkeypatch.setattr(principals.LANGSMITH_API_KEYS, "verify", verify)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app()),
        base_url="http://test",
        cookies=cookie("alice", str(uuid4())),
    ) as client:
        response = await client.post(
            "/dashboard/api/machine", headers={"Authorization": f"Bearer {secret}"}
        )
    assert response.status_code == 200
    assert response.json() == {"machine": True}
    now = datetime.now(UTC)
    page = await store.list_logs(
        start_time=now - timedelta(minutes=1),
        end_time=now,
        limit=10,
        api_key_id="langsmith:key-1",
    )
    (entry,) = page.items
    assert entry.user_id is None
    assert entry.enrichments.actor_kind == "api_key"
    assert entry.enrichments.actor_login == "bot:ws"
    assert secret not in entry.model_dump_json()


async def test_admin_query_paginates_equal_timestamps_and_filters(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "audit-test-secret-that-is-at-least-32-bytes")
    monkeypatch.setattr(deps, "is_admin", lambda email, *, login: login == "admin")
    now = datetime.now(UTC)
    user_id = uuid4()
    entries = [
        AuditLog(
            request_time=now,
            operation_name="update_settings",
            user_id=user_id,
            enrichments=AuditLogEnrichments(actor_kind="person"),
        )
        for _ in range(3)
    ]
    for entry in entries:
        await store.append(entry)
    await store.append(entries[0])
    await store.append(AuditLog(operation_name="other", request_time=now))
    params = {
        "start_time": now.isoformat(),
        "end_time": now.isoformat(),
        "user_id": str(user_id),
        "operation_name": "update_settings",
        "limit": "2",
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app()), base_url="http://test"
    ) as client:
        assert (await client.get("/dashboard/api/audit-logs", params=params)).status_code == 401
        client.cookies.update(cookie("ordinary", str(uuid4())))
        assert (await client.get("/dashboard/api/audit-logs", params=params)).status_code == 403
        client.cookies.update(cookie("admin", str(uuid4())))
        first = await client.get("/dashboard/api/audit-logs", params=params)
        assert first.status_code == 200
        data = first.json()
        assert len(data["items"]) == 2
        after = AuditLogsCursor.model_validate_json(data["cursor"])
        assert after.request_time == now
        second = await client.get(
            "/dashboard/api/audit-logs", params={**params, "cursor": data["cursor"]}
        )
        assert second.status_code == 200
        last = second.json()
        assert last["cursor"] is None
        assert [item["id"] for item in data["items"] + last["items"]] == [
            str(e.id) for e in sorted(entries, key=lambda e: e.id, reverse=True)
        ]
        assert (
            await client.get("/dashboard/api/audit-logs", params={**params, "cursor": "invalid"})
        ).status_code == 400
