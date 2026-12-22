"""The thread index in PostgreSQL: each thread's metadata, runtime and last known status.

The index answers thread reads, updates and searches in the Agent Server's own
shape, so callers of ``client.threads`` see no change, and each change is copied
to the thread's runtimes. Runs, checkpoints and streams stay with the runtime.
"""

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Final, Literal, Self
from uuid import UUID, uuid7

from langgraph_sdk.schema import ThreadSelectField
from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, ValidationError
from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncConnection

from openswe.agent_api.client import MDA_RUNTIME, RUNTIME_METADATA_KEY
from openswe.database.postgres import reads, transaction
from openswe.database.shared_reads import SharedReads
from openswe.github.pull_request_key import PullRequestKey
from openswe.sandboxes.this_mac import MacSandbox
from openswe.thread_ids import mda_successor_thread_id
from openswe.threads.creation import TITLE_LOCKED_KEY
from openswe.ui_invalidations import Topic

Runtime = Literal["local", "mda"]
ThreadStatus = Literal["idle", "busy", "interrupted", "error"]
SortBy = Literal["thread_id", "status", "created_at", "updated_at"]
SelectField = Literal[
    "thread_id", "created_at", "updated_at", "metadata", "status", "values", "interrupts", "config"
]

# When someone last stopped the thread, in epoch milliseconds.
STOPPED_AT_KEY: Final = "stopped_at_ms"
# The MDA tenant a thread was created in. Set once at creation; updates never change it.
MDA_TENANT_KEY: Final = "mda_tenant"
# The MDA deployment a thread runs on, when not the one at MDA_RUNTIME_URL: POORWILL for
# the one at MDA_POORWILL_RUNTIME_URL. Set once at creation; updates never change it, so
# every later read, run and cancel finds the thread where it was made.
MDA_DEPLOYMENT_KEY: Final = "mda_deployment"
POORWILL: Final = "poorwill"
_LIVE_RUN: Final = frozenset({"pending", "running"})
# What the index keeps of an Agent Server thread; its values are its whole conversation.
INDEXED_FIELDS: Final[list[ThreadSelectField]] = [
    "thread_id",
    "metadata",
    "status",
    "created_at",
    "updated_at",
]
# A thread made before its owner linked GitHub names them ``user:<owner_user_id>``, while
# their session and every later thread name them by their GitHub login. The thread's owner
# is ``owner_user_id``, so it reads as that person's GitHub login once they link one, unless
# another person's GitHub identity carries the same login, as after a rename and reuse.
_METADATA: Final = """(CASE
    WHEN metadata->>'owner_login' = 'user:' || (metadata->>'owner_user_id') THEN metadata
        || coalesce((
            SELECT jsonb_build_object('owner_login', github.login) FROM user_identity AS github
            WHERE github.user_id = CAST(metadata->>'owner_user_id' AS uuid)
              AND github.provider = 'github' AND github.login <> ''
              AND NOT EXISTS (
                  SELECT 1 FROM user_identity AS other
                  WHERE other.provider = 'github'
                    AND lower(other.login) = lower(github.login)
                    AND other.user_id <> github.user_id
              )
            ORDER BY github.external_id
            LIMIT 1
        ), '{}'::jsonb)
    ELSE metadata
END) AS metadata"""
_COLUMNS: Final = f"thread_id, runtime, {_METADATA}, status, created_at, updated_at"
# The thread's sidebar title, derived as ``summary.metadata_title`` does.
_TITLE: Final = """(CASE
    WHEN jsonb_typeof(metadata->'title') = 'string' AND btrim(metadata->>'title') <> ''
        THEN metadata->>'title'
    WHEN metadata->>'kind' = 'reviewer' THEN coalesce('Review: ' || nullif(concat_ws(' ',
        CASE WHEN jsonb_typeof(metadata->'pr'->'number') = 'number'
            THEN '#' || (metadata->'pr'->>'number') END,
        nullif(btrim(metadata->'pr'->>'title'), '')), ''), 'Review: pending')
    ELSE 'Untitled agent'
END)"""


# Every metadata field the dashboard's thread search reads, lowercased, as the
# trigram-indexed ``thread_search_text`` function (migration 0116) derives it.
# It may hold more than the dashboard matches, never less, since the dashboard
# checks each thread it gets back again; changing it takes a migration that
# replaces the function and rebuilds its index.
_SEARCHABLE: Final = "thread_search_text(metadata)"
# A title match outranks a match elsewhere at any age (3 x the floor > 1); within
# each, recent activity counts most, its weight halving every half-life down to
# the floor, so an old thread stays findable.
_RECENCY_HALF_LIFE: Final = timedelta(days=7)
_RECENCY_FLOOR: Final = 0.4
_RANK: Final = f"""CAST((CASE
        WHEN starts_with(lower({_TITLE}), :text) THEN 4
        WHEN strpos(lower({_TITLE}), :text) > 0 THEN 3
        ELSE 1
    END) * ({_RECENCY_FLOOR} + {1 - _RECENCY_FLOOR} * power(0.5, least(
        extract(epoch FROM clock_timestamp() - updated_at)
        / {_RECENCY_HALF_LIFE.total_seconds()}, 64))) AS float8)"""


# Within ``SHARED_READS.scope()`` a thread is read once and later reads share it; any
# write to the index from within the scope forgets every shared read. A write from
# another request forgets nothing, so a read that checks for one, such as a stop that
# came while a run started, passes ``fresh=True``.
SHARED_READS: Final = SharedReads("indexed_thread_reads")

_status = TypeAdapter(ThreadStatus)


def as_status(value: object) -> ThreadStatus | None:
    """``value`` as a thread status, or ``None`` when it is not one."""
    try:
        return _status.validate_python(value)
    except ValidationError:
        return None


_metadata = TypeAdapter(dict[str, JsonValue])


def _time(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value) if isinstance(value, str) and value else None


class ThreadExistsError(Exception):
    """``create`` with ``if_exists="raise"`` found the thread already indexed."""


class SandboxAlreadyBoundError(Exception):
    """``create`` found an external sandbox already bound to another thread."""


class IndexedThread(BaseModel):
    thread_id: str
    runtime: Runtime
    metadata: dict[str, JsonValue]
    status: ThreadStatus
    created_at: datetime
    updated_at: datetime
    # How well the thread matched a text search, higher first; ``None`` outside one.
    rank: float | None = None

    @classmethod
    def from_row(cls, row: RowMapping) -> Self:
        return cls.model_validate(dict(row))

    @classmethod
    async def sandbox_caller(cls, sandbox_id: str, *, limit: int) -> tuple[Self, bool] | None:
        """Read the first non-worker binding and its pinned owner's GitHub link together."""
        async with reads() as conn:
            row = (
                (
                    await conn.execute(
                        text(f"""
                        WITH bound AS (
                            SELECT {_COLUMNS} FROM thread_index
                            WHERE metadata @> CAST(:filter AS jsonb)
                            ORDER BY created_at, thread_id
                            LIMIT :limit
                        )
                        SELECT {_COLUMNS}, coalesce((
                            SELECT login <> '' FROM user_identity
                            WHERE user_id = CAST(bound.metadata->>'owner_user_id' AS uuid)
                              AND provider = 'github'
                            ORDER BY external_id
                            LIMIT 1
                        ), false) AS owner_has_github
                        FROM bound
                        WHERE metadata->>'task_id' IS NULL
                          AND (SELECT count(*) FROM bound) < :limit
                        ORDER BY created_at, thread_id
                        LIMIT 1
                    """),
                        {"filter": json.dumps({"sandbox_id": sandbox_id}), "limit": limit},
                    )
                )
                .mappings()
                .one_or_none()
            )
        return (cls.from_row(row), bool(row["owner_has_github"])) if row else None

    @property
    def latest_run_live(self) -> bool:
        """Whether the latest run recorded in its metadata is still pending or running."""
        return self.metadata.get("latest_run_status") in _LIVE_RUN

    @property
    def on_a_mac(self) -> bool:
        """Whether this is a This Mac thread, which ran on its owner's machine and runs no more."""
        return MacSandbox.names(self.metadata.get("sandbox_id"))

    @property
    def tenant_scoped(self) -> bool:
        """Whether MDA scopes it to a tenant, the only way the backend's runs act as a person."""
        tenant = self.metadata.get(MDA_TENANT_KEY)
        return isinstance(tenant, str) and bool(tenant)

    @classmethod
    def from_agent_server(cls, thread: Mapping[str, object]) -> Self | None:
        """The thread as the local Agent Server keeps it; ``None`` without its timestamps."""
        raw_metadata = thread.get("metadata")
        metadata = _metadata.validate_python(raw_metadata if isinstance(raw_metadata, dict) else {})
        created_at, updated_at = _time(thread.get("created_at")), _time(thread.get("updated_at"))
        thread_id = thread.get("thread_id")
        if created_at is None or updated_at is None or not isinstance(thread_id, str):
            return None
        return cls(
            thread_id=thread_id,
            runtime="mda" if metadata.get(RUNTIME_METADATA_KEY) == MDA_RUNTIME else "local",
            metadata=metadata,
            status=as_status(thread.get("status")) or "idle",
            created_at=created_at,
            updated_at=updated_at,
        )

    @staticmethod
    def updatable(metadata: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
        """``metadata`` an update may write: except backend-pinned authority fields."""
        return {
            key: value
            for key, value in metadata.items()
            if key
            not in {
                MDA_TENANT_KEY,
                MDA_DEPLOYMENT_KEY,
                "relayed_thread",
                "user_mount_scope",
                "user_files_owner",
            }
        }

    async def update_if_current(
        self, metadata: Mapping[str, JsonValue], status: ThreadStatus
    ) -> Self | None:
        """Update this snapshot only if no writer has changed it since it was read."""
        async with transaction() as conn:
            row = (
                (
                    await conn.execute(
                        text(
                            "UPDATE thread_index SET metadata = metadata || CAST(:metadata AS jsonb), "
                            "status_since = CASE WHEN status = :status THEN status_since "
                            "ELSE clock_timestamp() END, status = :status, "
                            "updated_at = clock_timestamp() WHERE thread_id = :thread_id "
                            f"AND updated_at = :updated_at RETURNING {_COLUMNS}"
                        ),
                        {
                            "thread_id": self.thread_id,
                            "updated_at": self.updated_at,
                            "metadata": json.dumps(IndexedThread.updatable(metadata)),
                            "status": status,
                        },
                    )
                )
                .mappings()
                .first()
            )
        SHARED_READS.forget()
        return None if row is None else self.from_row(row)

    def stopped_since(self, moment_ms: int) -> bool:
        """Whether someone stopped the thread at or after ``moment_ms``."""
        stopped = self.metadata.get(STOPPED_AT_KEY)
        return isinstance(stopped, int) and stopped >= moment_ms

    async def pull_requests(self, conn: AsyncConnection) -> set[PullRequestKey]:
        """The open pull requests whose pages show this thread: those it works on, or the one it reviews."""
        # Imported on use: the pull request registry's imports reach back into this module.
        from openswe.github.pull_requests import PullRequest

        keys = set(await PullRequest.open_keys_for_thread(conn, self.thread_id))
        if self.metadata.get("kind") == "reviewer" and isinstance(
            pr := self.metadata.get("pr"), dict
        ):
            owner, repo, number = pr.get("owner"), pr.get("name"), pr.get("number")
            if isinstance(owner, str) and isinstance(repo, str) and isinstance(number, int):
                keys.add(PullRequestKey.of(owner, repo, number))
        return keys

    def as_langgraph(self, select: Sequence[SelectField] | None = None) -> dict[str, JsonValue]:
        """The thread as the Agent Server serves it; its state stays with the runtime."""
        thread: dict[str, JsonValue] = {
            "thread_id": self.thread_id,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "metadata": self.metadata,
            "status": self.status,
            "values": {},
            "interrupts": {},
            "config": {},
            "error": None,
        }
        if select:
            thread = {key: thread[key] for key in select if key in thread}
        if self.rank is not None:
            thread["search_rank"] = self.rank
        return thread


# The longest a text search over thread_index may run.
TEXT_SEARCH_TIMEOUT: Final = "15s"


class ThreadSearch(BaseModel):
    """The Agent Server's ``POST /threads/search`` body, as far as Open SWE uses it.

    ``text`` is Open SWE's own: it keeps threads whose searchable metadata holds
    it and ranks them by :data:`_RANK` ahead of ``sort_by``.
    """

    model_config = ConfigDict(extra="ignore")

    metadata: dict[str, JsonValue] = {}
    ids: list[str] | None = None
    status: ThreadStatus | None = None
    runtime: Runtime | None = None
    sort_by: SortBy = "created_at"
    sort_order: Literal["asc", "desc"] = "desc"
    activity_order: bool = False
    limit: int = Field(default=10, ge=0)
    offset: int = Field(default=0, ge=0)
    select: list[SelectField] | None = None
    text: str | None = None

    def _where(self) -> tuple[str, dict[str, object]]:
        clauses = ["metadata @> CAST(:filter AS jsonb)"]
        params: dict[str, object] = {"filter": json.dumps(self.metadata)}
        if self.text:
            clauses.append(
                f"({_SEARCHABLE} LIKE :pattern OR "
                f"(length(:text) >= 3 AND :text ~ '^[[:alpha:] _-]+$' AND :text OPERATOR(public.<%) {_SEARCHABLE}))"
            )
            params["text"] = self.text.lower()
            params["pattern"] = f"%{self._escaped_text}%"
        if self.ids is not None:
            clauses.append("thread_id = ANY(:ids)")
            params["ids"] = self.ids
        if self.runtime is not None:
            clauses.append("runtime = :runtime")
            params["runtime"] = self.runtime
        if self.status is not None:
            clauses.append("status = :status")
            params["status"] = self.status
        return " AND ".join(clauses), params

    @property
    def _escaped_text(self) -> str:
        """The search text as a ``LIKE`` literal, its wildcards and escape character matched as-is."""
        text = (self.text or "").lower()
        return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    async def _limit_text_search(self, conn: AsyncConnection) -> None:
        """Bound a text search's time and set the fuzzy match's ``word_similarity`` floor for ``<%``."""
        if not self.text:
            return
        # Past this a text search errors instead of holding the caller (and the database) for minutes.
        await conn.execute(text(f"SET LOCAL statement_timeout = '{TEXT_SEARCH_TIMEOUT}'"))
        await conn.execute(text("SET LOCAL pg_trgm.word_similarity_threshold = 0.5"))

    async def run(self, *, conn: AsyncConnection | None = None) -> list[IndexedThread]:
        """The matching threads, read in ``conn``'s transaction when given.

        A text search's limits then hold for the rest of that transaction. Without
        ``conn``, only a text search opens a transaction, to keep its limits to itself;
        any other is one statement, read on its own.
        """
        if conn is None:
            async with transaction() if self.text else reads() as connection:
                return await self.run(conn=connection)
        where, params = self._where()
        order = "ASC" if self.sort_order == "asc" else "DESC"
        ordering = self.sort_by
        if self.activity_order and self.sort_by == "updated_at":
            ordering = "last_activity_at"
        columns, ranking = _COLUMNS, ""
        if self.text:
            columns, ranking = f"{_COLUMNS}, {_RANK} AS rank", "rank DESC, "
        await self._limit_text_search(conn)
        rows = (
            await conn.execute(
                text(
                    f"SELECT {columns} FROM thread_index WHERE {where} "
                    f"ORDER BY {ranking}{ordering} {order}, thread_id {order} "
                    "LIMIT :limit OFFSET :offset"
                ),
                {**params, "limit": self.limit, "offset": self.offset},
            )
        ).mappings()
        return [IndexedThread.from_row(row) for row in rows]

    async def count(self) -> int:
        where, params = self._where()
        # As in ``run``: only a text search needs a transaction.
        async with transaction() if self.text else reads() as conn:
            await self._limit_text_search(conn)
            counted = await conn.scalar(
                text(f"SELECT count(*) FROM thread_index WHERE {where}"), params
            )
        return int(counted or 0)


class OwnedThreadSearch(ThreadSearch):
    owner_id: UUID
    owner_login: str

    def _where(self) -> tuple[str, dict[str, object]]:
        where, params = super()._where()
        params["owner"] = json.dumps({"owner_user_id": str(self.owner_id)})
        params["owner_login"] = self.owner_login.strip().lower()
        return (
            f"{where} AND (metadata @> CAST(:owner AS jsonb) OR "
            "(metadata->>'owner_user_id' IS NULL AND "
            "lower(btrim(metadata->>'owner_login')) = :owner_login))",
            params,
        )


async def has_sandbox(sandbox_id: str) -> bool:
    """Whether any indexed thread is already bound to ``sandbox_id``."""
    async with transaction() as conn:
        row = await conn.scalar(
            text("SELECT 1 FROM thread_index WHERE metadata @> CAST(:filter AS jsonb) LIMIT 1"),
            {"filter": json.dumps({"sandbox_id": sandbox_id})},
        )
    return row is not None


@SHARED_READS.forgets
async def create(
    thread_id: str,
    *,
    runtime: Runtime,
    metadata: Mapping[str, JsonValue] | None = None,
    if_exists: Literal["raise", "do_nothing"] = "raise",
    status: ThreadStatus = "idle",
    created_at: datetime | None = None,
    updated_at: datetime | None = None,
) -> IndexedThread:
    """Index a thread; with ``do_nothing`` an existing one is returned as it is."""
    from openswe.sandboxes.user_mount import UserMount

    meta = dict(metadata or {})
    meta.pop("user_mount_scope", None)
    meta.pop("user_files_owner", None)
    if runtime == "mda" and created_at is None:
        if owner := await UserMount.for_new_thread(meta):
            meta["user_files_owner"] = str(owner)
    external_sandbox_id = (
        meta.get("sandbox_id")
        if meta.get("sandbox_owner") == "external"
        and meta.get("task_id") is None
        and isinstance(meta.get("sandbox_id"), str)
        else None
    )
    async with transaction() as conn:
        if external_sandbox_id is not None:
            await conn.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                {"key": f"external_sandbox:{external_sandbox_id}"},
            )
            taken = await conn.scalar(
                text(
                    "SELECT 1 FROM thread_index "
                    "WHERE thread_id <> :thread_id AND metadata @> CAST(:filter AS jsonb) LIMIT 1"
                ),
                {"thread_id": thread_id, "filter": json.dumps({"sandbox_id": external_sandbox_id})},
            )
            if taken is not None:
                raise SandboxAlreadyBoundError(external_sandbox_id)
        row = (
            (
                await conn.execute(
                    text(
                        f"""
                    INSERT INTO thread_index
                        (id, thread_id, runtime, metadata, status, created_at, updated_at)
                    VALUES (:id, :thread_id, :runtime, CAST(:metadata AS jsonb), :status,
                            coalesce(:created_at, clock_timestamp()),
                            coalesce(:updated_at, :created_at, clock_timestamp()))
                    ON CONFLICT (thread_id) DO NOTHING
                    RETURNING {_COLUMNS}
                    """
                    ),
                    {
                        "id": uuid7(),
                        "thread_id": thread_id,
                        "runtime": runtime,
                        "metadata": json.dumps(meta),
                        "status": status,
                        "created_at": created_at,
                        "updated_at": updated_at,
                    },
                )
            )
            .mappings()
            .first()
        )
        if row is not None:
            await Topic.THREADS.activity(conn, IndexedThread.from_row(row).metadata)
    if row is not None:
        return IndexedThread.from_row(row)
    if if_exists == "raise":
        raise ThreadExistsError(thread_id)
    existing = await get(thread_id)
    if existing is None:
        raise ThreadExistsError(thread_id)
    return existing


@SHARED_READS.forgets
async def import_newer(threads: Sequence[IndexedThread]) -> None:
    """Index threads as the Agent Server has them, except those the index has a newer copy of."""
    if not threads:
        return
    async with transaction() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO thread_index
                    (id, thread_id, runtime, metadata, status, created_at, updated_at)
                VALUES (:id, :thread_id, :runtime, CAST(:metadata AS jsonb), :status,
                        :created_at, :updated_at)
                ON CONFLICT (thread_id) DO UPDATE SET
                    runtime = EXCLUDED.runtime, metadata = EXCLUDED.metadata,
                    status = EXCLUDED.status, updated_at = EXCLUDED.updated_at
                WHERE thread_index.updated_at < EXCLUDED.updated_at
                """
            ),
            [
                {
                    "id": uuid7(),
                    **thread.model_dump(exclude={"metadata"}),
                    "metadata": json.dumps(thread.metadata),
                }
                for thread in threads
            ],
        )


@SHARED_READS.forgets
async def sync(thread_id: str, read: Callable[[], Awaitable[IndexedThread | None]]) -> None:
    """Index a thread as ``read`` finds it on the Agent Server now, or drop it once gone.

    Syncs of one thread take turns, each reading inside its turn, so a sync that
    read an older copy can never land after one that read a newer copy. The
    status here is kept, since it follows runs the Agent Server does not see
    for threads that run on MDA.
    """
    async with transaction() as conn:
        await conn.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"thread_index:{thread_id}"},
        )
        thread = await read()
        if thread is None:
            await conn.execute(
                text("DELETE FROM thread_index WHERE thread_id = :thread_id"),
                {"thread_id": thread_id},
            )
            return
        await conn.execute(
            text(
                """
                INSERT INTO thread_index
                    (id, thread_id, runtime, metadata, status, created_at, updated_at)
                VALUES (:id, :thread_id, :runtime, CAST(:metadata AS jsonb), :status,
                        :created_at, :updated_at)
                ON CONFLICT (thread_id) DO UPDATE SET
                    runtime = EXCLUDED.runtime, metadata = EXCLUDED.metadata,
                    updated_at = greatest(thread_index.updated_at, EXCLUDED.updated_at)
                """
            ),
            {
                "id": uuid7(),
                **thread.model_dump(exclude={"metadata"}),
                "metadata": json.dumps(thread.metadata),
            },
        )


async def get(
    thread_id: str,
    *,
    conn: AsyncConnection | None = None,
    for_update: bool = False,
    fresh: bool = False,
) -> IndexedThread | None:
    """The indexed thread. Within ``SHARED_READS.scope()`` a plain read is shared, unless
    ``fresh``: one that must see what another request wrote since asks for it."""
    if conn is None:
        if for_update:
            # A lock outlives its statement only inside a transaction.
            async with transaction() as connection:
                return await get(thread_id, conn=connection, for_update=True)
        if fresh:
            return await _read(thread_id)
        shared = await SHARED_READS.read(thread_id, lambda: _read(thread_id))
        # Each caller gets its own copy, so one that edits its metadata changes no other's.
        return None if shared is None else shared.model_copy(deep=True)
    locked = " FOR UPDATE" if for_update else ""
    row = (
        (
            await conn.execute(
                text(f"SELECT {_COLUMNS} FROM thread_index WHERE thread_id = :thread_id{locked}"),
                {"thread_id": thread_id},
            )
        )
        .mappings()
        .first()
    )
    return None if row is None else IndexedThread.from_row(row)


async def _read(thread_id: str) -> IndexedThread | None:
    # A plain read needs no transaction.
    async with reads() as connection:
        return await get(thread_id, conn=connection)


async def live_thread_id(thread_id: str) -> str:
    """Where new activity for ``thread_id`` goes: the thread itself, or for a ``local``
    thread, which takes none, or a recovered review, its deterministic successor."""
    while (thread := await get(thread_id)) is not None:
        successor = mda_successor_thread_id(thread_id)
        if thread.runtime != "local" and thread.metadata.get("succeeded_by") != successor:
            break
        thread_id = successor
    return thread_id


async def current_thread_id(thread_id: str) -> str:
    """The thread to read for ``thread_id``: its successor once activity has moved
    there, else the thread itself."""
    live = await live_thread_id(thread_id)
    if live != thread_id and await get(live) is not None:
        return live
    return thread_id


@SHARED_READS.forgets
async def update(
    thread_id: str, metadata: Mapping[str, JsonValue], *, unless_title_locked: bool = False
) -> IndexedThread | None:
    """Merge ``metadata`` into the thread's, key by key, as the Agent Server's PATCH does;
    with ``unless_title_locked``, not into a thread a person renamed."""
    locked = (
        f"AND metadata -> '{TITLE_LOCKED_KEY}' IS DISTINCT FROM 'true' "
        if unless_title_locked
        else ""
    )
    async with transaction() as conn:
        row = (
            (
                await conn.execute(
                    text(
                        f"UPDATE thread_index SET metadata = metadata || CAST(:metadata AS jsonb), "
                        f"updated_at = clock_timestamp() WHERE thread_id = :thread_id {locked}"
                        f"RETURNING {_COLUMNS}"
                    ),
                    {
                        "thread_id": thread_id,
                        "metadata": json.dumps(IndexedThread.updatable(metadata)),
                    },
                )
            )
            .mappings()
            .first()
        )
        if row is not None and metadata.keys() & {"updated_at_ms", "title", "resolved"}:
            await Topic.THREADS.activity(conn, IndexedThread.from_row(row).metadata)
    return None if row is None else IndexedThread.from_row(row)


@SHARED_READS.forgets
async def pin_user_mount(thread_id: str, scope: str, sandbox_id: str) -> IndexedThread | None:
    """Pin one scope before granting access, even when first runs race."""
    async with transaction() as conn:
        result = await conn.execute(
            text(
                "UPDATE thread_index SET metadata = metadata || CAST(:patch AS jsonb), "
                "updated_at = clock_timestamp() WHERE thread_id = :thread_id "
                "AND metadata ->> 'sandbox_id' = :sandbox_id "
                "AND metadata ->> 'visibility' = 'private' "
                "AND (NOT (metadata ? 'user_mount_scope') OR metadata ->> 'user_mount_scope' = :scope) "
                f"RETURNING {_COLUMNS}"
            ),
            {
                "thread_id": thread_id,
                "sandbox_id": sandbox_id,
                "scope": scope,
                "patch": json.dumps({"user_mount_scope": scope}),
            },
        )
        row = result.mappings().first()
    return None if row is None else IndexedThread.from_row(row)


@SHARED_READS.forgets
async def update_unless_newer(
    thread_id: str, metadata: Mapping[str, JsonValue], *, stamp_key: str, stamp: datetime
) -> bool:
    """Merge ``metadata``, with ``stamp`` under ``stamp_key``, unless the thread already holds
    a later stamp there; an event delivered out of order leaves the newer write in place.
    Returns whether it was written."""
    async with transaction() as conn:
        result = await conn.execute(
            text(
                "UPDATE thread_index SET metadata = metadata || CAST(:metadata AS jsonb), "
                "updated_at = clock_timestamp() WHERE thread_id = :thread_id "
                "AND (metadata ->> :stamp_key IS NULL "
                "OR CAST(metadata ->> :stamp_key AS timestamptz) <= :stamp)"
            ),
            {
                "thread_id": thread_id,
                "metadata": json.dumps(
                    {**IndexedThread.updatable(metadata), stamp_key: stamp.isoformat()}
                ),
                "stamp_key": stamp_key,
                "stamp": stamp,
            },
        )
    return result.rowcount > 0


@SHARED_READS.forgets
async def set_status(
    thread_id: str,
    status: ThreadStatus,
    *,
    metadata: Mapping[str, JsonValue] | None = None,
    expected_run_id: str | None = None,
    prior_run_id: str | None = None,
) -> None:
    """Record the thread's status; starting or stopping work makes its owner's thread lists and
    its pull requests' pages stale.

    When ``expected_run_id`` is given with a non-busy status, ``metadata`` is merged only if
    ``latest_run_id`` has not advanced past ``prior_run_id`` (or already equals
    ``expected_run_id``), and a newer live run keeps its ``status`` untouched so a late or
    racing completion cannot overwrite it.
    """
    updatable = IndexedThread.updatable(metadata) if metadata else {}
    params: dict[str, object] = {"thread_id": thread_id, "status": status}
    if expected_run_id is not None and status != "busy":
        params["expected_run_id"] = expected_run_id
        params["prior_run_id"] = prior_run_id
        matches_run = (
            "(metadata->>'latest_run_id' IS NOT DISTINCT FROM CAST(:prior_run_id AS text) "
            "OR metadata->>'latest_run_id' = :expected_run_id)"
        )
        newer_live = (
            f"(NOT {matches_run} AND metadata->>'latest_run_status' IN ('pending', 'running'))"
        )
        status_expr = f"CASE WHEN {newer_live} THEN previous.previous_status ELSE :status END"
        if updatable:
            params["metadata"] = json.dumps(updatable)
            metadata_clause = (
                f"metadata = CASE WHEN {matches_run} "
                "THEN metadata || CAST(:metadata AS jsonb) ELSE metadata END, "
            )
        else:
            metadata_clause = ""
    else:
        status_expr = ":status"
        if updatable:
            params["metadata"] = json.dumps(updatable)
            metadata_clause = "metadata = metadata || CAST(:metadata AS jsonb), "
        else:
            metadata_clause = ""
    async with transaction() as conn:
        row = (
            (
                await conn.execute(
                    text(
                        f"UPDATE thread_index SET {metadata_clause}status = {status_expr}, "
                        "updated_at = clock_timestamp(), "
                        f"status_since = CASE WHEN previous.previous_status = ({status_expr}) "
                        "THEN status_since ELSE clock_timestamp() END "
                        "FROM (SELECT status AS previous_status "
                        "FROM thread_index WHERE thread_id = :thread_id FOR UPDATE) AS previous "
                        f"WHERE thread_id = :thread_id RETURNING {_COLUMNS}, previous_status"
                    ),
                    params,
                )
            )
            .mappings()
            .first()
        )
        if row is None or (row["previous_status"] == "busy") == (row["status"] == "busy"):
            return
        thread = IndexedThread.from_row(row)
        await Topic.THREADS.run_status(conn, thread.metadata)
        for key in await thread.pull_requests(conn):
            await Topic.PULL_REQUESTS.invalidate(conn, key=key)


@SHARED_READS.forgets
async def delete(thread_id: str, *, conn: AsyncConnection | None = None) -> bool:
    """Remove the thread from the index; a supplied ``conn`` keeps it in the caller's
    transaction."""
    if conn is None:
        async with transaction() as connection:
            return await delete(thread_id, conn=connection)
    row = (
        (
            await conn.execute(
                text(f"DELETE FROM thread_index WHERE thread_id = :thread_id RETURNING {_COLUMNS}"),
                {"thread_id": thread_id},
            )
        )
        .mappings()
        .first()
    )
    if row is not None:
        await Topic.THREADS.activity(conn, IndexedThread.from_row(row).metadata)
    return row is not None


async def busy_since(before: datetime, *, limit: int = 200) -> list[IndexedThread]:
    """Threads marked busy since before ``before``: a run may have ended unannounced."""
    async with transaction() as conn:
        rows = (
            await conn.execute(
                text(
                    f"SELECT {_COLUMNS} FROM thread_index "
                    "WHERE runtime = 'mda' AND status = 'busy' AND status_since < :before "
                    "ORDER BY status_since LIMIT :limit"
                ),
                {"before": before, "limit": limit},
            )
        ).mappings()
        return [IndexedThread.from_row(row) for row in rows]
