"""Tool: ``publish_artifact``. Publish a sandbox HTML artifact for review or sharing."""

import logging
import posixpath
import re
from collections.abc import Mapping
from typing import Any
from uuid import uuid7

from deepagents.backends.sandbox import TRUNCATION_MSG
from deepagents.backends.utils import EMPTY_CONTENT_WARNING

from openswe.prompts import prompt
from openswe.run_config import RunConfig
from openswe.sandboxes.state import SandboxBackendProxy, get_sandbox_backend
from openswe.threads.plan_store import (
    PLAN_FILE_DIRECTORY,
    PLAN_STATUS_SHARED,
    save_plan_content,
)
from openswe.utils.html_artifact import DEFAULT_TITLE, wrap_html_artifact

logger = logging.getLogger(__name__)

_MAX_ARTIFACT_LINES = 20_000


async def publish_artifact(
    artifact_file_path: str,
) -> dict[str, Any]:
    """Implement the `publish_artifact` tool."""
    if not isinstance(artifact_file_path, str):
        return {"success": False, "error": "artifact_file_path must be a string"}
    path = artifact_file_path.strip()
    if not path:
        return {"success": False, "error": "artifact_file_path cannot be empty"}
    if not path.startswith("/") or "\x00" in path or not path.lower().endswith(".html"):
        return {
            "success": False,
            "error": "artifact_file_path must be an absolute sandbox path ending in .html",
        }

    cfg = RunConfig.from_runtime()
    thread_id = cfg.thread_id
    if not thread_id:
        return {"success": False, "error": "no thread_id in run config"}

    try:
        backend = await get_sandbox_backend(thread_id)
        content = await _read_artifact_file(backend, path)
        fragment = content.strip()
        if not fragment or fragment == EMPTY_CONTENT_WARNING:
            return {"success": False, "error": "artifact file cannot be empty"}
        document = wrap_html_artifact(fragment, title=_title_from_path(path))
        response: dict[str, object] = {"success": True}
        if posixpath.dirname(path) != PLAN_FILE_DIRECTORY:
            path = f"{PLAN_FILE_DIRECTORY}/{uuid7()}.html"
            result = await backend.awrite(path, content)
            if result.error:
                raise ValueError(result.error)
            response["next_step"] = prompt("tools/publish-artifact-next-step", path=path)
        response["path"] = path
        await save_plan_content(
            thread_id, html=document, status=PLAN_STATUS_SHARED, plan_file_path=path
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("publish_artifact failed for thread %s", thread_id)
        return {"success": False, "error": f"failed to publish artifact: {exc}"}
    return response


async def _read_artifact_file(backend: SandboxBackendProxy, path: str) -> str:
    result = await backend.aread(path, offset=0, limit=_MAX_ARTIFACT_LINES)
    error = _value(result, "error")
    if error:
        raise ValueError(error)
    file_data = _value(result, "file_data")
    if file_data is None:
        raise ValueError("artifact file could not be read")
    encoding = _value(file_data, "encoding")
    if encoding is not None and encoding != "utf-8":
        raise ValueError("artifact file must be UTF-8 text")
    content = _value(file_data, "content")
    if not isinstance(content, str):
        raise ValueError("artifact file content was not text")
    if content.endswith(TRUNCATION_MSG) or content.count("\n") + 1 >= _MAX_ARTIFACT_LINES:
        raise ValueError("artifact file is too large")
    return content


def _value(value: Any, key: str) -> Any:
    if isinstance(value, Mapping):
        return value.get(key)
    return getattr(value, key, None)


def _title_from_path(path: str) -> str:
    """Fallback artifact name for an artifact file that carries no title of its own."""
    stem = posixpath.splitext(posixpath.basename(path))[0]
    stem = re.sub(r"^\d{4}-\d{2}-\d{2}-", "", stem)
    words = stem.replace("-", " ").replace("_", " ").strip()
    return words[:1].upper() + words[1:] if words else DEFAULT_TITLE
