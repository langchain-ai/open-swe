"""PostgreSQL regressions for pull requests and their thread/review links."""

import asyncio
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid7

import pytest
from sqlalchemy import text

from openswe.database import postgres
from openswe.github import pull_request_dashboard_routes, pull_requests
from openswe.github.pull_requests import PullRequest, PullRequestEvent
from openswe.github.repositories import Repository
from openswe.webhooks import common
from tests.github_channel import deliver_github_event

pytestmark = pytest.mark.usefixtures("registry_db")


@pytest.fixture(autouse=True)
def _authorized_logins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLOWED_GITHUB_USERS", "Ada")
    monkeypatch.setenv("ALLOWED_GITHUB_ORGS", "")


def _pr() -> PullRequest:
    return PullRequest(owner="lc", repo="repo", number=7)


def _client_returning(*pages: list[dict[str, object]]) -> MagicMock:
    client = MagicMock()
    client.threads.search = AsyncMock(side_effect=[*pages, []])
    return client


async def test_linking_never_overwrites_what_save_wrote() -> None:
    await PullRequest(
        owner="lc",
        repo="repo",
        number=7,
        state="merged",
        title="Add widget",
        body="Widget description",
        author="ada",
    ).save()
    linked = await _pr().link_thread("fixer")
    reviewed = await _pr().link_review(reviewer_thread_id="rev", github_review_id=11)

    assert (linked.state, linked.title, linked.author, linked.body) == (
        "merged",
        "Add widget",
        "ada",
        "Widget description",
    )
    assert (reviewed.state, reviewed.title, reviewed.author, reviewed.body) == (
        "merged",
        "Add widget",
        "ada",
        "Widget description",
    )


async def test_save_from_a_later_event_updates_github_fields() -> None:
    await PullRequest(owner="lc", repo="repo", number=7, title="Add widget").save()
    saved = await PullRequest(
        owner="lc", repo="repo", number=7, state="merged", title="Add widget (final)"
    ).save()

    assert (saved.state, saved.title) == ("merged", "Add widget (final)")
    assert saved.created_at is not None and saved.updated_at is not None


async def test_opening_origin_fills_once_and_survives_later_saves() -> None:
    await PullRequest(owner="lc", repo="repo", number=7, title="From webhook").save()
    await PullRequest(
        owner="lc",
        repo="repo",
        number=7,
        opening_model_id="claude-opus-5-5",
        opening_effort="high",
        langsmith_run_id="run-1",
        slack_team_id="T1",
        slack_channel_id="C1",
        slack_thread_ts="1.0",
        slack_message_ts="1.5",
    ).save()
    await PullRequest(
        owner="lc",
        repo="repo",
        number=7,
        slack_channel_id="C2",
        opening_model_id="other",
        langsmith_run_id="run-2",
    ).save()
    saved = await PullRequest(owner="lc", repo="repo", number=7, state="merged").save()

    assert (
        saved.opening_model_id,
        saved.opening_effort,
        saved.langsmith_run_id,
        saved.slack_team_id,
        saved.slack_channel_id,
        saved.slack_thread_ts,
        saved.slack_message_ts,
    ) == ("claude-opus-5-5", "high", "run-1", "T1", "C1", "1.0", "1.5")


async def test_backfill_promotes_the_oldest_thread_and_skips_reviewer_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://github.com/lc/repo/pull/7"
    client = _client_returning(
        [
            {"thread_id": "newer", "metadata": {"pr_url": url}, "created_at": "2026-02-01"},
            {"thread_id": "reviewer", "metadata": {"kind": "reviewer"}, "created_at": "2026-01-01"},
            {"thread_id": "older", "metadata": {"pr_url": url}, "created_at": "2026-01-15"},
        ]
    )
    monkeypatch.setattr(pull_requests, "langgraph_client", lambda: client)

    threads = await (await PullRequest.load("lc", "repo", 7)).linked_threads()

    assert threads == ["older", "newer"]
    stored = await PullRequest.get("lc", "repo", 7)
    assert stored is not None
    assert stored.primary_thread_id == "older"


async def test_backfill_runs_once_and_later_reads_use_the_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://github.com/lc/repo/pull/7"
    client = _client_returning([{"thread_id": "t1", "metadata": {"pr_url": url}}])
    monkeypatch.setattr(pull_requests, "langgraph_client", lambda: client)

    await (await PullRequest.load("lc", "repo", 7)).linked_threads()
    search_calls = client.threads.search.await_count
    await (await PullRequest.load("lc", "repo", 7)).linked_threads()

    assert client.threads.search.await_count == search_calls


async def test_entity_rows_get_synthetic_uuid7_ids_that_survive_resaves() -> None:
    saved = await _pr().link_review(reviewer_thread_id="rev", github_review_id=11)
    resaved = await PullRequest(owner="lc", repo="repo", number=7, title="Retitled").save()
    repository = await Repository.get("lc/repo")

    assert repository is not None
    assert {repository.id.version, saved.id.version, saved.reviews[0].id.version} == {7}
    assert resaved.id == saved.id
    assert [review.id for review in resaved.reviews] == [saved.reviews[0].id]


async def test_ensure_reads_an_existing_pull_request_while_a_writer_holds_the_row() -> None:
    created = await _pr().ensure()
    linked = await _pr().link_thread("opener")
    async with postgres.session() as writer:
        await writer.execute(
            text("SELECT id FROM pull_request WHERE id = :id FOR UPDATE"), {"id": created.id}
        )
        async with asyncio.timeout(2):
            existing = await _pr().ensure()

    assert existing.id == created.id
    assert existing.updated_at == linked.updated_at
    assert existing.thread_ids == ["opener"]


async def test_blocked_pr_write_releases_repository_for_other_writers() -> None:
    created = await _pr().save(repository_private=False)
    async with asyncio.TaskGroup() as tasks, postgres.session() as blocker:
        await blocker.execute(
            text("SELECT id FROM pull_request WHERE id = :id FOR UPDATE"), {"id": created.id}
        )
        saving = tasks.create_task(_pr().save(repository_private=True))
        async with asyncio.timeout(2):
            while not await blocker.scalar(
                text(
                    "SELECT EXISTS (SELECT FROM pg_locks "
                    "WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
                )
            ):
                await asyncio.sleep(0.01)
            repository = await Repository.get("lc/repo")
            assert repository is not None and repository.private is True
            await PullRequest(owner="lc", repo="repo", number=8).save(repository_private=False)
            assert not saving.done()
    assert saving.result().id == created.id


async def test_review_queue_recency_tracks_approval_changes_and_new_requesters() -> None:
    first = await _pr().link_review(reviewer_thread_id="first")
    second = await PullRequest(owner="lc", repo="repo", number=8).link_review(
        reviewer_thread_id="second"
    )
    user_id = uuid7()

    async def most_recent() -> PullRequest:
        (row,) = await PullRequest.review_candidates(["lc/repo"], user_id, limit=1)
        return row

    assert (await most_recent()).id == second.id
    await PullRequest.record_auto_approval("lc", "repo", 7, "head")
    assert (await most_recent()).id == first.id

    async def record_check(note_id: int | None) -> None:
        await PullRequest.record_approval_check(
            "lc", "repo", 8, head_sha="head", verdict="success", note_id=note_id
        )

    await record_check(None)
    await PullRequest.record_auto_approval("lc", "repo", 7, "head")
    assert (await most_recent()).id == second.id

    await first.add_requesters({"ada": None})
    await record_check(None)
    assert (await most_recent()).id == first.id

    await record_check(42)
    await first.add_requesters({"Ada": None})
    assert (await most_recent()).id == second.id


async def test_relinking_a_review_updates_the_row_with_the_same_github_id() -> None:
    first = await _pr().link_review(reviewer_thread_id="rev", github_review_id=11, finding_count=3)
    saved = await _pr().link_review(reviewer_thread_id="rev", github_review_id=11, finding_count=1)

    assert [review.github_review_id for review in saved.reviews] == [11]
    assert saved.reviews[0].finding_count == 1
    assert saved.reviews[0].id == first.reviews[0].id
    assert saved.reviews[0].url == "https://github.com/lc/repo/pull/7#pullrequestreview-11"


async def test_completion_without_publication_is_idempotent_per_thread_and_head() -> None:
    await _pr().link_review(reviewer_thread_id="rev", github_review_id=11, head_sha="oldsha")
    for head_sha in ("newsha", "newsha", "nextsha"):
        await _pr().link_review(reviewer_thread_id="rev", head_sha=head_sha)
    await _pr().link_review(reviewer_thread_id="other", head_sha="newsha")

    stored = await PullRequest.get("lc", "repo", 7)
    assert stored is not None
    assert {
        (review.reviewer_thread_id, review.head_sha, review.github_review_id)
        for review in stored.reviews
    } == {
        ("rev", "oldsha", 11),
        ("rev", "newsha", None),
        ("rev", "nextsha", None),
        ("other", "newsha", None),
    }
    assert len(stored.reviews) == 4
    assert all(
        review.url == stored.url for review in stored.reviews if review.github_review_id is None
    )


async def test_backfill_still_runs_after_a_newer_thread_was_linked_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://github.com/lc/repo/pull/7"
    client = _client_returning([{"thread_id": "opener", "metadata": {"pr_url": url}}])
    monkeypatch.setattr(pull_requests, "langgraph_client", lambda: client)

    linked = await _pr().link_thread("commenter", source="github_pr_comment")
    threads = await linked.linked_threads()

    assert set(threads) == {"commenter", "opener"}
    stored = await PullRequest.get("lc", "repo", 7)
    assert stored is not None and stored.legacy_threads_discovered_at is not None


async def test_failed_legacy_scan_is_retried_on_the_next_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = MagicMock()
    client.threads.search = AsyncMock(side_effect=RuntimeError("langgraph down"))
    monkeypatch.setattr(pull_requests, "langgraph_client", lambda: client)

    assert await (await PullRequest.load("lc", "repo", 7)).linked_threads() == []
    searches = client.threads.search.await_count
    assert await (await PullRequest.load("lc", "repo", 7)).linked_threads() == []

    assert client.threads.search.await_count > searches


async def test_search_matches_ranked_titles_and_bodies_and_filters_before_pagination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await PullRequest(owner="lc", repo="private", number=1, title="Widgets").save()
    await PullRequest(owner="lc", repo="repo", number=2, title="Widgets").save()
    body_match = await PullRequest(
        owner="lc", repo="repo", number=3, title="Improve rendering", body="Renders widgets"
    ).save()
    monkeypatch.setattr(
        pull_request_dashboard_routes,
        "accessible_repo_full_names",
        AsyncMock(return_value={"lc/repo"}),
    )
    page = await pull_request_dashboard_routes.api_search_pull_requests(
        "widget", limit=1, offset=0, session={"sub": "ada"}
    )
    assert [row.number for row in page.pull_requests] == [2]
    assert page.has_more
    next_page = await pull_request_dashboard_routes.api_search_pull_requests(
        "widget", limit=1, offset=1, session={"sub": "ada"}
    )
    assert [row.number for row in next_page.pull_requests] == [3]
    assert not next_page.has_more
    await PullRequest(owner="lc", repo="repo", number=4, title="Widgtes").save()
    assert [
        row.number for row in await PullRequest.search("widget", repositories=["lc/repo"], offset=2)
    ] == []
    assert [
        row.number for row in await PullRequest.search("widgtes", repositories=["lc/repo"])
    ] == [4]

    body_match.body = ""
    await body_match.save()
    assert [row.number for row in await PullRequest.search("widget", repositories=["LC/REPO"])] == [
        2
    ]
    assert [
        row.number for row in await PullRequest.search("widgtes", repositories=["lc/repo"])
    ] == [4]
    assert await PullRequest.search("widget", repositories=[]) == []
    assert await PullRequest.search("   ", repositories=["lc/repo"]) == []


@pytest.mark.parametrize("action", ["opened", "edited"])
async def test_webhooks_sync_descriptions_without_auto_review(
    action: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await PullRequest(owner="lc", repo="repo", number=7, body="Old description").save()
    monkeypatch.setattr(common, "get_client", lambda **kwargs: _client_returning())
    monkeypatch.setattr(common, "is_repo_auto_review_enabled", AsyncMock(return_value=False))
    monkeypatch.setattr(common, "update_agent_pr_usage_from_webhook", AsyncMock())
    payload = {
        "action": action,
        "repository": {"owner": {"login": "lc"}, "name": "repo", "full_name": "lc/repo"},
        "pull_request": {"number": 7, "title": "Retitled widgets", "body": "New description"},
    }
    delivered = await deliver_github_event(monkeypatch, "pull_request", payload)
    assert "track_pull_request_state" in delivered.work
    saved = await PullRequest.get("lc", "repo", 7)
    assert saved is not None and (saved.title, saved.body) == (
        "Retitled widgets",
        "New description",
    )
    event = PullRequestEvent.model_validate(
        {**payload, "pull_request": {"number": 7, "title": "Retitled widgets", "body": None}}
    )
    cleared = event.to_pull_request()
    assert cleared is not None
    assert (await cleared.save()).body == ""
