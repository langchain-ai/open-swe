import asyncio
import json

import httpx2
from rt.team_review import TeamReview
from runtime_api.team_review import TeamReviewAssignment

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
                TeamReview.dispatch(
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
