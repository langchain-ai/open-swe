import asyncio
import json

import httpx2
import pytest
from rt.team_review import parse_findings
from runtime_api.team_review import TeamReviewAssignment, dispatch_team_review

_MODEL = "claude-sonnet-4-6"


async def test_tool_free_calls_overlap() -> None:
    dispatched = asyncio.Event()
    posted: list[str] = []

    async def gateway(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "POST" and request.url.path == "/anthropic/v1/messages"
        body = json.loads(request.content)
        assert body["model"] == _MODEL and body["max_tokens"] == 2048
        assert "tools" not in body
        posted.append(body["system"])
        if len(posted) == 2:
            dispatched.set()
        await dispatched.wait()
        return httpx2.Response(
            200, json={"model": "backup-model", "content": [{"type": "text", "text": "Finding"}]}
        )

    async with (
        httpx2.AsyncClient(
            base_url="https://gateway.test", transport=httpx2.MockTransport(gateway)
        ) as client,
        asyncio.timeout(2),
    ):
        first, second = await asyncio.gather(
            *(
                dispatch_team_review(
                    client,
                    TeamReviewAssignment(
                        name=name,
                        model="anthropic:claude-sonnet-4-6",
                        instructions=name,
                        changes="patch",
                    ),
                )
                for name in ("first", "second")
            )
        )
    assert (
        first
        == second
        == {
            "status": "completed",
            "returned_model": "backup-model",
            "findings": "Finding",
        }
    )
    assert sorted(posted) == ["first", "second"]


@pytest.mark.parametrize("text", ['{"findings":[]}', '```json\n{"findings":[]}\n```'])
def test_shadow_findings_accept_json_and_fenced_json(text: str) -> None:
    assert parse_findings(text).findings == []
