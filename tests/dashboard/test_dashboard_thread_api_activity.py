import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import httpx2
import pytest
from fastapi import FastAPI

from openswe.dashboard.oauth import require_session
from openswe.database import postgres
from openswe.slack import routed_work
from openswe.threads import handlers as thread_api
from openswe.threads import listing, routes, store
from openswe.threads.principals import Principal, require_principal
from openswe.threads.runtimes import MdaRun
from openswe.trace_metadata import TRACE_PROJECT_KEY
from openswe.users.models import User, UserIdentity
from openswe.utils import langsmith as langsmith_utils
from tests.conftest import ThreadStoreOverClient, patch_thread_module

pytestmark = pytest.mark.usefixtures("registry_db")


class FakeThreads:
    def __init__(self, metadata: dict[str, Any], *, status: str = "idle") -> None:
        self.thread = {"thread_id": "tid", "status": status, "metadata": metadata.copy()}
        self.updates: list[dict[str, Any]] = []

    async def get(self, thread_id: str) -> dict[str, Any]:
        assert thread_id == "tid"
        return self.thread

    async def get_state(self, thread_id: str) -> dict[str, Any]:
        assert thread_id == "tid"
        return {"values": {"messages": []}}

    async def update(self, *, thread_id: str, metadata: dict[str, Any]) -> None:
        assert thread_id == "tid"
        self.updates.append(metadata)
        self.thread["metadata"] = {**self.thread["metadata"], **metadata}

    async def search(self, **kwargs: Any) -> list[dict[str, Any]]:
        return [self.thread]


class FakeRuns:
    def __init__(self, status: str, run_id: str = "run-1") -> None:
        # Newest first, as LangGraph lists them.
        self.runs = [{"run_id": run_id, "status": status}]

    async def list(
        self, thread_id: str, limit: int = 1, status: str | None = None
    ) -> list[dict[str, str]]:
        assert thread_id == "tid"
        assert limit == 1
        return [run for run in self.runs if status in (None, run["status"])][:limit]

    async def latest_run(self, thread_id: str) -> MdaRun | None:
        runs = await self.list(thread_id)
        return (
            MdaRun.model_validate({**runs[0], "created_at": "2026-11-01T00:00:00Z"})
            if runs
            else None
        )


class FakeClient:
    def __init__(
        self,
        metadata: dict[str, Any],
        run_status: str,
        *,
        thread_status: str = "idle",
    ) -> None:
        self.threads = FakeThreads(metadata, status=thread_status)
        self.runs = FakeRuns(run_status)

    def serve(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Serve the dashboard's thread reads, its index and its runtime from this client."""
        patch_thread_module(monkeypatch, "langgraph_client", lambda: self)
        threads = ThreadStoreOverClient()
        runtimes = SimpleNamespace(runs_on=lambda runtime, _metadata: self.runs)
        patch_thread_module(monkeypatch, "THREADS", threads)
        monkeypatch.setattr(routes, "THREADS", threads)
        for module in (store, routes):
            monkeypatch.setattr(module, "RUNTIMES", runtimes)


@pytest.mark.parametrize("run_status", ["running", "success", "error", "interrupted"])
async def test_get_dashboard_thread_does_not_mark_thread_viewed(monkeypatch, run_status) -> None:
    client = FakeClient(
        {
            "source": "dashboard",
            "github_login": "octocat",
            "latest_run_id": "run-1",
            "latest_run_status": run_status,
        },
        run_status,
        thread_status="busy" if run_status == "running" else "idle",
    )
    client.serve(monkeypatch)

    result = await thread_api.get_dashboard_thread("tid", "octocat")

    assert result["viewed"] is True
    assert "last_viewed_run_id" not in client.threads.thread["metadata"]
    assert client.threads.updates == []


async def test_list_keeps_stored_status_when_a_run_read_hangs(monkeypatch) -> None:
    client = FakeClient(
        {
            "source": "dashboard",
            "github_login": "octocat",
            "latest_run_id": "run-1",
            "latest_run_status": "running",
        },
        "success",
        thread_status="busy",
    )

    async def hang(*args: Any, **kwargs: Any) -> list[dict[str, str]]:
        await asyncio.Event().wait()
        return []

    client.serve(monkeypatch)
    monkeypatch.setattr(client.runs, "list", hang)
    monkeypatch.setattr(client.runs, "latest_run", hang)
    monkeypatch.setattr(listing, "_RUN_REFRESH_TIMEOUT_SECONDS", 0.01)

    async with asyncio.timeout(5):
        [summary] = await listing._summarize_threads(client, [client.threads.thread])

    assert summary["status"] == "running"
    assert summary["traceUrl"] is None
    assert client.threads.updates == []


async def test_detail_records_a_run_that_finished_since_the_index_saw_it(monkeypatch) -> None:
    client = FakeClient(
        {
            "source": "dashboard",
            "github_login": "octocat",
            "latest_run_id": "run-1",
            "latest_run_status": "running",
        },
        "success",
    )
    client.serve(monkeypatch)
    monkeypatch.setattr(routed_work, "THREADS", thread_api.THREADS)
    read_thread = AsyncMock(wraps=client.threads.get)
    monkeypatch.setattr(client.threads, "get", read_thread)

    latest = AsyncMock(
        return_value=MdaRun.model_validate(
            {
                "run_id": "run-1",
                "status": "success",
                "created_at": "2026-11-01T00:00:00Z",
                "metadata": {TRACE_PROJECT_KEY: "routed"},
            }
        )
    )
    monkeypatch.setattr(client.runs, "latest_run", latest)

    async def project_url(project: str | None) -> str:
        return f"https://smith.langchain.com/projects/{project}"

    monkeypatch.setattr(langsmith_utils, "_compose_langsmith_project_url", project_url)

    result = await thread_api.get_dashboard_thread("tid", "octocat")

    assert result["status"] == "finished"
    assert result["traceUrl"] == "https://smith.langchain.com/projects/routed/t/tid"
    latest.assert_awaited_once_with("tid")
    read_thread.assert_awaited_once_with("tid")
    # What the sidebar and the commands proxy read until the next refresh.
    assert client.threads.updates == [{"latest_run_id": "run-1", "latest_run_status": "success"}]


class TestThreadReadState:
    @pytest.fixture(autouse=True)
    async def context(self, monkeypatch, registry_db) -> None:
        async with postgres.session() as session:
            session.add_all(
                [
                    User(
                        identities=[UserIdentity(provider="github", external_id=login, login=login)]
                    )
                    for login in ("octocat", "other")
                ]
            )
        self.client = FakeClient(
            {
                "source": "dashboard",
                "owner_login": "octocat",
                "latest_run_id": "run-1",
                "latest_run_status": "success",
            },
            "success",
        )
        self.client.serve(monkeypatch)
        self.session = {"sub": "octocat"}
        self.app = FastAPI()
        self.app.include_router(routes.router, prefix="/dashboard/api")
        self.app.dependency_overrides[require_session] = self.authenticated_session
        self.app.dependency_overrides[require_principal] = self.authenticated_principal

    async def authenticated_session(self) -> dict[str, str]:
        return self.session

    async def authenticated_principal(self) -> Principal:
        return Principal.of_login(self.session["sub"])

    @pytest.mark.parametrize("has_run", [True, False])
    async def test_read_unread_is_personal_and_survives_detail_polling(self, has_run: bool) -> None:
        if not has_run:
            self.client.threads.thread["metadata"].pop("latest_run_id")
            self.client.runs.runs = []
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test"
        ) as client:
            url = "/dashboard/api/threads/tid/read-state"
            response = await client.put(url, json={"viewed": True})
            assert response.status_code == 200
            assert response.json() == {"viewed": True}
            assert (await thread_api.get_dashboard_thread("tid", "octocat"))["viewed"] is True
            assert (await thread_api.get_dashboard_thread("tid", "other"))["viewed"] is True
            self.session = {"sub": "other"}
            assert (await client.put(url, json={"viewed": True})).status_code == 200
            self.session = {"sub": "octocat"}
            response = await client.put(url, json={"viewed": False})
            assert response.json() == {"viewed": False}
            response = await client.get("/dashboard/api/threads/tid?mark_viewed=true")
            assert response.status_code == 200
            assert response.json()["viewed"] is False
            response = await client.get("/dashboard/api/threads/tid")
            assert response.json()["viewed"] is False
            assert (await thread_api.get_dashboard_thread("tid", "other"))["viewed"] is True
            assert "last_viewed_run_id" not in self.client.threads.thread["metadata"]

    @pytest.mark.parametrize(
        "outage",
        [
            httpx2.HTTPStatusError(
                "Service Unavailable",
                request=httpx2.Request("GET", "http://mda/threads/tid/runs"),
                response=httpx2.Response(503),
            ),
            httpx2.ConnectTimeout("timed out"),
        ],
    )
    async def test_read_is_saved_while_the_runtime_is_unavailable(
        self, monkeypatch, outage: Exception
    ) -> None:
        monkeypatch.setattr(self.client.runs, "latest_run", AsyncMock(side_effect=outage))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test"
        ) as client:
            response = await client.put(
                "/dashboard/api/threads/tid/read-state", json={"viewed": True}
            )
        assert response.status_code == 200
        assert response.json() == {"viewed": True}
        assert self.client.threads.updates == []

    @pytest.mark.parametrize("action", ["mark_read", "mark_unread"])
    async def test_tool_changes_only_requesting_persons_read_state(
        self, monkeypatch, action
    ) -> None:
        from openswe.tools import threads as threads_tool

        await routes.api_set_thread_read_state(
            "tid", routes.ThreadReadState(viewed=True), {"sub": "other"}
        )
        monkeypatch.setattr(
            threads_tool,
            "_actor",
            AsyncMock(
                return_value=threads_tool._Actor(login="octocat", email=None, name="Octocat")
            ),
        )
        monkeypatch.setattr(threads_tool, "get_config", lambda: {"configurable": {}})
        monkeypatch.setattr(threads_tool, "get_dashboard_thread", thread_api.get_dashboard_thread)
        result = await threads_tool.manage_thread("tid", action)
        assert result == {"success": True, "thread_id": "tid", "viewed": action == "mark_read"}
        assert (await thread_api.get_dashboard_thread("tid", "octocat"))["viewed"] is (
            action == "mark_read"
        )
        assert (await thread_api.get_dashboard_thread("tid", "other"))["viewed"] is True

    async def test_owner_id_is_stable_in_detail_and_lists(self) -> None:
        owner = await User.for_login("github", "octocat")
        assert owner is not None
        detail = await thread_api.get_dashboard_thread("tid", "octocat")
        assert detail["ownerId"] == str(owner.id)
        thread = self.client.threads.thread
        variants: list[dict[str, object]] = [
            {"owner_login": "octocat"},
            {"owner_login": "OCTOCAT"},
            {"owner_login": "missing"},
            {"owner_login": f"user:{owner.id}"},
            {"owner_user_id": str(owner.id), "owner_login": "renamed-owner"},
            {"owner_type": "system", "owner_user_id": str(owner.id), "owner_login": "octocat"},
        ]
        with (
            patch.object(User, "for_github_logins", wraps=User.for_github_logins) as batch,
            patch.object(User, "for_login", wraps=User.for_login) as individual,
        ):
            summaries = await listing._summarize_threads(
                self.client,
                [{**thread, "metadata": {**thread["metadata"], **variant}} for variant in variants],
            )
        assert [summary["ownerId"] for summary in summaries] == [
            str(owner.id),
            str(owner.id),
            None,
            str(owner.id),
            str(owner.id),
            None,
        ]
        assert batch.await_count == 1
        individual.assert_not_awaited()
        thread["metadata"]["owner_type"] = "system"
        detail = await thread_api.get_dashboard_thread("tid", "octocat")
        assert detail["ownerId"] is None

    async def test_automation_capability_is_only_computed_on_detail(self) -> None:
        owner = await User.for_login("github", "octocat")
        assert owner is not None
        self.client.threads.thread["metadata"].update(
            {
                "source": "schedule",
                "thread_category": "automation",
                "automation_creator_user_id": str(owner.id),
            }
        )
        threads = [{**self.client.threads.thread, "thread_id": f"tid-{i}"} for i in range(25)]
        with patch.object(User, "get", wraps=User.get) as get_user:
            summaries = await listing._summarize_threads(
                self.client, threads, viewer_login="octocat"
            )
        assert all(item["automationCanPost"] is None for item in summaries)
        get_user.assert_not_awaited()
        assert (await thread_api.get_dashboard_thread("tid", "octocat"))["automationCanPost"]
        assert not (await thread_api.get_dashboard_thread("tid", "other"))["automationCanPost"]
        self.client.threads.thread["metadata"]["automation_system"] = True
        assert not (await thread_api.get_dashboard_thread("tid", "octocat"))["automationCanPost"]

    async def test_only_eligible_response_is_unread_in_detail_and_lists(self) -> None:
        await routes.api_set_thread_read_state(
            "tid", routes.ThreadReadState(viewed=True), self.session
        )
        self.client.threads.thread["metadata"]["latest_run_id"] = "run-2"
        self.client.runs.runs = [{"run_id": "run-2", "status": "success"}]
        assert (await thread_api.get_dashboard_thread("tid", "octocat"))["viewed"] is True
        saved = await routes.THREAD_READ_STATES.saved("octocat", "tid") or {}
        saved["latest_response_id"] = "message:7"
        await routes.THREAD_READ_STATES.put("octocat", saved, "tid")
        detail = await thread_api.get_dashboard_thread("tid", "octocat")
        assert detail["viewed"] is False
        assert detail["unreadResponseId"] == "message:7"
        assert detail["latestRunId"] == "run-2"
        summaries = await listing._summarize_threads(
            self.client, [self.client.threads.thread], viewer_login="octocat"
        )
        assert summaries[0]["viewed"] is False
        assert summaries[0]["latestRunId"] == "run-2"
        self.client.threads.thread["metadata"]["latest_run_id"] = "run-1"
        await routes.api_set_thread_read_state(
            "tid", routes.ThreadReadState(viewed=True), self.session
        )
        summaries = await listing._summarize_threads(
            self.client, [self.client.threads.thread], viewer_login="octocat"
        )
        assert summaries[0]["viewed"] is True
        summaries = await listing._summarize_threads(
            self.client, [self.client.threads.thread], viewer_login="other"
        )
        assert summaries[0]["viewed"] is True

    async def test_a_reply_is_unread_only_for_whoever_asked_for_its_run(self) -> None:
        owner = await User.for_login("github", "octocat")
        assert owner is not None
        states = routes.THREAD_READ_STATES
        assert not await states.record_reply("tid", "run-1", "reply-1")
        await states.asked("tid", owner.id, "run-1")
        assert not await states.record_reply("tid", "run-2", "reply-2")
        assert await states.record_reply("tid", "run-1", "reply-1")
        assert (await thread_api.get_dashboard_thread("tid", "octocat"))["viewed"] is False

    @pytest.mark.parametrize("observed", [None, "message:1"])
    async def test_stale_acknowledgement_preserves_new_response(self, observed) -> None:
        await routes.THREAD_READ_STATES.put("octocat", {"latest_response_id": "message:2"}, "tid")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test"
        ) as client:
            response = await client.put(
                "/dashboard/api/threads/tid/read-state",
                json={"viewed": True, "responseId": observed},
            )
            assert response.json() == {"viewed": False}
            response = await client.put(
                "/dashboard/api/threads/tid/read-state",
                json={"viewed": True, "responseId": "message:2"},
            )
            assert response.json() == {"viewed": True}
            response = await client.put(
                "/dashboard/api/threads/tid/read-state",
                json={"viewed": True, "responseId": observed},
            )
            assert response.json() == {"viewed": True}
            assert (await thread_api.get_dashboard_thread("tid", "octocat"))["viewed"] is True

    async def test_legacy_read_markers_belong_only_to_owner(self) -> None:
        self.client.threads.thread["metadata"].update(
            last_viewed_run_id="run-1", last_viewed_at_ms=123, viewed=False
        )
        assert (await thread_api.get_dashboard_thread("tid", "octocat"))["viewed"] is False
        assert (await thread_api.get_dashboard_thread("tid", "other"))["viewed"] is True
        await routes.THREAD_READ_STATES.put("octocat", {"latest_response_id": "message:1"}, "tid")
        result = await thread_api.get_dashboard_thread("tid", "octocat")
        assert result["viewed"] is False
        assert result["viewedAt"] == 123
        await routes.api_set_thread_read_state(
            "tid", routes.ThreadReadState(viewed=True), self.session
        )
        assert (await thread_api.get_dashboard_thread("tid", "octocat"))["viewed"] is True

    async def test_review_walkthrough_uses_personal_view_time(self) -> None:
        metadata = self.client.threads.thread["metadata"]
        metadata.update(
            source="review_chat",
            github_login="octocat",
            repo_owner="acme",
            repo_name="repo",
            pr_number=1,
            walkthrough_state="ready",
            walkthrough_ready_at_ms=1,
        )
        await routes.api_set_thread_read_state(
            "tid", routes.ThreadReadState(viewed=True), self.session
        )
        result = await thread_api.get_dashboard_thread("tid", "octocat")
        assert result["viewed"] is True
        metadata["walkthrough_ready_at_ms"] = result["viewedAt"] + 1
        assert (await thread_api.get_dashboard_thread("tid", "octocat"))["viewed"] is False
        stale = await routes.api_set_thread_read_state(
            "tid",
            routes.ThreadReadState(viewed=True, responseId=result["unreadResponseId"]),
            self.session,
        )
        assert stale.viewed is False

    async def test_unreadable_and_missing_threads_cannot_change_read_state(
        self, monkeypatch
    ) -> None:
        self.client.threads.thread["metadata"]["visibility"] = "private"
        self.session = {"sub": "other"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test"
        ) as client:
            response = await client.put(
                "/dashboard/api/threads/tid/read-state", json={"viewed": True}
            )
            assert response.status_code == 404
            monkeypatch.setattr(
                routes, "THREADS", SimpleNamespace(get=AsyncMock(return_value=None))
            )
            response = await client.put(
                "/dashboard/api/threads/missing/read-state", json={"viewed": False}
            )
            assert response.status_code == 404
            self.app.dependency_overrides.pop(require_session)
            response = await client.put(
                "/dashboard/api/threads/tid/read-state", json={"viewed": True}
            )
            assert response.status_code == 401
        assert await routes.THREAD_READ_STATES.saved("other", "tid") is None
