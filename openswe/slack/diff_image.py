"""Render and host a diff without posting a separate Slack file message."""

import asyncio
import logging
from dataclasses import dataclass
from typing import Final

from openswe.expedited_review.diff_image import render_diff_png
from openswe.expedited_review.eligibility import ChangedFile
from openswe.slack.client import upload_slack_thread_file, wait_for_slack_file
from openswe.slack.http import SLACK_REQUEST_ERRORS, SlackClient, slack_error
from openswe.utils.startup_trace import apm_span

logger = logging.getLogger(__name__)

# How long a card waits for Slack to process its image before posting without it;
# a later job adds an image that takes longer.
_READY_GRACE: Final = 2.0


@dataclass(frozen=True)
class HostedDiff:
    """An uploaded diff image; a block may cite it only once Slack has processed it."""

    file_id: str
    ready: bool


@dataclass
class SlackDiffImage:
    files: list[ChangedFile]
    filename: str

    @staticmethod
    async def delete_unused(file_id: str) -> None:
        """Remove an upload that was never attached to a card."""
        try:
            async with SlackClient.bot() as client:
                await client.files_delete(file=file_id)
        except SLACK_REQUEST_ERRORS as exc:
            error = slack_error(exc)
            if error not in {"file_not_found", "file_deleted"}:
                logger.warning(
                    "Could not delete unused Slack diff image",
                    extra={"slack_error": error, "slack_file_id": file_id},
                )

    async def upload(self, tags: dict[str, object]) -> HostedDiff | None:
        """Host the image, or return ``None`` to let the caller fall back to text."""
        if not self.files:
            return None
        try:
            with apm_span("slack.diff_image.render", tags):
                png = await asyncio.to_thread(render_diff_png, self.files)
            with apm_span("slack.diff_image.upload", tags):
                file_id = await upload_slack_thread_file(
                    None, None, self.filename, png, title="Diff"
                )
            with apm_span("slack.diff_image.processing", tags):
                ready = await wait_for_slack_file(file_id, timeout=_READY_GRACE)
        except Exception:
            logger.warning("Could not render or upload a Slack diff image", exc_info=True)
            return None
        return HostedDiff(file_id, ready)
