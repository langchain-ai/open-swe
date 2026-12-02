"""A send reads a thread as running only while its runtime says so."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from openswe.threads.index import IndexedThread, ThreadStatus
from openswe.threads.store import THREADS


def _thread(status: ThreadStatus, run_status: str) -> IndexedThread:
    now = datetime.now(UTC)
    return IndexedThread(
        thread_id="t1",
        runtime="mda",
        metadata={"latest_run_status": run_status},
        status=status,
        created_at=now,
        updated_at=now,
    )


@pytest.mark.parametrize(
    ("status", "run_status"), [("busy", "running"), ("idle", "success"), ("error", "error")]
)
async def test_a_thread_whose_index_agrees_is_not_read_again(
    monkeypatch: pytest.MonkeyPatch, status: ThreadStatus, run_status: str
) -> None:
    refresh = AsyncMock()
    monkeypatch.setattr(THREADS, "with_latest_run", refresh)

    thread = _thread(status, run_status)
    assert await THREADS.with_current_run(thread) is thread
    refresh.assert_not_awaited()
