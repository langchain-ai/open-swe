import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest

from evals.reviewer import team_replay
from openswe.review.team_agents import TeamAgent, TeamAgentConfig, TeamAgentRegistry
from openswe.review.team_review import TeamReviewPlanner


async def test_team_replay_uses_live_prompt_and_pinned_comparison(monkeypatch):
    base, head, sha = "a" * 40, "b" * 40, "c" * 40
    agent = TeamAgent(
        name="security",
        config=TeamAgentConfig(
            owners=["@langchain-ai/security"],
            paths=["pilot/*"],
            exclude=["ignored/*"],
            mode="shadow",
            model="anthropic:claude-sonnet-4-6",
        ),
        instructions=(("INSTRUCTIONS.md", "Keep Security instructions simple."),),
    )
    patch = {"filename": "src/service.py", "patch": "+new"}
    assert TeamReviewPlanner.assignment(agent, [patch]) is None
    assert (
        TeamReviewPlanner.assignment(agent, [{**patch, "filename": "ignored/x"}], replay=True)
        is None
    )
    repo = Mock(compare=AsyncMock(return_value=SimpleNamespace(files=[patch])))
    github = Mock()
    github.repo.side_effect = ["definition-repo", repo, repo]
    read = AsyncMock(return_value=TeamAgentRegistry(sha, (agent,)))
    monkeypatch.setattr(TeamAgentRegistry, "_read", read)
    replay = await team_replay.TeamReplay.load(github, "security", "org/definitions", sha, 1)
    read.assert_awaited_once_with("definition-repo", sha)
    normalize = AsyncMock(return_value=[])
    monkeypatch.setattr(team_replay, "_normalize", normalize)

    def gateway(request):
        body = json.loads(request.content)
        assert request.url.path == "/anthropic/v1/messages"
        assert body["model"] == "claude-sonnet-4-6"
        assert body["max_tokens"] == 2048
        assert "Keep Security instructions simple." in body["system"]
        assert "tools" not in body and "expected only" not in str(body)
        assert json.loads(body["messages"][0]["content"])[0]["patch"] == "+new"
        if reject:
            return httpx2.Response(429, text="private gateway response")
        return httpx2.Response(
            200,
            json={
                "model": "claude-sonnet-4-6",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "No findings."}],
            },
        )

    inputs = {"repo": "org/benchmark", "base_sha": base, "head_sha": head, "pr_url": "good"}
    reject = False
    async with httpx2.AsyncClient(
        base_url="https://gateway.test", transport=httpx2.MockTransport(gateway)
    ) as client:
        await replay._trial(client, inputs)
        await replay._trial(client, {**inputs, "pr_url": "bad", "base_sha": "main"})
        reject = True
        await replay._trial(client, {**inputs, "pr_url": "limited"})
    github.repo.assert_called_with("org", "benchmark")
    repo.compare.assert_awaited_with(base, head)
    normalize.assert_awaited_once_with("No findings.")
    assert (await replay.replay(inputs))["comments"] == []
    assert replay.metadata["definition_sha"] == sha
    with pytest.raises(RuntimeError, match="stage=github_comparison"):
        await replay.replay({"pr_url": "bad"})
    with pytest.raises(RuntimeError) as failed:
        await replay.replay({"pr_url": "limited"})
    assert str(failed.value) == (
        "Team replay failed (stage=reviewer_dispatch error_type=HTTPStatusError http_status=429)"
    )


@pytest.mark.parametrize("status", ["no_findings", "unparseable", "findings"])
async def test_normalizer_only_accepts_explicit_no_findings(status, monkeypatch):
    response = team_replay._Findings(status=status, findings=[])
    model = Mock()
    model.with_structured_output.return_value.ainvoke = AsyncMock(return_value=response)
    monkeypatch.setattr(team_replay, "make_model", lambda *args, **kwargs: model)
    if status == "no_findings":
        assert await team_replay._normalize("No findings.") == []
    else:
        with pytest.raises(ValueError, match="could not be normalized"):
            await team_replay._normalize("raw review")
