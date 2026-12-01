from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import TracebackType
from unittest.mock import AsyncMock, MagicMock

import httpx2
import pytest
from langsmith.sandbox import ResourceNotFoundError

from openswe.github.http import GitHubAppUnavailable, GitHubError
from openswe.github.pull_request_status import PullRequestClient
from openswe.jobs import queue
from openswe.review.sandboxes import ReviewSandboxes
from openswe.sandboxes.thread_sandbox import ThreadSandbox
from openswe.thread_ids import mda_successor_thread_id, reviewer_thread_id
from openswe.threads import index, succession
from openswe.threads.runtimes import Runtimes
from openswe.threads.store import THREADS


class _Sandboxes:
    """LangSmith's sandboxes, as the delete call sees them."""

    def __init__(self, *names: str) -> None:
        self.names = set(names)

    async def __aenter__(self) -> _Sandboxes:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None

    async def get_sandbox(self, *, name: str) -> str:
        if name not in self.names:
            raise ResourceNotFoundError(f"Sandbox '{name}' not found", resource_type="sandbox")
        return name

    async def delete_sandbox(self, name: str) -> None:
        if name not in self.names:
            raise ResourceNotFoundError(f"Sandbox '{name}' not found", resource_type="sandbox")
        self.names.remove(name)


@pytest.fixture
def sandboxes(monkeypatch: pytest.MonkeyPatch) -> _Sandboxes:
    sandboxes = _Sandboxes("own-box", "shared-box", "ext-box", "review-box")
    monkeypatch.setattr(
        "openswe.sandboxes.providers.langsmith.get_async_sandbox_client", lambda: sandboxes
    )
    monkeypatch.setattr(THREADS.copies, "start", MagicMock())
    copies = MagicMock(
        create=AsyncMock(),
        update=AsyncMock(),
        delete=AsyncMock(),
        indexed=AsyncMock(return_value=None),
    )
    monkeypatch.setattr(Runtimes, "mda", property(lambda _self: copies))
    monkeypatch.setattr(Runtimes, "local", property(lambda _self: copies))
    return sandboxes


async def _run_deletion(sandbox_id: str) -> None:
    job = await queue.get(f"{ThreadSandbox.DELETE_JOB}:{sandbox_id}")
    assert job is not None
    await ThreadSandbox.delete_job(job)


@pytest.mark.asyncio
async def test_deleting_a_thread_deletes_only_the_sandbox_it_owns(
    registry_db, sandboxes: _Sandboxes
) -> None:
    """A deleted thread's own MDA sandbox goes, even with task workers still bound to it; a task
    worker's, an attached eval sandbox and one another thread still uses stay, and one LangSmith
    already deleted is no error."""
    worker = {"task_id": "00000000-0000-0000-0000-000000000001"}
    for thread_id, metadata in (
        ("coordinator", {"sandbox_owner": "mda", "sandbox_id": "own-box"}),
        ("worker", {**worker, "sandbox_host_thread_id": "coordinator", "sandbox_id": "own-box"}),
        ("first", {"sandbox_owner": "mda", "sandbox_id": "shared-box"}),
        ("second", {"sandbox_owner": "mda", "sandbox_id": "shared-box"}),
        ("eval", {"sandbox_owner": "external", "sandbox_id": "ext-box"}),
        ("stale", {"sandbox_owner": "mda", "sandbox_id": "gone-box"}),
    ):
        await index.create(thread_id, runtime="mda", metadata=metadata)

    for thread_id in ("worker", "coordinator", "first", "eval", "stale"):
        thread = await THREADS.get(thread_id)
        assert thread is not None
        await THREADS.delete(thread)
    for sandbox_id in ("own-box", "shared-box", "gone-box"):
        await _run_deletion(sandbox_id)

    assert await queue.get(f"{ThreadSandbox.DELETE_JOB}:ext-box") is None
    assert sandboxes.names == {"shared-box", "ext-box", "review-box"}


class _GitHub:
    """The pull request as GitHub answers it, or the error it answers with."""

    def __init__(self) -> None:
        self.state = "closed"
        self.error: Exception | None = None

    async def pull(self) -> dict[str, object]:
        if self.error is not None:
            raise self.error
        return {"number": 7, "state": self.state}


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> _GitHub:
    github = _GitHub()

    @asynccontextmanager
    async def as_app(_owner: str, _repo: str, _number: int) -> AsyncIterator[_GitHub]:
        yield github

    monkeypatch.setattr(PullRequestClient, "as_app", as_app)
    return github


def _github_error(status: int) -> GitHubError:
    url = "https://api.github.com/repos/acme/api/pulls/7"
    return GitHubError(httpx2.Response(status, request=httpx2.Request("GET", url)))


_PULL = {"pull_request": {"number": 7}, "repository": {"full_name": "acme/api"}}


@pytest.mark.asyncio
async def test_closing_a_pull_request_deletes_its_review_sandbox_and_reopening_restarts_it(
    registry_db, sandboxes: _Sandboxes, github: _GitHub
) -> None:
    """A closed pull request's reviewer loses its sandbox once the grace passes, unless the
    pull request reopens first. The thread stays bound to the deleted sandbox, and the next
    review restarts on a successor thread with none."""
    reviewer = reviewer_thread_id("acme", "api", 7)
    await index.create(
        reviewer,
        runtime="mda",
        metadata={"kind": "reviewer", "sandbox_owner": "mda", "sandbox_id": "review-box"},
    )
    key = ReviewSandboxes(owner="acme", repo="api", number=7).key

    await ReviewSandboxes.on_close({**_PULL, "action": "closed"})
    await ReviewSandboxes.on_close({**_PULL, "action": "reopened"})
    assert await queue.get(key) is None

    await ReviewSandboxes.on_close({**_PULL, "action": "closed"})
    job = await queue.get(key)
    assert job is not None
    await ReviewSandboxes.run(job)
    await _run_deletion("review-box")

    assert "review-box" not in sandboxes.names
    thread = await THREADS.get(reviewer)
    assert thread is not None
    assert thread.metadata.get("sandbox_id") == "review-box"
    successor = await succession.succeed(reviewer, restart_deleted=True)
    assert successor == mda_successor_thread_id(reviewer)
    restarted = await THREADS.get(successor)
    assert restarted is not None
    assert restarted.metadata.get("sandbox_id") is None


@pytest.mark.asyncio
async def test_a_close_handled_after_its_reopen_keeps_the_review_sandbox(
    registry_db, sandboxes: _Sandboxes, github: _GitHub
) -> None:
    """Deliveries aren't ordered: a ``closed`` handled after the ``reopened`` that follows it
    still queues the cleanup, which finds the pull request open on GitHub and deletes nothing."""
    await index.create(
        reviewer_thread_id("acme", "api", 7),
        runtime="mda",
        metadata={"kind": "reviewer", "sandbox_owner": "mda", "sandbox_id": "review-box"},
    )
    key = ReviewSandboxes(owner="acme", repo="api", number=7).key
    github.state = "open"

    await ReviewSandboxes.on_close({**_PULL, "action": "reopened"})
    await ReviewSandboxes.on_close({**_PULL, "action": "closed"})
    job = await queue.get(key)
    assert job is not None
    await ReviewSandboxes.run(job)

    assert await queue.get(f"{ThreadSandbox.DELETE_JOB}:review-box") is None
    assert "review-box" in sandboxes.names


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "last_try", "deletes"),
    [
        (_github_error(404), False, True),
        (_github_error(503), False, False),
        (_github_error(503), True, True),
        (GitHubAppUnavailable("no GitHub App installation on acme/api"), False, False),
        (GitHubAppUnavailable("no GitHub App installation on acme/api"), True, True),
    ],
    ids=[
        "pull-request-gone",
        "outage-retries",
        "outage-on-last-try",
        "no-installation-retries",
        "no-installation-on-last-try",
    ],
)
async def test_cleanup_deletes_once_github_cannot_see_the_pull_request(
    registry_db,
    sandboxes: _Sandboxes,
    github: _GitHub,
    error: Exception,
    last_try: bool,
    deletes: bool,
) -> None:
    """With no timer left, a cleanup that gives up leaks the sandboxes for good: one GitHub
    answers can't see the pull request deletes them. An outage retries, as does a missing
    installation, which a failed lookup also reports; both delete on the queue's last try."""
    await index.create(
        reviewer_thread_id("acme", "api", 7),
        runtime="mda",
        metadata={"kind": "reviewer", "sandbox_owner": "mda", "sandbox_id": "review-box"},
    )
    github.error = error
    cleanup = ReviewSandboxes(owner="acme", repo="api", number=7)

    if deletes:
        await cleanup.delete(last_try=last_try)
    else:
        with pytest.raises(type(error)):
            await cleanup.delete(last_try=last_try)

    queued = await queue.get(f"{ThreadSandbox.DELETE_JOB}:review-box")
    assert (queued is not None) == deletes
