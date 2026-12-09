"""``mda/rt/background_notices.py`` reads the completion notice the backend writes.

MDA ends a run whose notices the agent already read, so a notice it fails to read only
costs a run, but one it misreads could hide news; it is standard library only so this
test can load it.
"""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

from openswe import background_tasks


def _mda_copy() -> ModuleType:
    path = Path(__file__).parents[2] / "mda" / "rt" / "background_notices.py"
    spec = importlib.util.spec_from_file_location("mda_background_notices", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_MDA = _mda_copy()


def test_the_sender_and_final_states_match() -> None:
    assert _MDA.SENDER == background_tasks._BACKGROUND_TASK_SENDER["id"]
    assert background_tasks.TERMINAL_STATES == _MDA.TERMINAL_STATES


@pytest.mark.parametrize(
    ("status", "exit_code"),
    [("completed", 0), ("failed", 2), ("failed", -9), ("timed_out", None), ("lost", None)],
)
def test_each_notice_the_backend_writes_is_read_as_written(
    status: str, exit_code: int | None
) -> None:
    task_id = "cmd-d46bc781-44c1-4605-870b-ac37f31a55ae"
    body = background_tasks._notification(
        {
            "task_id": task_id,
            "status": status,
            "exit_code": exit_code,
            "duration_seconds": 8.03,
            "output_path": f"/tmp/open-swe-background-tasks/{task_id}/output.log",
        }
    )

    notice = _MDA.BackgroundNotice.parse(body)

    assert notice == _MDA.BackgroundNotice(task_id, status, exit_code)
