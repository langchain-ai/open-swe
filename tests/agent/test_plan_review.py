from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from deepagents.backends import FilesystemBackend
from fastapi import HTTPException

from openswe.database import postgres
from openswe.threads.plan_store import (
    ThreadPlan,
)


async def _seed_plan(thread_id: str, value: dict[str, Any]) -> None:
    async with postgres.session() as session:
        session.add(ThreadPlan(thread_id=thread_id, value=value))


async def test_publish_artifact_mirrors_sandbox_html_without_replacing_a_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registry_db: None
) -> None:
    import importlib

    from openswe.threads import plan_store

    tool = importlib.import_module("openswe.tools.publish_artifact")

    backend = FilesystemBackend(root_dir=str(tmp_path), virtual_mode=True)
    source = "/workspace/.open-swe/artifacts/report.html"
    await backend.awrite(source, "<p>Report</p>")
    await backend.awrite("/workspace/plans/report.html", "Original plan")
    monkeypatch.setattr(
        "openswe.run_config.get_config", lambda: {"configurable": {"thread_id": "t"}}
    )
    monkeypatch.setattr(tool, "get_sandbox_backend", AsyncMock(return_value=backend))
    monkeypatch.setattr(plan_store, "_merge_thread_metadata", AsyncMock())

    result = await tool.publish_artifact(source)

    assert result["success"] is True
    saved = await plan_store.get_plan_content("t")
    assert saved and saved["plan_file_path"] == result["path"]
    mirror = tmp_path / result["path"].lstrip("/")
    assert mirror.parent == tmp_path / "workspace/plans"
    assert mirror.read_text() == "<p>Report</p>"
    assert (mirror.parent / "report.html").read_text() == "Original plan"


async def test_publish_artifact_wraps_a_fragment_with_a_title_from_the_filename(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    publish_artifact_tool = importlib.import_module("openswe.tools.publish_artifact")

    saved: dict[str, Any] = {}

    class _Backend:
        async def aread(self, file_path: str, offset: int = 0, limit: int = 2000) -> dict[str, Any]:
            return {
                "file_data": {
                    "encoding": "utf-8",
                    "content": "<h1>Plan</h1><script>go()</script>",
                }
            }

    async def fake_backend(thread_id: str) -> _Backend:
        return _Backend()

    async def fake_save_content(thread_id: str, **kwargs: Any) -> None:
        saved.update(kwargs)

    monkeypatch.setattr(
        "openswe.run_config.get_config", lambda: {"configurable": {"thread_id": "thread-1"}}
    )
    monkeypatch.setattr(publish_artifact_tool, "get_sandbox_backend", fake_backend)
    monkeypatch.setattr(publish_artifact_tool, "save_plan_content", fake_save_content)

    result = await publish_artifact_tool.publish_artifact(
        artifact_file_path="/workspace/plans/2026-06-29-add-webhook-retries.html"
    )

    assert result["success"] is True
    assert saved["html"].startswith("<!doctype html>")
    assert "<title>Add webhook retries</title>" in saved["html"]
    assert "<script>go()</script>" in saved["html"]


async def test_list_workflow_approvals_requires_readable_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    from openswe.threads import workflow_approval_api

    async def fake_metadata(thread_id: str) -> dict[str, Any]:
        assert thread_id == "thread-1"
        return {"source": "unknown"}

    monkeypatch.setattr(workflow_approval_api, "fetch_thread_metadata", fake_metadata)

    with pytest.raises(HTTPException) as exc:
        await workflow_approval_api.list_workflow_push_approvals(
            "thread-1", {"sub": "octocat", "email": "octo@example.com"}
        )

    assert exc.value.status_code == 404


# --- manual plan editing -------------------------------------------------


async def test_republished_artifact_drops_legacy_approval(
    monkeypatch: pytest.MonkeyPatch, registry_db: None
) -> None:
    from openswe.threads import plan_api, plan_store

    metadata: dict[str, object] = {
        "source": "slack",
        "plan_status": "approved",
        "plan_approved_by": "reviewer",
        "plan_approved_at": "2026-08-16T12:00:00+00:00",
    }

    async def merge_metadata(thread_id: str, changes: dict[str, object]) -> None:
        metadata.update(changes)

    monkeypatch.setattr(plan_store, "_merge_thread_metadata", merge_metadata)
    monkeypatch.setattr(plan_api, "fetch_thread_metadata", AsyncMock(return_value=metadata))
    await plan_store.save_plan_content("t1", html="<p>Updated artifact</p>")
    result = await plan_api.get_plan(
        "t1", session={"sub": "reviewer", "email": None, "name": "Reviewer"}
    )
    assert result["status"] == "shared"
    assert result["approvedBy"] is None
    assert result["approvedAt"] is None


async def test_dismissal_clears_when_artifact_is_republished(
    monkeypatch: pytest.MonkeyPatch, registry_db: None
) -> None:
    from openswe.threads import plan_api, plan_store

    session = {"sub": "owner", "email": None}
    monkeypatch.setattr(plan_store, "_merge_thread_metadata", AsyncMock())
    monkeypatch.setattr(
        plan_api,
        "fetch_thread_metadata",
        AsyncMock(return_value={"source": "dashboard", "github_login": "owner"}),
    )
    await plan_store.save_plan_content("t1", html="<p>v1</p>")
    await plan_api.update_plan("t1", plan_api.PlanUpdate(dismissed=True), session=session)
    assert (await plan_api.get_plan("t1", session=session))["dismissed"] is True

    await plan_store.save_plan_content("t1", html="<p>v2</p>")
    assert (await plan_api.get_plan("t1", session=session))["dismissed"] is False


@pytest.mark.parametrize("status", ["ready", "approved", "cancelled", "shared"])
async def test_artifact_comments_remain_authorized_without_approval_gates(
    monkeypatch: pytest.MonkeyPatch, registry_db: None, status: str
) -> None:
    from openswe.threads import plan_api

    await _seed_plan("t", {"html": "<p>Report</p>", "status": status})
    monkeypatch.setattr(
        plan_api, "fetch_thread_metadata", AsyncMock(return_value={"source": "slack"})
    )
    author = {"sub": "alice", "name": "Alice"}
    comment = await plan_api.post_plan_comment("t", plan_api.CommentBody(body="Feedback"), author)
    assert (await plan_api.get_plan_comments("t", author))["comments"] == [comment]
    with pytest.raises(HTTPException) as exc:
        await plan_api.remove_plan_comment("t", comment["id"], {"sub": "bob"})
    assert exc.value.status_code == 403
    await plan_api.remove_plan_comment("t", comment["id"], author)
    assert (await plan_api.get_plan_comments("t", author))["comments"] == []


async def test_submit_artifact_comments_dispatches_only_for_comment_author(
    monkeypatch: pytest.MonkeyPatch, registry_db: None
) -> None:
    from openswe.threads import plan_api

    await _seed_plan("t", {"html": "<p>Report</p>"})
    monkeypatch.setattr(
        plan_api, "fetch_thread_metadata", AsyncMock(return_value={"source": "slack"})
    )
    author = {"sub": "alice", "name": "Alice"}
    await plan_api.post_plan_comment("t", plan_api.CommentBody(body="Feedback"), author)
    dispatch = AsyncMock()
    monkeypatch.setattr(plan_api, "dispatch_agent_run", dispatch)
    monkeypatch.setattr(plan_api, "_ensure_dashboard_github_token", AsyncMock())
    monkeypatch.setattr(plan_api, "_build_dashboard_configurable", AsyncMock(return_value={}))
    monkeypatch.setattr(plan_api, "langgraph_client", lambda: None)

    with pytest.raises(HTTPException) as exc:
        await plan_api.submit_plan_comments("t", {"sub": "bob"})
    assert exc.value.status_code == 422
    dispatch.assert_not_awaited()

    assert await plan_api.submit_plan_comments("t", author) == {"status": "submitted"}
    dispatch.assert_awaited_once()
    assert dispatch.await_args.kwargs["multitask_strategy"] == "enqueue"


async def test_legacy_markdown_artifact_edits_preserve_comments_and_path(
    monkeypatch: pytest.MonkeyPatch, registry_db: None
) -> None:
    from openswe.threads import plan_api, plan_store

    path = "/workspace/plans/legacy.md"
    await _seed_plan(
        "t",
        {
            "markdown": "# Old plan",
            "status": "approved",
            "plan_file_path": path,
        },
    )
    monkeypatch.setattr(
        plan_api, "fetch_thread_metadata", AsyncMock(return_value={"source": "slack"})
    )
    monkeypatch.setattr(plan_store, "_merge_thread_metadata", AsyncMock())
    write = AsyncMock(return_value=path)
    monkeypatch.setattr(plan_api, "write_plan_to_sandbox", write)
    author = {"sub": "alice"}
    comment = await plan_api.post_plan_comment("t", plan_api.CommentBody(body="Keep this"), author)
    result = await plan_api.update_plan("t", plan_api.PlanUpdate(markdown="# Updated"), author)
    assert result == {"status": "shared", "markdown": "# Updated"}
    assert (await plan_api.get_plan("t", author))["markdown"] == "# Updated"
    assert (await plan_api.get_plan_comments("t", author))["comments"] == [comment]
    write.assert_awaited_once_with("t", "# Updated", plan_file_path=path)


async def test_artifact_replies_survive_parent_deletion(
    monkeypatch: pytest.MonkeyPatch, registry_db: None
) -> None:
    from openswe.threads import plan_api

    monkeypatch.setattr(
        plan_api, "fetch_thread_metadata", AsyncMock(return_value={"source": "slack"})
    )
    alice = {"sub": "alice"}
    bob = {"sub": "bob"}
    parent = await plan_api.post_plan_comment("t", plan_api.CommentBody(body="Feedback"), alice)
    reply = await plan_api.post_plan_comment(
        "t", plan_api.CommentBody(body="Follow-on", parent_id=parent["id"]), bob
    )
    assert reply["parent_id"] == parent["id"]
    assert (await plan_api.get_plan_comments("t", alice))["comments"] == [parent, reply]
    for thread_id, parent_id, status in [("other", parent["id"], 404), ("t", reply["id"], 422)]:
        with pytest.raises(HTTPException) as exc:
            await plan_api.post_plan_comment(
                thread_id, plan_api.CommentBody(body="Invalid reply", parent_id=parent_id), alice
            )
        assert exc.value.status_code == status
    await plan_api.remove_plan_comment("t", parent["id"], alice)
    assert (await plan_api.get_plan_comments("t", bob))["comments"] == [
        {**reply, "parent_id": None}
    ]
    with pytest.raises(HTTPException) as exc:
        await plan_api.remove_plan_comment("t", reply["id"], alice)
    assert exc.value.status_code == 403
