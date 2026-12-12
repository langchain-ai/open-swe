import asyncio
import contextvars
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from openswe.threads import index
from openswe.threads.subagents import ThreadSubagents

pytestmark = pytest.mark.usefixtures("registry_db")


async def test_a_scope_reads_each_thread_once(monkeypatch: pytest.MonkeyPatch) -> None:
    created = await index.create("t1", runtime="mda", metadata={"title": "Fix it"})
    read = AsyncMock(wraps=index._read)
    monkeypatch.setattr(index, "_read", read)

    async with index.SHARED_READS.scope():
        first, again = await asyncio.gather(index.get("t1"), index.get("t1"))
        async with index.SHARED_READS.scope():
            nested = await index.get("t1")
        missing, missing_again = await index.get("nope"), await index.get("nope")

    assert first == again == nested == created
    assert missing is None and missing_again is None
    assert read.await_count == 2


async def test_each_caller_gets_its_own_copy() -> None:
    await index.create("t1", runtime="mda", metadata={"title": "Fix it"})

    async with index.SHARED_READS.scope():
        first = await index.get("t1")
        assert first is not None
        first.metadata["title"] = "Edited in memory"
        again = await index.get("t1")

    assert again is not None and again.metadata["title"] == "Fix it"


async def test_outside_a_scope_and_under_a_lock_every_read_goes_to_the_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await index.create("t1", runtime="mda")
    read = AsyncMock(wraps=index._read)
    monkeypatch.setattr(index, "_read", read)

    await index.get("t1")
    await index.get("t1")
    async with index.SHARED_READS.scope():
        await index.get("t1")
        assert await index.get("t1", for_update=True) is not None

    assert read.await_count == 3


async def _update_if_current(metadata: dict[str, object]) -> None:
    snapshot = await index.get("t1")
    assert snapshot is not None
    assert await snapshot.update_if_current(metadata, snapshot.status) is not None


@pytest.mark.parametrize(
    "write",
    [
        lambda: index.update("t1", {"title": "Renamed"}),
        lambda: index.set_status("t1", "busy"),
        lambda: index.update_unless_newer(
            "t1", {"title": "Renamed"}, stamp_key="at", stamp=datetime.now(UTC)
        ),
        lambda: index.delete("t1"),
        lambda: ThreadSubagents("t1").started("call-1", {"description": "Look around"}),
        lambda: _update_if_current({"title": "Renamed"}),
    ],
    ids=["update", "set_status", "update_unless_newer", "delete", "subagent", "update_if_current"],
)
async def test_a_write_to_the_index_is_seen_by_the_next_read(write) -> None:  # noqa: ANN001
    await index.create("t1", runtime="mda", metadata={"title": "Fix it"})

    async with index.SHARED_READS.scope():
        before = await index.get("t1")
        await write()
        after = await index.get("t1")

    assert before is not None
    assert after != before


async def test_a_thread_created_in_the_scope_is_seen() -> None:
    async with index.SHARED_READS.scope():
        assert await index.get("t1") is None
        created = await index.create("t1", runtime="mda")
        assert await index.get("t1") == created


async def test_a_task_started_in_the_scope_stops_sharing_once_it_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await index.create("t1", runtime="mda")
    read = AsyncMock(wraps=index._read)
    monkeypatch.setattr(index, "_read", read)
    ended = asyncio.Event()

    async def outlives_the_scope() -> None:
        await index.get("t1")
        await ended.wait()
        await index.get("t1")

    async with index.SHARED_READS.scope():
        await index.get("t1")
        task = asyncio.create_task(outlives_the_scope())
        await asyncio.sleep(0)
    ended.set()
    await task

    assert read.await_count == 2


async def _from_another_request(write) -> None:  # noqa: ANN001
    """Run ``write`` as another request would: outside this one's shared reads."""
    await asyncio.create_task(write(), context=contextvars.Context())


async def test_a_fresh_read_sees_another_requests_write() -> None:
    await index.create("t1", runtime="mda", metadata={"title": "Fix it"})

    async with index.SHARED_READS.scope():
        await index.get("t1")
        await _from_another_request(lambda: index.update("t1", {"title": "Renamed"}))
        shared, fresh = await index.get("t1"), await index.get("t1", fresh=True)

    assert shared is not None and shared.metadata["title"] == "Fix it"
    assert fresh is not None and fresh.metadata["title"] == "Renamed"


async def test_a_stop_from_another_request_interrupts_a_starting_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openswe.threads.runtimes import MdaRuntime

    mda = MdaRuntime("https://mda.test")
    await index.create("t1", runtime="mda")
    cancel = AsyncMock(return_value=True)
    monkeypatch.setattr(mda, "cancel", cancel)

    async with index.SHARED_READS.scope():
        await index.get("t1")
        await _from_another_request(lambda: index.update("t1", {index.STOPPED_AT_KEY: 2_000}))
        await mda.interrupt_if_stopped("t1", "run-1", starting_ms=1_000)

    cancel.assert_awaited_once_with("t1", "run-1")
