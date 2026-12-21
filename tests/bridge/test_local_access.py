"""What a local tool answers when the desktop's owner turns its action down."""

import pytest

from openswe.bridge.local_access import LocalAccessRun
from openswe.bridge.protocol import JsonObject, LocalActionParams, LocalActionRefused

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


async def test_a_desktop_without_paging_never_passes_its_first_page_off_as_a_later_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def perform(_run: LocalAccessRun, _params: LocalActionParams) -> JsonObject:
        return {"path": "/plan.md", "content": "the start"}

    monkeypatch.setattr(LocalAccessRun, "perform", perform)

    assert (await RUN.read_file("/plan.md", 0))["content"] == "the start"
    with pytest.raises(ValueError, match="update it"):
        await RUN.read_file("/plan.md", 65536)
