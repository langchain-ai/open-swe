import asyncio
from types import SimpleNamespace

import pytest
from deepagents.backends.protocol import ExecuteResponse

from openswe.sandboxes.providers import langsmith
from openswe.sandboxes.providers.langsmith import TimeoutLangSmithSandbox


class _StalledFileApi:
    async def ls(self, path: str, *, limit: int) -> None:
        await asyncio.sleep(60)


async def test_a_stalled_file_api_listing_is_answered_by_the_listing_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(langsmith, "_FILE_API_LS_TIMEOUT_SECONDS", 0.01)
    sb = TimeoutLangSmithSandbox.__new__(TimeoutLangSmithSandbox)
    object.__setattr__(sb, "_sandbox", SimpleNamespace(name="sandbox-test"))
    object.__setattr__(sb, "_async_sandbox", _StalledFileApi())
    object.__setattr__(sb, "_async_client", None)

    async def aexecute(command: str, *, timeout: int | None = None) -> ExecuteResponse:
        return ExecuteResponse(output='{"path": "/w/skills/review", "is_dir": true}\n', exit_code=0)

    monkeypatch.setattr(sb, "aexecute", aexecute)

    async with asyncio.timeout(5):
        result = await sb.als("/w/skills")

    assert [entry["path"] for entry in result.entries or []] == ["/w/skills/review"]
