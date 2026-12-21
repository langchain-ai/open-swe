import json
from typing import Annotated, Literal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid7

import httpx2
import pytest
from fastapi import HTTPException
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from openswe.github import http as github_http
from openswe.github import pull_request_actions as actions
from openswe.github import squash_message
from openswe.github.http import GitHubClient
from openswe.github.pull_request_status import BackgroundMergeRefused, PullRequestClient


def _pull(number: int) -> PullRequestClient:
    return GitHubClient(MagicMock()).repo("acme", "app").pull_request(number)


def response(payload, status=200):
    return httpx2.Response(
        status, json=payload, request=httpx2.Request("GET", "https://api.github.com")
    )


@pytest.fixture
def github(monkeypatch):
    def _install(request: AsyncMock) -> AsyncMock:
        monkeypatch.setattr(actions, "github_request", request)
        monkeypatch.setattr(squash_message, "github_request", request)
        return request

    return _install


@pytest.mark.parametrize(
    ("keep_head", "review_id", "expected_base", "dismissed"),
    [
        (True, None, None, {1, 5, 6}),
        (False, None, None, {1, 3, 5, 6, 7}),
        (False, 4, None, {1, 3}),
        (True, 4, None, {1}),
        (False, 999, None, set()),
        (True, 3, "old-base", {1, 3}),
    ],
    ids=[
        "head-moved",
        "not-approved",
        "scoped-to-own-login-and-earlier-reviews",
        "head-moved-before-own-review",
        "own-review-missing",
        "base-moved-with-same-head",
    ],
)
async def test_withdrawal_spares_only_the_live_head_and_reports_refusals(
    keep_head: bool, review_id: int | None, expected_base: str | None, dismissed: set[int]
) -> None:
    from openswe.review.approval_withdrawal import ApprovalWithdrawal

    specs = [
        (1, "open-swe[bot]", "APPROVED", "old"),
        (2, "alice", "APPROVED", "old"),
        (3, "open-swe[bot]", "APPROVED", "new"),
        (4, "open-swe[bot]", "COMMENTED", "old"),
        (5, "Open-SWE-Preview[bot]", "APPROVED", "old"),
        (6, "openswe-dev[bot]", "APPROVED", "old"),
        (7, "open-swe[bot]", "APPROVED", "new"),
    ]
    reviews = [
        {"id": i, "user": {"id": i, "login": login}, "state": state, "commit_id": commit}
        for i, login, state, commit in specs
    ]
    approvals = [(login, commit) for _, login, state, commit in specs if state == "APPROVED"]
    dismissals: list[int] = []

    def github(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/graphql":
            return httpx2.Response(200, json=_standing_approvals(approvals, head="new"))
        if request.method == "GET":
            return httpx2.Response(200, json=reviews)
        review_id = int(request.url.path.split("/")[-2])
        dismissals.append(review_id)
        # A submitted review can't be deleted, so a 404 is a refusal like a 403.
        return httpx2.Response({5: 404, 6: 403}.get(review_id, 200), json={})

    withdrawal = ApprovalWithdrawal(
        owner="acme",
        repo="app",
        number=9,
        keep_head=keep_head,
        review_id=review_id,
        expected_base_sha=expected_base,
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as http:
        pull = GitHubClient(http).repo("acme", "app").pull_request(9)
        if {5, 6} <= dismissed:
            with pytest.raises(RuntimeError, match=r"\[5, 6\]"):
                await withdrawal.run(pull)
        else:
            assert await withdrawal.run(pull) == ("new" if expected_base is None else None)

    assert set(dismissals) == dismissed


def _standing_approvals(approvals: list[tuple[str, str]], *, head: str) -> dict[str, object]:
    """GraphQL's answer, which names an app author by its slug."""
    nodes = [
        {"author": {"login": login.removesuffix("[bot]")}, "commit": {"oid": commit}}
        for login, commit in approvals
    ]
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "headRefOid": head,
                    "baseRefOid": "new-base",
                    "reviews": {"pageInfo": {"hasNextPage": False}, "nodes": nodes},
                }
            }
        }
    }


@pytest.mark.parametrize("keep_head", [True, False])
async def test_withdrawal_reads_once_when_robin_has_nothing_to_withdraw(keep_head: bool) -> None:
    from openswe.review.approval_withdrawal import ApprovalWithdrawal

    # Another reviewer's approval, plus Robin's of the head only when it is kept.
    approvals = [("alice", "old")] + ([("robin-agent[bot]", "new")] if keep_head else [])
    requests: list[str] = []

    def github(request: httpx2.Request) -> httpx2.Response:
        requests.append(f"{request.method} {request.url.path}")
        return httpx2.Response(200, json=_standing_approvals(approvals, head="new"))

    withdrawal = ApprovalWithdrawal(owner="acme", repo="app", number=9, keep_head=keep_head)
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as http:
        pull = GitHubClient(http).repo("acme", "app").pull_request(9)
        assert await withdrawal.run(pull) == "new"

    assert requests == ["POST /graphql"]


@pytest.mark.parametrize(
    ("expected_base", "identified", "dismissed"),
    [("old-base", True, [1]), ("new-base", True, []), ("old-base", False, [])],
    ids=["base-moved", "same-diff", "unidentified-legacy-job"],
)
async def test_delayed_cleanup_leaves_newer_approvals_on_the_same_head(
    expected_base: str, identified: bool, dismissed: list[int]
) -> None:
    from openswe.review.approval_withdrawal import ApprovalWithdrawal

    old = ApprovalWithdrawal(
        owner="acme",
        repo="app",
        number=9,
        expected_base_sha=expected_base,
        publication_id=uuid7() if identified else None,
        publication_head_sha="head" if identified else None,
    )
    newer = old.model_copy(update={"publication_id": uuid7()})
    reviews = [
        {
            "id": 1,
            "user": {"id": 10, "login": "robin-agent[bot]"},
            "state": "APPROVED",
            "commit_id": "head",
            "body": f"Approved {old.publication_marker}",
        },
        {
            "id": 2,
            "user": {"id": 10, "login": "robin-agent[bot]"},
            "state": "APPROVED",
            "commit_id": "head",
            "body": f"Quoted {old.publication_marker} {newer.publication_marker}",
        },
        {
            "id": 3,
            "user": {"id": 11, "login": "alice"},
            "state": "APPROVED",
            "commit_id": "head",
            "body": old.publication_marker,
        },
    ]
    dismissals: list[int] = []

    def github(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/graphql":
            return response(_standing_approvals([("robin-agent[bot]", "head")] * 2, head="head"))
        if request.method == "GET":
            return response(reviews)
        assert request.method == "PUT"
        dismissals.append(int(request.url.path.split("/")[-2]))
        return response({})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as http:
        pull = GitHubClient(http).repo("acme", "app").pull_request(9)
        await ApprovalWithdrawal.model_validate_json(old.model_dump_json()).run(pull)

    assert dismissals == dismissed


class _LegacyMergeAction(BaseModel):
    action: Literal["merge"]
    sha: str = Field(pattern=r"^[0-9a-fA-F]{40,64}$")
    merge_method: actions.MergeMethod
    auto_merge: bool = False
    resolve_conversations: bool = False
    bypass_rules: bool = False
    queue_only: bool = False


class TestAutoMergeCompatibility:
    @pytest.mark.parametrize("queue_only", [False, True])
    def test_legacy_api_rejects_explicit_auto_merge(self, queue_only: bool) -> None:
        payload = {
            "action": "enable-auto-merge",
            "sha": "a" * 40,
            "merge_method": "merge",
            **({"queue_only": True} if queue_only else {}),
        }
        current = TypeAdapter(actions.PullRequestAction).validate_python(payload)
        assert isinstance(current, actions.MergeAction)
        assert current.action == "enable-auto-merge"
        legacy = TypeAdapter(
            Annotated[
                _LegacyMergeAction
                | actions.DisableAutoMergeAction
                | actions.CloseAction
                | actions.MarkReadyAction
                | actions.UpdateBranchAction,
                Field(discriminator="action"),
            ]
        )
        with pytest.raises(ValidationError) as error:
            legacy.validate_python(payload)
        assert error.value.errors()[0]["type"] == "union_tag_invalid"


@pytest.mark.parametrize("status,merged", [(200, True), (200, False), (409, False), (403, False)])
async def test_merge_requires_github_confirmation(github, status, merged):
    request = github(
        AsyncMock(return_value=response({"merged": merged, "message": "Head changed"}, status))
    )
    action = actions.MergeAction(action="merge", sha="a" * 40, merge_method="squash")
    if status == 200 and merged:
        result = await actions.act_on_pull_request(_pull(1), action)
        assert result == actions.PullRequestActionResult(action="merge", done=True)
    else:
        with pytest.raises(HTTPException, match="Head changed") as error:
            await actions.act_on_pull_request(_pull(1), action)
        assert error.value.status_code == (status if 400 <= status < 500 else 502)
    assert request.await_args.args[1:] == (
        "PUT",
        "https://api.github.com/repos/acme/app/pulls/1/merge",
    )
    assert request.await_args.kwargs == {
        "json": {"sha": "a" * 40, "merge_method": "squash"},
        "max_retries": 0,
    }


async def test_empty_thread_scope_does_not_fall_back_to_bulk_resolution() -> None:
    def github(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "PUT"
        assert request.url.path == "/repos/acme/app/pulls/1/merge"
        return response({"merged": True})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as http:
        pull = GitHubClient(http).repo("acme", "app").pull_request(1)
        action = actions.MergeAction(
            action="merge",
            sha="a" * 40,
            merge_method="merge",
            resolve_conversations=True,
            resolve_thread_ids=[],
        )
        assert (await actions.act_on_pull_request(pull, action)).done


@pytest.mark.parametrize("status", [200, 403, 405, 409])
async def test_explicit_bypass_merges_immediately_or_reports_refusal(status: int) -> None:
    requests: list[dict[str, object]] = []

    def github(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "PUT"
        requests.append(json.loads(request.content))
        return response({"merged": status == 200, "message": "Merge refused"}, status)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as http:
        pull = GitHubClient(http).repo("acme", "app").pull_request(1)
        action = actions.MergeAction(
            action="merge",
            sha="a" * 40,
            merge_method="merge",
            auto_merge=True,
            resolve_conversations=True,
            bypass_rules=True,
        )
        if status == 200:
            result = await actions.act_on_pull_request(pull, action)
            assert result.done and not result.auto_merge
        else:
            with pytest.raises(HTTPException, match="Merge refused") as error:
                await actions.act_on_pull_request(pull, action)
            assert error.value.status_code == status
    assert requests == [{"sha": "a" * 40, "merge_method": "merge"}]


@pytest.mark.parametrize(
    "auto_merge,in_queue,queue_only,auto_merge_only",
    [
        (True, False, False, False),
        (True, True, False, False),
        (False, True, False, False),
        (False, False, True, False),
        (False, True, True, False),
        (False, False, False, True),
    ],
)
async def test_pending_merge_enables_github_auto_merge(
    auto_merge: bool, in_queue: bool, queue_only: bool, auto_merge_only: bool
) -> None:
    requests: list[dict[str, object]] = []

    def github(request: httpx2.Request) -> httpx2.Response:
        if request.method == "PUT":
            assert not queue_only
            return response({"message": "Pull request must be added to the merge queue"}, 405)
        if request.method == "GET":
            return response({"node_id": "PR_1", "head": {"sha": "a" * 40}})
        body = json.loads(request.content)
        if "MergeQueueRequirement" in body["query"]:
            return response({"data": {"node": {"isMergeQueueEnabled": True}}})
        requests.append(body)
        return response(
            {
                "data": {
                    "enablePullRequestAutoMerge": {
                        "pullRequest": {
                            "autoMergeRequest": None
                            if in_queue
                            else {"enabledAt": "2026-10-31T00:00:00Z"},
                            "isInMergeQueue": in_queue,
                        }
                    }
                }
            }
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as http:
        pull = GitHubClient(http).repo("acme", "app").pull_request(1)
        result = await actions.act_on_pull_request(
            pull,
            actions.MergeAction(
                action="enable-auto-merge" if auto_merge_only else "merge",
                sha="a" * 40,
                merge_method="merge",
                auto_merge=auto_merge,
                queue_only=queue_only,
            ),
        )
    assert result.done and result.auto_merge
    assert result.in_merge_queue is in_queue
    assert requests[0]["variables"] == {
        "input": {
            "pullRequestId": "PR_1",
            **({} if queue_only else {"mergeMethod": "MERGE"}),
            "expectedHeadOid": "a" * 40,
        }
    }


@pytest.mark.parametrize("queue_enabled,status", [(False, 409), (None, 502), (True, 422)])
async def test_queue_only_never_falls_back_to_direct_merge(
    queue_enabled: bool | None, status: int
) -> None:
    def github(request: httpx2.Request) -> httpx2.Response:
        assert request.method != "PUT"
        if request.method == "GET":
            return response({"node_id": "PR_1", "head": {"sha": "a" * 40}})
        body = json.loads(request.content)
        if "MergeQueueRequirement" in body["query"]:
            return response({"data": {"node": {"isMergeQueueEnabled": queue_enabled}}})
        assert queue_enabled is True
        return response({"errors": [{"message": "Pull request is in clean status"}]})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as http:
        pull = GitHubClient(http).repo("acme", "app").pull_request(1)
        with pytest.raises(HTTPException) as error:
            await actions.act_on_pull_request(
                pull,
                actions.MergeAction(
                    action="merge", sha="a" * 40, merge_method="merge", queue_only=True
                ),
            )
    assert error.value.status_code == status


@pytest.mark.parametrize(
    ("below", "status", "error_message"),
    [
        ("closed", "enqueued", None),
        ("closed", "failed", "Required checks have not passed"),
        ("closed", "merged", "This pull request has already merged"),
        ("open", None, "stacked on open pull requests"),
    ],
)
async def test_queue_only_for_a_github_stack(
    below: str, status: str | None, error_message: str | None
) -> None:
    def github(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if request.method == "POST":
            assert "MergeQueueRequirement" in json.loads(request.content)["query"]
            return response({"data": {"node": {"isMergeQueueEnabled": True}}})
        if request.method == "PUT":
            assert below == "closed"
            assert path == "/repos/acme/app/pulls/2/merge-async"
            assert json.loads(request.content) == {"sha": "a" * 40, "merge_action": "merge_queue"}
            return response({"status": "pending", "details": {"uuid": "abc-123"}}, 202)
        if path == "/repos/acme/app/pulls/2":
            return response({"node_id": "PR_2", "head": {"sha": "a" * 40}, "stack": {"number": 9}})
        if path == "/repos/acme/app/stacks/9":
            return response(
                {"pull_requests": [{"number": 1, "state": below}, {"number": 2, "state": "open"}]}
            )
        assert path == "/repos/acme/app/pulls/2/merge-async/abc-123"
        assert status is not None
        return response(
            {"status": status, "details": {"message": "Required checks have not passed"}}
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as http:
        pull = GitHubClient(http).repo("acme", "app").pull_request(2)
        action = actions.MergeAction(
            action="merge", sha="a" * 40, merge_method="squash", queue_only=True
        )
        if error_message is None:
            result = await actions.act_on_pull_request(pull, action)
            assert result.done and result.in_merge_queue
        else:
            with pytest.raises(HTTPException, match=error_message) as error:
                await actions.act_on_pull_request(pull, action)
            assert error.value.status_code == 422


@pytest.mark.parametrize(
    "payload",
    [
        {"errors": [{"message": "Auto-merge is not allowed"}]},
        {"data": {"enablePullRequestAutoMerge": {"pullRequest": {"autoMergeRequest": None}}}},
    ],
)
async def test_auto_merge_requires_github_confirmation(payload: dict[str, object]) -> None:
    def github(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            return response({"node_id": "PR_1", "head": {"sha": "a" * 40}})
        return response(payload)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as http:
        pull = GitHubClient(http).repo("acme", "app").pull_request(1)
        with pytest.raises(HTTPException) as error:
            await actions.act_on_pull_request(
                pull,
                actions.MergeAction(
                    action="merge", sha="a" * 40, merge_method="merge", auto_merge=True
                ),
            )
    assert error.value.status_code == (422 if "errors" in payload else 502)


@pytest.mark.parametrize(
    ("updated", "confirmed"),
    [
        ({"autoMergeRequest": None}, True),
        ({"autoMergeRequest": {"enabledAt": "2026-10-31T00:00:00Z"}}, False),
        ({}, False),
    ],
)
async def test_disable_auto_merge_requires_confirmation(
    updated: dict[str, object], confirmed: bool
):
    requests: list[dict[str, object]] = []

    def github(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            return response({"node_id": "PR_1"})
        requests.append(json.loads(request.content))
        return response({"data": {"disablePullRequestAutoMerge": {"pullRequest": updated}}})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as http:
        pull = GitHubClient(http).repo("acme", "app").pull_request(1)
        action = actions.DisableAutoMergeAction(action="disable-auto-merge")
        if confirmed:
            result = await actions.act_on_pull_request(pull, action)
            assert result.done and not result.auto_merge
        else:
            with pytest.raises(HTTPException) as error:
                await actions.act_on_pull_request(pull, action)
            assert error.value.status_code == 502
    assert requests[0]["variables"] == {"input": {"pullRequestId": "PR_1"}}


@pytest.mark.parametrize(
    "auto_merge,auto_merge_only,status",
    [
        (False, False, "clean"),
        (True, False, "clean"),
        (True, True, "clean"),
        (True, True, "unstable"),
    ],
)
async def test_merge_and_auto_merge_fall_back_to_each_other(
    auto_merge: bool, auto_merge_only: bool, status: str
) -> None:
    calls: list[str] = []

    def github(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            return response({"node_id": "PR_1", "head": {"sha": "a" * 40}})
        if request.method == "PUT":
            calls.append("merge")
            if auto_merge:
                return response({"merged": True})
            return response({"message": "Repository rule violations found"}, 405)
        calls.append("auto-merge")
        if auto_merge:
            return response({"errors": [{"message": f"Pull request is in {status} status"}]})
        return response(
            {
                "data": {
                    "enablePullRequestAutoMerge": {
                        "pullRequest": {"autoMergeRequest": {"enabledAt": "2026-10-31T00:00:00Z"}}
                    }
                }
            }
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as http:
        pull = GitHubClient(http).repo("acme", "app").pull_request(1)
        action = actions.MergeAction(
            action="enable-auto-merge" if auto_merge_only else "merge",
            sha="a" * 40,
            merge_method="merge",
            auto_merge=auto_merge,
        )
        if auto_merge_only:
            with pytest.raises(HTTPException, match=f"Pull request is in {status} status") as error:
                await actions.act_on_pull_request(pull, action)
            assert error.value.status_code == 422
            assert calls == ["auto-merge"]
        else:
            result = await actions.act_on_pull_request(pull, action)
            assert result.done and result.auto_merge is not auto_merge
            assert calls == (["auto-merge", "merge"] if auto_merge else ["merge", "auto-merge"])


@pytest.mark.parametrize(
    ("below", "result", "expected"),
    [
        ("closed", {"status": "merged", "details": {"message": "Merged", "sha": "b" * 40}}, None),
        ("closed", {"status": "failed", "details": {"message": "Checks failed"}}, "Checks failed"),
        ("open", None, "stacked on open pull requests"),
    ],
)
@pytest.mark.parametrize("dashboard", [True, False])
async def test_a_stacked_pull_request_merges_through_githubs_asynchronous_merge(
    below: str, result: dict[str, object] | None, expected: str | None, dashboard: bool
) -> None:
    merges: list[tuple[str, dict[str, object]]] = []

    def github(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if request.method == "PUT":
            merges.append((path.rsplit("/", 1)[-1], json.loads(request.content)))
            if path.endswith("/merge"):
                return response(
                    {
                        "message": "Merging stacked PRs via this endpoint is not supported. "
                        "Use the asynchronous merge endpoint instead."
                    },
                    405,
                )
            return response(
                {"status": "pending", "details": {"message": "Enqueued", "uuid": "abc-123"}}, 202
            )
        if path == "/repos/acme/app/pulls/2":
            return response({"stack": {"number": 9, "position": 2, "size": 3}})
        if path == "/repos/acme/app/stacks/9":
            return response(
                {
                    "pull_requests": [
                        {"number": 1, "state": below},
                        {"number": 2, "state": "open"},
                        {"number": 3, "state": "open"},
                    ]
                }
            )
        assert path == "/repos/acme/app/pulls/2/merge-async/abc-123"
        return response(result)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as http:
        pull = GitHubClient(http).repo("acme", "app").pull_request(2)
        if dashboard:
            merge = actions.act_on_pull_request(
                pull, actions.MergeAction(action="merge", sha="a" * 40, merge_method="merge")
            )
        else:
            merge = pull.merge(sha="a" * 40, method="merge")
        if expected is None:
            assert await merge
        else:
            with pytest.raises((HTTPException, BackgroundMergeRefused), match=expected):
                await merge
    direct = {"sha": "a" * 40, "merge_method": "merge"}
    assert merges[0] == ("merge", direct)
    assert merges[1:] == (
        []
        if below == "open"
        else [("merge-async", {**direct, "merge_action": "direct_merge", "bypass_rules": False})]
    )


async def test_a_refused_merge_reports_githubs_refusal_when_auto_merge_also_fails() -> None:
    def github(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            return response({"node_id": "PR_1", "head": {"sha": "a" * 40}})
        if request.method == "PUT":
            return response({"message": "Merge commits are not allowed"}, 405)
        return response({"errors": [{"message": "Auto-merge is not allowed"}]})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as http:
        pull = GitHubClient(http).repo("acme", "app").pull_request(1)
        with pytest.raises(HTTPException, match="Merge commits are not allowed") as error:
            await actions.act_on_pull_request(
                pull, actions.MergeAction(action="merge", sha="a" * 40, merge_method="merge")
            )
    assert error.value.status_code == 405


async def test_auto_merge_refuses_a_changed_head() -> None:
    def github(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "GET"
        return response({"node_id": "PR_1", "head": {"sha": "b" * 40}})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as http:
        pull = GitHubClient(http).repo("acme", "app").pull_request(1)
        with pytest.raises(HTTPException, match="head changed") as error:
            await actions.act_on_pull_request(
                pull,
                actions.MergeAction(
                    action="merge", sha="a" * 40, merge_method="squash", auto_merge=True
                ),
            )
    assert error.value.status_code == 409


@pytest.mark.parametrize("refused", [set(), {"T2"}])
@pytest.mark.parametrize("auto_merge", [False, True])
@pytest.mark.parametrize("scoped", [False, True])
async def test_merging_resolves_confirmed_conversations_first(
    refused: set[str], auto_merge: bool, scoped: bool
) -> None:
    resolved: list[str] = []
    merged: list[str] = []

    def github(request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            return response(
                {
                    "node_id": "PR_1",
                    "head": {"sha": "a" * 40},
                    "state": "open",
                    "draft": False,
                    "mergeable": True,
                }
            )
        if request.method == "PUT":
            merged.append(request.url.path)
            return response({"merged": True})
        body = json.loads(request.content)
        if "enablePullRequestAutoMerge" in body["query"]:
            merged.append("auto-merge")
            return response(
                {
                    "data": {
                        "enablePullRequestAutoMerge": {
                            "pullRequest": {
                                "autoMergeRequest": {"enabledAt": "2026-11-05T00:00:00Z"}
                            }
                        }
                    }
                }
            )
        thread_id = body["variables"].get("threadId")
        if thread_id is None:
            threads = [{"id": "T1", "isResolved": False}, {"id": "T2", "isResolved": False}]
            if scoped:
                threads.append({"id": "late", "isResolved": False})
            return response(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "reviewThreads": {
                                    "nodes": threads + [{"id": "T3", "isResolved": True}],
                                    "pageInfo": {"hasNextPage": False},
                                }
                            }
                        }
                    }
                }
            )
        resolved.append(thread_id)
        if thread_id in refused:
            return response({"errors": [{"message": "Resource not accessible"}]})
        return response({"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}})

    action = actions.MergeAction(
        action="merge",
        sha="a" * 40,
        merge_method="merge",
        resolve_conversations=not scoped,
        auto_merge=auto_merge,
        **({"resolve_thread_ids": ["T1", "T2", "T3", "other-pr"]} if scoped else {}),
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as http:
        pull = GitHubClient(http).repo("acme", "app").pull_request(1)
        if refused:
            with pytest.raises(HTTPException, match="Could not resolve 1 conversations;"):
                await actions.act_on_pull_request(pull, action)
        else:
            await actions.act_on_pull_request(pull, action)

    assert sorted(resolved) == ["T1", "T2"]
    assert merged == (
        [] if refused else ["auto-merge" if auto_merge else "/repos/acme/app/pulls/1/merge"]
    )


@pytest.mark.parametrize("auto_merge", [False, True])
async def test_squash_merge_sends_the_description_and_commits(github, monkeypatch, auto_merge):
    commit = {
        "commit": {"message": "fix: spelling", "author": {"name": "Ada", "email": "ada@x.com"}},
        "author": {"login": "ada"},
        "parents": [{"sha": "b" * 40}],
    }
    payloads = {
        "https://api.github.com/repos/acme/app/pulls/1": {
            "title": "fix: typo",
            "body": "Fix.",
            "node_id": "PR_1",
            "head": {"sha": "a" * 40},
        },
        "https://api.github.com/graphql": {
            "data": {
                "enablePullRequestAutoMerge": {
                    "pullRequest": {"autoMergeRequest": {"enabledAt": "2026-10-31T00:00:00Z"}}
                }
            }
        },
        "https://api.github.com/repos/acme/app/pulls/1/commits": [commit],
        "https://api.github.com/user": {"login": "octocat"},
        "https://api.github.com/repos/acme/app/pulls/1/merge": {"merged": True},
    }
    request = github(AsyncMock(side_effect=lambda _, __, url, **___: response(payloads[url])))
    monkeypatch.setattr(github_http, "github_request", request)
    action = actions.MergeAction(
        action="merge", sha="a" * 40, merge_method="squash", auto_merge=auto_merge
    )

    await actions.act_on_pull_request(_pull(1), action)

    if auto_merge:
        assert request.await_args.kwargs["json"]["variables"]["input"] == {
            "pullRequestId": "PR_1",
            "mergeMethod": "SQUASH",
            "expectedHeadOid": "a" * 40,
            "commitBody": "Fix.\n\n* fix: spelling\n\nCo-authored-by: Ada <ada@x.com>",
        }
        return
    assert request.await_args.kwargs["json"] == {
        "sha": "a" * 40,
        "merge_method": "squash",
        "commit_message": "Fix.\n\n* fix: spelling\n\nCo-authored-by: Ada <ada@x.com>",
    }


@pytest.mark.parametrize("status,state", [(200, "closed"), (200, "open"), (403, "open")])
async def test_close_requires_github_confirmation(github, status, state):
    request = github(
        AsyncMock(return_value=response({"state": state, "message": "Not permitted"}, status))
    )
    action = actions.CloseAction(action="close")
    if status == 200 and state == "closed":
        result = await actions.act_on_pull_request(_pull(7), action)
        assert result == actions.PullRequestActionResult(action="close", done=True)
    else:
        with pytest.raises(HTTPException, match="Not permitted"):
            await actions.act_on_pull_request(_pull(7), action)
    assert request.await_args.args[1:] == ("PATCH", "https://api.github.com/repos/acme/app/pulls/7")
    assert request.await_args.kwargs == {"json": {"state": "closed"}, "max_retries": 0}


async def test_a_close_reason_is_posted_as_a_comment_before_closing(github):
    request = github(
        AsyncMock(
            side_effect=[
                response({"comments": 0}),
                response({"id": 1}, 201),
                response({"state": "closed"}),
            ]
        )
    )
    action = actions.CloseAction(action="close", reason="  Superseded by #8  ")

    await actions.act_on_pull_request(_pull(7), action)

    calls = [(call.args[1:], call.kwargs.get("json")) for call in request.await_args_list]
    assert calls == [
        (("GET", "https://api.github.com/repos/acme/app/issues/7"), None),
        (
            ("POST", "https://api.github.com/repos/acme/app/issues/7/comments"),
            {"body": "Superseded by #8"},
        ),
        (("PATCH", "https://api.github.com/repos/acme/app/pulls/7"), {"state": "closed"}),
    ]


async def test_retrying_a_close_does_not_post_the_same_reason_twice(github):
    request = github(
        AsyncMock(
            side_effect=[
                response({"comments": 101}),
                response([{"body": "Stale"}]),
                response({"state": "closed"}),
            ]
        )
    )
    action = actions.CloseAction(action="close", reason="Stale")

    await actions.act_on_pull_request(_pull(7), action)

    assert [call.args[1:] for call in request.await_args_list] == [
        ("GET", "https://api.github.com/repos/acme/app/issues/7"),
        ("GET", "https://api.github.com/repos/acme/app/issues/7/comments?per_page=100&page=2"),
        ("PATCH", "https://api.github.com/repos/acme/app/pulls/7"),
    ]


async def test_a_refused_reason_comment_leaves_the_pull_request_open(github):
    request = github(
        AsyncMock(side_effect=[response({"comments": 0}), response({"message": "Locked"}, 403)])
    )
    action = actions.CloseAction(action="close", reason="Stale")

    with pytest.raises(HTTPException, match="Locked"):
        await actions.act_on_pull_request(_pull(7), action)

    assert request.await_count == 2


async def test_marking_ready_reads_the_node_id_over_rest_then_confirms_the_mutation(
    github, monkeypatch
):
    monkeypatch.setattr(actions, "GITHUB_API_BASE", "https://fake-gh")
    monkeypatch.setattr(actions, "GITHUB_GRAPHQL", "https://fake-gh/graphql")
    request = github(
        AsyncMock(
            side_effect=[
                response({"node_id": "PR_node_7", "draft": True}),
                response(
                    {"data": {"markPullRequestReadyForReview": {"pullRequest": {"isDraft": False}}}}
                ),
            ]
        )
    )
    result = await actions.act_on_pull_request(
        _pull(7), actions.MarkReadyAction(action="mark-ready")
    )
    assert result == actions.PullRequestActionResult(action="mark-ready", done=True)
    assert [call.args[1:] for call in request.await_args_list] == [
        ("GET", "https://fake-gh/repos/acme/app/pulls/7"),
        ("POST", "https://fake-gh/graphql"),
    ]
    assert request.await_args_list[0].kwargs == {"max_retries": 0}
    assert request.await_args_list[1].kwargs["json"]["variables"] == {"pullRequestId": "PR_node_7"}


@pytest.mark.parametrize("draft", [True, False])
async def test_a_closed_pull_request_cannot_be_marked_ready(github, draft):
    request = github(
        AsyncMock(
            return_value=response({"node_id": "PR_node_7", "state": "closed", "draft": draft})
        )
    )
    with pytest.raises(HTTPException, match="closed and cannot be marked ready") as error:
        await actions.act_on_pull_request(_pull(7), actions.MarkReadyAction(action="mark-ready"))
    assert error.value.status_code == 409
    assert request.await_count == 1


async def test_an_unreadable_pull_request_never_reaches_the_mutation(github):
    request = github(AsyncMock(return_value=response({"message": "Not Found"}, 404)))
    with pytest.raises(HTTPException, match="Not Found") as error:
        await actions.act_on_pull_request(_pull(7), actions.MarkReadyAction(action="mark-ready"))
    assert error.value.status_code == 404
    assert request.await_count == 1


@pytest.mark.parametrize("status", [202, 422])
async def test_updating_the_branch_pins_the_head_the_viewer_saw(github, status):
    request = github(
        AsyncMock(return_value=response({"message": "expected head sha didn't match"}, status))
    )
    action = actions.UpdateBranchAction(action="update-branch", sha="b" * 40)
    if status == 202:
        result = await actions.act_on_pull_request(_pull(7), action)
        assert result == actions.PullRequestActionResult(action="update-branch", done=True)
    else:
        with pytest.raises(HTTPException, match="expected head sha") as error:
            await actions.act_on_pull_request(_pull(7), action)
        assert error.value.status_code == 422
    assert request.await_args.args[1:] == (
        "PUT",
        "https://api.github.com/repos/acme/app/pulls/7/update-branch",
    )
    assert request.await_args.kwargs == {
        "json": {"expected_head_sha": "b" * 40},
        "max_retries": 0,
    }


@pytest.mark.parametrize("head", ["a", "b"])
async def test_resolve_and_merge_checks_head_and_reports_persistent_resolution(head):
    resolved = []

    def github(request):
        if request.method == "GET":
            return response(
                {"head": {"sha": head * 40}, "state": "open", "draft": False, "mergeable": True}
            )
        if request.method == "PUT":
            return response({"merged": False, "message": "Merge refused"}, 409)
        body = json.loads(request.content)
        thread_id = body["variables"].get("threadId")
        if thread_id:
            resolved.append(thread_id)
            return response({"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}})
        return response(
            {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "reviewThreads": {
                                "nodes": [{"id": "T1", "isResolved": False}],
                                "pageInfo": {"hasNextPage": False},
                            }
                        }
                    }
                }
            }
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as http:
        pull = GitHubClient(http).repo("acme", "app").pull_request(1)
        with pytest.raises(HTTPException) as error:
            await actions.act_on_pull_request(
                pull,
                actions.MergeAction(
                    action="merge", sha="a" * 40, merge_method="merge", resolve_conversations=True
                ),
            )
    assert error.value.status_code == 409
    if head == "a":
        assert resolved == ["T1"]
        assert "1 conversations were already resolved" in error.value.detail
    else:
        assert resolved == []
        assert "head changed" in error.value.detail
