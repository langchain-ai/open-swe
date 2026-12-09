"""Sandbox background-command completion notices, and whether the agent already read
what one says.

A notice that arrives while its thread's agent is busy waits as a run of its own behind
the live one. By then the agent may have polled the command itself and read its final
state, so the run would only reread the conversation to learn nothing new.

The notice says only the command's id, final status, exit code, duration and output
path; it points the agent at ``background_task(status)`` for the output. A status record
holds all of that and the output, so a model that read the record in the same final state
has nothing to learn from the notice. A record read while the command still ran says
nothing about how it ended.

Standard library only: ``tests/agent/test_mda_background_notices.py`` holds it to the
notice the backend writes (``openswe.background_tasks``).
"""

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Final, Self

SENDER: Final = "system:background-task"
TERMINAL_STATES: Final = frozenset({"completed", "failed", "timed_out", "stopped", "lost"})
# The tools whose results show the model a command's status record: the poll tool, the
# launch tool (for a command that ended while launching), and code mode's `eval`, whose
# result is what its script printed.
RECORD_TOOLS: Final = frozenset({"background_task", "background_execute", "eval"})
# ``runs/background-task-completion`` as the backend renders it, whole.
_NOTICE: Final = re.compile(
    r"A sandbox background command finished\.\n"
    r"Task: (?P<task_id>cmd-[0-9a-f-]+)\n"
    r"Status: (?P<status>[a-z_]+)\n"
    r"Exit code: (?P<exit_code>-?\d+|None)\n"
    r"Duration: [^\n]*\n"
    r"Output: [^\n]*\n"
    r"Use background_task\(status, task_id\) only if you need the bounded output, then continue\."
)


@dataclass(frozen=True)
class BackgroundNotice:
    """What one completion notice tells the agent about its command's end."""

    task_id: str
    status: str
    exit_code: int | None

    @classmethod
    def parse(cls, body: str) -> Self | None:
        """The notice ``body`` is, or None for any other text."""
        match = _NOTICE.fullmatch(body.strip())
        if match is None or match["status"] not in TERMINAL_STATES:
            return None
        code = match["exit_code"]
        return cls(match["task_id"], match["status"], None if code == "None" else int(code))

    def shown_in(self, text: str) -> bool:
        """Whether ``text``, a tool result as the model read it, holds this command's
        status record in this same final state."""
        if self.task_id not in text:
            return False
        decoder = json.JSONDecoder()
        start = text.find("{")
        while start != -1:
            try:
                value, end = decoder.raw_decode(text, start)
            except ValueError:
                start = text.find("{", start + 1)
                continue
            if any(self._is(record) for record in self._records(value)):
                return True
            start = text.find("{", end)
        return False

    def _is(self, record: dict[str, object]) -> bool:
        if "exit_code" not in record:
            return False
        code = record["exit_code"]
        return (
            record.get("task_id") == self.task_id
            and record.get("status") == self.status
            and (code is None or (isinstance(code, int) and not isinstance(code, bool)))
            and code == self.exit_code
        )

    @classmethod
    def _records(cls, value: object) -> Iterator[dict[str, object]]:
        """Every object in ``value``: a listing nests one record per command."""
        if isinstance(value, dict):
            yield value
            for item in value.values():
                yield from cls._records(item)
        elif isinstance(value, list):
            for item in value:
                yield from cls._records(item)
