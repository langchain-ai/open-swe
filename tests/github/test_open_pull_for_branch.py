"""A branch's open pull request is found over GraphQL and read over REST only when there is one."""

import json

import httpx2
import pytest

from openswe.github.http import GITHUB_GRAPHQL, GitHubClient, RepoClient


class _GitHub:
    """Answers the branch query with ``ref`` and serves ``pulls/<n>``, recording requests."""

    def __init__(self, ref: object, *, graphql_status: int = 200) -> None:
        self.ref = ref
        self.graphql_status = graphql_status
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if str(request.url) == GITHUB_GRAPHQL:
            if self.graphql_status != 200:
                return httpx2.Response(self.graphql_status, json={"message": "unavailable"})
            return httpx2.Response(200, json={"data": {"repository": {"ref": self.ref}}})
        if request.url.path.endswith("/pulls"):
            return httpx2.Response(200, json=[{"number": 12}])
        number = int(request.url.path.rsplit("/", 1)[-1])
        return httpx2.Response(200, json={"number": number, "head": {"ref": "feature"}})

    @property
    def rest(self) -> list[str]:
        return [r.url.path for r in self.requests if str(r.url) != GITHUB_GRAPHQL]


def _repo(client: httpx2.AsyncClient) -> RepoClient:
    client.headers["Authorization"] = "token ghs_installation"
    return GitHubClient(client, installation_id=1).repo("acme", "app")


def _node(number: int, into: str = "acme/app", *, cross: bool = False) -> dict[str, object]:
    return {"number": number, "isCrossRepository": cross, "repository": {"nameWithOwner": into}}


def _with(*nodes: dict[str, object], more: bool = False) -> dict[str, object]:
    return {"associatedPullRequests": {"nodes": list(nodes), "pageInfo": {"hasNextPage": more}}}


async def test_a_branch_with_an_open_pull_request_reads_it() -> None:
    github = _GitHub(_with(_node(12)))
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as client:
        pull = await _repo(client).open_pull_for_branch("feature")

    assert pull is not None and pull["number"] == 12
    assert github.rest == ["/repos/acme/app/pulls/12"]
    variables = json.loads(github.requests[0].content)["variables"]
    assert variables == {"owner": "acme", "repo": "app", "ref": "refs/heads/feature"}


async def test_pull_requests_other_repositories_head_with_the_branch_are_not_its_own() -> None:
    # Forks open pull requests in themselves from this repository's branch; GitHub lists
    # them on the branch, but REST's ``head=<owner>:<branch>`` never found them.
    github = _GitHub(_with(_node(50, "someone/app", cross=True), _node(12)))
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as client:
        pull = await _repo(client).open_pull_for_branch("feature")
        github.ref = _with(_node(50, "someone/app", cross=True))
        only_forks = await _repo(client).open_pull_for_branch("feature")

    assert pull is not None and pull["number"] == 12
    assert only_forks is None


async def test_a_branch_heading_more_pull_requests_than_a_page_is_looked_up_over_rest() -> None:
    github = _GitHub(_with(_node(50, "someone/app", cross=True), more=True))
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as client:
        pull = await _repo(client).open_pull_for_branch("feature")

    assert pull is not None and pull["number"] == 12
    assert github.rest == ["/repos/acme/app/pulls", "/repos/acme/app/pulls/12"]


@pytest.mark.parametrize("ref", [_with(), None], ids=["no-open-pull", "branch-gone"])
async def test_a_branch_without_an_open_pull_request_spends_no_rest_call(ref: object) -> None:
    github = _GitHub(ref)
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as client:
        assert await _repo(client).open_pull_for_branch("feature") is None

    assert github.rest == []


async def test_a_failed_lookup_is_none_unless_strict() -> None:
    github = _GitHub(_with(_node(12)), graphql_status=502)
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as client:
        assert await _repo(client).open_pull_for_branch("feature") is None
        with pytest.raises(httpx2.HTTPStatusError):
            await _repo(client).open_pull_for_branch("feature", strict=True)


async def test_an_answer_without_a_list_is_a_failed_lookup() -> None:
    github = _GitHub({"associatedPullRequests": None})
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as client:
        with pytest.raises(ValueError, match="without a list"):
            await _repo(client).open_pull_for_branch("feature", strict=True)
