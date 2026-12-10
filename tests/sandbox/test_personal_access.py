from unittest.mock import AsyncMock

import pytest

from openswe.dashboard import profiles
from openswe.sandboxes import personal_access
from openswe.sandboxes.personal_access import own_github_token, personal_thread
from tests.conftest import LangSmithUsers


@pytest.mark.parametrize(
    ("metadata", "personal"),
    [
        ({"owner_type": "user", "visibility": "private"}, True),
        ({"owner_type": "user", "visibility": "public"}, False),
        ({"owner_type": "user"}, False),
        ({"owner_type": "system", "visibility": "private"}, False),
        ({"owner_type": "user", "visibility": "private", "thread_category": "automation"}, False),
        ({"owner_type": "user", "visibility": "private", "source": "schedule"}, False),
        ({"owner_type": "user", "visibility": "private", "automation_creator_user_id": "u"}, False),
        (
            {
                "owner_type": "user",
                "visibility": "private",
                "thread_category": "automation",
                "source": "schedule",
                "automation_creator_user_id": "u",
                "automation_input": "creator",
            },
            True,
        ),
    ],
)
def test_only_a_persons_own_private_thread_is_personal(
    metadata: dict[str, object], personal: bool
) -> None:
    assert personal_thread(metadata) is personal


@pytest.mark.parametrize(
    ("accepted", "refreshed", "expected"),
    [
        ({"ghu_old": True}, None, "ghu_old"),
        ({"ghu_old": False, "ghu_new": True}, "ghu_new", "ghu_new"),
        ({"ghu_old": False}, None, None),
        ({"ghu_old": False, "ghu_new": False}, "ghu_new", None),
    ],
)
async def test_a_token_github_refuses_is_refreshed_or_dropped(
    monkeypatch: pytest.MonkeyPatch,
    langsmith_users: LangSmithUsers,
    accepted: dict[str, bool],
    refreshed: str | None,
    expected: str | None,
) -> None:
    """A stored token that still looks current but GitHub refuses (the person revoked Robin)
    is refreshed once; if that fails too, there is none, so the thread hears to reconnect."""

    async def stored(_login: str, *, force_refresh: bool = False) -> str | None:
        return refreshed if force_refresh else "ghu_old"

    monkeypatch.setattr(profiles, "get_valid_access_token", stored)
    monkeypatch.setattr(
        personal_access, "_github_accepts", AsyncMock(side_effect=lambda t: accepted[t])
    )

    assert await own_github_token(langsmith_users.add("octocat")) == expected
