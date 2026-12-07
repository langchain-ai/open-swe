"""Dashboard API for pull requests and the coding threads that work on them."""

import logging
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from openswe.audit_logs.middleware import audit_endpoint
from openswe.dashboard.deps import SESSION_DEP
from openswe.dashboard.oauth import session_user_id
from openswe.dashboard.repo_access import require_repo_access_for_user
from openswe.github.comments import PrState
from openswe.github.http import GitHubClient
from openswe.github.pull_request_actions import (
    PullRequestAction,
    PullRequestActionResult,
    ResolveReviewThreads,
    ResolveReviewThreadsResult,
    act_on_pull_request,
    resolve_review_threads,
)
from openswe.github.pull_request_key import PullRequestKey
from openswe.github.pull_request_status import (
    MergePreflight,
    OpenPullRequest,
    OpenPullRequests,
    list_open_pull_requests,
    pull_request_identity,
)
from openswe.github.pull_requests import PullRequest
from openswe.github.repos import accessible_repo_full_names
from openswe.github.shared_status import SharedPullRequestStatus
from openswe.threads.pr_fixes import (
    PullRequestThreadIntent,
    PullRequestThreadRun,
    PullRequestThreadStatus,
    pull_request_thread_running,
    start_pull_request_thread,
)
from openswe.ui_invalidations.topics import Topic
from openswe.users import User

router = APIRouter(tags=["pull-requests"])
logger = logging.getLogger(__name__)


class PullRequestSearchResult(BaseModel):
    repo: str
    number: int
    url: str
    title: str
    state: PrState


class PullRequestSearchResults(BaseModel):
    pull_requests: list[PullRequestSearchResult]
    has_more: bool


@router.get("/pull-requests/search")
async def api_search_pull_requests(
    q: str = Query(min_length=1, max_length=1000),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    session: dict[str, str] = SESSION_DEP,
) -> PullRequestSearchResults:
    accessible = await accessible_repo_full_names(session["sub"])
    rows = await PullRequest.search(
        q, repositories=sorted(accessible), limit=limit + 1, offset=offset
    )
    return PullRequestSearchResults(
        pull_requests=[
            PullRequestSearchResult(
                repo=row.repo_full_name,
                number=row.number,
                url=row.url,
                title=row.title,
                state=row.state,
            )
            for row in rows[:limit]
        ],
        has_more=len(rows) > limit,
    )


@router.get("/pull-requests")
async def api_list_pull_requests(
    repo: str = "",
    lightweight: bool = False,
    sort: Literal["created", "updated"] = "updated",
    direction: Literal["asc", "desc"] = "desc",
    page: int = 1,
    scope: Literal["mine", "review-requested"] = "mine",
    session: dict[str, Any] = SESSION_DEP,
) -> OpenPullRequests:
    async with GitHubClient.as_user(session["sub"]) as github:
        return await list_open_pull_requests(
            github,
            session["sub"],
            repo,
            lightweight=lightweight,
            sort=sort,
            direction=direction,
            page=page,
            scope=scope,
        )


@router.get("/repos/{owner}/{repo}/pulls/{number}")
async def api_pull_request_details(
    owner: str,
    repo: str,
    number: int,
    session: dict[str, Any] = SESSION_DEP,
    refresh: bool = False,
) -> OpenPullRequest | None:
    if pull_request_identity({"repo_full_name": f"{owner}/{repo}", "number": number}) is None:
        raise HTTPException(422, "invalid pull request")
    viewer = await User.for_session(session_user_id(session), str(session["sub"]))
    # A shared status was read with someone else's token, so only a viewer whose own
    # login (the one this session's reads use) can read the repository may have it.
    shared = (
        viewer is not None
        and (viewer.github_login or "").lower() == str(session["sub"]).lower()
        and await viewer.can_read_repository(f"{owner}/{repo}")
    )
    async with GitHubClient.as_user(session["sub"]) as github:
        pull = github.repo(owner, repo).pull_request(number)
        if not shared:
            return await pull.load()
        if refresh:
            return await SharedPullRequestStatus.refresh(pull)
        return await SharedPullRequestStatus.read(pull)


@router.get("/repos/{owner}/{repo}/pulls/{number}/merge-preflight")
async def api_merge_preflight(
    owner: str,
    repo: str,
    number: int,
    session: dict[str, str] = SESSION_DEP,
) -> MergePreflight:
    if pull_request_identity({"repo_full_name": f"{owner}/{repo}", "number": number}) is None:
        raise HTTPException(422, "invalid pull request")
    async with GitHubClient.as_user(session["sub"]) as github:
        try:
            return await github.repo(owner, repo).pull_request(number).merge_preflight()
        except ValueError as exc:
            logger.warning("Could not read merge preflight: %s", type(exc).__name__)
            raise HTTPException(502, "Could not check review conversations") from exc


@router.post("/repos/{owner}/{repo}/pulls/{number}/action")
@audit_endpoint
async def api_act_on_pull_request(
    owner: str,
    repo: str,
    number: int,
    body: PullRequestAction,
    session: dict[str, Any] = SESSION_DEP,
) -> PullRequestActionResult:
    try:
        async with GitHubClient.as_user(session["sub"]) as github:
            return await act_on_pull_request(github.repo(owner, repo).pull_request(number), body)
    finally:
        # Every open view of it, and its shared status, are stale now; a failed merge
        # may already have resolved its conversations.
        await Topic.wrote_to_github(PullRequestKey.of(owner, repo, number))


@router.get("/repos/{owner}/{repo}/pulls/{number}/thread")
async def api_pull_request_thread_status(
    owner: str, repo: str, number: int, session: dict[str, str] = SESSION_DEP
) -> PullRequestThreadStatus:
    return await pull_request_thread_running(
        owner, repo, number, session["sub"], session.get("email")
    )


@router.post("/repos/{owner}/{repo}/pulls/{number}/thread")
@audit_endpoint
async def api_start_pull_request_thread(
    owner: str,
    repo: str,
    number: int,
    body: PullRequestThreadIntent,
    session: dict[str, str] = SESSION_DEP,
) -> PullRequestThreadRun:
    return await start_pull_request_thread(
        owner, repo, number, session["sub"], session.get("email"), intent=body
    )


@router.post("/repos/{owner}/{repo}/pulls/{number}/review-threads/resolve")
@audit_endpoint
async def api_resolve_review_threads(
    owner: str,
    repo: str,
    number: int,
    body: ResolveReviewThreads,
    session: dict[str, Any] = SESSION_DEP,
) -> ResolveReviewThreadsResult:
    await require_repo_access_for_user(session["sub"], f"{owner}/{repo}")
    try:
        async with GitHubClient.as_user(session["sub"]) as github:
            return await resolve_review_threads(
                github.repo(owner, repo).pull_request(number), body.thread_ids
            )
    finally:
        await Topic.wrote_to_github(PullRequestKey.of(owner, repo, number))
