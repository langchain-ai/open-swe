"""GitHub App installation token generation."""

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from functools import partial
from urllib.parse import quote

import httpx2
from githubkit.auth import AppAuthStrategy
from githubkit.exception import RequestError, RequestFailed
from githubkit_schemas.v2022_11_28.types import (
    AppInstallationsInstallationIdAccessTokensPostBodyType,
    AppPermissionsType,
)
from pydantic import TypeAdapter

from openswe.config import ENV
from openswe.github.http import GitHubAppNotInstalled, GitHubAppUnavailable
from openswe.github.metering import MeteredTransport
from openswe.github.sdk import GITHUB_API_VERSION, github_sdk
from openswe.run_config import RunConfig
from openswe.utils import ttl_cache

logger = logging.getLogger(__name__)

GITHUB_APP_ID = ENV.GITHUB_APP_ID.get()
GITHUB_APP_PRIVATE_KEY = ENV.GITHUB_APP_PRIVATE_KEY.get()
GITHUB_APP_INSTALLATION_ID = ENV.GITHUB_APP_INSTALLATION_ID.get()

# Installation tokens are valid for 1 hour. Reuse a minted token until it is
# within this window of expiring so chat/review requests don't pay a fresh
# JWT-sign + GitHub round-trip every message. A caller that keeps the token for
# longer asks for more with ``min_lifetime``.
_TOKEN_CACHE_MARGIN = timedelta(minutes=10)
PermissionMap = Mapping[str, str]
PermissionKey = tuple[tuple[str, str], ...]
ScopeKey = tuple[str, tuple[int, ...], tuple[str, ...], PermissionKey]

# scope key -> (token, expires_at, parsed expiry).
_TOKEN_CACHE: dict[ScopeKey, tuple[str, str | None, datetime]] = {}
# Installation-wide tokens minted only because a caller needed more life than the shared
# one had left. Kept apart so they never replace the token replicas share.
_LONGER_LIVED: dict[ScopeKey, tuple[str, str | None, datetime]] = {}

# GitHub ETags vary by token, so replicas that each mint their own installation token
# never revalidate one another's cached responses. Installation-wide tokens are shared,
# encrypted, through the cache every replica reads; narrowed tokens stay in-process.
_SHARED_TOKEN_PREFIX = "openswe:github-app-token:v1:"
_SHARED_TOKEN_READ_TIMEOUT = 0.25
_SHARED_TOKEN_WRITE_TIMEOUT = 2.0
# Replicas reach the refresh margin together and each mints; the last write wins. Each
# replica re-reads the shared token this often and adopts it, so they converge again.
_SHARED_TOKEN_RECHECK_SECONDS = 60.0
# scope key -> monotonic time this replica last read the shared token. A key it never read
# is due at once: the monotonic clock starts near zero on a freshly booted host.
_SHARED_TOKEN_CHECKED: dict[ScopeKey, float] = {}


def normalize_permissions(permissions: PermissionMap | None) -> PermissionKey:
    """Return a stable, hashable permission scope key."""
    if not permissions:
        return ()
    return tuple(sorted((str(k), str(v)) for k, v in permissions.items() if str(k) and str(v)))


def _scope_key(
    installation_id: str,
    repository_ids: Sequence[int] | None,
    repositories: Sequence[str] | None,
    permissions: PermissionMap | None = None,
) -> ScopeKey:
    """Cache key segregating installation, repo, and permission-scoped tokens."""
    ids = tuple(sorted(int(i) for i in repository_ids)) if repository_ids else ()
    names = tuple(sorted(str(r) for r in repositories)) if repositories else ()
    return installation_id, ids, names, normalize_permissions(permissions)


def _parse_expiry(expires_at: object) -> datetime | None:
    """Best-effort parse of a GitHub ``expires_at`` ISO timestamp to a UTC datetime."""
    if not isinstance(expires_at, str):
        return None
    raw = expires_at.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _cached_token(
    key: ScopeKey,
    *,
    now: datetime,
    min_lifetime: timedelta,
    kept: dict[ScopeKey, tuple[str, str | None, datetime]] = _TOKEN_CACHE,
) -> tuple[str, str | None] | None:
    cached = kept.get(key)
    if cached is None:
        return None
    token, expires_at, expires = cached
    if now + min_lifetime < expires:
        return token, expires_at
    if now + _TOKEN_CACHE_MARGIN >= expires:
        kept.pop(key, None)
    return None


def _shares(key: ScopeKey) -> bool:
    """Whether the token for ``key`` is installation-wide, so every replica can use it."""
    _, ids, names, permissions = key
    return not ids and not names and not permissions


async def _shared_token(
    key: ScopeKey, *, min_lifetime: timedelta
) -> tuple[str, str | None, datetime] | None:
    """An installation token another replica minted, if it has ``min_lifetime`` left."""
    from langgraph_api.cache import cache_get

    from openswe.encryption import decrypt_token

    try:
        async with asyncio.timeout(_SHARED_TOKEN_READ_TIMEOUT):
            value: object = await cache_get(_SHARED_TOKEN_PREFIX + key[0])
    except Exception:
        logger.warning("Shared GitHub App token read failed", exc_info=True)
        return None
    if not isinstance(value, dict):
        return None
    sealed, expires_at = value.get("token"), value.get("expires_at")
    expires = _parse_expiry(expires_at)
    if not isinstance(sealed, str) or not isinstance(expires_at, str) or expires is None:
        return None
    if datetime.now(UTC) + min_lifetime >= expires:
        return None
    token = decrypt_token(sealed)
    return (token, expires_at, expires) if token else None


async def _share_token(key: ScopeKey, token: str, expires_at: str, expires: datetime) -> None:
    """Offer a freshly minted installation token to the other replicas until it expires."""
    from langgraph_api.cache import cache_set

    from openswe.encryption import EncryptionKeyMissingError, encrypt_token

    ttl = expires - datetime.now(UTC) - _TOKEN_CACHE_MARGIN
    if ttl <= timedelta(0):
        return
    try:
        sealed = encrypt_token(token)
    except EncryptionKeyMissingError:
        return
    try:
        async with asyncio.timeout(_SHARED_TOKEN_WRITE_TIMEOUT):
            await cache_set(
                _SHARED_TOKEN_PREFIX + key[0], {"token": sealed, "expires_at": expires_at}, ttl
            )
    except Exception:
        logger.warning("Shared GitHub App token write failed", exc_info=True)


def clear_app_token_cache() -> None:
    """Drop all cached installation tokens (test/maintenance hook)."""
    _TOKEN_CACHE.clear()
    _LONGER_LIVED.clear()
    _SHARED_TOKEN_CHECKED.clear()


def _app_auth() -> AppAuthStrategy:
    return AppAuthStrategy(GITHUB_APP_ID, GITHUB_APP_PRIVATE_KEY.replace("\\n", "\n"))


class AppInstallations:
    """Which App installation covers each organization and repository, kept for a while.

    Every ``GitHubClient.as_app(owner, repo)`` and every org membership read asks, so each
    lookup used to cost a GitHub round trip. A reinstall moves an owner to a new
    installation: installation webhooks forget every kept answer on the replica they
    reach, and a caller whose token can't be minted forgets its answer and asks again.
    A failed lookup is never kept.
    """

    TTL_SECONDS = 600
    REPO_KEY = "github-app-installation:{}/{}"
    ORG_KEY = "github-app-installation:{}"

    def __init__(self) -> None:
        self._keys: set[str] = set()

    async def for_repo(self, owner: str, repo: str, *, strict: bool = False) -> int | None:
        owner, repo = owner.strip(), repo.strip()
        if not owner or not repo:
            return None
        return await self._lookup(
            self.REPO_KEY.format(owner.lower(), repo.lower()),
            partial(self._ask_github_for_repo, owner, repo),
            {"owner": owner, "repo": repo},
            strict=strict,
        )

    async def for_org(self, org: str, *, strict: bool = False) -> int | None:
        org = org.strip()
        if not org:
            return None
        return await self._lookup(
            self.ORG_KEY.format(org.lower()),
            partial(self._ask_github_for_org, org),
            {"org": org},
            strict=strict,
        )

    async def forget(self, owner: str, repo: str | None = None) -> None:
        """Forget the kept installation on ``owner/repo``, or on the ``owner`` org."""
        owner = owner.strip().lower()
        ttl_cache.invalidate(
            self.ORG_KEY.format(owner)
            if repo is None
            else self.REPO_KEY.format(owner, repo.strip().lower())
        )

    async def forget_all(self) -> None:
        for key in self._keys:
            ttl_cache.invalidate(key)
        self._keys.clear()

    async def _lookup(
        self,
        key: str,
        ask: Callable[[], Awaitable[int]],
        extra: Mapping[str, str],
        *,
        strict: bool,
    ) -> int | None:
        """The installation id, or ``None`` when it can't be had. With ``strict`` that
        raises instead: :class:`GitHubAppNotInstalled` only when GitHub answers 404."""
        if not GITHUB_APP_ID or not GITHUB_APP_PRIVATE_KEY:
            if strict:
                raise GitHubAppUnavailable("GitHub App is not configured")
            return None
        self._keys.add(key)
        try:
            return await ttl_cache.cached(key, self.TTL_SECONDS, ask, serve_stale=False)
        except Exception as exc:
            logger.warning(
                "Failed to resolve GitHub App installation", extra=dict(extra), exc_info=True
            )
            if not strict:
                return None
            status = exc.response.status_code if isinstance(exc, RequestFailed) else None
            if status == 404:
                where = "/".join(extra.values())
                raise GitHubAppNotInstalled(f"no GitHub App installation on {where}") from exc
            retryable = isinstance(exc, RequestError) or status == 429 or (status or 0) >= 500
            raise GitHubAppUnavailable(
                "GitHub App installation lookup failed", retryable=retryable
            ) from exc

    @classmethod
    async def _ask_github_for_repo(cls, owner: str, repo: str) -> int:
        async with github_sdk(_app_auth()) as client:
            response = await client.rest(GITHUB_API_VERSION).apps.async_get_repo_installation(
                quote(owner, safe=""), quote(repo, safe="")
            )
        return cls._installation_id(response.json())

    @classmethod
    async def _ask_github_for_org(cls, org: str) -> int:
        async with github_sdk(_app_auth()) as client:
            response = await client.rest(GITHUB_API_VERSION).apps.async_get_org_installation(
                quote(org, safe="")
            )
        return cls._installation_id(response.json())

    @staticmethod
    def _installation_id(payload: object) -> int:
        installation_id = payload.get("id") if isinstance(payload, dict) else None
        if not isinstance(installation_id, int) or installation_id <= 0:
            raise ValueError("GitHub answered without an installation id")
        return installation_id


INSTALLATIONS = AppInstallations()


async def get_github_app_installation_id_for_org(org: str, *, strict: bool = False) -> int | None:
    """Resolve the GitHub App installation for an organization."""
    return await INSTALLATIONS.for_org(org, strict=strict)


async def get_github_app_installation_id_for_repo(
    owner: str, repo: str, *, strict: bool = False
) -> int | None:
    """Resolve the GitHub App installation that can access a repository."""
    return await INSTALLATIONS.for_repo(owner, repo, strict=strict)


async def get_github_app_installation_token(
    *,
    installation_id: str | int | None = None,
    repository_ids: Sequence[int] | None = None,
    repositories: Sequence[str] | None = None,
    permissions: PermissionMap | None = None,
    log_errors: bool = True,
    raise_errors: bool = False,
) -> str | None:
    """Exchange the GitHub App JWT for an installation access token."""
    token, _ = await get_github_app_installation_token_with_expiry(
        installation_id=installation_id,
        repository_ids=repository_ids,
        repositories=repositories,
        permissions=permissions,
        log_errors=log_errors,
        raise_errors=raise_errors,
    )
    return token


async def _local_dev_token() -> str | None:
    """Under `langgraph dev`, the `gh` CLI stands in for an unconfigured App."""
    from openswe.dashboard.dev_login import gh_token

    return await gh_token()


async def get_github_app_installation_token_with_expiry(
    *,
    installation_id: str | int | None = None,
    repository_ids: Sequence[int] | None = None,
    repositories: Sequence[str] | None = None,
    permissions: PermissionMap | None = None,
    log_errors: bool = True,
    raise_errors: bool = False,
    min_lifetime: timedelta = _TOKEN_CACHE_MARGIN,
    force_refresh: bool = False,
) -> tuple[str | None, str | None]:
    """Exchange the GitHub App JWT for an installation access token and its expiry.

    A cached token is returned only while it has more than ``min_lifetime`` left.
    """
    try:
        cfg = RunConfig.from_runtime()
    except RuntimeError:
        cfg = None
    if cfg is not None and not cfg.github_linked:
        raise PermissionError(
            "Threads without a linked GitHub account cannot use GitHub App credentials"
        )
    resolved_installation_id = str(
        GITHUB_APP_INSTALLATION_ID if installation_id is None else installation_id
    ).strip()
    if (
        not GITHUB_APP_ID
        or not GITHUB_APP_PRIVATE_KEY
        or not resolved_installation_id.isdigit()
        or int(resolved_installation_id) <= 0
    ):
        if permissions is None:
            local_token = await _local_dev_token()
            if local_token:
                return local_token, None
        logger.debug("GitHub App env vars not fully configured, skipping app token")
        if raise_errors:
            raise GitHubAppUnavailable("GitHub App is not configured")
        return None, None

    key = _scope_key(resolved_installation_id, repository_ids, repositories, permissions)
    now = datetime.now(UTC)
    longer_lived = _shares(key) and min_lifetime > _TOKEN_CACHE_MARGIN and not force_refresh
    kept = _LONGER_LIVED if longer_lived else _TOKEN_CACHE
    previous = kept.get(key)
    if not force_refresh:
        checked = False
        if (
            _shares(key)
            and not longer_lived
            and time.monotonic()
            >= _SHARED_TOKEN_CHECKED.get(key, -math.inf) + _SHARED_TOKEN_RECHECK_SECONDS
        ):
            checked = True
            _SHARED_TOKEN_CHECKED[key] = time.monotonic()
            if shared := await _shared_token(key, min_lifetime=min_lifetime):
                _TOKEN_CACHE[key] = shared
        cached = _cached_token(key, now=now, min_lifetime=min_lifetime)
        if cached is None and longer_lived:
            cached = _cached_token(key, now=now, min_lifetime=min_lifetime, kept=_LONGER_LIVED)
        if cached is not None:
            return cached
        if (
            _shares(key)
            and not checked
            and (shared := await _shared_token(key, min_lifetime=min_lifetime))
        ):
            _TOKEN_CACHE[key] = shared
            return shared[0], shared[1]

    body: AppInstallationsInstallationIdAccessTokensPostBodyType = {}
    if repository_ids:
        body["repository_ids"] = list(repository_ids)
    elif repositories:
        body["repositories"] = list(repositories)
    permission_key = normalize_permissions(permissions)
    try:
        if permission_key:
            body["permissions"] = TypeAdapter(AppPermissionsType).validate_python(
                dict(permission_key), extra="forbid"
            )
        async with github_sdk(_app_auth()) as client:
            response = await client.rest(
                GITHUB_API_VERSION
            ).apps.async_create_installation_access_token(int(resolved_installation_id), data=body)
            data = response.json()
            token, expires_at = data.get("token"), data.get("expires_at")
            parsed = _parse_expiry(expires_at)
            if kept.get(key) is not previous:
                newer = _cached_token(
                    key, now=datetime.now(UTC), min_lifetime=min_lifetime, kept=kept
                )
                if newer is not None:
                    return newer
            if isinstance(token, str) and token:
                MeteredTransport.remember_installation(token, int(resolved_installation_id))
            if isinstance(token, str) and token and parsed is not None:
                kept[key] = (token, expires_at, parsed)
                # Replacing the shared token early would split replicas across two tokens,
                # and so two sets of ETags, until the older one aged out.
                if _shares(key) and not longer_lived and isinstance(expires_at, str):
                    await _share_token(key, token, expires_at, parsed)
                    _SHARED_TOKEN_CHECKED[key] = time.monotonic()
            return token, expires_at
    except Exception as exc:
        if log_errors:
            logger.exception("Failed to get GitHub App installation token")
        else:
            logger.debug("Failed to get GitHub App installation token", exc_info=True)
        if raise_errors:
            retryable = gone = False
            if isinstance(exc, RequestFailed):
                response = exc.response.raw_response
                gone = response.status_code == 404
                retryable = (
                    response.status_code == 429
                    or 500 <= response.status_code < 600
                    or (
                        response.status_code == 403
                        and (
                            response.headers.get("X-RateLimit-Remaining") == "0"
                            or "Retry-After" in response.headers
                            or "rate limit" in response.text.lower()
                        )
                    )
                )
            elif isinstance(exc, RequestError):
                retryable = isinstance(exc.exc, httpx2.TransportError)
            raise GitHubAppUnavailable(
                "GitHub App token unavailable", retryable=retryable, gone=gone
            ) from exc
        return None, None
