import asyncio
import hashlib
import logging
from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from openswe.run_config import RunConfig
from openswe.slack.client import (
    SLACK_THREAD_MAX_MESSAGES,
    SlackFileDownloadError,
    download_slack_file,
    fetch_slack_thread_messages,
    format_slack_messages_for_prompt,
    get_slack_user_names,
    slack_image_file_urls,
    slack_message_bot_id,
)
from openswe.slack.http import SLACK_REQUEST_ERRORS, slack_error
from openswe.slack.staged_files import SLACK_FILE_DIR
from openswe.slack.tools.read_channel_messages import ChannelNotReadable, readable_channel
from openswe.tools import access as tool_access

if TYPE_CHECKING:
    from deepagents.backends.protocol import SandboxBackendProtocol

logger = logging.getLogger(__name__)
_MAX_LINKED_IMAGES = 4
_IMAGE_SUFFIXES = {".gif", ".heic", ".heif", ".jpeg", ".jpg", ".png", ".webp"}


class ThreadImages:
    """Images listed on messages returned by an authorized Slack thread read."""

    def __init__(self, by_message: Mapping[str, list[str]]) -> None:
        self.by_message = by_message

    async def stage(self, message_ts: str) -> dict[str, object]:
        from openswe.sandboxes.state import get_sandbox_backend

        urls = list(dict.fromkeys(self.by_message.get(message_ts, ())))
        if not urls:
            return {
                "image_error": "No image attachments found on that message in the returned thread."
            }
        candidates = [
            (url, suffix) for url in urls if (suffix := self._supported_suffix(url)) is not None
        ][:_MAX_LINKED_IMAGES]
        if not candidates:
            return {"image_paths": [], "images_not_staged": len(urls)}
        thread_id = RunConfig.from_runtime().thread_id
        if not thread_id:
            return {"image_error": "No sandbox is available to stage these images."}
        try:
            backend = await get_sandbox_backend(thread_id)
        except Exception as exc:
            logger.warning(
                "Could not open the sandbox for linked Slack images",
                extra={"sandbox_error": type(exc).__name__},
            )
            return {"image_paths": [], "images_not_staged": len(urls)}
        images = await asyncio.gather(
            *(self._stage_image(url, suffix, backend) for url, suffix in candidates)
        )
        return {
            "image_paths": [path for path in images if path is not None],
            "images_not_staged": len(urls) - sum(path is not None for path in images),
        }

    @staticmethod
    def _supported_suffix(url: str) -> str | None:
        try:
            suffix = PurePosixPath(urlparse(url).path).suffix.lower()
        except ValueError:
            logger.warning("Could not parse a linked Slack image URL")
            return None
        return suffix if suffix in _IMAGE_SUFFIXES else None

    @staticmethod
    async def _stage_image(url: str, suffix: str, backend: SandboxBackendProtocol) -> str | None:
        try:
            data = await download_slack_file(url, max_bytes=10 * 1024 * 1024)
        except SlackFileDownloadError as exc:
            logger.warning(
                "Could not download an image from a linked Slack thread",
                extra={"slack_error": exc.code},
            )
            return None

        digest = hashlib.sha256(url.encode()).hexdigest()
        path = f"{SLACK_FILE_DIR}/linked-{digest}{suffix}"
        try:
            results = await backend.aupload_files([(path, data)])
        except Exception as exc:
            logger.warning(
                "Could not upload an image from a linked Slack thread",
                extra={"sandbox_error": type(exc).__name__},
            )
            return None
        if results and not results[0].error:
            return path
        logger.warning("Could not stage an image from a linked Slack thread")
        return None


async def fetch_and_format_thread(channel_id: str, message_ts: str) -> dict[str, Any]:
    """Fetch thread messages and resolve author names."""
    try:
        messages = await fetch_slack_thread_messages(channel_id, message_ts, complete=True)
    except SLACK_REQUEST_ERRORS as exc:
        code = slack_error(exc)
        error = f"Could not read the source Slack thread (Slack error: {code})."
        if code == "channel_not_found":
            error += (
                " The channel could not be found or accessed; it may be unavailable or "
                "inaccessible. Upload the needed file directly in this conversation."
            )
        if code == "not_in_channel":
            error += (
                " Robin is not a member of that channel. Forwarding a message "
                "does not grant access to its source channel or original files. Ask someone "
                "with access to invite Robin to the source channel, or upload the needed "
                "file directly in this conversation."
            )
        return {"success": False, "error": error, "slack_error": code}
    if not messages:
        return {"success": False, "messages": []}

    user_ids = [
        user_id for msg in messages if isinstance(user_id := msg.get("user"), str) and user_id
    ]
    user_names = await get_slack_user_names(user_ids) if user_ids else {}

    truncated = len(messages) >= SLACK_THREAD_MAX_MESSAGES
    formatted = format_slack_messages_for_prompt(messages, user_names)
    if truncated:
        formatted = (
            f"[thread truncated — showing most recent {len(messages)} messages]\n{formatted}"
        )
    return {
        "success": True,
        "formatted": formatted,
        "count": len(messages),
        "truncated": truncated,
        "human_timestamps": [
            msg["ts"]
            for msg in messages
            if not slack_message_bot_id(msg) and isinstance(msg.get("ts"), str)
        ],
        "image_urls": {
            msg["ts"]: urls
            for msg in messages
            if isinstance(msg.get("ts"), str) and (urls := slack_image_file_urls(msg))
        },
    }


@tool_access.access(tool_access.Policy(trusted="anywhere"))
async def slack_read_thread_messages(
    channel_id: str, message_ts: str, image_message_ts: str | None = None
) -> dict[str, Any]:
    """Implement the `slack_read_thread_messages` tool."""
    if not channel_id or not channel_id.strip():
        return {"success": False, "error": "channel_id is required"}
    if not message_ts or not message_ts.strip():
        return {"success": False, "error": "message_ts is required"}
    channel_id = channel_id.strip()
    try:
        await readable_channel(channel_id, await tool_access.resolve_access())
    except ChannelNotReadable as exc:
        return {"success": False, "error": str(exc)}

    result = await fetch_and_format_thread(channel_id, message_ts.strip())
    if not result.get("success"):
        if "error" in result:
            return result
        return {
            "success": False,
            "error": "Could not fetch thread messages. The bot may not have access to "
            "that channel, or the message may have been deleted.",
        }

    image_urls = result.pop("image_urls")
    result["image_message_timestamps"] = list(image_urls)
    if image_message_ts is not None:
        result.update(await ThreadImages(image_urls).stage(image_message_ts.strip()))
    return result
