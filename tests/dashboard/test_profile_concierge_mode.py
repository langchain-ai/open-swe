"""PostgreSQL regressions for the dashboard profile endpoints."""

from contextlib import AsyncExitStack

import pytest

from openswe.dashboard.deps import DashboardRead
from openswe.dashboard.principal import AuthorizedClaims, DashboardPrincipal
from openswe.dashboard.profiles import (
    ProfileUpdate,
    get_my_profile,
    patch_my_agent_preferences,
    put_my_profile,
)
from openswe.database import postgres
from openswe.users import User, UserPreferences
from openswe.users.preferences import AgentPreferencesPatch

pytestmark = pytest.mark.usefixtures("registry_db")

_SESSION = {"sub": "ada", "email": "ada@example.com"}


@pytest.fixture(autouse=True)
def _authorized(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLOWED_GITHUB_USERS", "ada")
    monkeypatch.setenv("ALLOWED_GITHUB_ORGS", "")


@pytest.fixture
async def reader():
    person = await User.sign_in("github", "1", login="ada")
    async with AsyncExitStack() as scope:
        db = await scope.enter_async_context(postgres.session())
        yield DashboardRead(
            DashboardPrincipal.from_session(_SESSION),
            person,
            AuthorizedClaims(_SESSION, person),
            "ada@example.com",
            db,
            scope,
        )


async def test_turning_concierge_mode_on(reader: DashboardRead) -> None:
    assert (await get_my_profile(reader))["concierge_mode"] is False
    saved = await put_my_profile(ProfileUpdate(concierge_mode=True), reader)
    assert saved["concierge_mode"] is True
    await reader.close()
    assert await User.preferences_for_login("ada") == UserPreferences(concierge_mode=True)


async def test_saving_agent_preferences_keeps_newer_profile_settings(
    reader: DashboardRead,
) -> None:
    await put_my_profile(ProfileUpdate(default_repo="org/new"), reader)
    saved = await patch_my_agent_preferences(
        AgentPreferencesPatch(progress_updates="detailed"), reader
    )
    assert saved == {
        "thread_title_instructions": "",
        "default_thread_model": "",
        "default_thread_effort": "",
        "progress_updates": "detailed",
        "personal_listening_channel_id": "",
    }
    assert (await get_my_profile(reader))["default_repo"] == "org/new"
    await reader.close()
    assert (await User.preferences_for_login("ada")).progress_updates == "detailed"


async def test_only_explicit_null_clears_saved_effort(reader: DashboardRead) -> None:
    await patch_my_agent_preferences(AgentPreferencesPatch(default_thread_effort="medium"), reader)
    saved = await patch_my_agent_preferences(
        AgentPreferencesPatch(progress_updates="quiet"), reader
    )
    assert saved["default_thread_effort"] == "medium"
    await patch_my_agent_preferences(AgentPreferencesPatch(default_thread_effort=None), reader)
    await reader.close()
    assert (await User.preferences_for_login("ada")).default_thread_effort == ""
