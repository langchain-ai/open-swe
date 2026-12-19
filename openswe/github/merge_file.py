"""Git's own three-way content merge of one file, as merge-ort runs it."""

import asyncio
import hashlib
import logging
import subprocess
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

_GIT_ENV = {
    "PATH": "/usr/bin:/bin",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_ATTR_NOSYSTEM": "1",
    "HOME": "/nonexistent",
}
_TIMEOUT_SECONDS = 10
_ATTEMPTS = 2
_BINARY_PROBE_BYTES = 8000


class MergeFileError(RuntimeError):
    """Git couldn't run the merge, so its answer says nothing about the content."""


def blob_oid(data: bytes) -> str:
    """The Git object ID of a blob holding ``data``."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


async def merge_file(base: bytes, ours: bytes, theirs: bytes) -> bytes | None:
    """``ours`` and ``theirs`` merged from ``base`` with histogram diff, merge-ort's default.

    ``None`` when the merge conflicts or the content is binary, as Git judges it; raises
    ``MergeFileError`` when Git can't start, times out or dies twice, which may pass on retry.
    """
    if any(b"\0" in data[:_BINARY_PROBE_BYTES] for data in (base, ours, theirs)):
        return None

    def _run() -> bytes | None:
        with tempfile.TemporaryDirectory() as directory:
            names = []
            for name, data in (("ours", ours), ("base", base), ("theirs", theirs)):
                path = Path(directory, name)
                path.write_bytes(data)
                names.append(str(path))
            status: int | None = None
            for attempt in range(_ATTEMPTS):
                try:
                    result = subprocess.run(
                        [
                            "git",
                            "merge-file",
                            "-p",
                            "--diff-algorithm=histogram",
                            *names,
                        ],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        env=_GIT_ENV,
                        cwd=directory,
                        timeout=_TIMEOUT_SECONDS,
                        check=False,
                    )
                except OSError as error:
                    raise MergeFileError("Git is unavailable for a squash content merge") from error
                except subprocess.TimeoutExpired as error:
                    raise MergeFileError("Git timed out on a squash content merge") from error
                status = result.returncode
                if status == 0:
                    return result.stdout
                if 0 < status < 128:
                    return None
                logger.warning(
                    "Git's squash content merge failed",
                    extra={"status": status, "attempt": attempt + 1},
                )
            raise MergeFileError(f"Git's content merge failed with status {status}")

    return await asyncio.to_thread(_run)
