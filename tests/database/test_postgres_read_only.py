from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.pool import QueuePool

from openswe.database import postgres
from openswe.threads import index
from openswe.users.models import User
from openswe.users.records import UserRecord, UserRecords
from openswe.utils.json_types import JsonObject


async def test_lock_timeout_correlates_waiter_and_slow_transactions(
    registry_db: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await postgres.close()
    monkeypatch.setenv("POSTGRES_SLOW_QUERY_MS", "10")
    async with postgres.transaction() as holder:
        holder_pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        await holder.execute(text("SELECT pg_advisory_xact_lock(12345)"))
        with pytest.raises(DBAPIError, match="lock timeout"):
            async with postgres.transaction() as waiter:
                waiter_pid = await waiter.scalar(text("SELECT pg_backend_pid()"))
                await waiter.execute(text("SET LOCAL lock_timeout = '50ms'"))
                await waiter.execute(text("SELECT pg_advisory_xact_lock(12345)"))

    assert any(
        record.__dict__.get("query_failed") and record.__dict__["postgres_pid"] == waiter_pid
        for record in caplog.records
    )
    assert {
        record.__dict__["postgres_pid"]
        for record in caplog.records
        if record.__dict__.get("transaction_duration_ms", 0) >= 10
    } == {holder_pid, waiter_pid}


async def test_read_only_transaction_rejects_writes(registry_db: None) -> None:
    async with postgres.read_only_transaction() as conn:
        assert (await conn.execute(text("SELECT 1"))).scalar_one() == 1
        with pytest.raises(DBAPIError, match="read-only transaction"):
            await conn.execute(text("CREATE TABLE forbidden_write (id INTEGER)"))


async def test_untrusted_read_only_transaction_discards_session_state(
    registry_db: None,
) -> None:
    lock_key = 815_196_729
    async with postgres.untrusted_read_only_transaction() as conn:
        await conn.execute(text("SELECT pg_advisory_lock(:key)"), {"key": lock_key})

    async with postgres.connection() as conn:
        acquired = await conn.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key})
        assert acquired is True
        await conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key})


async def test_borrowed_session_keeps_reads_and_writes_in_the_callers_transaction(
    registry_db: None,
) -> None:
    person = User()
    records = UserRecords("session_reuse")
    async with postgres.session() as outer:
        outer.add(person)
        await outer.flush()
        outer.add(UserRecord(user_id=person.id, kind=records.kind, key="pin", value={"rank": 1}))
        await outer.flush()
        assert await records.keys(f"user:{person.id}", session=outer) == ["pin"]
        assert await records.get(f"user:{person.id}", "pin", session=outer) == {"rank": 1}
        async with postgres.session(outer) as borrowed:
            await borrowed.execute(text("SELECT 1"))
        await outer.rollback()
    assert await User.get(person.id) is None


async def test_optional_preferences_leave_a_shared_transaction_usable(
    registry_db: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openswe.dashboard import user_preferences

    class UnreadablePreferences(UserRecords):
        async def get(
            self, login: str, key: str = "", *, session: AsyncSession | None = None
        ) -> JsonObject | None:
            assert session is not None
            await session.execute(text("SELECT 1 / 0"))
            return None

    monkeypatch.setattr(user_preferences, "USER_PREFERENCES", UnreadablePreferences("preferences"))
    async with postgres.session() as session:
        preferences = await user_preferences.get_user_preferences("alice", session=session)
        assert preferences["default_visibility"] == "private"
        assert await session.scalar(text("SELECT 1")) == 1


async def _driver_in_transaction(conn: AsyncConnection) -> bool:
    raw = await conn.get_raw_connection()
    return raw.driver_connection.is_in_transaction()


async def test_reads_run_each_statement_without_a_transaction(registry_db: None) -> None:
    async with postgres.reads() as conn:
        assert (await conn.execute(text("SELECT 1"))).scalar_one() == 1
        assert not await _driver_in_transaction(conn)


async def test_a_connection_used_for_reads_goes_back_to_the_pool_transactional(
    registry_db: None,
) -> None:
    async with postgres.reads() as conn:
        await conn.execute(text("SELECT 1"))
        used = (await conn.get_raw_connection()).driver_connection

    async with postgres.transaction() as conn:
        await conn.execute(text("SELECT 1"))
        assert (await conn.get_raw_connection()).driver_connection is used
        assert await _driver_in_transaction(conn)


async def test_a_thread_read_takes_no_transaction_unless_it_locks(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await index.create("t1", runtime="mda", metadata={"title": "Fix it"})
    opened: list[str] = []
    monkeypatch.setattr(
        index, "transaction", _recording(postgres.transaction, "transaction", opened)
    )
    monkeypatch.setattr(index, "reads", _recording(postgres.reads, "reads", opened))

    assert (await index.get("t1")) is not None
    assert (await index.get("t1", for_update=True)) is not None

    assert opened == ["reads", "transaction"]


def _recording(
    factory: Callable[[], AbstractAsyncContextManager[AsyncConnection]],
    name: str,
    opened: list[str],
) -> Callable[[], AbstractAsyncContextManager[AsyncConnection]]:
    def open_() -> AbstractAsyncContextManager[AsyncConnection]:
        opened.append(name)
        return factory()

    return open_


async def test_warm_leaves_every_pooled_connection_open(registry_db: None) -> None:
    await postgres.warm()

    pool = postgres.engine().pool
    assert isinstance(pool, QueuePool)
    assert pool.checkedin() == pool.size()


async def test_checkout_records_its_wait_and_whether_it_opened_a_connection(
    registry_db: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await postgres.close()
    recorded: list[tuple[dict[str, float], dict[str, str]]] = []
    monkeypatch.setattr(
        postgres.OtlpMetrics,
        "record_latencies",
        lambda seconds, *, attributes: recorded.append((dict(seconds), dict(attributes))),
    )
    monkeypatch.setenv("POSTGRES_SLOW_CHECKOUT_MS", "0")
    async with postgres.connection() as conn:
        await conn.execute(text("SELECT 1"))
    async with postgres.reads() as conn:
        await conn.execute(text("SELECT 1"))

    assert [list(seconds) for seconds, _ in recorded] == [
        ["open_swe_postgres_checkout"],
        ["open_swe_postgres_checkout"],
    ]
    # The first checkout opened the pool's connection; the second got it back.
    assert [attributes for _, attributes in recorded] == [
        {"pool_full": "false", "opened": "true", "outcome": "ok"},
        {"pool_full": "false", "opened": "false", "outcome": "ok"},
    ]
    assert not any(record.getMessage() == "Slow PostgreSQL checkout" for record in caplog.records)


async def test_slow_checkout_is_logged_with_the_pool_state(
    registry_db: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await postgres.close()
    # Every reading of the clock is 0.3s after the last, so the checkout takes at least that.
    ticks = iter(range(10_000))
    monkeypatch.setattr(postgres, "monotonic", lambda: next(ticks) * 0.3)
    monkeypatch.setenv("POSTGRES_SLOW_CHECKOUT_MS", "250")
    async with postgres.connection():
        pass

    (slow,) = [r for r in caplog.records if r.getMessage() == "Slow PostgreSQL checkout"]
    assert slow.__dict__["checkout_ms"] >= 250
    assert slow.__dict__["pool_checked_out"] == 0
    assert slow.__dict__["checkout_pool_full"] is False


async def test_a_checkout_that_times_out_on_a_full_pool_is_recorded(
    registry_db: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await postgres.close()
    monkeypatch.setenv("ANALYTICS_POOL_SIZE", "1")
    monkeypatch.setenv("ANALYTICS_POOL_OVERFLOW", "0")
    monkeypatch.setenv("ANALYTICS_POOL_TIMEOUT_SECONDS", "1")
    recorded: list[dict[str, str]] = []
    monkeypatch.setattr(
        postgres.OtlpMetrics,
        "record_latencies",
        lambda seconds, *, attributes: recorded.append(dict(attributes)),
    )
    try:
        async with postgres.connection():
            with pytest.raises(postgres.PoolTimeoutError):
                async with postgres.connection():
                    pass
    finally:
        await postgres.close()

    assert recorded[-1] == {"pool_full": "true", "opened": "false", "outcome": "timeout"}
    (failed,) = [r for r in caplog.records if r.getMessage() == "PostgreSQL checkout failed"]
    assert failed.__dict__["checkout_ms"] >= 1000
    assert failed.__dict__["pool_checked_out"] == failed.__dict__["pool_limit"] == 1
