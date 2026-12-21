"""Act on a pull request using the signed-in user's GitHub permissions."""

import logging
import re
from collections.abc import Collection
from typing import Annotated, ClassVar, Literal

import httpx2
from fastapi import HTTPException
from pydantic import BaseModel, Field, ValidationError

from openswe.github.http import (
    GITHUB_API_BASE,
    GITHUB_GRAPHQL,
    GitHubClient,
    GitHubError,
    GraphQLError,
    github_request,
)
from openswe.github.pull_request_status import (
    AutoFixSummary,
    BackgroundMergePending,
    BackgroundMergeRefused,
    MergeOutcome,
    PullRequestClient,
    pull_request_identity,
)
from openswe.github.repo_merge_methods import MergeMethod
from openswe.github.squash_message import GitHubUser, SquashSource

logger = logging.getLogger(__name__)

PullRequestActionName = Literal[
    "merge",
    "enable-auto-merge",
    "disable-auto-merge",
    "enable-auto-fix",
    "disable-auto-fix",
    "close",
    "mark-ready",
    "update-branch",
]
_COMMENTS_PER_PAGE = 100

# REST cannot clear the draft flag, so marking a PR ready has to go through GraphQL.
_READY_MUTATION = """
mutation MarkPullRequestReady($pullRequestId: ID!) {
  markPullRequestReadyForReview(input: {pullRequestId: $pullRequestId}) {
    pullRequest {
      isDraft
    }
  }
}
"""


class PullRequestActionResult(BaseModel):
    action: PullRequestActionName
    done: bool
    auto_merge: bool = False
    in_merge_queue: bool = False
    auto_fix: AutoFixSummary | None = None


def _graphql_error_message(payload: dict[str, object]) -> str | None:
    errors = payload.get("errors")
    if isinstance(errors, list):
        for error in errors:
            if not isinstance(error, dict):
                continue
            message = error.get("message")
            if isinstance(message, str) and message:
                return message
    return None


def _node(payload: dict[str, object], *keys: str) -> dict[str, object] | None:
    current: object = payload
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current if isinstance(current, dict) else None


class _PullRequestActionBase(BaseModel):
    transport_failure: ClassVar[str]
    invalid_response: ClassVar[str]
    unconfirmed: ClassVar[str]

    async def perform(
        self, client: httpx2.AsyncClient, owner: str, repo: str, number: int
    ) -> MergeOutcome | None:
        """Act on the PR; a merge reports its confirmed GitHub outcome."""
        raise NotImplementedError

    async def _request(
        self,
        client: httpx2.AsyncClient,
        method: str,
        url: str,
        payload: dict[str, object] | None = None,
    ) -> tuple[httpx2.Response, dict[str, object]]:
        try:
            if payload is None:
                response = await github_request(client, method, url, max_retries=0)
            else:
                response = await github_request(client, method, url, max_retries=0, json=payload)
        except httpx2.HTTPError as exc:
            raise HTTPException(502, self.transport_failure) from exc
        try:
            parsed = response.json()
        except ValueError as exc:
            raise HTTPException(502, self.invalid_response) from exc
        if not isinstance(parsed, dict):
            raise HTTPException(502, self.invalid_response)
        return response, parsed

    def _refusal(self, response: httpx2.Response, payload: dict[str, object]) -> HTTPException:
        message = payload.get("message")
        return HTTPException(
            response.status_code if 400 <= response.status_code < 500 else 502,
            message if isinstance(message, str) and message else self.unconfirmed,
        )

    async def _confirm(
        self,
        client: httpx2.AsyncClient,
        method: str,
        url: str,
        payload: dict[str, object],
        field: str,
        expected: object,
    ) -> None:
        response, parsed = await self._request(client, method, url, payload)
        if not response.is_success or parsed.get(field) != expected:
            raise self._refusal(response, parsed)


_MERGEABLE_NOW = re.compile(r"\b(clean|unstable) status\b", re.IGNORECASE)


class MergeAction(_PullRequestActionBase):
    action: Literal["merge", "enable-auto-merge"]
    sha: str = Field(pattern=r"^[0-9a-fA-F]{40,64}$")
    merge_method: MergeMethod
    auto_merge: bool = False
    resolve_conversations: bool = False
    resolve_thread_ids: list[str] = Field(default_factory=list, max_length=1000)
    bypass_rules: bool = False
    queue_only: bool = False

    transport_failure: ClassVar[str] = (
        "Could not confirm merge. Refresh to check the PR before retrying."
    )
    invalid_response: ClassVar[str] = (
        "GitHub returned an invalid merge response. Refresh to check the PR."
    )
    unconfirmed: ClassVar[str] = "GitHub did not confirm the merge."

    async def perform(
        self, client: httpx2.AsyncClient, owner: str, repo: str, number: int
    ) -> MergeOutcome:
        if self.queue_only and self.bypass_rules:
            raise HTTPException(422, "Queue entry cannot bypass repository rules.")
        if self.action == "enable-auto-merge" and self.bypass_rules:
            raise HTTPException(422, "Auto-merge cannot bypass repository rules.")
        pull = GitHubClient(client).repo(owner, repo).pull_request(number)
        resolved: list[str] = []
        thread_ids = (
            self.resolve_thread_ids if "resolve_thread_ids" in self.model_fields_set else None
        )
        if not self.bypass_rules and (
            thread_ids or (thread_ids is None and self.resolve_conversations)
        ):
            current = await pull.pull()
            head = current.get("head")
            if not isinstance(head, dict) or head.get("sha") != self.sha:
                raise HTTPException(
                    409, "The PR head changed. Refresh before resolving conversations."
                )
            if (
                current.get("state") != "open"
                or current.get("draft") is not False
                or current.get("mergeable") is not True
            ):
                raise HTTPException(
                    409, "The PR is not ready to merge. No conversations were resolved."
                )
            result = await resolve_review_threads(pull, thread_ids)
            resolved = result.resolved
            if result.failed:
                raise HTTPException(
                    502,
                    f"Could not resolve {len(result.failed)} conversations; nothing was merged. "
                    f"{len(resolved)} conversations were already resolved; review them on GitHub before retrying.",
                )
        try:
            return await self._merge(client, owner, repo, number, pull)
        except HTTPException as exc:
            if resolved:
                raise HTTPException(
                    exc.status_code,
                    f"{exc.detail} {len(resolved)} conversations were already resolved; "
                    "review them on GitHub before retrying.",
                ) from exc
            raise

    async def _merge(
        self,
        client: httpx2.AsyncClient,
        owner: str,
        repo: str,
        number: int,
        pull: PullRequestClient,
    ) -> MergeOutcome:
        if self.queue_only:
            return await self._enable_auto_merge(pull, None)
        message = (
            await self._squash_message(client, owner, repo, number)
            if self.merge_method == "squash"
            else None
        )
        if self.action == "enable-auto-merge":
            return await self._enable_auto_merge(pull, message)
        if self.bypass_rules:
            return await self._merge_now(client, pull, owner, repo, number, message)
        if self.auto_merge:
            try:
                return await self._enable_auto_merge(pull, message)
            except HTTPException as exc:
                if exc.status_code != 422 or not _MERGEABLE_NOW.search(str(exc.detail)):
                    raise
            return await self._merge_now(client, pull, owner, repo, number, message)
        try:
            return await self._merge_now(client, pull, owner, repo, number, message)
        except HTTPException as refusal:
            if refusal.status_code != 405:
                raise
            try:
                return await self._enable_auto_merge(pull, message)
            except HTTPException as exc:
                raise refusal from exc

    async def _enable_auto_merge(
        self, pull: PullRequestClient, message: str | None
    ) -> Literal["auto_merge", "queued"]:
        try:
            return await pull.enable_auto_merge(
                sha=self.sha,
                method=self.merge_method,
                commit_message=message,
                queue_only=self.queue_only,
            )
        except GitHubError as exc:
            raise HTTPException(exc.response.status_code, exc.message) from exc
        except (GraphQLError, BackgroundMergeRefused) as exc:
            raise HTTPException(422, exc.message) from exc
        except BackgroundMergePending as exc:
            raise HTTPException(
                504, "GitHub is still processing queue entry. Refresh to check the PR."
            ) from exc
        except (httpx2.HTTPError, ValueError) as exc:
            intent = "queue entry" if self.queue_only else "auto-merge"
            raise HTTPException(
                502, f"Could not confirm {intent}. Refresh before retrying."
            ) from exc

    async def _merge_now(
        self,
        client: httpx2.AsyncClient,
        pull: PullRequestClient,
        owner: str,
        repo: str,
        number: int,
        message: str | None,
    ) -> Literal["merged", "queued"]:
        payload: dict[str, object] = {"sha": self.sha, "merge_method": self.merge_method}
        if message is not None:
            payload["commit_message"] = message
        response, parsed = await self._request(
            client,
            "PUT",
            f"{GITHUB_API_BASE}/repos/{owner}/{repo}/pulls/{number}/merge",
            payload,
        )
        if response.is_success and parsed.get("merged") is True:
            return "merged"
        refusal = self._refusal(response, parsed)
        if response.is_success or not PullRequestClient.merges_only_in_background(
            str(refusal.detail)
        ):
            raise refusal
        try:
            return await pull.merge_in_background(
                sha=self.sha,
                method=self.merge_method,
                commit_message=message,
                bypass_rules=self.bypass_rules,
            )
        except GitHubError as exc:
            status = exc.response.status_code
            raise HTTPException(status if 400 <= status < 500 else 502, exc.message) from exc
        except BackgroundMergeRefused as exc:
            raise HTTPException(422, exc.message) from exc
        except BackgroundMergePending as exc:
            raise HTTPException(
                504, "GitHub is still merging this pull request. Refresh to check it."
            ) from exc
        except (httpx2.HTTPError, ValueError) as exc:
            raise HTTPException(502, self.transport_failure) from exc

    async def _squash_message(
        self, client: httpx2.AsyncClient, owner: str, repo: str, number: int
    ) -> str | None:
        source = await SquashSource.fetch(client, owner, repo, number)
        if source is None:
            return None
        try:
            response = await github_request(client, "GET", f"{GITHUB_API_BASE}/user")
            response.raise_for_status()
            merger = GitHubUser.model_validate(response.json()).login
        except httpx2.HTTPError, ValueError, ValidationError:
            logger.warning(
                "Could not read the merging user; keeping them as a co-author",
                extra={"pr_repo_full_name": f"{owner}/{repo}", "pr_number": number},
                exc_info=True,
            )
            merger = None
        return source.message(merger)


class CloseAction(_PullRequestActionBase):
    action: Literal["close"]
    reason: str = Field(default="", max_length=65_536)

    transport_failure: ClassVar[str] = (
        "Could not confirm close. Refresh to check the PR before retrying."
    )
    invalid_response: ClassVar[str] = (
        "GitHub returned an invalid close response. Refresh to check the PR."
    )
    unconfirmed: ClassVar[str] = "GitHub did not confirm the close."

    async def _latest_comment_body(
        self, client: httpx2.AsyncClient, owner: str, repo: str, number: int
    ) -> str | None:
        issue_url = f"{GITHUB_API_BASE}/repos/{owner}/{repo}/issues/{number}"
        response, issue = await self._request(client, "GET", issue_url)
        if not response.is_success:
            raise self._refusal(response, issue)
        count = issue.get("comments")
        if not isinstance(count, int) or count < 1:
            return None
        last_page = (count + _COMMENTS_PER_PAGE - 1) // _COMMENTS_PER_PAGE
        try:
            listed = await github_request(
                client,
                "GET",
                f"{issue_url}/comments?per_page={_COMMENTS_PER_PAGE}&page={last_page}",
                max_retries=0,
            )
            comments = listed.json()
        except (httpx2.HTTPError, ValueError) as exc:
            raise HTTPException(502, self.transport_failure) from exc
        if not listed.is_success or not isinstance(comments, list) or not comments:
            logger.warning(
                "Could not read the latest pull request comment",
                extra={"pr_repo_full_name": f"{owner}/{repo}", "pr_number": number},
            )
            raise HTTPException(502, self.transport_failure)
        last = comments[-1]
        body = last.get("body") if isinstance(last, dict) else None
        return body.strip() if isinstance(body, str) else None

    async def perform(self, client: httpx2.AsyncClient, owner: str, repo: str, number: int) -> None:
        reason = self.reason.strip()
        # A retry after a failed close must not post the same reason twice.
        if reason and await self._latest_comment_body(client, owner, repo, number) != reason:
            response, payload = await self._request(
                client,
                "POST",
                f"{GITHUB_API_BASE}/repos/{owner}/{repo}/issues/{number}/comments",
                {"body": reason},
            )
            if not response.is_success:
                raise self._refusal(response, payload)
        await self._confirm(
            client,
            "PATCH",
            f"{GITHUB_API_BASE}/repos/{owner}/{repo}/pulls/{number}",
            {"state": "closed"},
            "state",
            "closed",
        )


class MarkReadyAction(_PullRequestActionBase):
    action: Literal["mark-ready"]

    transport_failure: ClassVar[str] = (
        "Could not confirm the change. Refresh to check the PR before retrying."
    )
    invalid_response: ClassVar[str] = (
        "GitHub returned an invalid response. Refresh to check the PR."
    )
    unconfirmed: ClassVar[str] = "GitHub did not confirm the pull request is ready for review."

    async def perform(self, client: httpx2.AsyncClient, owner: str, repo: str, number: int) -> None:
        response, pull = await self._request(
            client, "GET", f"{GITHUB_API_BASE}/repos/{owner}/{repo}/pulls/{number}"
        )
        if not response.is_success:
            raise self._refusal(response, pull)
        if pull.get("state") == "closed":
            raise HTTPException(
                409, "This pull request is closed and cannot be marked ready for review."
            )
        node_id = pull.get("node_id")
        if not isinstance(node_id, str) or not node_id:
            raise HTTPException(502, self.invalid_response)
        if pull.get("draft") is False:
            return
        await self._mark_ready(client, node_id)

    async def _mark_ready(self, client: httpx2.AsyncClient, node_id: str) -> None:
        response, payload = await self._request(
            client,
            "POST",
            GITHUB_GRAPHQL,
            {"query": _READY_MUTATION, "variables": {"pullRequestId": node_id}},
        )
        message = _graphql_error_message(payload)
        if message is not None or not response.is_success:
            raise HTTPException(
                response.status_code if 400 <= response.status_code < 500 else 502,
                message or self.unconfirmed,
            )
        ready = _node(payload, "data", "markPullRequestReadyForReview", "pullRequest")
        if ready is None or ready.get("isDraft") is not False:
            raise HTTPException(502, self.unconfirmed)


class UpdateBranchAction(_PullRequestActionBase):
    action: Literal["update-branch"]
    sha: str = Field(pattern=r"^[0-9a-fA-F]{40,64}$")

    transport_failure: ClassVar[str] = (
        "Could not confirm the branch update. Refresh to check the PR before retrying."
    )
    invalid_response: ClassVar[str] = (
        "GitHub returned an invalid branch update response. Refresh to check the PR."
    )
    unconfirmed: ClassVar[str] = "GitHub did not accept the branch update."

    async def perform(self, client: httpx2.AsyncClient, owner: str, repo: str, number: int) -> None:
        # GitHub queues the merge and answers 202; expected_head_sha refuses a stale view.
        response, payload = await self._request(
            client,
            "PUT",
            f"{GITHUB_API_BASE}/repos/{owner}/{repo}/pulls/{number}/update-branch",
            {"expected_head_sha": self.sha},
        )
        if not response.is_success:
            raise self._refusal(response, payload)


class DisableAutoMergeAction(_PullRequestActionBase):
    action: Literal["disable-auto-merge"]

    async def perform(self, client: httpx2.AsyncClient, owner: str, repo: str, number: int) -> None:
        pull = GitHubClient(client).repo(owner, repo).pull_request(number)
        try:
            await pull.disable_auto_merge()
        except GitHubError as exc:
            raise HTTPException(exc.response.status_code, exc.message) from exc
        except GraphQLError as exc:
            raise HTTPException(422, exc.message) from exc
        except (httpx2.HTTPError, ValueError) as exc:
            raise HTTPException(
                502, "Could not confirm auto-merge was disabled. Refresh before retrying."
            ) from exc


class AutoFixAction(BaseModel):
    action: Literal["enable-auto-fix", "disable-auto-fix"]
    thread_id: str | None = Field(default=None, max_length=200)
    address_comments: bool = True


PullRequestAction = Annotated[
    MergeAction
    | DisableAutoMergeAction
    | AutoFixAction
    | CloseAction
    | MarkReadyAction
    | UpdateBranchAction,
    Field(discriminator="action"),
]


_RESOLVE_THREAD_MUTATION = """
mutation ResolveReviewThread($threadId: ID!) {
  resolveReviewThread(input: {threadId: $threadId}) {
    thread {
      isResolved
    }
  }
}
"""


class ResolveReviewThreads(BaseModel):
    thread_ids: list[str] = Field(min_length=1, max_length=500)


class ResolveReviewThreadsResult(BaseModel):
    resolved: list[str]
    failed: list[str]


async def _resolve_review_thread(client: httpx2.AsyncClient, thread_id: str) -> bool:
    try:
        response = await github_request(
            client,
            "POST",
            GITHUB_GRAPHQL,
            json={"query": _RESOLVE_THREAD_MUTATION, "variables": {"threadId": thread_id}},
        )
        payload = response.json()
    except httpx2.HTTPError, ValueError:
        logger.warning(
            "Failed to resolve review thread",
            extra={"review_thread_id": thread_id},
            exc_info=True,
        )
        return False
    if not isinstance(payload, dict):
        logger.warning("Unexpected resolve response", extra={"review_thread_id": thread_id})
        return False
    thread = _node(payload, "data", "resolveReviewThread", "thread")
    if thread is None or thread.get("isResolved") is not True:
        logger.warning(
            "GitHub did not resolve review thread",
            extra={
                "review_thread_id": thread_id,
                "github_error": _graphql_error_message(payload),
            },
        )
        return False
    return True


async def resolve_review_threads(
    pull: PullRequestClient, thread_ids: Collection[str] | None = None
) -> ResolveReviewThreadsResult:
    """Resolve ``thread_ids`` among this PR's open threads, or all of them when ``None``."""
    owner, repo, number = pull.repo.owner, pull.repo.name, pull.number
    if pull_request_identity({"repo_full_name": f"{owner}/{repo}", "number": number}) is None:
        raise HTTPException(422, "invalid pull request")
    threads = await pull.unresolved_threads()
    if threads is None:
        logger.warning(
            "Review threads unavailable for resolve",
            extra={"pr_repo_full_name": f"{owner}/{repo}", "pr_number": number},
        )
        raise HTTPException(502, "GitHub did not return the review threads")
    open_ids = {
        thread_id
        for thread in threads
        if isinstance(thread_id := thread.get("thread_id"), str) and thread_id
    }
    wanted = open_ids if thread_ids is None else dict.fromkeys(thread_ids)
    resolved: list[str] = []
    failed: list[str] = []
    # Serial on purpose: GitHub's secondary rate limit punishes concurrent mutations.
    for thread_id in wanted:
        if thread_id not in open_ids:
            continue
        resolved_now = await _resolve_review_thread(pull.repo.github.http, thread_id)
        (resolved if resolved_now else failed).append(thread_id)
    return ResolveReviewThreadsResult(resolved=resolved, failed=failed)


async def act_on_pull_request(
    pull: PullRequestClient, action: PullRequestAction
) -> PullRequestActionResult:
    owner, repo, number = pull.repo.owner, pull.repo.name, pull.number
    if pull_request_identity({"repo_full_name": f"{owner}/{repo}", "number": number}) is None:
        raise HTTPException(422, "invalid pull request")
    if not isinstance(action, _PullRequestActionBase):
        raise HTTPException(422, f"Unsupported pull request action: {action.action}")
    try:
        outcome = await action.perform(pull.repo.github.http, owner, repo, number)
    except HTTPException as exc:
        logger.warning(
            "Pull request action failed",
            extra={
                "pr_repo_full_name": f"{owner}/{repo}",
                "pr_number": number,
                "pr_action": action.action,
                "status_code": exc.status_code,
                "error_detail": exc.detail,
            },
            exc_info=exc.__cause__ is not None,
        )
        raise
    return PullRequestActionResult(
        action=action.action,
        done=True,
        # Older clients must also keep queued PRs open until GitHub merges them.
        auto_merge=outcome in {"auto_merge", "queued"},
        in_merge_queue=outcome == "queued",
    )
