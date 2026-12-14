import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlparse

import httpx2
import pytest

from openswe.slack import client as slack_client
from openswe.slack import staged_files
from openswe.utils import url_safety


class DownloadStream(httpx2.AsyncByteStream):
    def __init__(self, chunks: list[bytes | BaseException]) -> None:
        self.chunks = chunks
        self.read_count = 0
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            self.read_count += 1
            if isinstance(chunk, BaseException):
                raise chunk
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture
def download_http(monkeypatch: pytest.MonkeyPatch):
    responses: list[httpx2.Response] = []
    requests: list[httpx2.Request] = []

    async def handle(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return responses.pop(0)

    async_client = httpx2.AsyncClient
    monkeypatch.setattr(
        httpx2,
        "AsyncClient",
        lambda **kwargs: async_client(**{**kwargs, "transport": httpx2.MockTransport(handle)}),
    )
    monkeypatch.setattr(
        url_safety,
        "resolve_and_validate",
        lambda url: (urlparse(url).hostname, ["1.1.1.1"]),
    )
    monkeypatch.setenv("SLACK_BOT_TOKEN", "test-slack-token")
    monkeypatch.setattr(slack_client, "SLACK_FILE_DOWNLOAD_MAX_BYTES", 3)
    return responses, requests


def _entry(name: str, url: str) -> staged_files.SlackFileEntry:
    return staged_files.SlackFileEntry(name=name, url=url)


def test_earlier_images_do_not_crowd_out_the_latest_attachment() -> None:
    screenshots = [
        {
            "files": [
                {
                    "name": f"shot-{i}.png",
                    "mimetype": "image/png",
                    "url_private": f"https://files.slack.com/{i}.png",
                }
            ]
        }
        for i in range(10)
    ]
    latest = {
        "files": [{"name": "results.csv", "url_private": "https://files.slack.com/results.csv"}]
    }

    entries = staged_files.slack_file_entries([*screenshots, latest])

    assert len(entries) == 10
    assert entries[0] == _entry("results.csv", "https://files.slack.com/results.csv")


@pytest.mark.asyncio
async def test_download_slack_file_skips_redirect_body_and_drops_token(download_http) -> None:
    responses, requests = download_http
    redirect = DownloadStream([b"do not read this redirect body"])
    payload = DownloadStream([b"zip"])
    responses.extend(
        [
            httpx2.Response(302, headers={"Location": "https://cdn.example/file"}, stream=redirect),
            httpx2.Response(200, stream=payload),
        ]
    )

    assert await slack_client.download_slack_file("https://files.slack.com/a.zip") == b"zip"
    assert redirect.read_count == 0
    assert redirect.closed and payload.closed
    assert requests[0].headers["Authorization"] == "Bearer test-slack-token"
    assert "Authorization" not in requests[1].headers
    assert [request.headers["Host"] for request in requests] == ["files.slack.com", "cdn.example"]
    assert [request.extensions["sni_hostname"] for request in requests] == [
        "files.slack.com",
        "cdn.example",
    ]
    assert all(request.url.host == "1.1.1.1" for request in requests)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_private", "sandbox_unavailable"), [(False, False), (False, True), (True, False)]
)
async def test_read_linked_slack_thread_stages_only_authorized_selected_images(
    download_http,
    slack_api,
    grant_tool_access,
    monkeypatch: pytest.MonkeyPatch,
    source_private: bool,
    sandbox_unavailable: bool,
) -> None:
    from deepagents.backends.protocol import FileUploadResponse

    from openswe import event_claims
    from openswe.sandboxes import state
    from openswe.slack.channels import SlackChannel
    from openswe.slack.tools import read_thread_messages as reader

    monkeypatch.setattr(SlackChannel, "save_all", AsyncMock())
    monkeypatch.setattr(event_claims, "remaining", AsyncMock(return_value=0))
    grant_tool_access(slack_public_channel="CDEST", slack_context=True)
    messages = [
        {
            "ts": "1.0",
            "user": "U1",
            "text": "Mockup",
            "files": [
                {
                    "mimetype": "image/png",
                    "url_private": "https://files.slack.com/files-pri/T1-FROOT/screenshot.png",
                }
            ],
        },
        {
            "ts": "2.0",
            "bot_id": "B1",
            "text": "Design preview",
            "files": [
                {"mimetype": mime_type, "url_private": f"https://files.slack.com/{path}"}
                for mime_type, path in [
                    ("image/heic", "files-pri/T1-FOK/photo.HEIC"),
                    ("image/png", "files-pri/T1-FUPLOAD/screenshot.png"),
                    ("image/png", "files-pri/T1-FDENIED/screenshot.png"),
                    ("image/svg+xml", "files-pri/T1-FSVG/diagram.svg"),
                    ("image/png", "files-pri/T1-FLATE/screenshot.png"),
                    ("image/png", "files-pri/T1-FOVER/screenshot.png"),
                ]
            ],
        },
    ]
    for channel in ["CDEST", "CSOURCE"]:
        slack_api.respond(
            {
                "ok": True,
                "channel": {
                    "id": channel,
                    "is_channel": True,
                    "is_private": channel == "CSOURCE" and source_private,
                    "is_ext_shared": False,
                    "is_pending_ext_shared": False,
                },
            }
        )
    slack_api.respond({"ok": True, "messages": messages})
    slack_api.respond({"ok": True, "user": {"profile": {"display_name": "Alice"}}})
    monkeypatch.setattr(reader.RunConfig, "from_runtime", lambda: SimpleNamespace(thread_id="run"))
    written: dict[str, bytes] = {}

    async def upload(files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        if any(data == b"err" for _, data in files):
            raise OSError("sandbox upload unavailable")
        written.update(files)
        return [FileUploadResponse(path=path) for path, _ in files]

    monkeypatch.setattr(
        state,
        "get_sandbox_backend",
        AsyncMock(
            return_value=SimpleNamespace(aupload_files=upload),
            side_effect=OSError("sandbox unavailable") if sandbox_unavailable else None,
        ),
    )
    responses, requests = download_http
    responses.extend(
        [
            httpx2.Response(200, content=b"img"),
            httpx2.Response(200, content=b"err"),
            httpx2.Response(403),
            httpx2.Response(200, content=b"png"),
        ]
    )

    result = await reader.slack_read_thread_messages("CSOURCE", "1.0", image_message_ts="2.0")

    if source_private:
        assert result["success"] is False
        assert not requests and not written
        return
    assert result["success"] is True
    assert "Design preview" in result["formatted"]
    assert result["image_message_timestamps"] == ["1.0", "2.0"]
    assert result["human_timestamps"] == ["1.0"]
    if sandbox_unavailable:
        assert result["image_paths"] == [] and result["images_not_staged"] == 6
        assert not requests and not written
        return
    assert result["images_not_staged"] == 4
    photo, screenshot = result["image_paths"]
    assert photo.startswith(f"{staged_files.SLACK_FILE_DIR}/") and photo.endswith(".heic")
    assert screenshot.endswith(".png")
    assert written == {photo: b"img", screenshot: b"png"}
    assert {request.url.path for request in requests} == {
        "/files-pri/T1-FOK/photo.HEIC",
        "/files-pri/T1-FUPLOAD/screenshot.png",
        "/files-pri/T1-FDENIED/screenshot.png",
        "/files-pri/T1-FLATE/screenshot.png",
    }
    assert all(
        request.headers["Authorization"] == "Bearer test-slack-token" for request in requests
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("content_length", [None, "invalid", "1"])
async def test_download_slack_file_stops_reading_oversize_payload(
    download_http, content_length
) -> None:
    responses, _ = download_http
    stream = DownloadStream([b"ab", b"cd", b"must not be read"])
    headers = {"Content-Length": content_length} if content_length is not None else {}
    responses.append(httpx2.Response(200, headers=headers, stream=stream))
    with pytest.raises(slack_client.SlackFileDownloadError, match="file_too_large"):
        await slack_client.download_slack_file("https://files.slack.com/a/x.zip")
    assert stream.read_count == 2
    assert stream.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [httpx2.ReadError("interrupted"), asyncio.CancelledError()])
async def test_download_slack_file_closes_interrupted_stream(download_http, failure) -> None:
    responses, _ = download_http
    stream = DownloadStream([b"a", failure])
    responses.append(httpx2.Response(200, stream=stream))

    if isinstance(failure, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await slack_client.download_slack_file("https://files.slack.com/a.zip")
    else:
        with pytest.raises(slack_client.SlackFileDownloadError, match="download_failed"):
            await slack_client.download_slack_file("https://files.slack.com/a.zip")
    assert stream.closed


@pytest.mark.asyncio
async def test_download_slack_file_closes_redirect_before_blocking_private_host(
    download_http, monkeypatch
) -> None:
    responses, requests = download_http
    stream = DownloadStream([b"unused"])
    responses.append(
        httpx2.Response(302, headers={"Location": "http://127.0.0.1/file"}, stream=stream)
    )
    resolve = url_safety.resolve_and_validate

    def public_host(url: str) -> tuple[str, list[str]]:
        if "127.0.0.1" in url:
            raise url_safety.UnsafeUrlError(url, "private host")
        return resolve(url)

    monkeypatch.setattr(url_safety, "resolve_and_validate", public_host)

    with pytest.raises(slack_client.SlackFileDownloadError, match="unsafe_download_url"):
        await slack_client.download_slack_file("https://files.slack.com/a.zip")
    assert len(requests) == 1
    assert stream.read_count == 0
    assert stream.closed


@pytest.mark.asyncio
async def test_slack_files_wait_for_the_runs_sandbox_and_land_there_once(
    monkeypatch, tmp_path
) -> None:
    """The webhook only records the files: MDA creates the thread's sandbox when its run starts."""
    from deepagents.backends.protocol import FileUploadResponse

    from openswe.sandboxes import state

    metadata: dict[str, object] = {}

    async def read_metadata(_thread_id: str) -> dict[str, object]:
        return dict(metadata)

    async def write_metadata(*, thread_id: str, metadata: dict[str, object]) -> None:
        stored.update(metadata)

    stored = metadata
    client = MagicMock()
    client.threads.update = write_metadata
    monkeypatch.setattr(state, "get_sandbox_metadata", read_metadata)
    monkeypatch.setattr(staged_files, "get_client", lambda: client)

    async def download(url: str) -> bytes:
        return b"zip"

    async def upload(files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        for path, content in files:
            (tmp_path / path.rsplit("/", 1)[-1]).write_bytes(content)
        return [FileUploadResponse(path=path) for path, _ in files]

    backend = MagicMock()
    backend.aupload_files = AsyncMock(side_effect=upload)
    monkeypatch.setattr(slack_client, "download_slack_file", download)

    first = await staged_files.queue_slack_files(
        "thread-1",
        [
            _entry("bundle.zip", "https://files.slack.com/first.zip"),
            _entry("bundle.zip", "https://files.slack.com/second.zip"),
        ],
    )
    # A later message before the run starts names its files apart from those waiting.
    later = await staged_files.queue_slack_files(
        "thread-1", [_entry("bundle.zip", "https://files.slack.com/third.zip")]
    )
    backend.aupload_files.assert_not_awaited()

    run_read = dict(metadata)
    # A message queued after the run read the thread waits for the next run, not lost.
    racing = await staged_files.queue_slack_files(
        "thread-1", [_entry("late.csv", "https://files.slack.com/late.csv")]
    )
    await staged_files.upload_files("thread-1", run_read, backend)
    assert metadata[staged_files.PENDING_SLACK_FILES_KEY] == [
        {"url": "https://files.slack.com/late.csv", "path": racing[0].sandbox_path}
    ]
    await staged_files.upload_files("thread-1", dict(metadata), backend)

    assert [*first, *later] == [
        staged_files.StagedSlackFile("bundle.zip", "/workspace/.open-swe/slack-files/bundle.zip"),
        staged_files.StagedSlackFile(
            "bundle-1.zip", "/workspace/.open-swe/slack-files/bundle-1.zip"
        ),
        staged_files.StagedSlackFile(
            "bundle-2.zip", "/workspace/.open-swe/slack-files/bundle-2.zip"
        ),
    ]
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "bundle-1.zip",
        "bundle-2.zip",
        "bundle.zip",
        "late.csv",
    ]
    assert (tmp_path / "bundle-2.zip").read_bytes() == b"zip"
    assert metadata[staged_files.PENDING_SLACK_FILES_KEY] is None


@pytest.mark.asyncio
async def test_delivery_skips_only_the_files_that_fail_and_bounds_files_in_flight(
    monkeypatch, caplog
) -> None:
    """Files go up concurrently, a few at a time; one file's failure leaves the others."""
    from deepagents.backends.protocol import FileUploadResponse

    from openswe.sandboxes import state

    names = [
        "ok-1.png",
        "ok-2.png",
        "ok-3.png",
        "ok-4.png",
        "ok-5.png",
        "gone.png",
        "broken-download.png",
        "rejected.png",
        "upload-raises.png",
    ]
    directory = staged_files.SLACK_FILE_DIR
    metadata = {
        staged_files.PENDING_SLACK_FILES_KEY: [
            {"url": f"https://files.slack.com/{name}", "path": f"{directory}/{name}"}
            for name in names
        ]
    }
    stored: dict[str, object] = dict(metadata)

    async def write_metadata(*, thread_id: str, metadata: dict[str, object]) -> None:
        stored.update(metadata)

    client = MagicMock()
    client.threads.update = write_metadata
    monkeypatch.setattr(
        state, "get_sandbox_metadata", AsyncMock(side_effect=lambda _: dict(stored))
    )
    monkeypatch.setattr(staged_files, "get_client", lambda: client)

    async def download(url: str) -> bytes:
        name = url.rsplit("/", 1)[-1]
        if name == "gone.png":
            raise slack_client.SlackFileDownloadError("file_not_found")
        if name == "broken-download.png":
            raise ConnectionError("reset by peer")
        return name.encode()

    written: dict[str, bytes] = {}
    in_flight = 0
    most_in_flight = 0

    async def upload(files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        nonlocal in_flight, most_in_flight
        in_flight += 1
        most_in_flight = max(most_in_flight, in_flight)
        try:
            await asyncio.sleep(0.01)
            responses = []
            for path, content in files:
                if path.endswith("upload-raises.png"):
                    raise TimeoutError
                if path.endswith("rejected.png"):
                    responses.append(FileUploadResponse(path=path, error="permission_denied"))
                    continue
                written[path] = content
                responses.append(FileUploadResponse(path=path))
            return responses
        finally:
            in_flight -= 1

    backend = MagicMock()
    backend.aupload_files = AsyncMock(side_effect=upload)
    monkeypatch.setattr(slack_client, "download_slack_file", download)

    with caplog.at_level("INFO", logger=staged_files.logger.name):
        await staged_files.upload_files("thread-1", metadata, backend)

    assert stored[staged_files.PENDING_SLACK_FILES_KEY] is None
    assert written == {
        f"{directory}/ok-{index}.png": f"ok-{index}.png".encode() for index in range(1, 6)
    }
    assert 1 < most_in_flight <= staged_files._DELIVERY_CONCURRENCY
    failures = {
        record.file: record.slack_error
        for record in caplog.records
        if record.getMessage() == "Slack file staging failed"
    }
    assert failures == {
        f"{directory}/broken-download.png": "ConnectionError",
        f"{directory}/rejected.png": "permission_denied",
        f"{directory}/upload-raises.png": "TimeoutError",
    }


@pytest.mark.asyncio
async def test_download_slack_file_requires_a_bot_token(monkeypatch: pytest.MonkeyPatch) -> None:
    from openswe.slack import client as slack_client
    from openswe.slack.http import SlackConfigurationError

    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)

    with pytest.raises(SlackConfigurationError, match="SLACK_BOT_TOKEN is required"):
        await slack_client.download_slack_file("https://files.slack.com/a/x.zip")


@pytest.mark.asyncio
async def test_a_delivery_cut_off_partway_leaves_the_files_queued_for_the_next_attempt(
    monkeypatch,
) -> None:
    """A binding retried after the backend died mid-delivery still finds the files to write."""
    from deepagents.backends.protocol import FileUploadResponse

    from openswe.sandboxes import state

    path = f"{staged_files.SLACK_FILE_DIR}/results.csv"
    metadata: dict[str, object] = {
        staged_files.PENDING_SLACK_FILES_KEY: [
            {"url": "https://files.slack.com/results.csv", "path": path}
        ]
    }

    async def write_metadata(*, thread_id: str, metadata: dict[str, object]) -> None:
        stored.update(metadata)

    stored = metadata
    client = MagicMock()
    client.threads.update = write_metadata
    monkeypatch.setattr(
        state, "get_sandbox_metadata", AsyncMock(side_effect=lambda _: dict(stored))
    )
    monkeypatch.setattr(staged_files, "get_client", lambda: client)
    monkeypatch.setattr(slack_client, "download_slack_file", AsyncMock(return_value=b"a,b"))

    written: dict[str, bytes] = {}

    async def upload(files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        written.update(files)
        return [FileUploadResponse(path=name) for name, _ in files]

    backend = MagicMock()
    backend.aupload_files = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await staged_files.upload_files("thread-1", dict(metadata), backend)
    assert staged_files.slack_files_pending(metadata)

    backend.aupload_files = AsyncMock(side_effect=upload)
    await staged_files.upload_files("thread-1", dict(metadata), backend)

    assert written == {path: b"a,b"}
    assert metadata[staged_files.PENDING_SLACK_FILES_KEY] is None


@pytest.mark.asyncio
async def test_a_file_still_going_at_the_deadline_is_skipped_and_written_ones_are_not_redone(
    monkeypatch,
) -> None:
    """A slow file costs one delivery, and a retry never writes a finished file over edits."""
    from deepagents.backends.protocol import FileUploadResponse

    from openswe.sandboxes import state

    directory = staged_files.SLACK_FILE_DIR
    stored: dict[str, object] = {
        staged_files.PENDING_SLACK_FILES_KEY: [
            {"url": "https://files.slack.com/results.csv", "path": f"{directory}/results.csv"},
            {"url": "https://files.slack.com/archive.zip", "path": f"{directory}/archive.zip"},
        ]
    }

    async def write_metadata(*, thread_id: str, metadata: dict[str, object]) -> None:
        stored.update(metadata)

    client = MagicMock()
    client.threads.update = write_metadata
    monkeypatch.setattr(
        state, "get_sandbox_metadata", AsyncMock(side_effect=lambda _: dict(stored))
    )
    monkeypatch.setattr(staged_files, "get_client", lambda: client)
    monkeypatch.setattr(slack_client, "download_slack_file", AsyncMock(return_value=b"bytes"))

    written: dict[str, bytes] = {}

    async def upload(files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        for path, content in files:
            if path.endswith("archive.zip"):
                await asyncio.sleep(10)
            written[path] = content
        return [FileUploadResponse(path=path) for path, _ in files]

    backend = MagicMock()
    backend.aupload_files = AsyncMock(side_effect=upload)
    await staged_files.upload_files("thread-1", dict(stored), backend, timeout=0.05)

    assert written == {f"{directory}/results.csv": b"bytes"}
    assert stored[staged_files.PENDING_SLACK_FILES_KEY] is None
    # The run edits the file it got; the next delivery has nothing to put back over it.
    written[f"{directory}/results.csv"] = b"edited"
    backend.aupload_files.reset_mock()
    await staged_files.upload_files("thread-1", dict(stored), backend)
    backend.aupload_files.assert_not_awaited()
    assert written[f"{directory}/results.csv"] == b"edited"


@pytest.mark.asyncio
async def test_a_same_name_file_queued_after_one_was_written_gets_its_own_path(
    monkeypatch,
) -> None:
    """A path stays taken once given, so a later `report.csv` never lands on an earlier one."""
    from deepagents.backends.protocol import FileUploadResponse

    from openswe.sandboxes import state

    stored: dict[str, object] = {}

    async def write_metadata(*, thread_id: str, metadata: dict[str, object]) -> None:
        stored.update(metadata)

    client = MagicMock()
    client.threads.update = write_metadata
    monkeypatch.setattr(
        state, "get_sandbox_metadata", AsyncMock(side_effect=lambda _: dict(stored))
    )
    monkeypatch.setattr(staged_files, "get_client", lambda: client)
    monkeypatch.setattr(slack_client, "download_slack_file", AsyncMock(return_value=b"bytes"))
    backend = MagicMock()
    backend.aupload_files = AsyncMock(
        side_effect=lambda files: [FileUploadResponse(path=path) for path, _ in files]
    )

    [first] = await staged_files.queue_slack_files(
        "thread-1", [_entry("report.csv", "https://files.slack.com/first.csv")]
    )
    await staged_files.upload_files("thread-1", dict(stored), backend)
    assert not staged_files.slack_files_pending(stored)
    [second] = await staged_files.queue_slack_files(
        "thread-1", [_entry("report.csv", "https://files.slack.com/second.csv")]
    )

    assert first.sandbox_path == f"{staged_files.SLACK_FILE_DIR}/report.csv"
    assert second.sandbox_path == f"{staged_files.SLACK_FILE_DIR}/report-1.csv"
    # A dashboard upload goes to its own directory, so the Slack names don't rename it.
    [dashboard] = await staged_files.queue_slack_files(
        "thread-1",
        [_entry("report.csv", "https://files.slack.com/third.csv")],
        directory=staged_files.DASHBOARD_FILE_DIR,
    )
    assert dashboard.sandbox_path == f"{staged_files.DASHBOARD_FILE_DIR}/report.csv"
