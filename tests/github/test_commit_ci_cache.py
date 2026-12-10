"""A commit's CI read over REST is shared briefly by every poller and replica."""

from datetime import timedelta

import httpx2
import pytest

from openswe.github.http import GitHubClient, RepoClient

_SHA = "a" * 40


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


class _GitHub:
    """Answers check runs and statuses for one commit, counting each request."""

    def __init__(self) -> None:
        self.requests = 0
        self.conclusion = "success"

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests += 1
        if request.url.path.endswith("/check-runs"):
            run = {"id": 1, "name": "test", "status": "completed", "conclusion": self.conclusion}
            return httpx2.Response(200, json={"total_count": 1, "check_runs": [run]})
        status = {"context": "lint", "state": "success"}
        return httpx2.Response(200, json={"total_count": 1, "statuses": [status]})


def _repo(client: httpx2.AsyncClient, token: str = "ghs_installation") -> RepoClient:
    client.headers["Authorization"] = f"token {token}"
    return GitHubClient(client, installation_id=1).repo("acme", "app")


async def test_a_second_poller_reuses_the_first_ones_read(
    shared_cache: dict[str, object],
) -> None:
    github = _GitHub()
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as client:
        first = await _repo(client).commit_ci_over_rest(_SHA)
        read = github.requests
        github.conclusion = "failure"
        again = await _repo(client).commit_ci_over_rest(_SHA)

    assert github.requests == read
    assert again == first
    assert again.runs[0]["conclusion"] == "success"
    assert again.statuses == [{"context": "lint", "state": "success"}]


async def test_a_fresh_read_asks_github_and_refreshes_what_others_reuse(
    shared_cache: dict[str, object],
) -> None:
    github = _GitHub()
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as client:
        await _repo(client).commit_ci_over_rest(_SHA)
        github.conclusion = "failure"
        fresh = await _repo(client).commit_ci_over_rest(_SHA, fresh=True)
        read = github.requests
        reused = await _repo(client).commit_ci_over_rest(_SHA)

    assert fresh.runs[0]["conclusion"] == "failure"
    assert reused.runs[0]["conclusion"] == "failure"
    assert github.requests == read


async def test_another_commit_or_token_is_not_served_the_kept_read(
    shared_cache: dict[str, object],
) -> None:
    github = _GitHub()
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as client:
        await _repo(client).commit_ci_over_rest(_SHA)
        read = github.requests
        await _repo(client).commit_ci_over_rest("b" * 40)
        after_other_commit = github.requests
        await _repo(client, token="gho_someone").commit_ci_over_rest(_SHA)

    assert after_other_commit > read
    assert github.requests > after_other_commit


async def test_an_unreadable_cache_falls_back_to_github(monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_: object, **__: object) -> object:
        raise ConnectionError("cache down")

    monkeypatch.setattr("langgraph_api.cache.cache_get", broken)
    monkeypatch.setattr("langgraph_api.cache.cache_set", broken)
    github = _GitHub()
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as client:
        ci = await _repo(client).commit_ci_over_rest(_SHA)

    assert ci.runs[0]["conclusion"] == "success"
    assert github.requests == 2
