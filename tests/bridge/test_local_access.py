"""What a local tool answers when the desktop's owner turns its action down."""

import pytest

from openswe.bridge.local_access import LocalAccessRun
from openswe.bridge.protocol import JsonObject, LocalActionRefused

RUN = LocalAccessRun(thread_id="thread-1", thread_title=None, bridge_id="bridge-1")


@pytest.fixture(autouse=True)
def _current_run(monkeypatch: pytest.MonkeyPatch) -> None:
    async def current() -> LocalAccessRun:
        return RUN

    monkeypatch.setattr(LocalAccessRun, "current", current)


async def test_a_refusal_is_answered_instead_of_raised() -> None:
    async def refused(_run: LocalAccessRun) -> JsonObject:
        raise LocalActionRefused("Local action denied")

    assert await LocalAccessRun.answer(refused) == {"ok": False, "error": "Local action denied"}


async def test_a_failed_action_still_raises() -> None:
    async def failed(_run: LocalAccessRun) -> JsonObject:
        raise RuntimeError("ENOENT: no such file or directory")

    with pytest.raises(RuntimeError, match="ENOENT"):
        await LocalAccessRun.answer(failed)
