"""Publishing a review lists the pull request's reviews again only when Robin may have a change request."""

from collections.abc import AsyncGenerator, Iterator
from contextlib import ExitStack, asynccontextmanager
from unittest.mock import AsyncMock, Mock, patch

import httpx2
import pytest

from openswe.dashboard.settings import Settings
from openswe.github.http import GitHubClient, RepoClient
from openswe.review.approval_withdrawal import ApprovalWithdrawal

_ROBIN_CHANGE_REQUEST = 3
# What REST lists: Robin's standing change request among reviews that are not its to dismiss.
_REST_REVIEWS = [
    {"id": 1, "user": {"id": 1, "login": "alice"}, "state": "CHANGES_REQUESTED"},
    {"id": 2, "user": {"id": 2, "login": "robin-agent[bot]"}, "state": "DISMISSED"},
    {
        "id": _ROBIN_CHANGE_REQUEST,
        "user": {"id": 2, "login": "robin-agent[bot]"},
        "state": "CHANGES_REQUESTED",
    },
    {"id": 4, "user": {"id": 2, "login": "robin-agent[bot]"}, "state": "COMMENTED"},
]
_LIST = "GET /repos/o/r/pulls/7/reviews"
_DISMISS = f"PUT /repos/o/r/pulls/7/reviews/{_ROBIN_CHANGE_REQUEST}/dismissals"


def _graphql(change_requests: object) -> dict[str, object]:
    pull: dict[str, object] = {
        "headRefOid": "a" * 40,
        "baseRefOid": "b" * 40,
        "reviews": {"pageInfo": {"hasNextPage": False}, "nodes": []},
    }
    if change_requests is not None:
        pull["changeRequests"] = change_requests
    return {"data": {"repository": {"pullRequest": pull}}}


def _change_requests(*logins: str | None, more: bool = False) -> dict[str, object]:
    """GraphQL's change requests, which name an app author by its slug and a deleted one not at all."""
    return {
        "pageInfo": {"hasNextPage": more},
        "nodes": [{"author": {"login": login} if login else None} for login in logins],
    }


@pytest.fixture(autouse=True)
def _isolate_publish_review() -> Iterator[None]:
    module = "openswe.tools.publish_review"
    stubs: dict[str, object] = {
        "get_settings": AsyncMock(return_value=Settings({})),
        "get_thread_id_from_runtime": Mock(return_value="tid"),
        "PullRequest.link_review": AsyncMock(),
        "fetch_pr_review_threads": AsyncMock(return_value=[]),
        "replace_findings": AsyncMock(),
        "list_findings_async": AsyncMock(return_value=[]),
        "open_swe_review_exists": AsyncMock(return_value=False),
        "clear_review_started_comment": AsyncMock(),
        "settle_review_check_run": AsyncMock(),
        "set_reviewer_thread_metadata": AsyncMock(),
        "_record_reviewer_usage": AsyncMock(),
        "_maybe_post_slack_completion_reply": AsyncMock(),
        "_resolve_review_trace_url": AsyncMock(return_value=None),
        "_resolve_threads_for_resolved_findings": AsyncMock(return_value=0),
        "PullRequestApproval.record_auto_approval": AsyncMock(),
        "post_pull_request_review": AsyncMock(return_value={"id": 77}),
        "fetch_pr_diff": AsyncMock(return_value=None),
        "resolve_review_head_sha": AsyncMock(
            side_effect=lambda thread_id, configurable: configurable.get("head_sha")
        ),
    }
    with ExitStack() as stack:
        for name, stub in stubs.items():
            stack.enter_context(patch(f"{module}.{name}", stub))
        stack.enter_context(
            patch(
                "openswe.github.pull_request_status.PullRequestClient.head_sha",
                AsyncMock(return_value=""),
            )
        )
        stack.enter_context(patch.object(RepoClient, "blob_oids", AsyncMock(return_value={})))
        stack.enter_context(patch.object(ApprovalWithdrawal, "queue", autospec=True))
        stack.enter_context(patch("openswe.review.approval_withdrawal.queue.cancel", AsyncMock()))
        yield


@pytest.mark.parametrize("empty_re_review", [True, False], ids=["empty-re-review", "posted-review"])
@pytest.mark.parametrize(
    ("answer", "listed"),
    [
        (_graphql(_change_requests()), False),
        (_graphql(_change_requests("alice", "bob")), False),
        (_graphql(_change_requests("alice", "robin-agent")), True),
        (_graphql(_change_requests("Open-SWE-Preview")), True),
        (_graphql(_change_requests("openswe-dev[bot]")), True),
        # Robin's may be on the page this read left unread, or be the one GitHub does not name.
        (_graphql(_change_requests(*["alice"] * 100, more=True)), True),
        (_graphql(_change_requests("alice", None)), True),
        (_graphql(None), True),
        (_graphql({"pageInfo": {}, "nodes": []}), True),
        ({"errors": [{"message": "Something went wrong"}], "data": None}, True),
    ],
    ids=[
        "no-change-requests",
        "only-other-reviewers",
        "robin-has-one",
        "preview-app-has-one",
        "dev-app-has-one",
        "more-than-one-page",
        "unnamed-author",
        "answer-without-change-requests",
        "answer-without-page-info",
        "graphql-failed",
    ],
)
async def test_reviews_are_listed_again_unless_robin_surely_has_no_change_request(
    answer: dict[str, object], listed: bool, empty_re_review: bool
) -> None:
    from openswe.tools.publish_review import _publish_review_async

    requests: list[str] = []

    def github(request: httpx2.Request) -> httpx2.Response:
        requests.append(f"{request.method} {request.url.path}")
        if request.url.path == "/graphql":
            return httpx2.Response(200, json=answer)
        return httpx2.Response(200, json=_REST_REVIEWS if request.method == "GET" else {})

    @asynccontextmanager
    async def connect(
        cls: type[GitHubClient], *, token: str | None = None, timeout: object = None
    ) -> AsyncGenerator[GitHubClient]:
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as http:
            yield cls(http)

    with patch.object(GitHubClient, "connect", classmethod(connect)):
        result = await _publish_review_async(
            owner="o",
            repo="r",
            pr_number=7,
            head_sha="a" * 40,
            token="t",
            is_re_review=empty_re_review,
        )

    assert result["success"] is True
    assert result.get("skipped_empty_re_review", False) is empty_re_review
    assert requests == ["POST /graphql", *([_LIST, _DISMISS] if listed else [])]


async def test_reviews_are_listed_when_the_approval_withdrawal_does_not_read_them() -> None:
    from openswe.tools.publish_review import _publish_review_async

    with (
        patch.object(ApprovalWithdrawal, "attempt", autospec=True, return_value="a" * 40),
        patch(
            "openswe.tools.publish_review._withdraw_open_swe_change_requests", AsyncMock()
        ) as withdrawn,
    ):
        result = await _publish_review_async(
            owner="o", repo="r", pr_number=7, head_sha="a" * 40, token="t", is_re_review=False
        )

    assert result["success"] is True
    withdrawn.assert_awaited_once_with(owner="o", repo="r", pr_number=7, token="t")
