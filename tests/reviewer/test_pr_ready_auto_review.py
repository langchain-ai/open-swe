"""Tests for the opened / ready_for_review auto-review webhook handlers."""

import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
import pytest

from openswe.dashboard.settings import SettingsUpdate, upsert_instance_settings
from openswe.github import http as github_http
from openswe.github import webhook as github_webhooks
from openswe.github.http import GitHubClient
from openswe.github.rule_directory import ScopedRule
from openswe.review import assessment_feedback
from openswe.review.approvals import ApprovalPolicy
from openswe.review.assessment_feedback import PublishedAssessment
from openswe.webhooks import common as webhook_common

pytestmark = pytest.mark.usefixtures("no_local_threads")


def _pr_payload(
    *,
    action: str,
    draft: bool,
    author: str = "alice",
    private: bool | None = None,
) -> dict[str, Any]:
    repository: dict[str, Any] = {"owner": {"login": "lc"}, "name": "repo", "id": 123}
    if private is not None:
        repository["private"] = private
    return {
        "action": action,
        "repository": repository,
        "pull_request": {
            "number": 7,
            "html_url": "https://github.com/lc/repo/pull/7",
            "title": "T",
            "draft": draft,
            "user": {"login": author},
            "head": {"sha": "headsha", "ref": "feat-x"},
            "base": {"sha": "basesha", "ref": "main"},
        },
        "sender": {"login": author, "id": 1},
    }


def _patch_dispatch_deps(monkeypatch: pytest.MonkeyPatch, fake_client: MagicMock) -> AsyncMock:
    monkeypatch.setattr(github_webhooks.index, "get", AsyncMock(return_value=None))
    monkeypatch.setattr(
        webhook_common,
        "get_github_app_installation_token_with_expiry",
        AsyncMock(return_value=("token", None)),
    )
    monkeypatch.setattr(
        webhook_common, "ensure_thread_exists_for_metadata", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(webhook_common, "cache_github_token_for_thread", MagicMock())
    set_metadata = AsyncMock()
    monkeypatch.setattr(webhook_common, "set_reviewer_thread_metadata", set_metadata)
    monkeypatch.setattr(webhook_common, "get_client", lambda url: fake_client)
    return set_metadata


@pytest.mark.asyncio
async def test_pr_ready_public_repo_uses_scoped_reviewer_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(github_webhooks.index, "get", AsyncMock(return_value=None))
    fake_client = MagicMock()
    fake_client.runs.create = AsyncMock()
    get_token = AsyncMock(return_value=("scoped-token", "expires"))
    monkeypatch.setattr(webhook_common, "get_github_app_installation_token_with_expiry", get_token)
    monkeypatch.setattr(
        webhook_common, "ensure_thread_exists_for_metadata", AsyncMock(return_value=True)
    )
    cache_token = MagicMock()
    monkeypatch.setattr(webhook_common, "cache_github_token_for_thread", cache_token)
    monkeypatch.setattr(webhook_common, "set_reviewer_thread_metadata", AsyncMock())
    monkeypatch.setattr(webhook_common, "get_client", lambda url: fake_client)
    monkeypatch.setattr(webhook_common, "get_profile", AsyncMock(return_value=None))
    monkeypatch.setattr(webhook_common, "get_settings", AsyncMock(return_value={}))

    await github_webhooks.process_github_pr_ready(
        _pr_payload(action="opened", draft=False, private=False)
    )

    get_token.assert_awaited_once_with(repository_ids=[123])
    assert fake_client.runs.create.await_args is not None
    _, kwargs = fake_client.runs.create.await_args
    assert kwargs["config"]["configurable"]["repo_private"] is False


@pytest.mark.asyncio
async def test_pr_ready_for_review_skips_when_head_already_reviewed(
    monkeypatch: pytest.MonkeyPatch, registry_db: None
) -> None:
    fake_client = MagicMock()
    fake_client.runs.create = AsyncMock()
    set_metadata = AsyncMock()
    get_token = AsyncMock(return_value=("token", None))
    monkeypatch.setattr(webhook_common, "get_github_app_installation_token_with_expiry", get_token)
    monkeypatch.setattr(webhook_common, "set_reviewer_thread_metadata", set_metadata)
    monkeypatch.setattr(
        webhook_common,
        "get_thread_metadata_safe",
        AsyncMock(
            return_value={
                "kind": "reviewer",
                "watch": False,
                "last_reviewed_sha": "headsha",
            }
        ),
    )
    monkeypatch.setattr(webhook_common, "get_client", lambda url: fake_client)
    monkeypatch.setattr(webhook_common, "get_profile", AsyncMock(return_value=None))
    monkeypatch.setattr(webhook_common, "get_settings", AsyncMock(return_value={}))

    await github_webhooks.process_github_pr_ready(
        _pr_payload(action="ready_for_review", draft=False)
    )

    fake_client.runs.create.assert_not_called()
    get_token.assert_not_awaited()
    set_metadata.assert_awaited_once()
    assert set_metadata.await_args is not None
    assert set_metadata.await_args.kwargs["watch"] is True


@pytest.mark.asyncio
async def test_pr_ready_for_review_submits_approval_withheld_on_draft(
    monkeypatch: pytest.MonkeyPatch, registry_db: None
) -> None:
    head = "a" * 40
    policy = ApprovalPolicy(rules=[ScopedRule(path="dead.md", body="Dead code.")])
    await PublishedAssessment(
        review_id=10,
        owner="lc",
        repo="repo",
        pr_number=7,
        head_sha=head,
        risk_score=1,
        decision="would_approve",
        explanation="Dead code removal.",
        policy_sha256=PublishedAssessment.policy_digest(policy.render()),
        skills_unavailable=True,
    ).save()
    fake_client = MagicMock()
    fake_client.runs.create = AsyncMock()
    _patch_dispatch_deps(monkeypatch, fake_client)
    monkeypatch.setattr(
        webhook_common,
        "get_thread_metadata_safe",
        AsyncMock(return_value={"kind": "reviewer", "last_reviewed_sha": head}),
    )
    monkeypatch.setattr(assessment_feedback, "approval_mode_for", AsyncMock(return_value="approve"))
    current_policy = AsyncMock(return_value=policy)
    monkeypatch.setattr(assessment_feedback.ApprovalPolicy, "fetch", current_policy)
    findings = AsyncMock(return_value=[])
    monkeypatch.setattr(assessment_feedback, "list_findings", findings)
    approvals: list[dict[str, Any]] = []
    changed_path = "open-swe/openswe/resources/default_prompt.md"
    base = "b" * 40

    def github(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/graphql":
            return httpx2.Response(
                200,
                json={
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "baseRefOid": base,
                                "headRefOid": head,
                                "reviews": {"nodes": [], "pageInfo": {"hasNextPage": False}},
                            }
                        }
                    }
                },
            )
        if request.method == "POST" and request.url.path.endswith("/pulls/7/reviews"):
            approvals.append(json.loads(request.content))
            return httpx2.Response(200, json={"id": 11})
        if request.method == "GET" and request.url.path.endswith("/pulls/7/files"):
            return httpx2.Response(200, json=[{"filename": changed_path, "status": "modified"}])
        if request.method == "GET" and request.url.path.endswith("/pulls/7"):
            return httpx2.Response(
                200,
                json={
                    "number": 7,
                    "state": "open",
                    "draft": False,
                    "head": {"sha": head},
                    "base": {"sha": base},
                },
            )
        return httpx2.Response(404, json={})

    @asynccontextmanager
    async def client(*, token: str, **_kwargs: object) -> AsyncGenerator[httpx2.AsyncClient]:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as http:
            yield http

    monkeypatch.setattr(github_http, "github_client", client)

    @asynccontextmanager
    async def as_app(*_args: object, **_kwargs: object) -> AsyncGenerator[GitHubClient]:
        async with GitHubClient.connect(token="app-token") as github:
            yield github

    monkeypatch.setattr(assessment_feedback.GitHubClient, "as_app", as_app)
    payload = _pr_payload(action="ready_for_review", draft=False)
    payload["pull_request"]["head"]["sha"] = head

    mode = AsyncMock(return_value="dry_run")
    monkeypatch.setattr(assessment_feedback, "approval_mode_for", mode)
    await github_webhooks.process_github_pr_ready(payload)
    fake_client.runs.create.assert_not_called()
    mode.return_value = "approve"

    await github_webhooks.process_github_pr_ready(payload)
    assert approvals == []
    assert fake_client.runs.create.await_count == 1
    fake_client.runs.create.reset_mock()
    changed_path = "docs/guide.md"

    findings.return_value = [{"id": "f1", "status": "open"}]
    await github_webhooks.process_github_pr_ready(payload)
    current_policy.return_value = ApprovalPolicy(
        rules=[ScopedRule(path="docs.md", body="Docs only.")]
    )
    findings.return_value = []
    await github_webhooks.process_github_pr_ready(payload)
    assert approvals == []
    assert fake_client.runs.create.await_count == 2
    for call in fake_client.runs.create.await_args_list:
        assert not call.kwargs["config"]["configurable"].get("re_review")

    fake_client.runs.create.reset_mock()
    current_policy.return_value = policy
    await github_webhooks.process_github_pr_ready(payload)
    await github_webhooks.process_github_pr_ready(payload)

    fake_client.runs.create.assert_not_called()
    assert len(approvals) == 1
    assert approvals[0]["event"] == "APPROVE"
    assert approvals[0]["commit_id"] == head
    assert "> [!WARNING]" in approvals[0]["body"]
    latest = await PublishedAssessment.latest("lc", "repo", 7)
    assert latest is not None and latest.review_id == 11 and latest.approved


@pytest.mark.asyncio
async def test_pr_ready_for_review_uses_re_review_after_previous_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_client = MagicMock()
    fake_client.runs.create = AsyncMock()
    set_metadata = _patch_dispatch_deps(monkeypatch, fake_client)
    monkeypatch.setattr(
        webhook_common,
        "get_thread_metadata_safe",
        AsyncMock(
            return_value={
                "kind": "reviewer",
                "watch": False,
                "last_reviewed_sha": "oldsha",
            }
        ),
    )
    monkeypatch.setattr(webhook_common, "get_profile", AsyncMock(return_value=None))
    monkeypatch.setattr(webhook_common, "get_settings", AsyncMock(return_value={}))

    await github_webhooks.process_github_pr_ready(
        _pr_payload(action="ready_for_review", draft=False)
    )

    fake_client.runs.create.assert_awaited_once()
    assert fake_client.runs.create.await_args is not None
    _, kwargs = fake_client.runs.create.await_args
    configurable = kwargs["config"]["configurable"]
    assert configurable["re_review"] is True
    assert configurable["last_reviewed_sha"] == "oldsha"
    assert configurable["head_sha"] == "headsha"
    assert any(
        "marked ready for review" in message["content"] for message in kwargs["input"]["messages"]
    )
    head_sha_writes = [
        c.kwargs.get("head_sha")
        for c in set_metadata.await_args_list
        if c.kwargs.get("head_sha") is not None
    ]
    assert "headsha" in head_sha_writes


@pytest.mark.asyncio
async def test_pr_ready_draft_user_override_off_wins_over_team_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_client = MagicMock()
    fake_client.runs.create = AsyncMock()
    _patch_dispatch_deps(monkeypatch, fake_client)
    monkeypatch.setattr(
        webhook_common,
        "get_profile",
        AsyncMock(return_value={"login": "alice", "review_draft_prs": False}),
    )
    monkeypatch.setattr(
        webhook_common, "get_settings", AsyncMock(return_value={"review_draft_prs": True})
    )

    await github_webhooks.process_github_pr_ready(_pr_payload(action="opened", draft=True))

    fake_client.runs.create.assert_not_called()


@pytest.mark.asyncio
async def test_pr_ready_draft_user_override_on_wins_over_team_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_client = MagicMock()
    fake_client.runs.create = AsyncMock()
    _patch_dispatch_deps(monkeypatch, fake_client)
    monkeypatch.setattr(
        webhook_common,
        "get_profile",
        AsyncMock(return_value={"login": "alice", "review_draft_prs": True}),
    )
    monkeypatch.setattr(
        webhook_common,
        "get_settings",
        AsyncMock(return_value={"review_draft_prs": False}),
    )

    await github_webhooks.process_github_pr_ready(_pr_payload(action="opened", draft=True))

    fake_client.runs.create.assert_awaited_once()


def _converted_to_draft_payload(author: str = "alice") -> dict[str, Any]:
    return {
        "action": "converted_to_draft",
        "repository": {"owner": {"login": "lc"}, "name": "repo"},
        "pull_request": {
            "number": 7,
            "head": {"ref": "feat-x"},
            "user": {"login": author},
        },
    }


@pytest.mark.asyncio
async def test_converted_to_draft_disables_watch_when_drafts_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[Any] = []

    async def fake_set(thread_id: str, **kwargs: Any) -> None:
        captured.append((thread_id, kwargs))

    with (
        patch(
            "openswe.webhooks.common.get_thread_metadata_safe",
            new_callable=AsyncMock,
            return_value={"kind": "reviewer", "watch": True},
        ),
        patch(
            "openswe.webhooks.common.get_profile",
            new_callable=AsyncMock,
            return_value={"login": "alice", "review_draft_prs": False},
        ),
        patch(
            "openswe.webhooks.common.get_settings",
            new_callable=AsyncMock,
            return_value={"review_draft_prs": False},
        ),
        patch("openswe.webhooks.common.set_reviewer_thread_metadata", side_effect=fake_set),
    ):
        await github_webhooks.process_github_pr_close(_converted_to_draft_payload())
    assert captured and captured[0][1]["watch"] is False


@pytest.mark.asyncio
async def test_pr_ready_draft_reads_the_global_default(
    monkeypatch: pytest.MonkeyPatch, registry_db: None
) -> None:
    fake_client = MagicMock()
    fake_client.runs.create = AsyncMock()
    _patch_dispatch_deps(monkeypatch, fake_client)
    monkeypatch.setattr(webhook_common, "get_profile", AsyncMock(return_value=None))
    await upsert_instance_settings(SettingsUpdate(review_draft_prs=True))

    await github_webhooks.process_github_pr_ready(_pr_payload(action="opened", draft=True))

    fake_client.runs.create.assert_awaited_once()


@pytest.mark.parametrize("draft", [False, True])
@pytest.mark.parametrize("inline", [False, True])
@pytest.mark.parametrize("action", ["opened", "synchronize"])
@pytest.mark.parametrize("implementation_busy", [False, True])
@pytest.mark.parametrize("registered", [False, True])
async def test_walkthrough_generation_includes_drafts_without_starting_an_assessment(
    monkeypatch: pytest.MonkeyPatch,
    draft: bool,
    inline: bool,
    action: str,
    implementation_busy: bool,
    registered: bool,
) -> None:
    from openswe.dashboard import settings_cache
    from openswe.review_scout.launch import ReviewScoutTarget

    payload = _pr_payload(action=action, draft=draft)
    payload["repository"]["full_name"] = "lc/repo"
    payload["pull_request"]["body"] = "Made by [Open SWE](https://example.com)"
    monkeypatch.setattr(
        settings_cache,
        "cached_settings",
        AsyncMock(return_value={"implementation_walkthrough_enabled": inline}),
    )
    monkeypatch.setattr(
        github_webhooks.PullRequest,
        "get",
        AsyncMock(return_value=MagicMock(thread_ids=["implementation"]) if registered else None),
    )
    monkeypatch.setattr(
        github_webhooks.THREADS,
        "get",
        AsyncMock(return_value=MagicMock(status="busy" if implementation_busy else "idle")),
    )
    monkeypatch.setattr(
        github_webhooks.index.ThreadSearch,
        "run",
        AsyncMock(return_value=[MagicMock()] if implementation_busy else []),
    )
    monkeypatch.setattr(ReviewScoutTarget, "walkthrough", AsyncMock(return_value=None))
    start = AsyncMock(return_value="run")
    monkeypatch.setattr(ReviewScoutTarget, "start", start)
    assessment = AsyncMock()
    monkeypatch.setattr(github_webhooks, "_dispatch_first_review_from_pr_payload", assessment)

    await github_webhooks.process_github_pr_walkthrough(payload)

    assert start.await_count == (0 if inline and implementation_busy else 1)
    assessment.assert_not_awaited()
