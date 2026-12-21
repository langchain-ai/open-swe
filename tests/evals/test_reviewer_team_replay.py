import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx2
import pytest
from langsmith import traceable, tracing_context
from langsmith.schemas import Example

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
    repo = Mock(
        compare=AsyncMock(
            side_effect=[
                SimpleNamespace(files=[patch]),
                SimpleNamespace(files=[{**patch, "patch": "+later"}]),
                SimpleNamespace(files=[patch]),
                SimpleNamespace(files=[patch]),
            ]
        )
    )
    github = Mock()
    github.repo.side_effect = ["definition-repo", repo, repo, repo, repo]
    read = AsyncMock(return_value=TeamAgentRegistry(sha, (agent,)))
    monkeypatch.setattr(TeamAgentRegistry, "_read", read)
    replay = await team_replay.TeamReplay.load(github, "security", "org/definitions", sha, 1)
    read.assert_awaited_once_with("definition-repo", sha)
    normalize = AsyncMock(side_effect=[[], [{"body": "Different snapshot."}]])
    monkeypatch.setattr(team_replay, "_normalize", normalize)

    def gateway(request):
        body = json.loads(request.content)
        assert request.url.path == "/anthropic/v1/messages"
        assert body["model"] == "claude-sonnet-4-6"
        assert body["max_tokens"] == 2048
        assert "Keep Security instructions simple." in body["system"]
        assert "tools" not in body and "expected only" not in str(body)
        diff = json.loads(body["messages"][0]["content"])[0]["patch"]
        assert diff in {"+new", "+later"}
        if reject:
            return httpx2.Response(429, text="private gateway response")
        if exhausted:
            return httpx2.Response(
                200,
                json={
                    "model": "claude-sonnet-4-6",
                    "stop_reason": "max_tokens",
                    "content": [{"type": "text", "text": "private output"}],
                },
            )
        return httpx2.Response(
            200,
            json={
                "model": "claude-sonnet-4-6",
                "stop_reason": "end_turn",
                "content": [
                    {
                        "type": "text",
                        "text": "No findings." if diff == "+new" else "Different snapshot.",
                    }
                ],
            },
        )

    inputs = {"repo": "org/benchmark", "base_sha": base, "head_sha": head, "pr_url": "same"}
    dataset_id = uuid4()
    first = Example(id=uuid4(), dataset_id=dataset_id, inputs=inputs)
    later = Example(id=uuid4(), dataset_id=dataset_id, inputs={**inputs, "head_sha": "d" * 40})
    missing = Example(id=uuid4(), dataset_id=dataset_id, inputs={**inputs, "base_sha": "main"})
    limited = Example(id=uuid4(), dataset_id=dataset_id, inputs=inputs)
    capped = Example(id=uuid4(), dataset_id=dataset_id, inputs=inputs)
    reject = exhausted = False
    monkeypatch.setenv("LANGSMITH_GATEWAY_API_KEY", "test-key")
    async_client = httpx2.AsyncClient
    with monkeypatch.context() as patch_client:
        patch_client.setattr(
            team_replay.httpx2,
            "AsyncClient",
            lambda **kwargs: async_client(
                **{**kwargs, "base_url": "https://gateway.test"},
                transport=httpx2.MockTransport(gateway),
            ),
        )
        await replay.run([first, later, missing])
        reject = True
        await replay.run([limited])
        reject, exhausted = False, True
        await replay.run([capped])
    github.repo.assert_called_with("org", "benchmark")
    assert [call.args for call in repo.compare.await_args_list] == [
        (base, head),
        (base, "d" * 40),
        (base, head),
        (base, head),
    ]
    assert replay.metadata["definition_sha"] == sha
    assert replay.errors[capped.id].describe() == (
        "stage=reviewer_dispatch error_type=IncompleteTeamReview reason=output_token_limit"
    )
    scored = traceable(replay.replay)
    with tracing_context(enabled="local"):
        assert (await scored(first.inputs, langsmith_extra={"reference_example_id": first.id}))[
            "comments"
        ] == []
        assert (await scored(later.inputs, langsmith_extra={"reference_example_id": later.id}))[
            "comments"
        ] == [{"body": "Different snapshot."}]
        with pytest.raises(
            RuntimeError, match="stage=github_comparison .*reason=invalid_pinned_shas"
        ):
            await scored(missing.inputs, langsmith_extra={"reference_example_id": missing.id})
        with pytest.raises(RuntimeError) as failed:
            await scored(limited.inputs, langsmith_extra={"reference_example_id": limited.id})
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


@pytest.mark.parametrize(
    ("files", "reason"),
    [
        ([{"filename": "private.py", "patch": "+secret"}] * 300, "comparison_file_limit"),
        (
            [{"filename": "private.py", "status": "renamed", "patch": "+secret"}],
            "invalid_changed_file",
        ),
        ([{"filename": "private.py"}], "no_eligible_patches"),
        ([{"filename": "private.py", "patch": "secret" * 20_000}], "patch_budget_exceeded"),
    ],
)
async def test_replay_comparison_failure_reports_only_reason(files, reason):
    agent = TeamAgent(
        name="security",
        config=TeamAgentConfig(
            owners=["@org/security"],
            paths=["pilot/*"],
            mode="shadow",
            model="anthropic:claude-sonnet-4-6",
        ),
        instructions=(),
    )
    github = Mock()
    github.repo.return_value.compare = AsyncMock(return_value=SimpleNamespace(files=files))
    replay = team_replay.TeamReplay(github, agent, "c" * 40, 1)
    example = Example(
        id=uuid4(),
        dataset_id=uuid4(),
        inputs={"repo": "org/private", "base_sha": "a" * 40, "head_sha": "b" * 40},
    )
    async with httpx2.AsyncClient() as client:
        await replay._trial(client, example)
    assert not replay.outputs
    assert replay.errors[example.id].describe() == (
        f"stage=github_comparison error_type=ReplayComparisonError reason={reason}"
    )
