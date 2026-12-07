"""Slack files a thread's sandbox receives once its run has opened it.

A message can bring files before the thread has a sandbox: Managed Deep Agents
creates the sandbox only when the thread's run starts. The webhook records where each
file goes and where Slack serves it; once the thread is bound to the run's sandbox, the
backend downloads the files and writes them there, before any tool call reaches it.
"""

import asyncio
import logging
import posixpath
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlparse
from uuid import UUID

from langgraph_sdk import get_client
from pydantic import BaseModel, TypeAdapter, ValidationError

from openswe.slack import client as slack_utils

if TYPE_CHECKING:
    from deepagents.backends.protocol import SandboxBackendProtocol

logger = logging.getLogger(__name__)

PENDING_SLACK_FILES_KEY = "slack_files_pending"
STAGED_SLACK_FILE_PATHS_KEY = "slack_file_paths"
"""Every sandbox path a thread's files were given, so a later file never takes one."""
SLACK_FILE_DIR = "/workspace/.open-swe/slack-files"
DASHBOARD_FILE_DIR = "/workspace/.open-swe/attachments"
_MAX_SLACK_FILE_ATTACHMENTS = 10
_DELIVERY_CONCURRENCY = 5
"""Files read and written at once; each can be up to 10 MB."""


@dataclass(frozen=True)
class SlackFileEntry:
    """A file a message brought, images included: served by Slack, or stored as a thread attachment."""

    name: str
    url: str = ""
    attachment_id: UUID | None = None


@dataclass(frozen=True)
class StagedSlackFile:
    """A Slack file staged in the thread's sandbox."""

    filename: str
    sandbox_path: str


def slack_file_entries(messages: Sequence[Mapping[str, object]]) -> list[SlackFileEntry]:
    """Files attached to the given messages, images included, newest message first.

    Newest first so earlier uploads in a long thread cannot crowd the latest ones out of the cap.
    """
    entries: list[SlackFileEntry] = []
    seen: set[str] = set()
    for message in reversed(messages):
        files = message.get("files")
        if not isinstance(files, list):
            continue
        for file_info in files:
            if not isinstance(file_info, dict) or file_info.get("url_private") in (None, ""):
                continue
            url = str(file_info["url_private"])
            if url in seen:
                continue
            seen.add(url)
            name = file_info.get("name")
            entries.append(SlackFileEntry(name=name if isinstance(name, str) else "", url=url))
            if len(entries) >= _MAX_SLACK_FILE_ATTACHMENTS:
                return entries
    return entries


def slack_files_section(staged: list[StagedSlackFile]) -> str:
    """The prompt section listing files staged for the thread's sandbox, or empty."""
    if not staged:
        return ""
    lines = [
        "## Slack File Attachments",
        "These files from Slack were staged into this thread's sandbox:",
        *[
            f"- `{file.sandbox_path}` (originally uploaded to Slack as `{file.filename}`)"
            for file in staged
        ],
    ]
    return "\n".join(lines)


class _PendingFile(BaseModel):
    url: str = ""
    attachment_id: UUID | None = None
    path: str

    async def content(self, thread_id: str) -> bytes | None:
        """The file's bytes, from the thread's attachments or Slack; ``None`` when unavailable."""
        if self.attachment_id is not None:
            from openswe.threads import attachments

            stored = await attachments.load(thread_id, self.attachment_id)
            return stored.data if stored is not None else None
        try:
            return await slack_utils.download_slack_file(self.url)
        except slack_utils.SlackFileDownloadError as error:
            logger.info("Slack file download skipped", extra={"slack_error": error.code})
            return None

    async def upload(
        self, thread_id: str, backend: SandboxBackendProtocol, limit: asyncio.Semaphore
    ) -> None:
        """Write the file into the thread's sandbox; a failed download or write only skips it.

        ``limit`` is shared by the files written together and bounds how many hold their bytes.
        """
        async with limit:
            try:
                content = await self.content(thread_id)
                if content is None:
                    return
                responses = await backend.aupload_files([(self.path, content)])
            except Exception as exc:
                logger.info(
                    "Slack file staging failed",
                    extra={"slack_error": type(exc).__name__, "file": self.path},
                    exc_info=True,
                )
                return
        error = responses[0].error if responses else "no response"
        if error:
            logger.info(
                "Slack file staging failed", extra={"slack_error": str(error), "file": self.path}
            )


_pending_files = TypeAdapter(list[_PendingFile])


def _pending(metadata: Mapping[str, object]) -> list[_PendingFile]:
    try:
        return _pending_files.validate_python(metadata.get(PENDING_SLACK_FILES_KEY) or [])
    except ValidationError:
        logger.warning("Dropping unreadable pending Slack files", exc_info=True)
        return []


def _given_paths(metadata: Mapping[str, object]) -> list[str]:
    """The sandbox paths the thread's files were given, written or still queued."""
    paths = metadata.get(STAGED_SLACK_FILE_PATHS_KEY)
    return [path for path in paths if isinstance(path, str)] if isinstance(paths, list) else []


def slack_files_pending(metadata: Mapping[str, object]) -> bool:
    """Whether files a Slack message brought wait for the thread's sandbox."""
    return bool(_pending(metadata))


def _sanitize_slack_filename(name: str, url: str) -> str:
    filename = name.strip()
    if not filename or "/" in filename or "\x00" in filename:
        parsed = urlparse(url).path
        filename = posixpath.basename(parsed) if parsed else ""
    filename = re.sub(r"[^A-Za-z0-9._-]", "_", filename).strip("._") or "slack-file"
    return filename[:120]


async def queue_slack_files(
    thread_id: str, entries: list[SlackFileEntry], *, directory: str = SLACK_FILE_DIR
) -> list[StagedSlackFile]:
    """Where each file goes in the thread's sandbox, recorded for the run to write it there."""
    if not entries:
        return []
    # deferred: the sandbox registry pulls in deepagents, which the webapp never loads
    from openswe.sandboxes.state import get_sandbox_metadata

    metadata = await get_sandbox_metadata(thread_id)
    pending = _pending(metadata)
    given = _given_paths(metadata)
    used_names = {
        posixpath.basename(path)
        for path in [*given, *(file.path for file in pending)]
        if posixpath.dirname(path) == directory
    }
    staged: list[StagedSlackFile] = []
    queued = {file.attachment_id: file.path for file in pending if file.attachment_id}
    for entry in entries:
        if path := queued.get(entry.attachment_id):
            staged.append(StagedSlackFile(posixpath.basename(path), path))
            continue
        filename = _sanitize_slack_filename(entry.name, entry.url)
        stem, extension = posixpath.splitext(filename)
        suffix = 1
        while filename in used_names:
            filename = f"{stem}-{suffix}{extension}"
            suffix += 1
        used_names.add(filename)
        sandbox_path = posixpath.join(directory, filename)
        pending.append(
            _PendingFile(url=entry.url, attachment_id=entry.attachment_id, path=sandbox_path)
        )
        given.append(sandbox_path)
        staged.append(StagedSlackFile(filename, sandbox_path))
    await get_client().threads.update(
        thread_id=thread_id,
        metadata={
            PENDING_SLACK_FILES_KEY: _pending_files.dump_python(
                pending, mode="json", exclude_none=True
            ),
            STAGED_SLACK_FILE_PATHS_KEY: given,
        },
    )
    return staged


async def _dequeue(thread_id: str, paths: set[str]) -> None:
    """Take ``paths`` off the thread's queue, keeping files queued since it was read."""
    from openswe.sandboxes.state import get_sandbox_metadata

    left = [
        file for file in _pending(await get_sandbox_metadata(thread_id)) if file.path not in paths
    ]
    await get_client().threads.update(
        thread_id=thread_id,
        metadata={
            PENDING_SLACK_FILES_KEY: _pending_files.dump_python(
                left, mode="json", exclude_none=True
            )
            if left
            else None
        },
    )


async def upload_files(
    thread_id: str,
    metadata: Mapping[str, object],
    backend: SandboxBackendProtocol,
    *,
    timeout: float | None = None,
) -> None:
    """Download the files waiting for the thread's sandbox and write them there, once each.

    Best-effort, as staging always was: a failed download or write only skips that file, and
    so does one still going after ``timeout``. Each file leaves the queue as soon as its own
    write ends, so a retry never writes it again over edits a run made; a delivery cut off
    without finishing (the backend dying) leaves only the files it hadn't finished for the
    next attempt. Files a message queued after ``metadata`` was read stay queued for the next run.
    """
    pending = _pending(metadata)
    if not pending:
        return
    # Each file is read and written on its own, a few at a time: the run waits on this
    # before its first tool call, and the cap bounds how many files' bytes are held at once. The LangSmith
    # backend writes a batch one request after another, so concurrent calls are what overlap.
    limit = asyncio.Semaphore(_DELIVERY_CONCURRENCY)
    queue = asyncio.Lock()

    async def deliver(file: _PendingFile) -> None:
        await file.upload(thread_id, backend, limit)
        async with queue:
            await _dequeue(thread_id, {file.path})

    tasks = {asyncio.create_task(deliver(file)): file for file in pending}
    try:
        done, late = await asyncio.wait(tasks, timeout=timeout)
    except BaseException:
        for task in tasks:
            task.cancel()
        raise
    if late:
        for task in late:
            task.cancel()
        await asyncio.gather(*late, return_exceptions=True)
        skipped = {tasks[task].path for task in late}
        logger.info("Slack file staging timed out", extra={"files": sorted(skipped)})
        async with queue:
            await _dequeue(thread_id, skipped)
    for task in done:
        task.result()
