import logging

import pytest

from openswe.dashboard import login_lost
from openswe.notifications.service import AppNotification
from openswe.users import User


async def test_a_dropped_login_is_logged_and_told_to_its_person_once_a_day(
    monkeypatch: pytest.MonkeyPatch, registry_db: None, caplog: pytest.LogCaptureFixture
) -> None:
    """Robin logs every time it drops someone's LangSmith login, and why, and tells them
    to sign in again; dropping it again the same day, or a blocked run, doesn't tell
    them twice."""
    monkeypatch.setenv("ALLOWED_GITHUB_USERS", "alice")
    alice = await User.sign_in("github", "1", login="alice")

    with caplog.at_level(logging.WARNING):
        await login_lost.login_dropped(f"user:{alice.id}", reason="refresh token revoked")
        await login_lost.login_dropped(f"user:{alice.id}", reason="refresh token revoked")
        await login_lost.login_lost(alice.id)

    [notice] = await AppNotification.pending(alice.id)
    assert notice.title == login_lost.TITLE
    # Every drop is logged, so they can be counted and alerted on.
    drops = [r for r in caplog.records if r.message == "Dropped a person's LangSmith login"]
    assert [r.__dict__["login_drop_reason"] for r in drops] == ["refresh token revoked"] * 2


async def test_telling_a_person_never_breaks_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failure to send the notice, or a key that names no person, is swallowed."""

    async def fail(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("database went away")

    monkeypatch.setattr(User, "get", fail)
    await login_lost.login_dropped("user:not-a-uuid", reason="x")
    await login_lost.login_lost(User.key_id("user:01a0af72-03ac-7161-9352-c55f2f1c6808"))
