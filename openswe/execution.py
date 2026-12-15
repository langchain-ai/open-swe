"""Immutable server-resolved execution profiles named by signed run tokens."""

import hashlib
import json
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Final, Self, cast

from pydantic import BaseModel, ConfigDict, Field

from openswe.dashboard.settings_records import SettingsRecords
from openswe.database import postgres
from openswe.sandboxes.providers.langsmith import LangSmithCreateOptions
from openswe.utils import ttl_cache
from openswe.utils.json_types import JsonObject
from openswe.utils.time import parse_iso

_profile: ContextVar[ExecutionProfile | None] = ContextVar("execution_profile", default=None)
_records = SettingsRecords("execution")
# Profiles read by digest. A digest names one profile for good, so each process reads it once:
# every call a run makes to the backend binds its profile.
_kept: OrderedDict[str, ExecutionProfile] = OrderedDict()
_KEPT_LIMIT: Final = 256
_KEEP_CACHE_TTL_SECONDS: Final = 3600.0


class SandboxAuthority(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    execution: str = Field(pattern=r"^[0-9a-f]{64}$")


class ReplacementPin(SandboxAuthority):
    invocation_id: str = Field(min_length=1)


class ExecutionProfile(BaseModel):
    """Pinned run data whose historical serialization stays frozen for digest verification."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    uses_defaults: bool = False
    create: LangSmithCreateOptions
    name: str | None = None
    instructions: str = ""
    repos: list[str] = Field(default_factory=list)
    refresh_workspace: str | None = None
    captured_at: str | None = None
    refresh_enabled: bool = False
    # Nothing sets it; profiles kept with one must still load and hash as they were kept.
    replacement: ReplacementPin | None = None

    @classmethod
    async def resolve(cls) -> Self:
        from openswe.execution_images import EXECUTION_IMAGES
        from openswe.sandboxes.lifecycle import SandboxCreateConfig

        defaults, image = await EXECUTION_IMAGES.published()
        return cls(
            uses_defaults=True,
            create=SandboxCreateConfig.from_defaults(defaults).langsmith_options(),
            instructions=defaults.prompt,
            repos=defaults.repos,
            captured_at=image.captured_at(defaults.snapshot_id),
            refresh_enabled=bool(defaults.update_script),
        )

    def for_review_thread(self) -> Self:
        """The profile a review thread's runs are pinned to.

        A review thread's new sandbox keeps no memory across a stop, so a later review boots
        it afresh instead of restoring that memory lazily: reviews prepare their checkout on
        disk on every run and keep no process alive between runs. It applies as a sandbox is
        created: one a thread is bound to keeps the options recorded for it.
        """
        # Sent as false, never left out: a sandbox created without it takes its snapshot's.
        extra_fields = {**self.create.extra_fields, "preserve_memory_on_stop": False}
        return self.model_copy(
            update={"create": self.create.model_copy(update={"extra_fields": extra_fields})}
        )

    def stale(self, *, interval_seconds: int = 8 * 60 * 60) -> bool:
        if not self.refresh_enabled or not self.create.snapshot_id:
            return False
        captured = parse_iso(self.captured_at)
        return (
            captured is None or (datetime.now(UTC) - captured).total_seconds() >= interval_seconds
        )

    def digest(self) -> str:
        return hashlib.sha256(
            json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    async def keep(self) -> str:
        digest = self.digest()

        async def _persist() -> str:
            key = f"run:{digest}"
            if await _records.get(key) is None:
                await _records.put(key, self.model_dump(mode="json"))
            return digest

        return await ttl_cache.cached(
            f"execution-profile-kept:{digest}", _KEEP_CACHE_TTL_SECONDS, _persist
        )

    @classmethod
    async def kept(cls, digest: str) -> Self:
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError("Invalid execution profile reference")
        if (kept := _kept.get(digest)) is not None:
            _kept.move_to_end(digest)
            return cast(Self, kept)
        data = await _records.get(f"run:{digest}")
        if data is None:
            raise LookupError("The run's execution profile is no longer available")
        profile = cls.model_validate(data)
        if profile.digest() != digest:
            raise ValueError("The run's execution profile has changed")
        _kept[digest] = profile
        while len(_kept) > _KEPT_LIMIT:
            _kept.popitem(last=False)
        return profile

    @classmethod
    def current(cls) -> ExecutionProfile | None:
        return _profile.get()

    @classmethod
    @contextmanager
    def bind(cls, profile: ExecutionProfile | None) -> Iterator[None]:
        profile_token = _profile.set(profile)
        try:
            yield
        finally:
            _profile.reset(profile_token)

    def prompt(self) -> str:
        from openswe.prompt import SystemPrompt

        return SystemPrompt.execution_section(self.instructions, self.repos)


class SandboxExecutionBindings:
    """Private authority records retained across token expiry and thread deletion, without GC."""

    async def bound(self, thread_id: str, sandbox_id: str) -> ExecutionProfile | None:
        data = await _records.get(f"sandbox:{thread_id}:{sandbox_id}")
        if not data:
            return None
        pin = SandboxAuthority.model_validate(data)
        return await ExecutionProfile.kept(pin.execution)

    async def bind(
        self, thread_id: str, sandbox_id: str, profile: ExecutionProfile, metadata: JsonObject
    ) -> None:
        from openswe.threads.store import THREADS

        execution = await profile.keep()
        sandbox_key = f"sandbox:{thread_id}:{sandbox_id}"
        async with postgres.session() as session:
            bound = await _records.get(sandbox_key, session=session)
            if bound and bound.get("execution") != execution:
                raise ValueError("The sandbox already has different creation authority")
            await _records.patch(
                sandbox_key,
                SandboxAuthority(execution=execution).model_dump(mode="json"),
                session=session,
            )
        await THREADS.update(thread_id=thread_id, metadata=metadata)

    async def release(self, thread_id: str, sandbox_id: str) -> None:
        """Forget the creation authority of ``thread_id``'s sandbox ``sandbox_id``, only once
        LangSmith confirms it deleted: MDA creates its replacement under the same name, bound
        with the authority of the run that creates it."""
        await _records.delete(f"sandbox:{thread_id}:{sandbox_id}")


SANDBOX_EXECUTION = SandboxExecutionBindings()
