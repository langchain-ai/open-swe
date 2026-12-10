"""GitHub as a private thread's owner, in its sandbox.

A private thread only its owner can read or steer reaches GitHub from its sandbox as that
person: Robin's proxy callback adds the token of the GitHub account they linked in Robin on
the wire (``own_github_token``), so it never enters the sandbox. That token is a GitHub App
user token, so it reaches what both the person and Robin's app can: their own permissions,
in the organizations Robin's app is installed on, plus public repositories. It never falls
back to the token Robin mints for its app: without a working sign-in the calls go without
credentials, and the thread is told to have its owner connect GitHub
(``tell_reconnect_github``). Other threads, which other people can steer, keep Robin's app
token, and so do personal automations an event starts, which run on what others write
(``personal_thread``); one its creator's schedule or *Run now* starts, on their own saved
prompt, uses their token like a private thread.
"""

import hashlib
import logging
from collections.abc import Mapping
from datetime import timedelta
from typing import Final

import httpx2

from openswe.trace_metadata import TraceVisibility
from openswe.users.models import User
from openswe.utils import ttl_cache
from openswe.utils.http_pool import pooled_transport

logger = logging.getLogger(__name__)

_RECONNECT_SCOPE: Final = "sandbox-github-reconnect"
#: How often a thread whose owner has no working GitHub sign-in is reminded of it.
_RECONNECT_EVERY: Final = timedelta(hours=1)
#: How long GitHub's answer on whether a token still works is kept: the proxy keeps the
#: callback's answer for as long (``CALLBACK_TTL_SECONDS``), so a token checked once a
#: callback costs one GitHub call per host every few minutes.
_TOKEN_CHECK_TTL: Final = 300.0
_TOKEN_CHECK_TIMEOUT: Final = 5.0
#: Thread metadata saying a personal automation's run reads only its creator's own saved
#: prompt (its schedule or *Run now* started it, not an event); see ``personal_thread``.
AUTOMATION_INPUT_KEY: Final = "automation_input"
CREATOR_INPUT: Final = "creator"


def personal_thread(metadata: Mapping[str, object]) -> bool:
    """Whether a thread is a person's own: owned by them, private to them, and steered only
    by them. A personal automation is private to its creator too: one its schedule or *Run
    now* started reads only its creator's saved prompt, so it is theirs; one an event started
    (an issue, a comment, a Slack message) runs on what others write, so it keeps Robin's app
    token and the repository scope its trigger records."""
    return (
        metadata.get("owner_type") == "user"
        and TraceVisibility.of(metadata) == TraceVisibility.PRIVATE
        and (not _automation(metadata) or metadata.get(AUTOMATION_INPUT_KEY) == CREATOR_INPUT)
    )


def _automation(metadata: Mapping[str, object]) -> bool:
    return (
        metadata.get("thread_category") == "automation"
        or metadata.get("source") == "schedule"
        or bool(metadata.get("automation_creator_user_id"))
    )


async def own_github_token(person: User) -> str | None:
    """The token of the GitHub account ``person`` linked in Robin, refreshed when it is near
    expiry or GitHub refuses it (they revoked Robin, or it was rotated elsewhere); none when
    they have not linked one, or it no longer works."""
    from openswe.dashboard.profiles import get_valid_access_token

    login = person.github_login
    if not login:
        return None
    try:
        token = await get_valid_access_token(login)
        if token is None or await _github_accepts(token):
            return token
        token = await get_valid_access_token(login, force_refresh=True)
        return token if token is not None and await _github_accepts(token) else None
    except Exception:
        logger.warning("Could not read a person's GitHub token", exc_info=True)
        return None


async def _github_accepts(token: str) -> bool:
    """Whether GitHub still accepts ``token``, as it last said within ``_TOKEN_CHECK_TTL``;
    anything but a ``401`` (a timeout, an outage, a rate limit) counts as accepted, so a
    GitHub blip never drops a working sign-in."""
    key = "sandbox-github-token-ok:" + hashlib.sha256(token.encode()).hexdigest()

    async def check() -> bool:
        try:
            async with httpx2.AsyncClient(
                transport=pooled_transport(), timeout=_TOKEN_CHECK_TIMEOUT
            ) as client:
                response = await client.get(
                    "https://api.github.com/user",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json",
                    },
                )
        except Exception:
            logger.warning("Could not ask GitHub whether a token still works", exc_info=True)
            return True
        return response.status_code != 401

    return await ttl_cache.cached(key, _TOKEN_CHECK_TTL, check, serve_stale=False)


async def refresh_sandbox_identity(thread_id: str, metadata: Mapping[str, object]) -> None:
    """Have a thread's running sandbox work out its GitHub credentials again on its next
    request, now that they may have changed (the thread was shared), rather than once
    LangSmith's proxy lets go of the answer it keeps (``CALLBACK_TTL_SECONDS``). A failure
    leaves that wait, logged."""
    from openswe.sandboxes.providers.langsmith import LiveSandboxProxy

    name = metadata.get("sandbox_id")
    if not isinstance(name, str) or not name or metadata.get("sandbox_owner") == "external":
        logger.info(
            "No sandbox to have ask again whose account it uses",
            extra={"agent_thread_id": thread_id, "sandbox_owner": metadata.get("sandbox_owner")},
        )
        return
    try:
        written = await LiveSandboxProxy.reapply(name)
        logger.info(
            "Had a sandbox ask again whose account it uses"
            if written
            else "Left a sandbox's proxy config as it was",
            extra={"agent_thread_id": thread_id, "sandbox_id": name},
        )
    except Exception:
        logger.warning(
            "Could not have a sandbox ask again whose account it uses",
            extra={"agent_thread_id": thread_id, "sandbox_id": name},
            exc_info=True,
        )


async def tell_reconnect_github(thread_id: str) -> None:
    """Tell a private thread that its owner's GitHub sign-in does not work, at most once
    every ``_RECONNECT_EVERY``."""
    from openswe import event_claims
    from openswe.input_messages import system_input
    from openswe.prompts import prompt
    from openswe.utils.thread_ops import queue_message_for_thread

    if not await event_claims.claim(_RECONNECT_SCOPE, thread_id, ttl=_RECONNECT_EVERY):
        return
    message = system_input(
        prompt("runs/sandbox-github-reconnect"),
        {"sender_id": "system:github-sign-in", "surface": "automation", "kind": "system"},
    )
    await queue_message_for_thread(thread_id, dict(message))
