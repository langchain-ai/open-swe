"""A pull request's REST payload, read once for every viewer loading it at about the same time.

The review page and its human-review panel each read the pull request whenever a viewer
loads them, and viewers load the same pull request in bursts: tabs refetch together when
it changes, and people share links. Conditional reads rarely spare these: an open pull
request's ETag changes whenever its base branch moves, which on a busy repository is
every few minutes. So a read is shared, across replicas, with loads that come after it
until GitHub reports the pull request changed (``Topic.PULL_REQUEST_STATE``) or
``_SHARED_FOR`` passes, whichever is first.

Only for display: anything that merges, approves or writes reads GitHub itself.
"""

import asyncio
import base64
import json
import logging
import zlib
from datetime import datetime, timedelta

from openswe.github.pull_request_key import PullRequestKey
from openswe.github.pull_request_status import PullRequestClient
from openswe.ui_invalidations.topics import Topic

logger = logging.getLogger(__name__)

_PREFIX = "openswe:shared-pull:v1"
# Bounds what a change GitHub never reports, such as the base branch moving, can leave stale.
_SHARED_FOR = timedelta(seconds=30)
# A slow shared cache must cost less than the read it would save.
_READ_TIMEOUT = 0.25
_WRITE_TIMEOUT = 2.0


class SharedPullRequest:
    """Share recent display reads of a pull request."""

    @classmethod
    async def read(
        cls, pull: PullRequestClient, *, rendered_body: bool = False
    ) -> dict[str, object]:
        """``pull.pull(rendered_body=...)``, shared with other loads since it last changed.

        Raises like ``PullRequestClient.pull``; a failed read is never shared.
        """
        from langgraph_api.cache import cache_get, cache_set

        repo = pull.repo
        pr = PullRequestKey.of(repo.owner, repo.name, pull.number)
        key = ":".join(
            (_PREFIX, repo.github.credential, str(pr), "rendered" if rendered_body else "plain")
        )
        try:
            changed_at, started_at = await Topic.last_changed(Topic.PULL_REQUEST_STATE.keyed(pr))
            async with asyncio.timeout(_READ_TIMEOUT):
                kept = cls._parse(await cache_get(key))
        except Exception:
            logger.warning("Shared pull request read failed", exc_info=True)
            return await pull.pull(rendered_body=rendered_body)
        if kept is not None and (changed_at is None or kept[0] >= changed_at):
            return kept[1]
        payload = await pull.pull(rendered_body=rendered_body)
        packed = zlib.compress(json.dumps(payload).encode())
        value = {"read_at": started_at.isoformat(), "payload": base64.b64encode(packed).decode()}
        try:
            async with asyncio.timeout(_WRITE_TIMEOUT):
                await cache_set(key, value, _SHARED_FOR)
        except Exception:
            logger.warning("Shared pull request write failed", exc_info=True)
        return payload

    @staticmethod
    def _parse(raw: object) -> tuple[datetime, dict[str, object]] | None:
        """A kept read and when it began; ``None`` for anything this release can't decode."""
        if not isinstance(raw, dict):
            return None
        read_at, packed = raw.get("read_at"), raw.get("payload")
        if not isinstance(read_at, str) or not isinstance(packed, str):
            return None
        try:
            payload = json.loads(zlib.decompress(base64.b64decode(packed, validate=True)))
            return (datetime.fromisoformat(read_at), payload) if isinstance(payload, dict) else None
        except ValueError, zlib.error:
            return None
