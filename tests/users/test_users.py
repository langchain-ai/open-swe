"""PostgreSQL regressions for users and their provider identities."""

import asyncio

import pytest
from sqlalchemy import func, insert, literal, select, text, update

from openswe.database import postgres
from openswe.users import (
    AccountConflict,
    UnauthorizedUser,
    User,
    UserPreferences,
    UserPreferencesPatch,
)
from openswe.users.models import UserIdentity

pytestmark = pytest.mark.usefixtures("registry_db")


@pytest.fixture(autouse=True)
def _authorized_logins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLOWED_GITHUB_USERS", "OctoCat,Octo-Cat,ada,bob,carol,Ada,renamed")
    monkeypatch.setenv("ALLOWED_GITHUB_ORGS", "")


async def _user_count() -> int:
    async with postgres.session() as session:
        return await session.scalar(select(func.count()).select_from(User)) or 0


@pytest.mark.parametrize("field", ["login", "email"])
async def test_identity_indexes_are_eligible_for_generic_plans(field: str) -> None:
    person = await User.sign_in("github", "1", login="ada", email="ada@example.com")
    lookup = "ada" if field == "login" else "ada@example.com"
    predicate = (
        UserIdentity.login_in([lookup]) if field == "login" else UserIdentity.email_in([lookup])
    )
    query = select(UserIdentity.user_id).where(UserIdentity.provider == "github", predicate)
    async with postgres.transaction() as conn:
        await conn.execute(
            insert(UserIdentity),
            [
                {
                    "provider": "github",
                    "external_id": f"other-{number}",
                    "user_id": person.id,
                    "login": f"other-{number}",
                    "email": f"other-{number}@example.com",
                }
                for number in range(1000)
            ],
        )
        await conn.execute(text("ANALYZE user_identity"))
        await conn.execute(text("SET LOCAL plan_cache_mode = force_generic_plan"))
        await conn.execute(text("SET LOCAL enable_seqscan = off"))
        compiled = query.compile(dialect=conn.dialect, compile_kwargs={"render_postcompile": True})
        value = literal(lookup).compile(
            dialect=conn.dialect, compile_kwargs={"literal_binds": True}
        )
        await conn.exec_driver_sql(f"PREPARE identity_lookup AS {compiled}")
        rows = await conn.exec_driver_sql(f"EXPLAIN EXECUTE identity_lookup('github', {value})")
        plan = "\n".join(rows.scalars())
        await conn.exec_driver_sql("DEALLOCATE identity_lookup")
    assert f"user_identity_{field}_idx" in plan


async def test_sync_admins_matches_github_logins_and_identity_emails_and_demotes() -> None:
    by_login = await User.sign_in("github", "1", login="OctoCat")
    by_email = await User.sign_in("github", "2", login="ada", email="Ada@Example.com")
    via_slack = await User.sign_in("github", "3", login="bob")
    await via_slack.link("slack", "U3", email="bob@example.com")
    stale = await User.sign_in("github", "4", login="carol", admin=True)

    changed = await User.sync_admins({"octocat", "ada@example.com", "bob@example.com"})

    assert changed == 4
    flags = {
        user.id: (reloaded.is_admin if (reloaded := await User.get(user.id)) else None)
        for user in (by_login, by_email, via_slack, stale)
    }
    assert flags == {by_login.id: True, by_email.id: True, via_slack.id: True, stale.id: False}
    assert await User.sync_admins({"octocat", "ada@example.com", "bob@example.com"}) == 0


async def test_user_search_filters_before_pagination_without_duplicate_identities() -> None:
    await User.sign_in("github", "1", login="bob")
    first = await User.sign_in("github", "2", login="ada", email="team@example.com")
    await first.link("slack", "U_FIRST", login="team", email="team@example.com")
    second = await User.sign_in("github", "3", login="carol", display_name="Team 100%_complete")

    for offset, expected in enumerate((first, second)):
        users, total = await User.page(offset=offset, limit=1, search=" TEAM ")
        assert total == 2
        assert [user.id for user in users] == [expected.id]

    for search, expected in (
        ("ADA", first),
        ("EXAMPLE.COM", first),
        ("u_first", first),
        ("%_", second),
        ("complte", second),
    ):
        users, total = await User.page(offset=0, limit=10, search=search)
        assert total == 1
        assert [user.id for user in users] == [expected.id]


async def test_the_github_directory_puts_closer_matches_and_named_people_first() -> None:
    ada = await User.sign_in("github", "1", login="ada", display_name="Ada Janicki")
    bob = await User.sign_in("github", "2", login="bob", display_name="Bob Nickel")
    carol = await User.sign_in("github", "3", login="carol")

    assert [user.id for user in await User.on_github()] == [ada.id, bob.id, carol.id]
    assert [user.id for user in await User.on_github(search="nick")] == [bob.id, ada.id]
    assert [user.id for user in await User.on_github(search="CAR")] == [carol.id]
    assert [user.id for user in await User.on_github(search="janicki", limit=1)] == [ada.id]


async def test_linking_slack_reaches_the_same_person_from_either_side() -> None:
    github_user = await User.sign_in("github", "1001", login="OctoCat")
    linked = await github_user.link("slack", "U0123", login="octo", team_id="T9")

    assert [i.provider for i in linked.identities] == ["github", "slack"]
    from_slack = await User.for_identity("slack", "U0123")
    from_login = await User.for_login("github", "octocat")
    assert from_slack is not None and from_slack.id == github_user.id
    assert from_login is not None and from_login.id == github_user.id
    by_slack_id = await User.for_identities("slack", ["U0123", "U_UNKNOWN", "1001"])
    assert {key: user.github_login for key, user in by_slack_id.items()} == {"U0123": "OctoCat"}
    assert await _user_count() == 1


async def test_linking_a_claimed_slack_identity_preserves_its_owner() -> None:
    first = await User.sign_in("github", "2002", login="ada")
    await first.link("slack", "U0123", team_id="T9")
    await first.link("slack", "U0123", team_id="T9")
    second = await User.sign_in("github", "1001", login="OctoCat")
    with pytest.raises(AccountConflict):
        await second.link("slack", "U0123")

    owner = await User.for_identity("slack", "U0123")
    assert owner is not None and owner.id == first.id
    reloaded_second = await User.get(second.id)
    assert reloaded_second is not None
    assert [i.provider for i in reloaded_second.identities] == ["github"]


async def test_a_session_follows_its_github_login_after_the_identity_moves() -> None:
    minted_for = await User.sign_in("github", "1001", login="OctoCat")
    new_owner = await User.sign_in("github", "2002", login="ada")
    await new_owner.link("github", "1001", login="OctoCat")

    resolved = await User.for_session(minted_for.id, "octocat")

    assert resolved is not None and resolved.id == new_owner.id
    assert await User.get(minted_for.id) is not None


async def test_a_session_keeps_its_user_after_a_rename_frees_the_login() -> None:
    renamed = await User.sign_in("github", "1001", login="ada")
    await User.sign_in("github", "1001", login="renamed")
    await User.sign_in("github", "2002", login="ada")

    resolved = await User.for_session(renamed.id, "ada")

    assert resolved is not None and resolved.id == renamed.id


async def test_an_unauthorized_github_login_gets_no_user_row() -> None:
    with pytest.raises(UnauthorizedUser):
        await User.sign_in("github", "666", login="outsider")

    assert await _user_count() == 0
    assert await User.for_identity("github", "666") is None


async def test_a_slack_account_cannot_establish_a_user_on_its_own() -> None:
    with pytest.raises(UnauthorizedUser):
        await User.sign_in("slack", "U0123", login="octo", team_id="T9")

    assert await _user_count() == 0


async def test_concurrent_first_sign_ins_settle_on_one_user() -> None:
    signed_in = await asyncio.gather(
        *(User.sign_in("github", "1001", login="OctoCat") for _ in range(5))
    )

    assert len({user.id for user in signed_in}) == 1
    assert await _user_count() == 1


async def test_preference_patches_merge_and_skip_unset_fields() -> None:
    await User.sign_in("github", "8", login="bob")
    preferences: dict[str, object] = {
        "concierge_mode": True,
        "future": "kept",
        "experimental_local_auto_mode": True,
    }
    async with postgres.session() as session:
        await session.execute(update(User).values(preferences=preferences))

    unchanged = await User.update_preferences("bob", UserPreferencesPatch())
    turned_off = await User.update_preferences("bob", UserPreferencesPatch(concierge_mode=False))

    assert unchanged == UserPreferences(concierge_mode=True)
    assert turned_off == UserPreferences(concierge_mode=False)
    stored = await User.for_login("github", "bob")
    assert stored is not None and stored.preferences == {**preferences, "concierge_mode": False}
