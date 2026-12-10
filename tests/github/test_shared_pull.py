"""Viewers loading a pull request at about the same time share one read of it."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx2
import pytest

from openswe.github.http import GitHubClient
from openswe.github.pull_request_status import PullRequestClient
from openswe.github.shared_pull import SharedPullRequest
from openswe.ui_invalidations.topics import Topic

_NOW = datetime(2026, 12, 10, 20, 0, tzinfo=UTC)


@pytest.fixture
def shared_cache(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """The platform's cross-replica cache, as a dict."""
    store: dict[str, object] = {}

    async def get(key: str) -> object:
        return store.get(key)

    async def put(key: str, value: object, ttl: timedelta | None = None) -> None:
        store[key] = value

    monkeypatch.setattr("langgraph_api.cache.cache_get", get)
    monkeypatch.setattr("langgraph_api.cache.cache_set", put)
    return store


@pytest.fixture
def last_changed(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """``Topic.last_changed``: the pull request never changed, and it is ``_NOW``."""
    mock = AsyncMock(return_value=(None, _NOW))
    monkeypatch.setattr(Topic, "last_changed", mock)
    return mock


class _GitHub:
    """Answers one pull request, counting reads."""

    def __init__(self) -> None:
        self.reads = 0
        self.title = "first"
        self.status = 200

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.reads += 1
        if self.status != 200:
            return httpx2.Response(self.status, json={"message": "unavailable"})
        rendered = "full+json" in request.headers.get("Accept", "")
        pr = {"number": 7, "title": self.title, "body_html": "<p>x</p>" if rendered else None}
        return httpx2.Response(200, json=pr)


def _pull(client: httpx2.AsyncClient, token: str = "ghs_installation") -> PullRequestClient:
    client.headers["Authorization"] = f"token {token}"
    return GitHubClient(client, installation_id=1).repo("acme", "app").pull_request(7)


@pytest.mark.usefixtures("shared_cache", "last_changed")
async def test_a_load_soon_after_another_reuses_its_read() -> None:
    github = _GitHub()
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as client:
        first = await SharedPullRequest.read(_pull(client))
        github.title = "edited"
        again = await SharedPullRequest.read(_pull(client))

    assert github.reads == 1
    assert again == first


@pytest.mark.usefixtures("shared_cache")
async def test_a_change_github_reported_after_the_read_is_read_again(
    last_changed: AsyncMock,
) -> None:
    github = _GitHub()
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as client:
        await SharedPullRequest.read(_pull(client))
        github.title = "edited"
        last_changed.return_value = (_NOW + timedelta(seconds=1), _NOW + timedelta(seconds=2))
        again = await SharedPullRequest.read(_pull(client))

    assert github.reads == 2
    assert again["title"] == "edited"


@pytest.mark.usefixtures("shared_cache", "last_changed")
async def test_reads_are_kept_apart_by_body_rendering_and_credential() -> None:
    github = _GitHub()
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as client:
        plain = await SharedPullRequest.read(_pull(client))
        rendered = await SharedPullRequest.read(_pull(client), rendered_body=True)
        await SharedPullRequest.read(_pull(client, token="gho_someone"))

    assert plain["body_html"] is None
    assert rendered["body_html"] == "<p>x</p>"
    assert github.reads == 3


@pytest.mark.usefixtures("shared_cache", "last_changed")
async def test_a_failed_read_is_not_shared() -> None:
    github = _GitHub()
    github.status = 404
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as client:
        with pytest.raises(httpx2.HTTPStatusError):
            await SharedPullRequest.read(_pull(client))
        github.status = 200
        pr = await SharedPullRequest.read(_pull(client))

    assert pr["title"] == "first"
    assert github.reads == 2


async def test_an_unreachable_cache_reads_github(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Topic, "last_changed", AsyncMock(side_effect=ConnectionError("db down")))
    github = _GitHub()
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as client:
        pr = await SharedPullRequest.read(_pull(client))

    assert pr["title"] == "first"
    assert github.reads == 1
