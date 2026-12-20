"""Dashboard API for the repos a user can reach through the GitHub App."""

import logging
import time
from collections.abc import AsyncIterable
from typing import Any, TypedDict

from fastapi import HTTPException
from githubkit.auth import TokenAuthStrategy
from githubkit.exception import RequestError, RequestFailed, RequestTimeout

from openswe.dashboard.profiles import get_valid_access_token
from openswe.github import repo_cache
from openswe.github.http import github_reauth_message
from openswe.github.sdk import GITHUB_API_VERSION, github_sdk

logger = logging.getLogger(__name__)

_SKIPPABLE_INSTALLATION_REPO_STATUS_CODES = frozenset({403, 404})
# How long ``accessible_repo_full_names`` trusts a cached listing. It is an
# authorization boundary (it decides which private PR metadata a person may
# see): installation webhooks clear the cache, so a repo removed from the App
# drops at once, while access lost on GitHub's side, such as leaving an org,
# shows within this window.
ACCESS_FRESH_MS = 60 * 1000
# How long a listing's repositories stand between full sweeps. Within it, a listing
# older than ``ACCESS_FRESH_MS`` is checked against the person's installations alone,
# one call instead of a paginated sweep of each: an installation they lost, as by
# leaving its org, drops at once, and a new one starts a full sweep. Access lost to a
# single repository of an installation they keep shows within this window.
ACCESS_SWEEP_MS = 10 * 60 * 1000


class InstallationAccount(TypedDict):
    login: str | None
    type: str | None


class InstallationSummary(TypedDict):
    id: int
    account: InstallationAccount | None


class RepositorySummary(TypedDict):
    full_name: str
    private: bool
    archived: bool
    installation_id: int


def _github_api_http_exception(status_code: int) -> HTTPException:
    if status_code == 401:
        return HTTPException(401, github_reauth_message())
    if status_code == 403:
        return HTTPException(403, "github API forbidden")
    if status_code == 404:
        return HTTPException(404, "github API resource not found")
    return HTTPException(502, f"github API error ({status_code})")


async def _collect[T](items: AsyncIterable[T], *, cap: int = 1000) -> list[T]:
    out: list[T] = []
    try:
        async for item in items:
            out.append(item)
            if len(out) >= cap:
                break
    except RequestTimeout as exc:
        logger.warning("GitHub API timed out while paginating")
        raise HTTPException(503, "github API request timed out") from exc
    except RequestFailed as exc:
        logger.warning(
            "GitHub API returned an error while paginating",
            extra={"status_code": exc.response.status_code},
        )
        raise _github_api_http_exception(exc.response.status_code) from exc
    except RequestError as exc:
        logger.warning("GitHub API request failed while paginating", exc_info=True)
        raise HTTPException(502, "github API request failed") from exc
    return out


async def fetch_user_installations_and_repos(
    login: str, *, repos: bool = True
) -> tuple[list[InstallationSummary], list[RepositorySummary]]:
    """Resolve the installations and repos a user can access via the GitHub App; only
    the installations, with no repos, unless ``repos``."""
    token = await get_valid_access_token(login)
    if not token:
        raise HTTPException(401, github_reauth_message(login))
    try:
        return await _fetch_with_token(token, repos=repos)
    except HTTPException as exc:
        if exc.status_code != 401:
            raise
        token = await get_valid_access_token(login, force_refresh=True)
        if not token:
            raise HTTPException(401, github_reauth_message(login)) from exc
        try:
            return await _fetch_with_token(token, repos=repos)
        except HTTPException as refreshed_exc:
            if refreshed_exc.status_code == 401:
                raise HTTPException(401, github_reauth_message(login)) from refreshed_exc
            raise


async def _fetch_with_token(
    token: str, *, repos: bool = True
) -> tuple[list[InstallationSummary], list[RepositorySummary]]:
    headers = {"X-GitHub-Api-Version": GITHUB_API_VERSION}
    async with github_sdk(TokenAuthStrategy(token), timeout=10.0, connect_timeout=3.0) as client:
        apps = client.rest(GITHUB_API_VERSION).apps
        records = await _collect(
            client.rest.paginate(
                apps.async_list_installations_for_authenticated_user,
                map_func=lambda response: response.json()["installations"],
                per_page=100,
                headers=headers,
            )
        )
        installations: list[InstallationSummary] = []
        repositories: list[RepositorySummary] = []
        for record in records:
            account = record.get("account")
            installations.append(
                {
                    "id": record["id"],
                    "account": {"login": account.get("login"), "type": account.get("type")}
                    if account
                    else None,
                }
            )
            if not repos:
                continue
            try:
                listed = await _collect(
                    client.rest.paginate(
                        apps.async_list_installation_repos_for_authenticated_user,
                        installation_id=record["id"],
                        map_func=lambda response: response.json()["repositories"],
                        per_page=100,
                        headers=headers,
                    )
                )
            except HTTPException as exc:
                if exc.status_code in _SKIPPABLE_INSTALLATION_REPO_STATUS_CODES:
                    logger.warning(
                        "Skipping inaccessible installation repository list",
                        extra={"installation_id": record["id"], "status_code": exc.status_code},
                    )
                    continue
                raise
            repositories.extend(
                {
                    "full_name": repo["full_name"],
                    "private": repo["private"],
                    "archived": repo.get("archived", False),
                    "installation_id": record["id"],
                }
                for repo in listed
            )
    return installations, repositories


async def build_repo_payload(login: str, *, cache: bool = True) -> dict[str, Any]:
    """List the person's installations and repos from GitHub now, and cache the listing
    unless ``cache`` is false."""
    read_at_ms = int(time.time() * 1000)
    installations, repositories = await fetch_user_installations_and_repos(login)
    payload = {
        "installations": [
            {
                "id": i.get("id"),
                "account": (i.get("account") or {}).get("login"),
                "account_type": (i.get("account") or {}).get("type"),
            }
            for i in installations
        ],
        "repositories": [
            {
                "full_name": r.get("full_name"),
                "private": r.get("private", False),
                "archived": r.get("archived", False),
                "installation_id": r.get("installation_id"),
            }
            for r in repositories
            if r.get("full_name")
        ],
        "swept_at_ms": int(time.time() * 1000),
    }
    if cache:
        await repo_cache.write_cached_repos(login, payload, read_at_ms=read_at_ms)
    return payload


class RepoListing:
    """The repos where Robin is installed that ``login`` can reach, as the dashboard lists
    them.

    Served from the per-login cache (stale-while-revalidate) unless refreshed, because
    the fan-out over every installation takes 10s+ for users with hundreds of
    accessible repos.
    """

    def __init__(self, login: str) -> None:
        self.login = login

    async def payload(self, *, refresh: bool = False) -> dict[str, Any]:
        if not refresh:
            try:
                cached = await repo_cache.read_cached_repos(self.login, strict=True)
            except repo_cache.RepoCacheUnreadable:
                return await build_repo_payload(self.login, cache=False)
            if cached is not None:
                payload, age_ms = cached
                swept_at_ms = payload.get("swept_at_ms")
                if isinstance(swept_at_ms, int):
                    age_ms = time.time() * 1000 - swept_at_ms
                if age_ms > repo_cache.REPO_LIST_FRESH_MS:
                    repo_cache.schedule_repo_cache_refresh(
                        self.login, lambda: build_repo_payload(self.login)
                    )
                return payload
        return await build_repo_payload(self.login)

    async def full_names(self) -> list[str]:
        """``owner/name`` of each repo the listing holds, archived ones left out."""
        return [
            repo["full_name"]
            for repo in (await self.payload()).get("repositories", [])
            if isinstance(repo.get("full_name"), str) and not repo.get("archived")
        ]


async def accessible_repo_full_names(login: str) -> frozenset[str]:
    """Lowercased ``owner/name`` of repos the user can access, bounded by the last full sweep."""
    payload = None
    try:
        cached = await repo_cache.read_cached_repos(login, strict=True)
    except repo_cache.RepoCacheUnreadable:
        cached = None
        payload = await build_repo_payload(login, cache=False)
    if cached is not None:
        listing, age_ms = cached
        swept_at_ms = listing.get("swept_at_ms")
        if isinstance(swept_at_ms, int):
            deadline_ms = swept_at_ms + ACCESS_SWEEP_MS
            if time.time() * 1000 <= deadline_ms:
                payload = listing
                if age_ms > ACCESS_FRESH_MS:
                    payload = await _recheck_installations(login, listing, deadline_ms)
    if payload is None:
        payload = await build_repo_payload(login)
    repositories = payload.get("repositories")
    return frozenset(
        repo["full_name"].lower()
        for repo in (repositories if isinstance(repositories, list) else [])
        if isinstance(repo, dict) and isinstance(repo.get("full_name"), str)
    )


async def _recheck_installations(
    login: str, payload: dict[str, Any], deadline_ms: int
) -> dict[str, Any] | None:
    """Drop lost installations or return ``None`` if a full sweep is needed."""
    repositories = payload.get("repositories")
    if not isinstance(repositories, list) or not all(
        isinstance(repo, dict) and isinstance(repo.get("installation_id"), int)
        for repo in repositories
    ):
        return None
    installations, _ = await fetch_user_installations_and_repos(login, repos=False)
    current = {installation["id"] for installation in installations}
    known = payload.get("installations")
    if not isinstance(known, list) or current - {
        entry.get("id") for entry in known if isinstance(entry, dict)
    }:
        return None
    rechecked = {
        **payload,
        "installations": [entry for entry in known if entry.get("id") in current],
        "repositories": [repo for repo in repositories if repo["installation_id"] in current],
    }
    # An installation webhook may have forgotten the listing while GitHub answered; its
    # repositories are then stale, and a full sweep replaces them.
    if not await repo_cache.recheck_cached_repos(login, payload, rechecked):
        return None
    return rechecked if time.time() * 1000 <= deadline_ms else None
