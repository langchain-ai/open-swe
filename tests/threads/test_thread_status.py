from datetime import UTC, datetime, timedelta

import pytest
from pydantic import JsonValue
from sqlalchemy import text

from openswe.database.postgres import transaction
from openswe.github.pull_requests import PullRequest
from openswe.threads import index, status
from openswe.threads.index import Runtime, ThreadStatus
from openswe.ui_invalidations import Topic, outbox

pytestmark = pytest.mark.usefixtures("registry_db")


class _Runtime:
    def __init__(self, statuses: dict[str, ThreadStatus]) -> None:
        self.statuses = statuses

    async def status(self, thread_id: str) -> ThreadStatus | None:
        return self.statuses.get(thread_id)

    async def indexed(self, thread_id: str) -> index.IndexedThread | None:
        known = self.statuses.get(thread_id)
        if known is None:
            return None
        now = datetime.now(UTC)
        return index.IndexedThread(
            thread_id=thread_id,
            runtime="mda",
            metadata={},
            status=known,
            created_at=now,
            updated_at=now,
        )


class _Runtimes:
    def __init__(self, statuses: dict[str, ThreadStatus]) -> None:
        self.runtime = _Runtime(statuses)

    def runs_on(self, _runtime: Runtime, _metadata: object) -> _Runtime:
        return self.runtime


async def _busy_since(
    thread_id: str, since: datetime, metadata: dict[str, JsonValue] | None = None
) -> None:
    await index.create(thread_id, runtime="mda", status="busy", metadata=metadata or {})
    async with transaction() as conn:
        await conn.execute(
            text("UPDATE thread_index SET status_since = :since WHERE thread_id = :thread_id"),
            {"since": since, "thread_id": thread_id},
        )


async def test_threads_stuck_busy_are_settled_from_their_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_ago = datetime.now(UTC) - timedelta(hours=1)
    await _busy_since("finished", long_ago)
    await _busy_since("still-running", long_ago)
    await _busy_since("just-started", datetime.now(UTC))
    await _busy_since("gone-from-runtime", long_ago)
    monkeypatch.setattr(
        status,
        "RUNTIMES",
        _Runtimes(
            {
                "finished": "interrupted",
                "still-running": "busy",
                "just-started": "idle",
                "gone-from-runtime": "idle",
            }
        ),
    )

    assert await status.reconcile_busy_threads() == 2

    settled = {
        thread_id: (await index.get(thread_id))
        for thread_id in ("finished", "still-running", "just-started", "gone-from-runtime")
    }
    assert {thread_id: thread.status for thread_id, thread in settled.items() if thread} == {
        "finished": "interrupted",
        "still-running": "busy",
        "just-started": "busy",
        "gone-from-runtime": "idle",
    }


async def test_a_channel_thread_mda_says_nothing_about_stays_busy_until_its_run_never_came(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_ago = datetime.now(UTC) - timedelta(hours=1)
    await _busy_since("hidden", datetime.now(UTC) - timedelta(minutes=2), {"channel": "linear"})
    await _busy_since("never-started", long_ago, metadata={"channel": "linear"})
    await _busy_since("shown", long_ago, metadata={"channel": "linear"})
    monkeypatch.setattr(status, "RUNTIMES", _Runtimes({"shown": "idle"}))

    assert await status.reconcile_busy_threads() == 2

    statuses = {
        thread_id: thread.status
        for thread_id in ("hidden", "never-started", "shown")
        if (thread := await index.get(thread_id))
    }
    # MDA may not have created it yet; long after, its run never started.
    assert statuses == {"hidden": "busy", "never-started": "idle", "shown": "idle"}


@pytest.mark.parametrize("finished", ["idle", "error", "interrupted"])
async def test_reviewer_status_reconciliation_refreshes_its_open_review_page(
    monkeypatch: pytest.MonkeyPatch, finished: ThreadStatus
) -> None:
    await _busy_since("reviewer", datetime.now(UTC) - timedelta(hours=1))
    await index.update(
        "reviewer",
        {"kind": "reviewer", "pr": {"owner": "Acme", "name": "Widgets", "number": 42}},
    )
    runtime = _Runtimes({"reviewer": "busy"})
    monkeypatch.setattr(status, "RUNTIMES", runtime)
    topic = "pull-requests/acme/widgets/42"

    await status.refresh_thread_status("reviewer")
    assert await outbox.invalidated_since({topic: 60}) == set()

    runtime.runtime.statuses["reviewer"] = finished
    assert await status.reconcile_busy_threads() == 1
    assert await outbox.invalidated_since({topic: 60, Topic.PULL_REQUESTS.name: 60}) == {
        topic,
        Topic.PULL_REQUESTS.name,
    }
    async with transaction() as conn:
        await conn.execute(text("DELETE FROM ui_invalidation"))

    await status.refresh_thread_status("reviewer")
    assert await outbox.invalidated_since({topic: 60}) == set()


async def test_a_pull_request_thread_starting_and_settling_refreshes_its_open_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await index.create("fixer", runtime="mda")
    await PullRequest(owner="Acme", repo="Widgets", number=42).link_thread("fixer")
    await PullRequest(owner="Acme", repo="Widgets", number=7, state="merged").save()
    await PullRequest(owner="Acme", repo="Widgets", number=7).link_thread("fixer")
    open_page, merged_page = "pull-requests/acme/widgets/42", "pull-requests/acme/widgets/7"
    monkeypatch.setattr(status, "RUNTIMES", _Runtimes({"fixer": "idle"}))

    async def invalidated() -> set[str]:
        topics = await outbox.invalidated_since({open_page: 60, merged_page: 60})
        async with transaction() as conn:
            await conn.execute(text("DELETE FROM ui_invalidation"))
        return topics

    await invalidated()
    await index.set_status("fixer", "busy")
    assert await invalidated() == {open_page}
    await index.set_status("fixer", "busy")
    assert await invalidated() == set()

    assert await status.refresh_thread_status("fixer") == "idle"
    assert await invalidated() == {open_page}


async def test_refresh_thread_status_persists_settled_run_metadata_only_when_not_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await index.create(
        "settled",
        runtime="mda",
        status="busy",
        metadata={"latest_run_status": "pending"},
    )
    runtime = _Runtimes({"settled": "busy"})
    monkeypatch.setattr(status, "RUNTIMES", runtime)

    assert (
        await status.refresh_thread_status(
            "settled", run_id="run-1", run_status="success", trace_project="routed"
        )
        == "busy"
    )
    still_busy = await index.get("settled")
    assert still_busy is not None
    assert still_busy.metadata["latest_run_status"] == "pending"

    runtime.runtime.statuses["settled"] = "idle"
    assert (
        await status.refresh_thread_status(
            "settled", run_id="run-1", run_status="success", trace_project="routed"
        )
        == "idle"
    )
    done = await index.get("settled")
    assert done is not None
    assert done.metadata["latest_run_status"] == "success"
    assert done.metadata["latest_run_id"] == "run-1"
    assert done.metadata["latest_run_trace_project"] == "routed"
    assert done.metadata["latest_run_trace_project_run_id"] == "run-1"

    # Late completion for an older run does not overwrite the newer settled run.
    assert (
        await status.refresh_thread_status(
            "settled", run_id="run-0", run_status="error", trace_project="old"
        )
        == "idle"
    )
    unchanged = await index.get("settled")
    assert unchanged is not None
    assert unchanged.metadata["latest_run_id"] == "run-1"
    assert unchanged.metadata["latest_run_status"] == "success"
    assert unchanged.metadata["latest_run_trace_project"] == "routed"

    # A racing completion for run-1 cannot overwrite a newer pending run-2.
    await index.set_status(
        "settled",
        "busy",
        metadata={"latest_run_id": "run-2", "latest_run_status": "pending"},
    )
    await index.set_status(
        "settled",
        "idle",
        metadata={"latest_run_id": "run-1", "latest_run_status": "success"},
        expected_run_id="run-1",
        prior_run_id="run-1",
    )
    live = await index.get("settled")
    assert live is not None
    assert live.status == "busy"
    assert live.metadata["latest_run_id"] == "run-2"
    assert live.metadata["latest_run_status"] == "pending"
