"""The subagents a thread spawned, as the sidebar lists them under the thread.

A subagent is a root-level ``task`` tool call. Its run reports the call's start and
result, and each lands in the thread's index metadata under :data:`SUBAGENTS_KEY`, by
the call's id, in one statement: a listing reads them with the thread, at no extra cost.
Nested subagents are left to the subagent view.
"""

import json
import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Final, Literal, TypedDict

from pydantic import JsonValue, TypeAdapter, ValidationError
from sqlalchemy import text

from openswe.database.postgres import transaction
from openswe.threads.index import SHARED_READS

logger = logging.getLogger(__name__)

SUBAGENTS_KEY: Final = "subagents"
_TITLE_CAP: Final = 200


class SubagentSummary(TypedDict):
    toolCallId: str
    title: str
    subagentType: str
    status: Literal["in_progress", "completed", "error"]
    startedAt: int
    endedAt: int | None


_ROWS: Final = TypeAdapter(dict[str, SubagentSummary])


class ThreadSubagents:
    """One thread's root-level subagents, kept in its index metadata."""

    def __init__(self, thread_id: str) -> None:
        self.thread_id = thread_id

    async def started(self, tool_call_id: str, arguments: Mapping[str, JsonValue]) -> None:
        """Record a ``task`` call the thread's agent just made."""
        subagent_type = arguments.get("subagent_type")
        row: SubagentSummary = {
            "toolCallId": tool_call_id,
            "title": self._title(arguments.get("description")),
            "subagentType": subagent_type
            if isinstance(subagent_type, str) and subagent_type
            else "subagent",
            "status": "in_progress",
            "startedAt": self._now_ms(),
            "endedAt": None,
        }
        await self._merge(
            "jsonb_set(metadata, '{subagents}', "
            "COALESCE(metadata -> 'subagents', '{}'::jsonb) || jsonb_build_object(CAST(:id AS text), CAST(:row AS jsonb)))",
            tool_call_id,
            row,
        )

    async def finished(self, tool_call_id: str, *, failed: bool) -> None:
        """Record the result of a ``task`` call :meth:`started` recorded."""
        patch: dict[str, object] = {
            "status": "error" if failed else "completed",
            "endedAt": self._now_ms(),
        }
        await self._merge(
            "jsonb_set(metadata, ARRAY['subagents', CAST(:id AS text)], "
            "(metadata -> 'subagents' -> CAST(:id AS text)) || CAST(:row AS jsonb))",
            tool_call_id,
            patch,
            only_if_started=True,
        )

    @staticmethod
    def listed(metadata: Mapping[str, JsonValue]) -> list[SubagentSummary]:
        """The thread's subagents, oldest first, as its index metadata keeps them."""
        try:
            kept = _ROWS.validate_python(metadata.get(SUBAGENTS_KEY) or {})
        except ValidationError:
            logger.warning("Ignoring a thread's malformed subagent rows", exc_info=True)
            return []
        return sorted(kept.values(), key=lambda row: (row["startedAt"], row["toolCallId"]))

    @SHARED_READS.forgets
    async def _merge(
        self,
        expression: str,
        tool_call_id: str,
        row: Mapping[str, object],
        *,
        only_if_started: bool = False,
    ) -> None:
        guard = (
            "AND metadata -> 'subagents' -> CAST(:id AS text) IS NOT NULL"
            if only_if_started
            else ""
        )
        async with transaction() as conn:
            await conn.execute(
                text(
                    f"UPDATE thread_index SET metadata = {expression} "
                    f"WHERE thread_id = :thread_id {guard}"
                ),
                {"thread_id": self.thread_id, "id": tool_call_id, "row": json.dumps(row)},
            )

    @staticmethod
    def _title(description: object) -> str:
        """The first line of the task description, which is how the model names the job."""
        first_line = (
            description.strip().split("\n", 1)[0].strip() if isinstance(description, str) else ""
        )
        if not first_line:
            return "Subagent"
        return first_line if len(first_line) <= _TITLE_CAP else first_line[: _TITLE_CAP - 1] + "…"

    @staticmethod
    def _now_ms() -> int:
        return int(datetime.now(UTC).timestamp() * 1000)
