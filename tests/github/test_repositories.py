"""Repository rows remember GitHub's numeric id and when it was last looked up."""

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from openswe.database import postgres
from openswe.github.repositories import Repository

pytestmark = pytest.mark.usefixtures("registry_db")


async def test_repository_without_metadata_does_not_wait_for_another_writer() -> None:
    repo = await Repository(full_name="Acme/API", private=True).save()
    async with postgres.session() as writer, postgres.session() as reader:
        await writer.execute(text("SELECT id FROM repository WHERE key = 'acme/api' FOR UPDATE"))
        await reader.execute(text("SET LOCAL lock_timeout = '500ms'"))
        same = await Repository(full_name="acme/api").save(reader)
        assert same.id == repo.id


async def test_ensure_id_for_existing_repository_does_not_wait_for_another_writer() -> None:
    repo = await Repository(full_name="Acme/API", private=True).save()
    async with postgres.session() as writer, postgres.session() as reader:
        await writer.execute(text("SELECT id FROM repository WHERE key = 'acme/api' FOR UPDATE"))
        await reader.execute(text("SET LOCAL lock_timeout = '500ms'"))
        assert await Repository.ensure_id(reader, "acme/api") == repo.id


async def test_unchanged_save_does_not_rewrite_stale_last_activity() -> None:
    repo = await Repository(full_name="acme/api", private=True, default_branch="main").save()
    async with postgres.session() as setup:
        stale = (
            await setup.execute(
                text(
                    "UPDATE repository"
                    " SET last_activity_at = clock_timestamp() - interval '1 hour'"
                    " WHERE id = :id"
                    " RETURNING last_activity_at"
                ),
                {"id": repo.id},
            )
        ).scalar_one()

    async with postgres.session() as holder, postgres.session() as saver:
        await holder.execute(text("SELECT id FROM repository WHERE key = 'acme/api' FOR SHARE"))
        await saver.execute(text("SET LOCAL lock_timeout = '500ms'"))
        saved = await Repository(full_name="acme/api", private=True, default_branch="main").save(
            saver
        )
        assert saved.id == repo.id
        assert saved.last_activity_at == stale


async def _wait_for_lock(
    observer: AsyncSession, pid: int, saving: asyncio.Task[Repository]
) -> None:
    async with asyncio.timeout(5):
        while not saving.done() and not await observer.scalar(
            text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": pid}
        ):
            await asyncio.sleep(0.01)


async def test_matching_saves_share_the_row_after_a_github_id_refresh() -> None:
    await Repository(full_name="acme/api", private=True).save()
    saves = []
    async with (
        postgres.session() as first,
        postgres.session() as second,
        asyncio.TaskGroup() as tasks,
    ):
        async with postgres.session() as refresh:
            await refresh.execute(
                text("UPDATE repository SET github_id = 11 WHERE key = 'acme/api'")
            )
            for session in (first, second):
                pid = (await session.execute(text("SELECT pg_backend_pid()"))).scalar_one()
                saving = tasks.create_task(
                    Repository(full_name="acme/api", private=True).save(session)
                )
                saves.append(saving)
                await _wait_for_lock(refresh, pid, saving)
        # Both saves must finish while both PR transactions remain open.
        async with asyncio.timeout(5):
            for saving in saves:
                assert (await saving).github_id == 11


@pytest.mark.parametrize(("private", "branch"), [(True, ""), (None, "main")])
async def test_newer_metadata_wins_over_an_uncommitted_change(
    private: bool | None, branch: str
) -> None:
    await Repository(full_name="acme/api", private=True, default_branch="main").save()
    async with postgres.session() as newer, asyncio.TaskGroup() as tasks:
        pid = (await newer.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        async with postgres.session() as older:
            await Repository(full_name="acme/api", private=False, default_branch="old").save(older)
            current = Repository(full_name="acme/api", private=private, default_branch=branch)
            saving = tasks.create_task(current.save(newer))
            await _wait_for_lock(older, pid, saving)

    stored = await Repository.get("acme/api")
    assert stored is not None
    assert stored.private is (private if private is not None else False)
    assert stored.default_branch == (branch or "old")


async def test_recorded_github_id_is_read_back_by_key() -> None:
    await Repository(full_name="Acme/API").save()
    checked_at = datetime.now(UTC)

    await Repository.record_github_ids({"acme/api": 11}, checked_at=checked_at)

    rows = await Repository.by_keys(["acme/api", "acme/unknown"])
    assert list(rows) == ["acme/api"]
    assert rows["acme/api"].github_id == 11
    assert rows["acme/api"].github_checked_at == checked_at


async def test_recording_a_missing_id_clears_it_and_adds_unknown_rows() -> None:
    await Repository(full_name="acme/api").save()
    await Repository.record_github_ids({"acme/api": 11}, checked_at=datetime.now(UTC))
    checked_at = datetime.now(UTC)

    await Repository.record_github_ids(
        {"acme/api": None, "acme/unknown": 22},
        checked_at=checked_at,
        full_names={"acme/unknown": "Acme/Unknown"},
    )

    rows = await Repository.by_keys(["acme/api", "acme/unknown"])
    assert rows["acme/api"].github_id is None
    assert rows["acme/api"].github_checked_at == checked_at
    assert rows["acme/unknown"].github_id == 22
    assert rows["acme/unknown"].full_name == "Acme/Unknown"


async def test_saving_a_repository_keeps_its_github_id() -> None:
    await Repository(full_name="acme/api").save()
    await Repository.record_github_ids({"acme/api": 11}, checked_at=datetime.now(UTC))

    await Repository(full_name="acme/api", default_branch="main").save()

    assert (await Repository.by_keys(["acme/api"]))["acme/api"].github_id == 11


async def test_a_lookup_spelled_another_way_leaves_the_repositorys_id_alone() -> None:
    await Repository.record_github_ids({"acme/api": 11}, checked_at=datetime.now(UTC))

    await Repository.record_github_ids({"acme/api.git": None}, checked_at=datetime.now(UTC))

    assert (await Repository.by_keys(["acme/api"]))["acme/api"].github_id == 11
