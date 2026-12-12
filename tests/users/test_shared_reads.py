import asyncio
from unittest.mock import AsyncMock

import pytest

from openswe.users import User
from openswe.users.display_name_backfill import persist_display_name
from openswe.users.shared_reads import SharedUserReads

pytestmark = pytest.mark.usefixtures("registry_db")


@pytest.fixture(autouse=True)
def _authorized_logins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLOWED_GITHUB_USERS", "ada")
    monkeypatch.setenv("ALLOWED_GITHUB_ORGS", "")


async def _ada() -> User:
    """Ada, signed in with GitHub and linked to Slack member ``U1``."""
    user = await User.sign_in("github", "1", login="ada")
    await user.link("slack", "U1")
    return user


async def test_a_scope_reads_each_person_once(monkeypatch: pytest.MonkeyPatch) -> None:
    ada = await _ada()
    read = AsyncMock(wraps=User._for_identity)
    monkeypatch.setattr(User, "_for_identity", read)

    async with SharedUserReads.scope():
        first, again, together = await asyncio.gather(
            User.for_identity("slack", "U1"),
            User.for_identity("slack", "U1"),
            User.for_identity("slack", "U1"),
        )
        async with SharedUserReads.scope():
            nested = await User.for_identity("slack", "U1")

    assert {user.id for user in (first, again, together, nested) if user} == {ada.id}
    read.assert_awaited_once()


async def test_outside_a_scope_every_lookup_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    await _ada()
    read = AsyncMock(wraps=User._for_identity)
    monkeypatch.setattr(User, "_for_identity", read)

    await User.for_identity("slack", "U1")
    await User.for_identity("slack", "U1")

    assert read.await_count == 2


async def test_a_lookup_in_the_callers_transaction_is_not_shared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller's transaction may hold writes the shared reads haven't seen."""
    read = AsyncMock(return_value=None)
    monkeypatch.setattr(User, "_for_identity", read)

    async with SharedUserReads.scope():
        await User.for_identity("slack", "U1")
        await User.for_identity("slack", "U1", session=AsyncMock())

    assert read.await_count == 2


async def test_a_write_to_a_person_is_seen_by_the_next_lookup() -> None:
    await _ada()

    async with SharedUserReads.scope():
        before = await User.for_identity("slack", "U1")
        await persist_display_name("U1", "Ada")
        after = await User.for_identity("slack", "U1")

    assert before is not None and before.display_name == ""
    assert after is not None and after.display_name == "Ada"


async def test_a_failed_lookup_is_tried_again(monkeypatch: pytest.MonkeyPatch) -> None:
    ada = await _ada()
    read = AsyncMock(side_effect=[RuntimeError("database went away"), ada])
    monkeypatch.setattr(User, "_for_login", read)

    async with SharedUserReads.scope():
        with pytest.raises(RuntimeError):
            await User.for_login("github", "ada")
        assert await User.for_login("github", "Ada") is ada

    assert read.await_count == 2


async def test_a_thread_send_reads_its_sender_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Building and starting a dashboard run share one read of the sender."""
    from openswe.threads.principals import Principal
    from openswe.threads.proxy import ThreadSend

    ada = await _ada()
    read = AsyncMock(wraps=User._for_login)
    monkeypatch.setattr(User, "_for_login", read)

    async def _start(self: ThreadSend) -> None:
        for _ in range(3):
            user = await User.for_login("github", self.login)
            assert user is not None and user.id == ada.id

    monkeypatch.setattr(ThreadSend, "_start", _start)
    request = AsyncMock(command=None)
    await ThreadSend("thread-1", Principal.of_login("ada", None), request).send()

    read.assert_awaited_once()


async def test_a_person_found_one_way_is_shared_by_id_and_by_every_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ada = await _ada()
    by_id = AsyncMock(wraps=User._get)
    by_identity = AsyncMock(wraps=User._for_identity)
    monkeypatch.setattr(User, "_get", by_id)
    monkeypatch.setattr(User, "_for_identity", by_identity)

    async with SharedUserReads.scope():
        assert await User.for_login("github", "ada") is not None
        found = [
            await User.get(ada.id),
            await User.for_identity("slack", "U1"),
            await User.for_identity("github", "1"),
        ]

    assert {user.id for user in found if user} == {ada.id}
    by_id.assert_not_awaited()
    by_identity.assert_not_awaited()


async def test_a_person_found_by_id_does_not_answer_a_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two people may have held one login, so a login is always looked up."""
    ada = await _ada()
    by_login = AsyncMock(wraps=User._for_login)
    monkeypatch.setattr(User, "_for_login", by_login)

    async with SharedUserReads.scope():
        await User.get(ada.id)
        await User.for_login("github", "ada")

    by_login.assert_awaited_once()


async def test_a_read_a_write_overtook_shares_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write while a lookup is in flight leaves the lookup's person unshared."""
    ada = await _ada()
    read_login, written = User._for_login, asyncio.Event()

    async def slow_login(provider: str, login: str) -> User | None:
        user = await read_login(provider, login)
        await written.wait()
        return user

    by_id = AsyncMock(wraps=User._get)
    monkeypatch.setattr(User, "_for_login", slow_login)
    monkeypatch.setattr(User, "_get", by_id)

    async with SharedUserReads.scope():
        looking = asyncio.create_task(User.for_login("github", "ada"))
        await asyncio.sleep(0.05)
        await persist_display_name("U1", "Ada")
        written.set()
        await looking
        renamed = await User.get(ada.id)

    by_id.assert_awaited_once()
    assert renamed is not None and renamed.display_name == "Ada"
