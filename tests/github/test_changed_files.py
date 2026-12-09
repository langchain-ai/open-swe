"""A pull request's file list is read from GitHub once per base and head commit."""

import asyncio
import base64
import json
import threading
import zlib
from datetime import timedelta
from unittest.mock import patch

import httpx2
import pytest

from openswe.github.changed_files import ChangedFilesCache, FileList, PullRequestTips
from openswe.github.http import GitHubClient

_CREDENTIAL = "installation:1"


class _PullRequest:
    """GitHub serving pull request 7 at ``head``, with ``count`` changed files."""

    def __init__(self, head: str, count: int) -> None:
        self.head, self.count = head, count
        self.base = "b" * 40
        # Applied right after the file list is served, as a retarget racing the read.
        self.retarget_to: str | None = None
        self.file_pages: list[int] = []
        self.fail = False
        self.tips_reads = 0
        self.confirmed = asyncio.Event()

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/graphql":
            self.tips_reads += 1
            if self.tips_reads > 1:
                self.confirmed.set()
            assert json.loads(request.content)["variables"]["number"] == 7
            tips = {"baseRefOid": self.base, "headRefOid": self.head}
            return httpx2.Response(200, json={"data": {"repository": {"pullRequest": tips}}})
        assert request.url.path == "/repos/acme/app/pulls/7/files"
        page = int(request.url.params["page"])
        self.file_pages.append(page)
        await asyncio.sleep(0)
        if self.fail:
            raise ValueError("Invalid GitHub response")
        if self.retarget_to is not None:
            self.base, self.retarget_to = self.retarget_to, None
        names = [f"src/file_{index:04}.py" for index in range(self.count)]
        batch = names[(page - 1) * 100 : page * 100]
        return httpx2.Response(
            200,
            json=[
                {
                    "filename": name,
                    "status": "modified",
                    "patch": "@@ -1 +1 @@\n-a\n+b",
                    "contents_url": f"https://api.github.com/repos/acme/app/contents/{name}"
                    f"?ref={self.head}",
                }
                for name in batch
            ],
            headers={"Link": '<https://api.github.com/next>; rel="next"'}
            if page * 100 < self.count
            else {},
        )


async def test_a_head_already_read_is_served_without_reading_its_files_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = _PullRequest("a" * 40, 3)
    monkeypatch.setattr("openswe.github.http.GITHUB_TRANSPORT", httpx2.MockTransport(github))
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as client:
        pull = GitHubClient(client).repo("acme", "app").pull_request(7)
        first = await pull.files()
    await asyncio.wait_for(github.confirmed.wait(), 1)
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as client:
        pull = GitHubClient(client).repo("acme", "app").pull_request(7)
        again, concurrent = await asyncio.gather(pull.files(), pull.files())
        assert concurrent == first
        assert github.file_pages == [1]
        assert again == first
        first[0]["filename"] = "mutated.py"
        assert again[0]["filename"] == "src/file_0000.py"
        again[0]["filename"] = "also-mutated.py"
        cached = await pull.files()
        assert cached[0]["filename"] == "src/file_0000.py"
        assert github.file_pages == [1]

        github.head = "c" * 40
        moved = await pull.files()

    assert github.file_pages == [1, 1]
    assert moved[0]["contents_url"].endswith("c" * 40)


async def test_a_retargeted_pull_request_reads_its_files_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = _PullRequest("a" * 40, 3)
    monkeypatch.setattr("openswe.github.http.GITHUB_TRANSPORT", httpx2.MockTransport(github))
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as client:
        pull = GitHubClient(client).repo("acme", "app").pull_request(7)
        github.retarget_to = "d" * 40
        await pull.files()
        await pull.files()
        await pull.files()
        github.base = "e" * 40
        await pull.files()

    # The list read while the base moved is not kept; the next one is, until the next retarget.
    assert github.file_pages == [1, 1, 1]


async def test_a_truncated_list_does_not_answer_a_read_of_more_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = _PullRequest("a" * 40, 150)
    monkeypatch.setattr("openswe.github.http.GITHUB_TRANSPORT", httpx2.MockTransport(github))
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as client:
        pull = GitHubClient(client).repo("acme", "app").pull_request(7)
        assert len(await pull.files()) == 100
        assert len(await pull.files(max_pages=30)) == 150
        assert len(await pull.files()) == 100
        assert len(await pull.files(max_pages=30)) == 150

    assert github.file_pages == [1, 1, 2]


@pytest.mark.parametrize("waiter_fails", [False, True])
async def test_failed_shared_reads_do_not_prevent_a_retry(
    waiter_fails: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = _PullRequest("a" * 40, 3)
    monkeypatch.setattr("openswe.github.http.GITHUB_TRANSPORT", httpx2.MockTransport(github))
    github.fail = True
    other_github = _PullRequest("a" * 40, 3)
    other_github.fail = waiter_fails
    async with (
        httpx2.AsyncClient(transport=httpx2.MockTransport(github)) as client,
        httpx2.AsyncClient(transport=httpx2.MockTransport(other_github)) as other_client,
    ):
        pull = GitHubClient(client).repo("acme", "app").pull_request(7)
        other_pull = GitHubClient(other_client).repo("acme", "app").pull_request(7)
        owner, waiter = await asyncio.gather(
            pull.files(), other_pull.files(), return_exceptions=True
        )
        assert isinstance(owner, ValueError)
        if waiter_fails:
            assert isinstance(waiter, ValueError)
        else:
            assert isinstance(waiter, list) and len(waiter) == 3
        assert github.file_pages == other_github.file_pages == [1]
        github.fail = False
        assert len(await pull.files()) == 3
    assert github.file_pages == [1, 1]


class _BlockedFiles:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    async def load(self) -> FileList:
        self.calls += 1
        self.started.set()
        assert await asyncio.to_thread(self.release.wait, 5)
        return [{"status": "modified", "contents_url": "https://api.github.com/file?ref=head"}]


async def test_cancelling_a_waiter_does_not_cancel_another_loops_read() -> None:
    cache = ChangedFilesCache()
    tips = PullRequestTips("base", "head")

    async def confirm() -> PullRequestTips:
        return tips

    loader = _BlockedFiles()
    owner = asyncio.create_task(
        asyncio.to_thread(
            asyncio.run, cache.read(_CREDENTIAL, "acme/app", 7, tips, 1, loader.load, confirm)
        )
    )
    try:
        assert await asyncio.to_thread(loader.started.wait, 5)
        waiter = asyncio.create_task(
            cache.read(_CREDENTIAL, "acme/app", 7, tips, 1, loader.load, confirm)
        )
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert loader.calls == 1
    finally:
        loader.release.set()
    assert len(await owner) == 1
    assert len(await cache.read(_CREDENTIAL, "acme/app", 7, tips, 1, loader.load, confirm)) == 1
    assert loader.calls == 1


async def test_cancelling_the_reading_task_lets_a_waiter_read_for_itself() -> None:
    cache = ChangedFilesCache()
    tips = PullRequestTips("base", "head")
    loader = _BlockedFiles()

    async def confirm() -> PullRequestTips:
        return tips

    owner = asyncio.create_task(
        cache.read(_CREDENTIAL, "acme/app", 7, tips, 1, loader.load, confirm)
    )
    assert await asyncio.to_thread(loader.started.wait, 5)
    waiter = asyncio.create_task(
        cache.read(_CREDENTIAL, "acme/app", 7, tips, 1, loader.load, confirm)
    )
    await asyncio.sleep(0)
    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner
    loader.release.set()
    assert len(await waiter) == 1
    assert loader.calls == 2


async def test_the_list_is_answered_before_its_tips_are_confirmed() -> None:
    """Confirming the base took a third GitHub call, ~250ms, before a review could start."""
    cache = ChangedFilesCache()
    tips = PullRequestTips("b" * 40, "a" * 40)
    listed: FileList = [
        {
            "filename": "src/app.py",
            "status": "modified",
            "contents_url": f"https://api.github.com/repos/acme/app/contents/src/app.py?ref={'a' * 40}",
        }
    ]
    loads = 0
    confirming = asyncio.Event()

    async def load() -> FileList:
        nonlocal loads
        loads += 1
        return listed

    async def confirm() -> PullRequestTips:
        await confirming.wait()
        return tips

    async def read() -> FileList:
        return await asyncio.wait_for(
            cache.read(_CREDENTIAL, "acme/app", 7, tips, 1, load, confirm), 1
        )

    assert await read() == listed
    # A read while the confirmation is pending shares the list rather than listing it again.
    assert await read() == listed
    confirming.set()
    for _ in range(10):
        await asyncio.sleep(0)
    assert await read() == listed

    assert loads == 1


async def _settled(cache: ChangedFilesCache) -> None:
    """Wait for confirmations, and the shared writes that follow them, still running."""
    await asyncio.gather(*cache._keeping)


def _listed_at(head: str, count: int = 1) -> FileList:
    return [
        {
            "filename": f"src/f{n}.py",
            "status": "modified",
            "contents_url": f"https://api.github.com/repos/acme/app/contents/src/f{n}.py?ref={head}",
        }
        for n in range(count)
    ]


class _Lister:
    def __init__(self, files: FileList) -> None:
        self.files = files
        self.calls = 0

    async def load(self) -> FileList:
        self.calls += 1
        return self.files


async def test_another_replica_reuses_a_confirmed_list() -> None:
    tips = PullRequestTips("b" * 40, "a" * 40)

    async def confirm() -> PullRequestTips:
        return tips

    first, second = ChangedFilesCache(), ChangedFilesCache()
    lister = _Lister(_listed_at(tips.head_sha))
    assert (
        await first.read(_CREDENTIAL, "acme/app", 7, tips, None, lister.load, confirm)
        == lister.files
    )
    await _settled(first)

    assert (
        await second.read(_CREDENTIAL, "acme/app", 7, tips, None, lister.load, confirm)
        == lister.files
    )
    assert lister.calls == 1
    # Other tips are another list.
    moved = PullRequestTips("b" * 40, "c" * 40)
    await second.read(_CREDENTIAL, "acme/app", 7, moved, None, lister.load, confirm)
    assert lister.calls == 2


async def test_a_list_is_not_reused_across_credentials() -> None:
    tips = PullRequestTips("b" * 40, "a" * 40)

    async def confirm() -> PullRequestTips:
        return tips

    first, second = ChangedFilesCache(), ChangedFilesCache()
    lister = _Lister(_listed_at(tips.head_sha))
    await first.read(_CREDENTIAL, "acme/app", 7, tips, None, lister.load, confirm)
    await _settled(first)
    await first.read("token:other", "acme/app", 7, tips, None, lister.load, confirm)
    await second.read("installation:2", "acme/app", 7, tips, None, lister.load, confirm)
    assert lister.calls == 3


async def test_an_unreadable_shared_entry_falls_back_to_github() -> None:
    from langgraph_api.cache import cache_set

    tips = PullRequestTips("b" * 40, "a" * 40)

    async def confirm() -> PullRequestTips:
        return tips

    first, second = ChangedFilesCache(), ChangedFilesCache()
    lister = _Lister(_listed_at(tips.head_sha))
    await first.read(_CREDENTIAL, "acme/app", 7, tips, None, lister.load, confirm)
    await _settled(first)
    # Valid compression and envelope, but not a file list, as a reshaped release might write.
    unreadable = base64.b64encode(zlib.compress(b'{"files": []}')).decode()
    await cache_set(
        ChangedFilesCache._shared_key((_CREDENTIAL, "acme/app", 7, tips.base_sha, tips.head_sha)),
        {"max_pages": None, "payload": unreadable},
        timedelta(hours=1),
    )

    assert await second.read(_CREDENTIAL, "acme/app", 7, tips, None, lister.load, confirm) == (
        lister.files
    )
    assert lister.calls == 2


async def test_an_unconfirmed_or_partial_list_is_not_shared() -> None:
    tips = PullRequestTips("b" * 40, "a" * 40)

    async def moved() -> PullRequestTips:
        return PullRequestTips("d" * 40, tips.head_sha)

    async def confirm() -> PullRequestTips:
        return tips

    first, second = ChangedFilesCache(), ChangedFilesCache()
    lister = _Lister(_listed_at(tips.head_sha))
    await first.read(_CREDENTIAL, "acme/app", 7, tips, None, lister.load, moved)
    await _settled(first)
    await second.read(_CREDENTIAL, "acme/app", 7, tips, None, lister.load, confirm)
    assert lister.calls == 2

    # One full page may be truncated, so it can't answer a read of every page.
    paged = _Lister(_listed_at(tips.head_sha, 100))
    third, fourth = ChangedFilesCache(), ChangedFilesCache()
    await third.read(_CREDENTIAL, "acme/app", 8, tips, 1, paged.load, confirm)
    await _settled(third)
    assert len(await fourth.read(_CREDENTIAL, "acme/app", 8, tips, 1, paged.load, confirm)) == 100
    assert paged.calls == 1
    await fourth.read(_CREDENTIAL, "acme/app", 8, tips, None, paged.load, confirm)
    assert paged.calls == 2


async def test_a_list_too_large_to_share_stays_in_its_replica() -> None:
    tips = PullRequestTips("b" * 40, "a" * 40)

    async def confirm() -> PullRequestTips:
        return tips

    first, second = ChangedFilesCache(max_shared_entry_bytes=1), ChangedFilesCache()
    lister = _Lister(_listed_at(tips.head_sha))
    await first.read(_CREDENTIAL, "acme/app", 7, tips, None, lister.load, confirm)
    await _settled(first)
    await first.read(_CREDENTIAL, "acme/app", 7, tips, None, lister.load, confirm)
    assert lister.calls == 1
    await second.read(_CREDENTIAL, "acme/app", 7, tips, None, lister.load, confirm)
    assert lister.calls == 2


async def _hang(*_args: object) -> None:
    await asyncio.Event().wait()


async def _unreachable(*_args: object) -> None:
    raise ConnectionError("cache down")


@pytest.mark.parametrize("broken", [_unreachable, _hang], ids=["unreachable", "hanging"])
async def test_an_unavailable_shared_cache_falls_back_to_github(broken: object) -> None:
    tips = PullRequestTips("b" * 40, "a" * 40)

    async def confirm() -> PullRequestTips:
        return tips

    cache = ChangedFilesCache()
    lister = _Lister(_listed_at(tips.head_sha))
    with (
        patch("langgraph_api.cache.cache_get", broken),
        patch("langgraph_api.cache.cache_set", broken),
        patch("openswe.github.changed_files._SHARED_WRITE_TIMEOUT", 0.05),
    ):
        assert (
            await cache.read(_CREDENTIAL, "acme/app", 7, tips, None, lister.load, confirm)
            == lister.files
        )
        await _settled(cache)
        assert (
            await cache.read(_CREDENTIAL, "acme/app", 7, tips, None, lister.load, confirm)
            == lister.files
        )
    # The replica still keeps its own copy.
    assert lister.calls == 1
