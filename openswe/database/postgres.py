import asyncio
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from operator import attrgetter
from pathlib import Path
from time import monotonic, perf_counter

from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy import (
    Connection,
    ExceptionContext,
    ExecutionContext,
    bindparam,
    event,
    make_url,
    text,
)
from sqlalchemy.engine import AdaptedConnection
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.exc import DisconnectionError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    create_async_engine,
)
from sqlalchemy.pool import ConnectionPoolEntry, QueuePool

from openswe.config import ENV
from openswe.utils.otlp_metrics import OtlpMetrics

logger = logging.getLogger(__name__)

_ENGINE: AsyncEngine | None = None
_ENGINE_URI: str | None = None
_MIGRATIONS: ScriptDirectory | None = None
SCHEMA = "open_swe"
MIGRATION_DIR = Path(__file__).with_name("migrations")
MIGRATION_LOCK = 557314367248862439
# When the pool last took a connection back, in its record's ``info``.
_RETURNED_AT = "openswe_returned_at"
# When the connection was opened, in its record's ``info``.
_OPENED_AT = "openswe_opened_at"
_CHECKOUT_METRIC = "open_swe_postgres_checkout"


def uri() -> str:
    value = ENV.POSTGRES_URI.optional()
    if value is None and ENV.LANGSMITH_LANGGRAPH_API_VARIANT.get() == "local_dev":
        value = "postgresql://postgres:postgres@127.0.0.1:5433/postgres"
    if value is None:
        raise RuntimeError("POSTGRES_URI is required")
    if value.startswith("postgres://"):
        value = "postgresql://" + value.removeprefix("postgres://")
    if value.startswith("postgresql://"):
        value = "postgresql+asyncpg://" + value.removeprefix("postgresql://")
    if not value.startswith("postgresql+asyncpg://"):
        raise ValueError("PostgreSQL URI must use a PostgreSQL scheme")
    url = make_url(value)
    if "sslmode" in url.query:
        if "ssl" in url.query:
            raise ValueError("PostgreSQL URI must specify only one SSL mode")
        sslmode = url.query["sslmode"]
        if not isinstance(sslmode, str):
            raise ValueError("PostgreSQL URI must specify only one SSL mode")
        url = url.update_query_dict({"ssl": sslmode}).difference_update_query(["sslmode"])
    return url.render_as_string(hide_password=False)


def require_configured() -> None:
    uri()


def engine() -> AsyncEngine:
    global _ENGINE, _ENGINE_URI
    database_uri = uri()
    if _ENGINE is None or _ENGINE_URI != database_uri:
        cache_size = ENV.POSTGRES_STATEMENT_CACHE_SIZE
        url = make_url(database_uri)
        if cache_size.optional() is not None or "prepared_statement_cache_size" not in url.query:
            url = url.update_query_dict(
                {"prepared_statement_cache_size": str(cache_size.get_int(25))}
            )
        _ENGINE = create_async_engine(
            url,
            pool_size=ENV.ANALYTICS_POOL_SIZE.get_int(5),
            max_overflow=ENV.ANALYTICS_POOL_OVERFLOW.get_int(35),
            pool_timeout=ENV.ANALYTICS_POOL_TIMEOUT_SECONDS.get_int(5),
            pool_recycle=ENV.POSTGRES_POOL_RECYCLE_SECONDS.get_int(600),
            connect_args={
                "server_settings": {"application_name": "open-swe"},
                "statement_cache_size": cache_size.get_int(25),
            },
        )
        event.listen(_ENGINE.sync_engine, "connect", _set_search_path)
        event.listen(_ENGINE.sync_engine, "before_cursor_execute", _query_started)
        event.listen(_ENGINE.sync_engine, "after_cursor_execute", _query_finished)
        event.listen(_ENGINE.sync_engine, "handle_error", _query_failed)
        event.listen(_ENGINE.sync_engine, "checkout", _replace_dead_connection)
        event.listen(_ENGINE.sync_engine, "checkin", _note_returned)
        _ENGINE_URI = database_uri
    return _ENGINE


def _set_search_path(dbapi_connection: DBAPIConnection, record: ConnectionPoolEntry) -> None:
    # Once per connection instead of SET LOCAL in every transaction. Not as a
    # startup parameter, which PgBouncer refuses unless told to track it.
    record.info[_OPENED_AT] = monotonic()
    if isinstance(dbapi_connection, AdaptedConnection):
        record.info["postgres_pid"] = dbapi_connection.driver_connection.get_server_pid()
    autocommit = dbapi_connection.autocommit
    dbapi_connection.autocommit = True
    cursor = dbapi_connection.cursor()
    cursor.execute(f"SET search_path TO {SCHEMA}, public")
    cursor.close()
    dbapi_connection.autocommit = autocommit


def _replace_dead_connection(
    dbapi_connection: DBAPIConnection, record: ConnectionPoolEntry, proxy: object
) -> None:
    # In place of pool_pre_ping, which spends three round trips on it (BEGIN, a
    # ping, ROLLBACK). One query finds the same dead connections: closed by the
    # server, or dropped without a word by a failover and reset on first write.
    if not isinstance(dbapi_connection, AdaptedConnection):
        return
    # A connection that answered moments ago is almost surely alive, and on a busy loop
    # each ping costs tens of milliseconds; a turn checks out about fifty connections.
    # If a failover did drop it, its query fails, and that disconnect invalidates the
    # whole pool, so every later checkout reconnects.
    returned = record.info.get(_RETURNED_AT)
    idle_limit = ENV.POSTGRES_PING_AFTER_IDLE_SECONDS.get_int(5)
    if isinstance(returned, float) and monotonic() - returned < idle_limit:
        return
    try:
        dbapi_connection.run_async(lambda connection: connection.execute("SELECT 1"))
    except Exception as exc:
        # Ask the driver connection, not its type: Datadog wraps it in a proxy that
        # is no asyncpg.Connection.
        if dbapi_connection.driver_connection.is_closed():
            raise DisconnectionError(str(exc)) from exc
        raise


def _note_returned(dbapi_connection: DBAPIConnection | None, record: ConnectionPoolEntry) -> None:
    record.info[_RETURNED_AT] = monotonic()


def _query_started(
    conn: Connection,
    cursor: object,
    statement: str,
    parameters: object,
    context: ExecutionContext,
    executemany: bool,
) -> None:
    conn.info["slow_query_started"] = perf_counter()


def _log_slow_query(conn: Connection, statement: str | None, failed: bool) -> None:
    started = conn.info.pop("slow_query_started", None)
    threshold = ENV.POSTGRES_SLOW_QUERY_MS.get_int(1000)
    if not isinstance(started, float) or threshold <= 0:
        return
    duration_ms = (perf_counter() - started) * 1000
    if duration_ms >= threshold:
        logger.warning(
            "Slow PostgreSQL query",
            extra={
                "duration_ms": round(duration_ms, 2),
                "postgres_pid": conn.info.get("postgres_pid"),
                "sql_statement": statement,
                "query_failed": failed,
            },
        )


def _query_finished(
    conn: Connection,
    cursor: object,
    statement: str,
    parameters: object,
    context: ExecutionContext,
    executemany: bool,
) -> None:
    _log_slow_query(conn, statement, False)


def _query_failed(context: ExceptionContext) -> None:
    if context.connection is not None:
        _log_slow_query(context.connection, context.statement, True)


@asynccontextmanager
async def checkout() -> AsyncGenerator[AsyncConnection]:
    """A pooled connection, timing how long it took to get one.

    Getting one can mean waiting for the pool, once every connection it allows is out;
    opening a new connection; or pinging one that sat idle. On a busy loop each of those
    also waits its turn. The time goes to the ``open_swe_postgres_checkout`` histogram,
    split by whether the pool was full, whether a connection was opened and how the
    checkout ended, so a slow request can be told apart: queued for the pool, opening
    connections, or a busy loop. A checkout that times out or fails is timed too: those
    are the slowest of all.
    """
    pool = engine().pool
    busy = pool.checkedout() if isinstance(pool, QueuePool) else 0
    limit = pool.size() + pool._max_overflow if isinstance(pool, QueuePool) else 0  # noqa: SLF001
    timing = _Checkout(started=monotonic(), pool_full=0 < limit <= busy, busy=busy, limit=limit)
    got_one = False
    try:
        async with engine().connect() as conn:
            got_one = True
            opened_at = conn.info.get(_OPENED_AT)
            timing.record(
                "ok",
                opened=isinstance(opened_at, float) and opened_at >= timing.started,
                postgres_pid=conn.info.get("postgres_pid"),
            )
            yield conn
    except Exception as error:
        if not got_one:
            timing.record("timeout" if isinstance(error, PoolTimeoutError) else "error")
        raise


@dataclass(frozen=True, slots=True)
class _Checkout:
    started: float
    pool_full: bool
    busy: int
    limit: int

    def record(self, outcome: str, *, opened: bool = False, postgres_pid: object = None) -> None:
        waited = monotonic() - self.started
        OtlpMetrics.record_latencies(
            {_CHECKOUT_METRIC: waited},
            attributes={
                "pool_full": str(self.pool_full).lower(),
                "opened": str(opened).lower(),
                "outcome": outcome,
            },
        )
        threshold = ENV.POSTGRES_SLOW_CHECKOUT_MS.get_int(250)
        if outcome == "ok" and not 0 < threshold <= waited * 1000:
            return
        logger.warning(
            "Slow PostgreSQL checkout" if outcome == "ok" else "PostgreSQL checkout failed",
            extra={
                "checkout_ms": round(waited * 1000, 2),
                "checkout_outcome": outcome,
                "checkout_pool_full": self.pool_full,
                "checkout_opened": opened,
                "pool_checked_out": self.busy,
                "pool_limit": self.limit,
                "postgres_pid": postgres_pid,
            },
        )


@asynccontextmanager
async def connection() -> AsyncIterator[AsyncConnection]:
    async with checkout() as conn:
        yield conn


@asynccontextmanager
async def transaction() -> AsyncIterator[AsyncConnection]:
    async with checkout() as conn:
        threshold = ENV.POSTGRES_SLOW_QUERY_MS.get_int(1000)
        pid = conn.info.get("postgres_pid")
        started = perf_counter()
        try:
            async with conn.begin():
                yield conn
        finally:
            duration_ms = (perf_counter() - started) * 1000
            if 0 < threshold <= duration_ms:
                logger.warning(
                    "Slow PostgreSQL transaction",
                    extra={"postgres_pid": pid, "transaction_duration_ms": round(duration_ms, 2)},
                )


@asynccontextmanager
async def reads() -> AsyncGenerator[AsyncConnection]:
    """A connection whose statements each run on their own, with no BEGIN or COMMIT.

    For plain reads: at READ COMMITTED every statement already takes its own snapshot,
    and a SELECT without FOR UPDATE holds no lock, so a transaction around reads only
    adds two round trips. Not for writes, or for reads that must lock or share a
    snapshot.
    """
    async with checkout() as conn:
        # Client-side for asyncpg: no statement is sent. The pool restores the
        # default isolation level when the connection is returned.
        await conn.execution_options(isolation_level="AUTOCOMMIT")
        yield conn


@asynccontextmanager
async def read_session(
    existing: AsyncSession | None = None,
) -> AsyncGenerator[AsyncSession]:
    """Borrow a caller-owned session, or read through ``reads()`` with no transaction."""
    if existing is not None:
        yield existing
        return
    async with reads() as conn, AsyncSession(bind=conn, expire_on_commit=False) as orm:
        yield orm


def read_only_transaction() -> AbstractAsyncContextManager[AsyncConnection]:
    return _read_only_transaction(discard_connection=False)


def untrusted_read_only_transaction() -> AbstractAsyncContextManager[AsyncConnection]:
    """A ``read_only_transaction`` for arbitrary SQL, whose connection never returns to the pool.

    Read-only SQL can still leave session state that a rollback keeps, such as
    a session advisory lock.
    """
    return _read_only_transaction(discard_connection=True)


@asynccontextmanager
async def _read_only_transaction(*, discard_connection: bool) -> AsyncIterator[AsyncConnection]:
    async with checkout() as conn:
        transaction = await conn.begin()
        try:
            await conn.execute(text("SET TRANSACTION READ ONLY"))
            yield conn
        finally:
            if transaction.is_active:
                await transaction.rollback()
            if discard_connection:
                await conn.invalidate()


@asynccontextmanager
async def snapshot_transaction() -> AsyncIterator[AsyncConnection]:
    """A read-only transaction whose every statement sees one database snapshot.

    ``read_only_transaction`` runs at READ COMMITTED, where each statement takes
    its own snapshot: a multi-statement read can observe rows written after the
    head version it already read, which is exactly the inconsistency a client
    reducing a snapshot plus a live event stream would double-apply.
    """
    async with checkout() as conn:
        transaction = await conn.begin()
        try:
            await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            yield conn
        finally:
            # The isolation level is transaction-scoped, so the rollback is what
            # resets it before the connection goes back to the pool.
            if transaction.is_active:
                await transaction.rollback()


@dataclass
class AfterCommit:
    callbacks: list[Callable[[], Awaitable[None]]] = field(default_factory=list)

    @classmethod
    async def defer(cls, session: AsyncSession, callback: Callable[[], Awaitable[None]]) -> None:
        pending = session.info.get("openswe_after_commit")
        if not isinstance(pending, cls):
            raise ValueError("After-commit callbacks require a postgres.session-owned transaction")
        pending.callbacks.append(callback)

    async def run(self) -> None:
        for callback in self.callbacks:
            await callback()


@asynccontextmanager
async def session(existing: AsyncSession | None = None) -> AsyncIterator[AsyncSession]:
    """Borrow a caller-owned session, or own a transaction and flush before commit."""
    if existing is not None:
        yield existing
        return
    pending = AfterCommit()
    try:
        async with transaction() as conn:
            async with AsyncSession(bind=conn, expire_on_commit=False) as orm:
                orm.info["openswe_after_commit"] = pending
                yield orm
                await orm.flush()
                if not conn.in_transaction():
                    pending.callbacks.clear()
        await pending.run()
    finally:
        pending.callbacks.clear()


async def migrate() -> None:
    logger.info(
        "Initializing database",
        extra={"database_setting": "POSTGRES_URI", "database_schema": SCHEMA},
    )
    migrations = await asyncio.to_thread(load_migrations)
    async with engine().connect() as conn:
        await conn.execution_options(isolation_level="AUTOCOMMIT")
        while not await conn.scalar(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": MIGRATION_LOCK}
        ):
            await conn.commit()
            await asyncio.sleep(0.1)
        await conn.commit()
        await conn.execution_options(isolation_level="READ COMMITTED")
        try:
            await conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}"))
            await conn.commit()
            await conn.run_sync(upgrade, migrations)
        finally:
            await conn.rollback()
            await conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": MIGRATION_LOCK})
            await conn.commit()
    logger.info(
        "Database initialized",
        extra={"database_setting": "POSTGRES_URI", "database_schema": SCHEMA},
    )


async def warm() -> None:
    """Open every connection the pool keeps, so the first requests after startup find them open.

    A new connection is a TCP and TLS handshake, authentication and the search path: round
    trips that, on a loop still busy with startup, cost each early request a tenth of a
    second or more.
    """
    pool = engine().pool
    size = pool.size() if isinstance(pool, QueuePool) else 1
    async with AsyncExitStack() as stack:
        opened = await asyncio.gather(
            *(stack.enter_async_context(engine().connect()) for _ in range(size)),
            return_exceptions=True,
        )
    failures = [result for result in opened if isinstance(result, BaseException)]
    if failures:
        logger.warning(
            "Opening pooled PostgreSQL connections failed",
            extra={"failed_connections": len(failures), "pool_size": size},
            exc_info=failures[0],
        )


def load_migrations() -> ScriptDirectory:
    global _MIGRATIONS
    if _MIGRATIONS is None:
        _MIGRATIONS = ScriptDirectory(str(MIGRATION_DIR))
        list(_MIGRATIONS.walk_revisions())
    return _MIGRATIONS


def upgrade(
    conn: Connection,
    migrations: ScriptDirectory,
    schema: str = SCHEMA,
    revision: str = "heads",
) -> None:
    external_transaction = conn.in_transaction()
    previous_path = conn.exec_driver_sql("SHOW search_path").scalar_one()
    scope = "LOCAL " if external_transaction else ""
    conn.exec_driver_sql(f"SET {scope}search_path TO {schema}, public")
    if not external_transaction:
        conn.commit()
    upgrade_revisions = attrgetter("_upgrade_revs")(migrations)
    context = MigrationContext.configure(
        connection=conn,
        opts={
            "fn": lambda current, _: upgrade_revisions(revision, current),
            "version_table_schema": schema,
            "transaction_per_migration": True,
        },
    )
    if ENV.OPENSWE_ENV.optional() == "preview":
        drop_stale_revisions(conn, context, migrations, schema)
        if not external_transaction:
            conn.commit()
    try:
        with Operations.context(context), context.begin_transaction():
            context.run_migrations()
    finally:
        if not external_transaction:
            conn.rollback()
            conn.execute(
                text("SELECT set_config('search_path', :path, false)"), {"path": previous_path}
            )
            conn.commit()


def drop_stale_revisions(
    conn: Connection,
    context: MigrationContext,
    migrations: ScriptDirectory,
    schema: str,
) -> None:
    """Forget stamped revisions the preview tree no longer chains to its heads.

    A revision is stale when its branch left the preview tree, so no script knows it
    (its tables stay behind), or when a rebase chained it beneath another stamped one.
    """
    current = set(context.get_current_heads())
    unknown = current - {script.revision for script in migrations.walk_revisions()}
    known = current - unknown
    if unknown and not known:
        # An empty alembic_version would replay every migration over the existing schema.
        raise CommandError(
            f"Every stamped revision is unknown ({', '.join(sorted(unknown))}); "
            "stamp a known revision before migrating"
        )
    superseded = known & {
        script.revision
        for head in known
        for script in migrations.walk_revisions(head=head)
        if script.revision != head
    }
    if unknown:
        logger.warning(
            "Dropping unknown migration revisions",
            extra={"unknown_revisions": sorted(unknown)},
        )
    if superseded:
        logger.warning(
            "Dropping superseded migration revisions",
            extra={"superseded_revisions": sorted(superseded)},
        )
    if stale := sorted(unknown | superseded):
        conn.execute(
            text(
                f"DELETE FROM {schema}.alembic_version WHERE version_num IN :revisions"
            ).bindparams(bindparam("revisions", expanding=True)),
            {"revisions": stale},
        )


def execute_revision(conn: Connection, migrations: ScriptDirectory, revision: str) -> None:
    context = MigrationContext.configure(connection=conn)
    with Operations.context(context):
        migrations.get_revision(revision).module.upgrade()


async def close() -> None:
    global _ENGINE, _ENGINE_URI
    if _ENGINE is not None:
        await _ENGINE.dispose()
    _ENGINE = None
    _ENGINE_URI = None
