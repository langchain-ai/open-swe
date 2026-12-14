"""Helpers for collaborative commit and PR attribution."""

import hashlib
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Self

import httpx2
from runtime_api import sandbox_setup

from openswe.analytics.identity import DisplayNameSource
from openswe.config import ENV
from openswe.input_messages import PersonIdentity
from openswe.users.preferences import ProgressUpdates
from openswe.utils import ttl_cache

if TYPE_CHECKING:
    from _typeshed import DataclassInstance
from openswe.utils.http import DEFAULT_HTTP_TIMEOUT
from openswe.utils.http_pool import pooled_transport

logger = logging.getLogger(__name__)

_GITHUB_API_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}
_PUBLIC_PROFILE_CACHE_TTL_SECONDS = 3600.0
# A thread's runs land on any worker, so a per-process cache misses most of them.
_PUBLIC_PROFILE_SHARED_CACHE_TTL = timedelta(hours=24)
_INSTALLATION_TOKEN_PREFIX = "ghs_"
# A revoked token stops resolving within this window.
_TOKEN_IDENTITY_CACHE_TTL = timedelta(hours=1)
_GITHUB_LOGIN_MAX_CHARS = 39
_GITHUB_LOGIN_ALLOWED = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")

OPEN_SWE_BOT_NAME = sandbox_setup.GIT_NAME
OPEN_SWE_BOT_EMAIL = sandbox_setup.GIT_EMAIL

PR_ATTRIBUTION_TEXT = "Made by [Robin]"
PR_ATTRIBUTION_TEXTS = (PR_ATTRIBUTION_TEXT, "Made by [Open SWE]")
PR_ATTRIBUTION_DEFAULT_URL = "https://github.com/langchain-ai/open-swe"
PR_ATTRIBUTION_FOOTER = f"{PR_ATTRIBUTION_TEXT}({PR_ATTRIBUTION_DEFAULT_URL})"


def build_pr_attribution_footer(
    thread_url: str | None = None,
    *,
    model_id: str | None = None,
    reasoning_effort: str | None = None,
    automated: bool = False,
    automation_url: str | None = None,
) -> str:
    """Build the Robin PR footer with deployment and model details."""
    url = thread_url.strip() if isinstance(thread_url, str) and thread_url.strip() else ""
    footer = PR_ATTRIBUTION_FOOTER
    environment = ENV.OPENSWE_ENV.optional()
    if environment in {"staging", "preview"}:
        footer += f" ({environment})"
    if automated:
        origin = f"[an automation]({automation_url})" if automation_url else "an automation"
        footer += f" · opened by {origin}"
    if url:
        footer += f" · [view thread]({url})"
    model = _normalize_text(model_id).replace("`", "")
    effort = _normalize_text(reasoning_effort).replace("`", "")
    if model:
        footer += f" · {model}"
        if effort:
            footer += f" ({effort})"
    return footer


@dataclass(frozen=True)
class CollaboratorIdentity:
    """Identity used for git trailers, PR attribution, and analytics."""

    display_name: str
    commit_name: str
    commit_email: str
    github_login: str = ""
    github_profile: bool = False
    github_user_id: int | None = None
    display_name_source: DisplayNameSource | None = None
    analytics_display_name: str = ""

    @classmethod
    def of_sender(cls, login: str, display_name: str = "") -> Self:
        """A ``user:<id>`` run login belongs to someone without GitHub: not a name or login."""
        if login.startswith("user:"):
            return cls(display_name=display_name, commit_name="", commit_email="")
        return cls(
            display_name=display_name or login,
            commit_name=login,
            commit_email="",
            github_login=login,
        )

    @property
    def login_noreply_email(self) -> str:
        """The login-only GitHub noreply address, the same from every surface."""
        return _github_noreply_email(self.github_login)

    @property
    def pr_attribution_name(self) -> str:
        """Display name with GitHub login when available."""
        if self.github_login and self.github_login != self.display_name:
            return f"{self.display_name} (@{self.github_login})"
        return self.display_name


@dataclass(frozen=True)
class ThreadParticipant:
    """A person in the thread, with everything the agent needs to act for them.

    Described once per thread; ``person_id`` is the id a message envelope's
    ``sender`` attribute points at.
    """

    identity: CollaboratorIdentity
    person_id: str
    workspace_admin: bool = False
    draft_prs: bool = True
    progress_updates: ProgressUpdates = "quiet"
    instructions: str = ""
    email: str = ""
    timezone: str = ""
    linked: bool = False
    slack_user_id: str = ""

    def as_person(self) -> PersonIdentity:
        """This person as the single context block the model is given for them."""
        person: PersonIdentity = {"id": self.person_id}
        if self.identity.display_name:
            person["display_name"] = self.identity.display_name
        if self.identity.github_login:
            person["github_login"] = self.identity.github_login
            person["commit_name"] = self.identity.commit_name
            person["commit_email"] = self.identity.commit_email
        if self.slack_user_id:
            person["slack_user_id"] = self.slack_user_id
        if self.email:
            person["email"] = self.email
        if self.timezone:
            person["timezone"] = self.timezone
        person["open_swe_account"] = "linked" if self.linked else "unlinked"
        person["workspace_admin"] = "yes" if self.workspace_admin else "no"
        person["new_prs"] = "as drafts" if self.draft_prs else "ready for review"
        if self.progress_updates != "quiet":
            person["progress_updates"] = self.progress_updates
        if self.instructions.strip():
            person["standing_instructions"] = self.instructions.strip()
        return person


def _normalize_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _github_noreply_email(login: str, user_id: Any = None) -> str:
    normalized_login = _normalize_text(login)
    if not normalized_login:
        return ""

    normalized_user_id = str(user_id).strip() if user_id is not None else ""
    if normalized_user_id:
        return f"{normalized_user_id}+{normalized_login}@users.noreply.github.com"
    return f"{normalized_login}@users.noreply.github.com"


async def _cached_across_workers[D: DataclassInstance](
    key: str, ttl: timedelta, kind: type[D], load: Callable[[], Awaitable[D | None]]
) -> D | None:
    """``load()`` cached in the platform cache every worker shares.

    Only hits are stored, and nothing is served past ``ttl``.
    """
    from langgraph_api.cache import cache_get, cache_set

    try:
        cached = await cache_get(key)
    except Exception:
        logger.warning(
            "Shared cache read failed", extra={"cached_kind": kind.__name__}, exc_info=True
        )
        cached = None
    if isinstance(cached, dict):
        try:
            return kind(**cached)
        except TypeError:
            logger.warning(
                "Ignoring a value cached in an older shape",
                extra={"cached_kind": kind.__name__},
                exc_info=True,
            )
    value = await load()
    if value is not None:
        try:
            await cache_set(key, asdict(value), ttl)
        except Exception:
            logger.warning(
                "Shared cache write failed", extra={"cached_kind": kind.__name__}, exc_info=True
            )
    return value


async def _identity_from_github_token(github_token: str | None) -> CollaboratorIdentity | None:
    # An installation token (GitHub's `ghs_` prefix) acts for no user, so `/user`
    # always answers 403; asking cost every bot-authenticated run a round trip.
    if not github_token or github_token.startswith(_INSTALLATION_TOKEN_PREFIX):
        return None
    return await _cached_across_workers(
        "openswe:github-token-identity:v1:" + hashlib.sha256(github_token.encode()).hexdigest(),
        _TOKEN_IDENTITY_CACHE_TTL,
        CollaboratorIdentity,
        lambda: _fetch_identity_from_github_token(github_token),
    )


async def _fetch_identity_from_github_token(github_token: str) -> CollaboratorIdentity | None:
    try:
        async with httpx2.AsyncClient(transport=pooled_transport(), timeout=5.0) as client:
            response = await client.get(
                "https://api.github.com/user",
                headers={
                    "Authorization": f"Bearer {github_token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
        if response.status_code != 200:  # noqa: PLR2004
            logger.debug("GitHub user lookup returned %s", response.status_code)
            return None

        payload = response.json()
        login = _normalize_text(payload.get("login"))
        display_name = _normalize_text(payload.get("name")) or login
        commit_email = _github_noreply_email(login, payload.get("id")) or _normalize_text(
            payload.get("email")
        )
        if not display_name or not commit_email:
            return None
        if commit_email == OPEN_SWE_BOT_EMAIL and display_name in {
            OPEN_SWE_BOT_NAME,
            "open-swe[bot]",
        }:
            return None
        return CollaboratorIdentity(
            display_name=display_name,
            commit_name=display_name,
            commit_email=commit_email,
            github_login=login,
            github_profile=True,
            github_user_id=_positive_int(payload.get("id")),
            display_name_source="github",
            analytics_display_name=display_name,
        )
    except httpx2.HTTPError:
        logger.debug("Failed to resolve GitHub user identity from token", exc_info=True)
        return None


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    return value if isinstance(value, int) and value > 0 else None


def _is_valid_github_login(login: str) -> bool:
    return (
        0 < len(login) <= _GITHUB_LOGIN_MAX_CHARS
        and not login.startswith("-")
        and not login.endswith("-")
        and all(char in _GITHUB_LOGIN_ALLOWED for char in login.lower())
    )


@dataclass(frozen=True)
class GitHubPublicProfile:
    """Public GitHub profile for a login, fetched without user OAuth."""

    user_id: int
    name: str


async def _fetch_public_github_profile(login: str) -> GitHubPublicProfile | None:
    from openswe.github.app import get_github_app_installation_token

    token = await get_github_app_installation_token(log_errors=False)
    if not token:
        return None
    try:
        async with httpx2.AsyncClient(
            transport=pooled_transport(), timeout=DEFAULT_HTTP_TIMEOUT
        ) as client:
            response = await client.get(
                f"https://api.github.com/users/{login}",
                headers={
                    "Authorization": f"Bearer {token}",
                    **_GITHUB_API_HEADERS,
                },
            )
        if response.status_code != 200:  # noqa: PLR2004
            logger.debug(
                "GitHub public profile lookup for %s returned %s", login, response.status_code
            )
            return None
        payload = response.json()
    except httpx2.HTTPError, ValueError:
        logger.debug("Failed to resolve GitHub public profile for %s", login, exc_info=True)
        return None
    user_id = _positive_int(payload.get("id"))
    if user_id is None or _normalize_text(payload.get("login")).lower() != login.lower():
        return None
    name = payload.get("name")
    if name is not None and not isinstance(name, str):
        return None
    return GitHubPublicProfile(user_id=user_id, name=_normalize_text(name))


async def resolve_public_github_profile(login: str) -> GitHubPublicProfile | None:
    """Cached ``GET /users/{login}`` via the installation token; misses never raise.

    Payloads are trusted only after strict validation: a positive numeric id, a
    ``login`` echoing the request (case-insensitively), and a ``name`` that is a
    string or null. Anything else is treated as a miss.
    """
    normalized = login.strip()
    if not _is_valid_github_login(normalized):
        return None

    async def _load() -> GitHubPublicProfile | None:
        return await _cached_across_workers(
            f"openswe:github-public-profile:v1:{normalized.lower()}",
            _PUBLIC_PROFILE_SHARED_CACHE_TTL,
            GitHubPublicProfile,
            lambda: _fetch_public_github_profile(normalized),
        )

    try:
        return await ttl_cache.cached(
            f"github-public-profile:{normalized.lower()}",
            _PUBLIC_PROFILE_CACHE_TTL_SECONDS,
            _load,
        )
    except Exception:
        logger.debug("Failed to resolve GitHub public profile for %s", normalized, exc_info=True)
        return None


async def _identity_from_config(config: dict[str, Any]) -> CollaboratorIdentity | None:
    configurable = config.get("configurable", {})
    slack_thread = configurable.get("slack_thread", {})
    linear_issue = configurable.get("linear_issue", {})

    github_login = _normalize_text(configurable.get("github_login"))
    if not github_login:
        return None

    display_name = (
        _normalize_text(slack_thread.get("triggering_user_name"))
        or _normalize_text(linear_issue.get("triggering_user_name"))
        or _normalize_text(configurable.get("user_email")).split("@", 1)[0]
    )
    github_user_id = configurable.get("github_user_id")
    commit_name = display_name or github_login
    github_profile = await resolve_public_github_profile(github_login)
    if github_profile is not None and github_profile.name:
        analytics_display_name = github_profile.name
        display_name_source: DisplayNameSource | None = "github"
    elif slack_thread.get("triggering_user_name"):
        # Slack names are only trusted server-side; the webhook fetches
        # them via users.info, never from the event payload.
        analytics_display_name = display_name
        display_name_source = "slack" if display_name else None
    else:
        analytics_display_name = ""
        display_name_source = None
    return CollaboratorIdentity(
        display_name=commit_name,
        commit_name=commit_name,
        commit_email=_github_noreply_email(github_login, github_user_id),
        github_login=github_login,
        github_user_id=(
            github_profile.user_id if github_profile is not None else _positive_int(github_user_id)
        ),
        display_name_source=display_name_source,
        analytics_display_name=analytics_display_name,
    )


async def resolve_triggering_user_identity(
    config: dict[str, Any],
    github_token: str | None = None,
) -> CollaboratorIdentity | None:
    """Resolve the triggering user's git identity, GitHub login required.

    Prefer the GitHub account identity derived from the token, then the config's
    GitHub login. A sender with no GitHub login has no commit identity: a Slack
    or Linear address is never an author email.
    """

    return await _identity_from_github_token(github_token) or await _identity_from_config(config)


async def resolve_participant_identities(logins: Iterable[str]) -> list[CollaboratorIdentity]:
    """Git identities for thread participants the agent may author commits as."""
    unique = sorted({login.strip() for login in logins if isinstance(login, str) and login.strip()})
    return [
        CollaboratorIdentity(
            display_name=login,
            commit_name=login,
            commit_email=_github_noreply_email(login),
            github_login=login,
        )
        for login in unique
    ]


def add_pr_collaboration_note(
    pr_body: str,
    identity: CollaboratorIdentity | None = None,
    thread_url: str | None = None,
    *,
    model_id: str | None = None,
    reasoning_effort: str | None = None,
    automated: bool = False,
    automation_url: str | None = None,
) -> str:
    """Make the Open SWE attribution footer the PR body's last line.

    The footer is platform-owned: it names the thread and the model that opened
    the PR, so an existing one — the agent's own, or a legacy double-attribution
    line — is replaced rather than kept alongside.
    """
    note = build_pr_attribution_footer(
        thread_url,
        model_id=model_id,
        reasoning_effort=reasoning_effort,
        automated=automated,
        automation_url=automation_url,
    )
    kept: list[str] = []
    legacy_names = (
        {identity.pr_attribution_name, identity.display_name} if identity is not None else set()
    )
    for line in pr_body.rstrip().splitlines():
        stripped = line.strip()
        if stripped.startswith(PR_ATTRIBUTION_TEXTS):
            continue
        if any(
            stripped == f"_Opened collaboratively by {name} and open-swe._" for name in legacy_names
        ):
            continue
        kept.append(line)
    body = "\n".join(kept).rstrip()
    return f"{body}\n\n{note}" if body else note
