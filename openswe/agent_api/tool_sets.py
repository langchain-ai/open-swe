"""Every tool an MDA run started with, kept by content for the run tokens that name it.

A run's context names its tools and carries none of their specs: the Agent Server
copies the context into every checkpoint and every read of the run, and the specs of
hundreds of integrations come to a megabyte. The backend keeps every tool here as it
starts the run, once per distinct set, and signs the set's digest into the run's
token (``RunSettings.tools``). The run reads the specs of those its catalog names,
and ``search_tools`` and code mode reach the rest, through ``runtime_api.tool_search``.
A set never changes under its digest, so each process reads it once.
"""

import asyncio
import hashlib
from collections import OrderedDict
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from functools import cached_property
from time import perf_counter
from typing import Final, Self, cast
from uuid import UUID, uuid7

from pydantic import BaseModel, JsonValue, TypeAdapter
from runtime_api.catalog import ToolSpec
from runtime_api.tool_search import ToolIndex
from sqlalchemy import ForeignKey, Select, String, bindparam, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, aggregate_order_by, insert
from sqlalchemy.orm import Mapped, mapped_column

from openswe.agent_api.tool_set_build import ToolSetBuild
from openswe.database import postgres
from openswe.database.orm import NOW, Base
from openswe.users.models import User
from openswe.utils import ttl_cache

# Past the life of any run token, so no run outlives the tools it names.
RETAINED: Final = timedelta(days=3)
# How stale a kept set's last start may be before a run starting with it marks it
# again; marking every start would write the same row for each run.
_MARKED_WITHIN: Final = timedelta(hours=1)
_LOCAL_KEPT_TTL_SECONDS: Final = _MARKED_WITHIN.total_seconds() / 2
PURGE_JOB: Final = "tool_sets_purge"
PURGE_SCHEDULE: Final = "41 * * * *"
# How many sets a process keeps read: a set never changes under its digest, so each
# run's searches and lookups read it once, and a set may come to a megabyte.
_READ_LIMIT: Final = 128
_DIGEST_CACHE_LIMIT: Final = 64
_specs = TypeAdapter(list[ToolSpec])
_digest_cache: OrderedDict[
    tuple[tuple[int, ...], tuple[str, ...]], tuple[tuple[ToolSpec, ...], str]
] = OrderedDict()


class KeptToolSet(Base):
    __tablename__ = "run_tool_sets"

    digest: Mapped[str]
    tools: Mapped[list[JsonValue]] = mapped_column(JSONB)
    # Those the graph keeps from the model: read by a run that names them, never searched.
    excluded: Mapped[list[str]] = mapped_column(JSONB)
    id: Mapped[UUID] = mapped_column(primary_key=True, default_factory=uuid7)
    created_at: Mapped[datetime] = mapped_column(server_default=NOW, init=False)
    updated_at: Mapped[datetime] = mapped_column(server_default=NOW, onupdate=NOW, init=False)
    created_by: Mapped[UUID | None] = mapped_column(
        ForeignKey(User.id, ondelete="SET NULL"), default=None
    )
    updated_by: Mapped[UUID | None] = mapped_column(
        ForeignKey(User.id, ondelete="SET NULL"), default=None
    )

    @classmethod
    def listing(cls) -> Select[tuple[list[JsonValue]]]:
        """One row for the set kept under ``digest``, with those of its tools that go by
        one of ``names``, in the order the set keeps them."""
        listed = (
            func.jsonb_array_elements(cls.tools)
            .table_valued("value", with_ordinality="position", name="listed")
            .render_derived()
        )
        named = listed.c.value.op("->>")("name") == func.any(
            bindparam("names", type_=ARRAY(String))
        )
        tools = (
            select(
                func.coalesce(
                    func.jsonb_agg(aggregate_order_by(listed.c.value, listed.c.position)),
                    func.jsonb_build_array(),
                )
            )
            .where(named)
            .correlate(cls)
            .scalar_subquery()
        )
        return select(tools.label("tools")).where(cls.digest == bindparam("digest"))


class _Digested(BaseModel):
    """What a digest is taken over."""

    tools: list[ToolSpec]
    excluded: list[str]


class ToolSetNotKeptError(LookupError):
    """No tool set is kept under the digest a run's token names."""


class ToolSet:
    """Every tool a run may call, without the run's grants, and those the graph excludes."""

    def __init__(self, tools: Sequence[ToolSpec], excluded: Iterable[str] = ()) -> None:
        self.tools = sorted(
            (
                tool if tool.grant is None else tool.model_copy(update={"grant": None})
                for tool in tools
            ),
            key=lambda tool: tool.name,
        )
        self.excluded = sorted(set(excluded))

    def _canonical(self) -> bytes:
        return _Digested(tools=self.tools, excluded=self.excluded).model_dump_json().encode()

    def _hash(self, build: ToolSetBuild | None = None) -> str:
        start = perf_counter()
        canonical = self._canonical()
        serialized = perf_counter()
        digest = hashlib.sha256(canonical).hexdigest()
        if build is not None:
            build.took("serialize", serialized - start)
            build.took("hash", perf_counter() - serialized)
            build.counted("serialized_bytes", len(canonical))
        return digest

    @cached_property
    def _index(self) -> ToolIndex:
        return ToolIndex(self.tools, self.excluded)

    def _cached_digest(self) -> tuple[tuple[tuple[int, ...], tuple[str, ...]], str | None]:
        key = (tuple(id(tool) for tool in self.tools), tuple(self.excluded))
        if (entry := _digest_cache.get(key)) is not None:
            cached_tools, cached_digest = entry
            if len(cached_tools) == len(self.tools) and all(
                a is b for a, b in zip(cached_tools, self.tools, strict=True)
            ):
                _digest_cache.move_to_end(key)
                return key, cached_digest
        return key, None

    def _remember_digest(self, key: tuple[tuple[int, ...], tuple[str, ...]], value: str) -> str:
        _digest_cache[key] = (tuple(self.tools), value)
        while len(_digest_cache) > _DIGEST_CACHE_LIMIT:
            _digest_cache.popitem(last=False)
        return value

    @property
    def digest(self) -> str:
        key, cached = self._cached_digest()
        if cached is not None:
            return cached
        return self._remember_digest(key, self._hash())

    async def keep(self, build: ToolSetBuild | None = None) -> str:
        """Keep this set, and return the digest a run's token names it by.

        Most runs start with a set already kept, which costs only marking it as still
        in use; only a new set is sent to the database. ``build`` takes what each step cost.
        """
        build = build if build is not None else ToolSetBuild()
        with build.blocking(), build.step("digest_lookup"):
            key, cached = self._cached_digest()
        build.counted("digest_cached", int(cached is not None))
        if cached is not None:
            digest = cached
        else:
            # Longer than serializing and hashing took: the rest is the wait for a thread.
            with build.step("hash_thread"):
                digest = self._remember_digest(key, await asyncio.to_thread(self._hash, build))

        async def _persist() -> str:
            cls = KeptToolSet
            with build.step("mark"):
                async with postgres.transaction() as conn:
                    marked = await conn.execute(
                        update(cls)
                        .where(cls.digest == digest, cls.updated_at < func.now() - _MARKED_WITHIN)
                        .values(updated_at=NOW)
                    )
                    kept = marked.rowcount > 0 or await conn.scalar(
                        select(cls.id).where(cls.digest == digest)
                    )
            build.kept = "marked" if marked.rowcount > 0 else "found"
            if not kept:
                build.kept = "inserted"
                with build.step("dump_thread"):
                    dumped = await asyncio.to_thread(_specs.dump_python, self.tools, mode="json")
                with build.step("insert"):
                    async with postgres.transaction() as conn:
                        await conn.execute(
                            insert(cls)
                            .values(
                                id=uuid7(),
                                digest=digest,
                                tools=dumped,
                                excluded=self.excluded,
                            )
                            .on_conflict_do_nothing(index_elements=[cls.digest])
                        )
            return digest

        with build.step("keep"):
            return await ttl_cache.cached(
                f"tool-set-kept:{digest}", _LOCAL_KEPT_TTL_SECONDS, _persist
            )

    @classmethod
    def _from_stored(cls, tools: list[JsonValue], excluded: list[str]) -> Self:
        kept = cls(_specs.validate_python(tools), excluded)
        _ = kept._index
        return kept

    @classmethod
    async def kept(cls, digest: str) -> Self:
        """The set kept under ``digest``, read from PostgreSQL once per process."""
        read = _read.get(digest)
        if read is not None:
            _read.move_to_end(digest)
            return cast(Self, read)
        async with postgres.session() as session:
            row = (
                await session.execute(
                    select(KeptToolSet.tools, KeptToolSet.excluded).where(
                        KeptToolSet.digest == digest
                    )
                )
            ).one_or_none()
        if row is None:
            raise ToolSetNotKeptError(digest)
        kept = await asyncio.to_thread(cls._from_stored, row.tools, row.excluded)
        _read[digest] = kept
        while len(_read) > _READ_LIMIT:
            _read.popitem(last=False)
        return kept

    @classmethod
    def read_here(cls, digest: str) -> bool:
        """Whether this process has read the set kept under ``digest``."""
        return digest in _read

    @classmethod
    async def resolved(cls, digest: str, name: str) -> ToolSpec | None:
        """The tool a run calls as ``name`` in the set kept under ``digest``, as ``resolve``
        finds it, without reading the set for it.

        A run's lookups land on whichever process answers, and most find one that has not
        read the run's set; reading a megabyte of specs and indexing them for search to
        return one would cost each of those lookups what a search costs once. PostgreSQL
        picks the tool out of the kept set instead, and only that one is read.
        """
        read = _read.get(digest)
        if read is not None:
            _read.move_to_end(digest)
            return read.resolve(name)
        async with postgres.reads() as conn:
            row = (await conn.execute(_RESOLVED, {"digest": digest, "name": name})).one_or_none()
        if row is None:
            raise ToolSetNotKeptError(digest)
        return None if row.tool is None else ToolSpec.model_validate(row.tool)

    @classmethod
    async def listed(cls, digest: str, names: Sequence[str]) -> list[ToolSpec]:
        """The tools by ``names`` in the set kept under ``digest``, as ``specs`` answers
        them, without reading the set for them.

        A run reads the specs its catalog names as it starts, from whichever process
        answers, and most have not read the run's set: every integration's tools come to
        megabytes to read, validate and index for search, where the catalog names about a
        tenth of them. PostgreSQL picks those out of the kept set instead.
        """
        read = _read.get(digest)
        if read is not None:
            _read.move_to_end(digest)
            return read.specs(names)
        async with postgres.reads() as conn:
            row = (
                await conn.execute(_LISTED, {"digest": digest, "names": list(names)})
            ).one_or_none()
        if row is None:
            raise ToolSetNotKeptError(digest)
        return cls(_specs.validate_python(row.tools)).specs(names)

    def specs(self, names: Iterable[str]) -> list[ToolSpec]:
        """The tools by ``names``, as a run's catalog names them."""
        wanted = set(names)
        return [tool for tool in self.tools if tool.name in wanted]

    def search(self, query: str) -> list[ToolSpec]:
        """The tools that best match ``query``, as ``ToolIndex.search`` ranks them."""
        return self._index.search(query)

    def resolve(self, name: str) -> ToolSpec | None:
        """The tool a run calls as ``name``: its own name, or ``tools.<name>`` from code mode."""
        return self._index.resolve(name)


# The sets this process read, least recently used first.
_read: OrderedDict[str, ToolSet] = OrderedDict()


def _resolved() -> Select[tuple[JsonValue | None]]:
    """One row for a kept set, with the tool ``ToolIndex.resolve`` finds by ``name`` or NULL.

    As the index does: the first tool, in the order the set keeps them, that goes by the
    name as its own or as its code name, among those the graph does not exclude.
    """
    cls = KeptToolSet
    listed = (
        func.jsonb_array_elements(cls.tools)
        .table_valued("value", with_ordinality="position", name="listed")
        .render_derived()
    )
    name = bindparam("name")
    own = listed.c.value.op("->>")("name")
    tool = (
        select(listed.c.value)
        .where(
            or_(own == name, listed.c.value.op("->>")("code_name") == name),
            ~func.jsonb_exists(cls.excluded, own),
        )
        .order_by(listed.c.position)
        .limit(1)
        .correlate(cls)
        .scalar_subquery()
    )
    return select(tool.label("tool")).where(cls.digest == bindparam("digest"))


_RESOLVED: Final = _resolved()


_LISTED: Final = KeptToolSet.listing()


async def purge_tool_sets() -> int:
    """Forget the tool sets no run has started with for longer than any run token lives."""
    cls = KeptToolSet
    async with postgres.transaction() as conn:
        result = await conn.execute(delete(cls).where(cls.updated_at < func.now() - RETAINED))
    return result.rowcount
