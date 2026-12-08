from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import httpx2
import pytest
from sqlalchemy import update

from openswe.database import postgres
from openswe.github import http as github_http
from openswe.github.http import GitHubClient
from openswe.github.pull_request_status import PullRequestClient
from openswe.github.pull_requests import PullRequest
from openswe.human_review import closed_sweep
from openswe.human_review.requests import HumanReviewRequest
from openswe.jobs.queue import Job


async def _open_request(number: int, *, age: timedelta, kind: str = "posted") -> PullRequest:
    pr = await PullRequest(owner="lc", repo="repo", number=number).save()
    request = await HumanReviewRequest(pull_request_id=pr.id, head_sha="abc", kind=kind).save()
    async with postgres.session() as session:
        await session.execute(
            update(HumanReviewRequest)
            .where(HumanReviewRequest.id == request.id)
            .values(created_at=datetime.now(UTC) - age)
        )
    return pr


def _graphql(nodes: dict[int, dict[str, Any] | None]) -> AsyncMock:
    return AsyncMock(
        return_value={"repository": {f"pr{number}": node for number, node in nodes.items()}}
    )


async def test_requests_of_merged_or_closed_prs_close_and_open_ones_stay(
    registry_db: None, github_app: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    merged = await _open_request(7, age=timedelta(days=30))
    closed = await _open_request(8, age=timedelta(days=2), kind="standard")
    await _open_request(9, age=timedelta(days=2))
    await _open_request(10, age=timedelta(days=2))
    await _open_request(11, age=timedelta(hours=1))
    graphql = _graphql(
        {
            7: {"state": "MERGED", "merged": True, "isDraft": False},
            8: {"state": "CLOSED", "merged": False, "isDraft": False},
            9: {"state": "OPEN", "merged": False, "isDraft": True},
            10: None,
        }
    )
    monkeypatch.setattr(GitHubClient, "graphql", graphql)

    async def pull(client: PullRequestClient) -> dict[str, object]:
        assert client.number in (7, 8)
        return {"state": "closed", "merged": client.number == 7}

    monkeypatch.setattr(PullRequestClient, "pull", pull)
    await closed_sweep.sweep(Job.__new__(Job))

    for number in (7, 8):
        assert await HumanReviewRequest.active_for("lc", "repo", number) is None
    for number in (9, 10, 11):
        assert await HumanReviewRequest.active_for("lc", "repo", number) is not None
    query = graphql.await_args.args[0]
    assert all(f"pr{number}:" in query for number in (7, 8, 9, 10))
    # A request younger than a day is left to its webhooks.
    assert "pr11:" not in query
    assert (await PullRequest.get("lc", "repo", merged.number)).state == "merged"
    assert (await PullRequest.get("lc", "repo", closed.number)).state == "closed"
    assert (await PullRequest.get("lc", "repo", 9)).state == "open"


@pytest.mark.parametrize(
    "failure",
    [httpx2.ConnectError("down"), ValueError("GitHub answered GraphQL without data")],
)
async def test_an_unreadable_repository_closes_nothing(
    registry_db: None,
    github_app: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
) -> None:
    await _open_request(7, age=timedelta(days=30))
    monkeypatch.setattr(GitHubClient, "graphql", AsyncMock(side_effect=failure))
    close = AsyncMock()
    monkeypatch.setattr(closed_sweep, "close_for_pull_request", close)

    await closed_sweep.sweep(Job.__new__(Job))

    close.assert_not_awaited()
    assert (await PullRequest.get("lc", "repo", 7)).state == "open"


async def test_a_repository_without_an_installation_is_skipped(
    registry_db: None, github_app: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _open_request(7, age=timedelta(days=30))
    github_app.return_value = None
    graphql = AsyncMock()
    monkeypatch.setattr(GitHubClient, "graphql", graphql)
    close = AsyncMock()
    monkeypatch.setattr(closed_sweep, "close_for_pull_request", close)

    await closed_sweep.sweep(Job.__new__(Job))

    graphql.assert_not_awaited()
    close.assert_not_awaited()


async def test_prs_are_read_in_batches(
    registry_db: None, github_app: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github_http, "_PULLS_PER_QUERY", 2)
    for number in (7, 8, 9):
        await _open_request(number, age=timedelta(days=2))
    graphql = _graphql({})
    monkeypatch.setattr(GitHubClient, "graphql", graphql)

    await closed_sweep.sweep(Job.__new__(Job))

    assert graphql.await_count == 2


@pytest.mark.parametrize("reopened", [False, True])
async def test_a_concurrent_pr_write_keeps_the_request_eligible_for_retry(
    registry_db: None, github_app: AsyncMock, monkeypatch: pytest.MonkeyPatch, reopened: bool
) -> None:
    pr = await _open_request(7, age=timedelta(days=2))
    monkeypatch.setattr(
        GitHubClient, "graphql", _graphql({7: {"state": "CLOSED", "merged": False}})
    )

    async def read_during_write(client: PullRequestClient) -> dict[str, object]:
        if reopened:
            await PullRequest(owner=pr.owner, repo=pr.repo, number=pr.number, state="open").save()
        else:
            await pr.link_thread("uploaded-session")
        return {"state": "closed", "merged": False}

    monkeypatch.setattr(PullRequestClient, "pull", read_during_write)
    await closed_sweep.sweep(Job.__new__(Job))

    assert (await PullRequest.get("lc", "repo", 7)).state == "open"
    assert await HumanReviewRequest.active_for("lc", "repo", 7) is not None

    monkeypatch.setattr(
        PullRequestClient,
        "pull",
        AsyncMock(return_value={"state": "open" if reopened else "closed", "merged": False}),
    )
    await closed_sweep.sweep(Job.__new__(Job))

    assert (await PullRequest.get("lc", "repo", 7)).state == ("open" if reopened else "closed")
    assert (await HumanReviewRequest.active_for("lc", "repo", 7) is not None) == reopened
