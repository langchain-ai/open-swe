import importlib
from unittest.mock import AsyncMock

import httpx2
import pytest

from openswe import baby_sit
from openswe.baby_sit import BabySitWatch
from openswe.github.http import GitHubError
from openswe.github.pull_request_status import PullRequestClient

manage_tool = importlib.import_module("openswe.tools.manage_baby_sit")


async def test_start_reports_retryable_github_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        manage_tool, "get_config", lambda: {"configurable": {"thread_id": "thread-1"}}
    )
    monkeypatch.setattr(
        manage_tool, "resolve_github_token", AsyncMock(return_value=("token", None))
    )
    response = httpx2.Response(
        503,
        text="Service unavailable",
        request=httpx2.Request("GET", "https://api.github.com/repos/acme/repo/pulls/7"),
    )
    monkeypatch.setattr(PullRequestClient, "pull", AsyncMock(side_effect=GitHubError(response)))

    result = await manage_tool.manage_baby_sit("https://github.com/acme/repo/pull/7")

    assert result["success"] is False
    assert result["retryable"] is True
    assert "temporarily unavailable" in result["error"]


async def test_manage_baby_sit_starts_cross_repo_watch_from_github_issue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configurable = {
        "thread_id": "thread-1",
        "source": "github",
        "github_login": "octocat",
        "repo": {"owner": "acme", "name": "default"},
        "github_issue": {"number": 12, "url": "https://github.com/acme/default/issues/12"},
    }
    monkeypatch.setattr(manage_tool, "get_config", lambda: {"configurable": configurable})
    monkeypatch.setattr(
        manage_tool, "resolve_github_token", AsyncMock(return_value=("token", None))
    )
    installation = AsyncMock(side_effect=[42, 84])
    monkeypatch.setattr(
        manage_tool,
        "get_github_app_installation_id_for_repo",
        installation,
    )
    monkeypatch.setattr(
        PullRequestClient,
        "pull",
        AsyncMock(return_value={"state": "open", "head": {"sha": "head-1", "ref": "feature"}}),
    )
    start = AsyncMock(
        return_value=BabySitWatch(
            key="acme/repo#7",
            pr_url="https://github.com/acme/repo/pull/7",
            head_sha="head-1",
        )
    )
    monkeypatch.setattr(manage_tool, "start_watch", start)

    result = await manage_tool.manage_baby_sit("https://github.com/acme/repo/pull/7")

    assert result["success"] is True
    assert result["poll_schedule"] == (
        "every 30 minutes while CI is pending or failing, hourly once green"
    )
    assert result["stops_after"] == "3 days without a push"
    assert start.await_args is not None
    assert start.await_args.kwargs["thread_id"] == "thread-1"
    assert start.await_args.kwargs["installation_id"] == 42
    assert start.await_args.kwargs["pr_ref"].owner == "acme"
    assert start.await_args.kwargs["pr_ref"].repo == "repo"
    assert start.await_args.kwargs["run_config"]["source_repo"] == {
        "owner": "acme",
        "name": "default",
    }
    assert start.await_args.kwargs["run_config"]["source_installation_id"] == 84
    assert start.await_args.kwargs["head_sha"] == "head-1"
    assert start.await_args.kwargs["head_ref"] == "feature"
    assert start.await_args.kwargs["source_context"].dump() == {
        "github_issue": {
            "number": 12,
            "url": "https://github.com/acme/default/issues/12",
        }
    }
    assert installation.await_args_list[0].args == ("acme", "repo")
    assert installation.await_args_list[1].args == ("acme", "default")


async def test_a_watch_started_from_another_repos_pull_request_answers_on_that_pull_request(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    configurable = {
        "thread_id": "thread-1",
        "source": "github",
        "repo": {"owner": "site", "name": "web"},
        "pr_number": 17,
    }
    monkeypatch.setattr(manage_tool, "get_config", lambda: {"configurable": configurable})
    monkeypatch.setattr(
        manage_tool, "resolve_github_token", AsyncMock(return_value=("token", None))
    )
    installations = {("tools", "bot"): 42, ("site", "web"): 84}
    monkeypatch.setattr(
        manage_tool,
        "get_github_app_installation_id_for_repo",
        AsyncMock(side_effect=lambda owner, repo: installations[(owner, repo)]),
    )
    monkeypatch.setattr(
        PullRequestClient,
        "pull",
        AsyncMock(return_value={"state": "open", "head": {"sha": "head-1", "ref": "feature"}}),
    )
    monkeypatch.setattr(baby_sit, "_ensure_watch_job", AsyncMock(return_value="job-1"))
    token = AsyncMock(return_value="installation-token")
    monkeypatch.setattr(baby_sit, "get_github_app_installation_token", token)
    comment = AsyncMock(return_value=True)
    monkeypatch.setattr(baby_sit, "post_github_comment", comment)

    result = await manage_tool.manage_baby_sit("https://github.com/tools/bot/pull/42")
    assert result["success"] is True
    watch = await baby_sit.WATCHES.get("tools/bot#42")
    assert watch is not None

    assert await baby_sit._notify_watch(watch, "CI is green")

    token.assert_awaited_once_with(installation_id=84)
    comment.assert_awaited_once_with(
        {"owner": "site", "name": "web"}, 17, "CI is green", token="installation-token"
    )
