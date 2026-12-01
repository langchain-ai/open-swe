"""Telling a person, once a day, that Robin can no longer use their LangSmith login.

Reviews of their pull requests, their automations and the follow-ups of their threads
call models on that login, so without it they stop. Nothing about that reaches the
person on its own: a Slack thread or an automation just doesn't run. So Robin says so
in the app and, since someone signed out can't open the app, on Slack a minute later.
"""

import logging
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

logger = logging.getLogger(__name__)

TITLE: Final = "Sign in to Robin again"
BODY: Final = (
    "Robin can no longer use your LangSmith login, so reviews of your pull requests, "
    "your automations and follow-ups to your threads won't run. Sign in to Robin again "
    "to fix it."
)


async def login_dropped(key: str, *, reason: str) -> None:
    """Record that Robin deleted the LangSmith login under ``key`` (``user:<id>``), and
    tell its person."""
    from openswe.users import User

    logger.warning(
        "Dropped a person's LangSmith login",
        extra={"login_key": key, "login_drop_reason": reason},
    )
    await login_lost(User.key_id(key))


async def login_lost(user_id: UUID | None) -> None:
    """Tell the person their login is gone, at most once a day; never raises."""
    if user_id is None:
        return
    from openswe.notifications.service import AppNotification
    from openswe.users import User
    from openswe.utils.dashboard_links import dashboard_base_url

    try:
        person = await User.get(user_id)
        if person is None:
            return
        url = dashboard_base_url() or ""
        link = f"<{url}|sign in to Robin again>" if url else "sign in to Robin again"
        await AppNotification.send(
            person,
            key=f"langsmith-login-lost:{datetime.now(UTC).date().isoformat()}",
            title=TITLE,
            body=BODY,
            url=url,
            fallback_text=(
                "Robin can no longer use your LangSmith login, so reviews of your pull "
                "requests, your automations and follow-ups to your threads won't run. "
                f"Please {link}."
            ),
            urgent=True,
        )
    except Exception:
        logger.warning(
            "Could not tell a person their LangSmith login is gone",
            extra={"robin_user_id": str(user_id)},
            exc_info=True,
        )
