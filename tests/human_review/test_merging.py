from contextlib import nullcontext
from unittest.mock import Mock

import httpx2
import pytest

from openswe.github.http import GitHubClient
from openswe.github.pull_requests import PullRequest
from openswe.human_review.merging import merge_pull_request
from openswe.human_review.requests import HumanReviewRequest


async def test_unconfirmed_background_merge_returns_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def github(request: httpx2.Request) -> httpx2.Response:
        match request.url.path:
            case "/repos/acme/app/pulls/2/merge":
                return httpx2.Response(
                    405,
                    json={
                        "message": "Merging stacked PRs via this endpoint is not supported. "
                        "Use the asynchronous merge endpoint instead."
                    },
                )
            case "/repos/acme/app/pulls/2":
                return httpx2.Response(200, json={"stack": {"number": 9}})
            case "/repos/acme/app/stacks/9":
                return httpx2.Response(
                    200, json={"pull_requests": [{"number": 2, "state": "open"}]}
                )
            case "/repos/acme/app/pulls/2/merge-async":
                return httpx2.Response(202, json={"status": "pending", "details": {}})
            case _:
                pytest.fail(f"Unexpected request: {request.url.path}")

    pr = PullRequest(owner="acme", repo="app", number=2)
    review = HumanReviewRequest(pull_request_id=pr.id, head_sha="a" * 40, kind="standard")
    review.pull_request = pr
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as http:
        client = GitHubClient(http)
        monkeypatch.setattr(GitHubClient, "as_app", Mock(return_value=nullcontext(client)))
        pull = client.repo(pr.owner, pr.repo).pull_request(pr.number)
        result = await merge_pull_request(review, review.head_sha, ["merge"], pull)

    assert result.status == "error"
    assert "Check it on GitHub before retrying" in result.message
