"""Dashboard API for pull requests and the coding threads that work on them."""

import logging
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from openswe import baby_sit
from openswe.audit_logs.middleware import audit_endpoint
from openswe.dashboard.deps import SESSION_DEP
from openswe.dashboard.oauth import session_user_id
from openswe.dashboard.profiles import get_profile
from openswe.dashboard.repo_access import require_repo_access_for_user
from openswe.github.app import get_github_app_installation_id_for_repo
from openswe.github.comments import PrState
from openswe.github.http import GitHubClient, read_result
from openswe.github.pull_request_actions import (
    AutoFixAction,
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
from openswe.slack.client import GitHubPrRef
from openswe.source_context import SourceContext
from openswe.threads.pr_fixes import (
    OpenThreadIntent,
    PullRequestThreadIntent,
    PullRequestThreadRun,
    PullRequestThreadStatus,
    authorize_pull_request_thread,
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
        listed = await list_open_pull_requests(
            github,
            session["sub"],
            repo,
            lightweight=lightweight,
            sort=sort,
            direction=direction,
            page=page,
            scope=scope,
        )
    summaries = await baby_sit.WATCHES.summaries_for(
        [(pr.repo, pr.number) for pr in listed.pull_requests]
    )
    for pr in listed.pull_requests:
        pr.auto_fix = summaries.get((pr.repo.lower(), pr.number))
    return listed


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
            status = await pull.load()
        elif refresh:
            status = await SharedPullRequestStatus.refresh(pull)
        else:
            status = await SharedPullRequestStatus.read(pull)
    if status is not None:
        watch = await baby_sit.WATCHES.get(baby_sit.watch_key(owner, repo, number))
        status.auto_fix = watch.summary() if watch and watch.auto_fix else None
    return status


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
        if isinstance(body, AutoFixAction):
            if (
                pull_request_identity({"repo_full_name": f"{owner}/{repo}", "number": number})
                is None
            ):
                raise HTTPException(422, "invalid pull request")
            login, email = session["sub"], session.get("email")
            if (
                body.action == "enable-auto-fix"
                and (await get_profile(login) or {}).get("experimental_auto_fix") is not True
            ):
                raise HTTPException(
                    403,
                    "Auto-fix is behind the experimental_auto_fix feature flag "
                    "(Settings → Feature flags)",
                )
            await require_repo_access_for_user(login, f"{owner}/{repo}")
            async with GitHubClient.as_user(login) as github:
                repo_client = github.repo(owner, repo)
                if not await repo_client.can_write(login):
                    raise HTTPException(
                        403, "Write access to this repository is required to manage Auto-Fix"
                    )
                pr = (
                    (await read_result(repo_client.pull_request(number).pull())).value
                    if body.action == "enable-auto-fix"
                    else None
                )
            key = baby_sit.watch_key(owner, repo, number)
            if body.action == "disable-auto-fix":
                existing = await baby_sit.WATCHES.get(key)
                if existing is not None and existing.auto_fix:
                    if existing.thread_id:
                        await authorize_pull_request_thread(existing.thread_id, login, email)
                    try:
                        await baby_sit.stop_watch(
                            key, thread_id=existing.thread_id or None, auto_fix_only=True
                        )
                    except baby_sit.BabySitError as exc:
                        raise HTTPException(409, str(exc)) from exc
                return PullRequestActionResult(action=body.action, done=True, auto_fix=None)
            if not pr:
                raise HTTPException(502, "Could not load pull request from GitHub")
            if pr.get("state") != "open":
                raise HTTPException(409, "Auto-fix can only be enabled on an open pull request")
            raw_head = pr.get("head")
            head: dict[str, object] = raw_head if isinstance(raw_head, dict) else {}
            head_sha, head_ref = str(head.get("sha") or ""), str(head.get("ref") or "")
            if not head_sha or not head_ref:
                raise HTTPException(502, "Pull request head commit is unavailable")
            installation_id = await get_github_app_installation_id_for_repo(owner, repo)
            if installation_id is None:
                raise HTTPException(
                    422, "GitHub App installation is unavailable for this repository"
                )
            pr_title = str(pr.get("title") or f"{owner}/{repo}#{number}")
            if thread_id := body.thread_id:
                await authorize_pull_request_thread(thread_id, login, email)
            else:
                thread_id = (
                    await start_pull_request_thread(
                        owner,
                        repo,
                        number,
                        login,
                        email,
                        intent=OpenThreadIntent(intent="open", title=pr_title),
                    )
                ).thread_id
            run_config: dict[str, object] = {
                "source": "dashboard",
                "origin": "dashboard",
                "thread_id": thread_id,
                "github_login": login,
                "pr_number": number,
                **({"user_email": email} if email else {}),
            }
            try:
                watch = await baby_sit.start_watch(
                    pr_ref=GitHubPrRef(
                        owner, repo, number, f"https://github.com/{owner}/{repo}/pull/{number}"
                    ),
                    title=pr_title,
                    head_sha=head_sha,
                    head_ref=head_ref,
                    installation_id=installation_id,
                    thread_id=thread_id,
                    run_config=run_config,
                    source_context=SourceContext(),
                    auto_fix=True,
                    address_comments=body.address_comments,
                )
            except baby_sit.BabySitError as exc:
                raise HTTPException(409, str(exc)) from exc
            return PullRequestActionResult(action=body.action, done=True, auto_fix=watch.summary())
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
