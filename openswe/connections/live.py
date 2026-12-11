"""Have running sandboxes ask again which connections they may use."""

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID

from openswe.sandboxes.configuration import SandboxIdleTTL
from openswe.sandboxes.personal_access import personal_thread, refresh_sandbox_identity
from openswe.threads.index import IndexedThread, ThreadSearch
from openswe.threads.store import THREADS

logger = logging.getLogger(__name__)


class LiveSandboxes:
    SCAN = 200

    @classmethod
    async def reapply_personal(cls, user_id: UUID) -> int:
        """Rewrite the proxy config of the sandboxes of the private threads that pin the
        person ``user_id`` as their owner, the only ones that use the person's connections."""
        threads = await THREADS.search(
            ThreadSearch(
                metadata={"owner_user_id": str(user_id)},
                sort_by="updated_at",
                sort_order="desc",
                limit=cls.SCAN,
            )
        )
        return await cls._reapply(threads, lambda thread: personal_thread(thread.metadata))

    @classmethod
    async def reapply_shared(cls) -> int:
        """Rewrite the proxy config of the sandboxes of recently active shared threads."""
        threads = await THREADS.search(
            ThreadSearch(sort_by="updated_at", sort_order="desc", limit=cls.SCAN)
        )
        ttl = SandboxIdleTTL.seconds()
        cutoff = datetime.now(UTC) - timedelta(seconds=ttl) if ttl > 0 else None
        return await cls._reapply(
            threads,
            lambda thread: (
                not personal_thread(thread.metadata)
                and (cutoff is None or thread.updated_at >= cutoff)
            ),
        )

    @classmethod
    async def _reapply(
        cls, threads: list[IndexedThread], keep: Callable[[IndexedThread], bool]
    ) -> int:
        if len(threads) >= cls.SCAN:
            logger.warning("Sandbox reapply scan hit its cap", extra={"scan_cap": cls.SCAN})
        seen: set[str] = set()
        for thread in threads:
            name = thread.metadata.get("sandbox_id")
            if not isinstance(name, str) or not name or name in seen or not keep(thread):
                continue
            seen.add(name)
            await refresh_sandbox_identity(thread.thread_id, thread.metadata)
        return len(seen)
