from unittest.mock import AsyncMock

import httpx2
import pytest
from runtime_api.team_review import TeamFinding, TeamResult, TeamReviewPublication

from openswe.github.http import Comparison, GitHubClient, RepoClient
from openswe.github.pull_request_status import PullRequestClient
from openswe.review.publish import render_review_body
from openswe.review.team_agents import TeamAgent, TeamAgentConfig, TeamAgentRegistry
from openswe.review.team_publication import TeamPublication

_HEAD = "a" * 40
_BASE = "b" * 40
_DEFINITIONS = "c" * 40
_PATH = "pilot/example.md"


@pytest.mark.asyncio
async def test_team_findings_retry_separately_and_update_only_matching_summary(monkeypatch):
    config = TeamAgentConfig(
        owners=["@org/security"],
        paths=["pilot/*"],
        mode="shadow",
        model="anthropic:claude-sonnet-4-6",
    )
    monkeypatch.setattr(
        TeamAgentRegistry,
        "from_default_branch",
        AsyncMock(
            return_value=TeamAgentRegistry(_DEFINITIONS, (TeamAgent("security", config, ()),))
        ),
    )
    request = TeamReviewPublication(
        run_id="review-run",
        definition_sha=_DEFINITIONS,
        head_sha=_HEAD,
        primary_review_id=42,
        results=[
            TeamResult(
                name="security",
                status="completed",
                findings=[
                    TeamFinding(path=_PATH, line=2, category="authorization"),
                    TeamFinding(path=_PATH, line=3, category="authentication"),
                ],
            )
        ],
    )
    job = TeamPublication(
        owner="org", repo="repo", number=1, thread_id="thread", base_sha=_BASE, result=request
    )
    repo = AsyncMock(spec=RepoClient)
    repo.full_name = "org/repo"
    repo.compare.return_value = Comparison(
        _BASE, [{"filename": _PATH, "patch": "@@ -1,2 +1,3 @@\n one\n+two\n three"}]
    )
    pull = AsyncMock(spec=PullRequestClient)
    pull.repo = repo
    pull.pull.return_value = {
        "state": "open",
        "head": {"sha": _HEAD, "repo": {"full_name": "org/repo"}},
        "base": {"repo": {"full_name": "org/repo", "private": True}},
    }
    bot = {"login": "robin-agent[bot]"}
    body = f"Primary verdict\n\n- **Robin · Active** — No issues reported.\n\n{job.marker('thread', 'review-run')}"
    pull.review.return_value = {"user": bot, "commit_id": _HEAD, "body": body}
    comments = []
    pull.review_publications.side_effect = lambda **_: list(comments)

    async def post(comment):
        comments.append({"user": bot, **comment})
        raise RuntimeError("response lost after GitHub accepted the comment")

    pull.add_review_comment.side_effect = post
    with pytest.raises(RuntimeError, match="response lost"):
        await job.publish(pull)
    assert len(comments) == 1
    assert (
        comments[0]["commit_id"],
        comments[0]["path"],
        comments[0]["side"],
        comments[0]["line"],
    ) == (_HEAD, _PATH, "RIGHT", 2)
    pull.comment.assert_not_awaited()
    assert "Security · Shadow — Authorization" in comments[0]["body"]
    pull.edit_review.assert_not_awaited()

    await job.publish(pull)
    assert len(comments) == 1
    review_id, updated_body = pull.edit_review.await_args.args
    assert review_id == 42
    assert updated_body.startswith("Primary verdict")
    assert (
        "Security · Shadow** — Some findings reported separately; others could not be posted."
        in updated_body
    )
    assert "Authorization" not in updated_body and "Authentication" not in updated_body
    pull.create_review.assert_not_awaited()

    pull.review.return_value["body"] = updated_body
    await job.publish(pull)
    assert pull.edit_review.await_count == 1
    pull.pull.return_value["head"]["sha"] = "d" * 40
    await job.publish(pull)
    assert pull.edit_review.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["shadow", "inactive", "active"])
async def test_only_shadow_reviewers_that_ran_report_a_status(monkeypatch, mode):
    config = TeamAgentConfig(
        owners=["@org/security"],
        paths=["pilot/*"],
        mode=mode,
        model="anthropic:claude-sonnet-4-6",
    )
    monkeypatch.setattr(
        TeamAgentRegistry,
        "from_default_branch",
        AsyncMock(
            return_value=TeamAgentRegistry(
                _DEFINITIONS,
                (TeamAgent("security", config, ()), TeamAgent("never_ran", config, ())),
            )
        ),
    )
    job = TeamPublication(
        owner="org",
        repo="repo",
        number=1,
        thread_id="thread",
        base_sha=_BASE,
        result=TeamReviewPublication(
            run_id="run",
            definition_sha=_DEFINITIONS,
            head_sha=_HEAD,
            primary_review_id=42,
            results=[TeamResult(name="security", status="timed_out", findings=[])],
        ),
    )
    pull = AsyncMock(spec=PullRequestClient)
    pull.repo = AsyncMock(spec=RepoClient)
    pull.repo.full_name = "org/repo"
    pull.repo.compare.return_value = Comparison(
        _BASE, [{"filename": _PATH, "patch": "@@ -1 +1 @@\n-a\n+b"}]
    )
    pull.pull.return_value = {
        "state": "open",
        "head": {"sha": _HEAD, "repo": {"full_name": "org/repo"}},
        "base": {"repo": {"full_name": "org/repo", "private": True}},
    }
    primary_body = render_review_body(
        pr_number=1, surfaced_count=1, team_review_marker=job.marker("thread", "run")
    )
    assert "found 1 potential issue" in primary_body
    assert "Robin · Active" not in primary_body
    pull.review.return_value = {
        "user": {"login": "robin-agent[bot]"},
        "commit_id": _HEAD,
        "body": primary_body,
    }
    await job.publish(pull)
    pull.comment.assert_not_awaited()
    pull.add_review_comment.assert_not_awaited()
    pull.create_review.assert_not_awaited()
    if mode == "shadow":
        _, body = pull.edit_review.await_args.args
        assert (
            "- **Robin · Active** — 1 potential issue reported.\n"
            "- **Security · Shadow** — Review timed out."
        ) in body
        assert "Never" not in body
    else:
        pull.edit_review.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("more_pages", [False, True])
async def test_advisory_publications_follow_next_link_at_page_budget(more_pages):
    github = AsyncMock(spec=GitHubClient)
    github.request.side_effect = [
        httpx2.Response(
            200,
            json=[{"body": "existing comment"}] * 100,
            headers={"Link": '<https://api.github.com/next>; rel="next"'}
            if page < 3 or more_pages
            else {},
        )
        for page in range(1, 4)
    ]
    pull = PullRequestClient(RepoClient(github, "org", "repo"), 1)
    if more_pages:
        with pytest.raises(ValueError, match="pagination budget"):
            await pull.review_publications(findings=True)
    else:
        assert len(await pull.review_publications(findings=True)) == 300
    assert github.request.await_count == 3
    assert github.request.await_args.args == ("GET", "repos/org/repo/pulls/1/comments")
