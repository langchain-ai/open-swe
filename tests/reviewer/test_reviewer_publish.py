"""Unit tests for the publish_review rendering and orchestration helpers."""

from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

import httpx2
import pytest

from openswe.dashboard.settings import Settings
from openswe.github.http import GitHubClient, RepoClient
from openswe.plugins.manifest import ReviewStep
from openswe.review.approval_withdrawal import ApprovalWithdrawal
from openswe.review.assessment_feedback import PublishedAssessment
from openswe.review.findings import Finding, new_finding
from openswe.review.publish import (
    ReviewAssessment,
    post_pull_request_review,
    render_inline_comment_body,
)
from openswe.review_apps.apps import ReviewApp, ReviewAppResult


def _assessment(head_sha: str = "a" * 40) -> ReviewAssessment:
    return ReviewAssessment(
        head_sha=head_sha,
        risk_score=1,
        decision="would_approve",
        explanation="Documentation only; satisfies the repository approval instructions.",
    )


async def test_stale_assessment_does_not_publish_or_advance_reviewed_commit() -> None:
    from openswe.tools.publish_review import _publish_review_async

    with (
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
        patch(
            "openswe.tools.publish_review.resolve_review_head_sha", AsyncMock(return_value="b" * 40)
        ),
        patch("openswe.tools.publish_review.post_pull_request_review", AsyncMock()) as post,
        patch("openswe.tools.publish_review.set_reviewer_thread_metadata", AsyncMock()) as metadata,
    ):
        result = await _publish_review_async(
            owner="o",
            repo="r",
            pr_number=7,
            head_sha="a" * 40,
            token="t",
            is_re_review=False,
            assessment=_assessment(),
            state={"review_approval_policy": "Docs only"},
        )
    assert result["success"] is False
    assert "commit" in result["error"]
    post.assert_not_awaited()
    metadata.assert_not_awaited()


async def test_invalid_open_swe_config_requests_changes_instead_of_assessing() -> None:
    from openswe.tools.publish_review import _publish_review_async

    post_review = AsyncMock(return_value={"id": 99})
    with (
        patch("openswe.run_config.get_config", return_value={"configurable": {"thread_id": "tid"}}),
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
        patch("openswe.tools.publish_review.list_findings_async", AsyncMock(return_value=[])),
        patch("openswe.tools.publish_review.post_pull_request_review", post_review),
        patch("openswe.tools.publish_review.fetch_review_comments", AsyncMock(return_value=[])),
        patch(
            "openswe.tools.publish_review._resolve_threads_for_resolved_findings",
            AsyncMock(return_value=0),
        ),
        patch("openswe.tools.publish_review._store_thread_ids_on_findings", AsyncMock()),
        patch("openswe.tools.publish_review.set_reviewer_thread_metadata", AsyncMock()),
        patch("openswe.tools.publish_review._maybe_post_slack_completion_reply", AsyncMock()),
    ):
        result = await _publish_review_async(
            owner="o",
            repo="r",
            pr_number=7,
            head_sha="a" * 40,
            token="t",
            is_re_review=True,
            assessment=_assessment(),
            state={
                "review_approval_policy": "Docs only",
                "review_config_errors": ["`.open-swe/settings.json` is not valid JSON"],
            },
        )

    assert result["success"] is True
    post_review.assert_awaited_once()
    kwargs = post_review.await_args.kwargs
    assert kwargs["event"] == "REQUEST_CHANGES"
    assert "`.open-swe/settings.json` is not valid JSON" in kwargs["body"]
    assert "Risk:" not in kwargs["body"]


def _f(**overrides: Any) -> Finding:
    construct_keys = {
        "severity",
        "confidence",
        "category",
        "file",
        "start_line",
        "end_line",
        "description",
        "sha",
        "title",
        "side",
        "suggestion",
        "diff_hunk",
        "finding_id",
        "in_diff",
    }
    kwargs: dict[str, Any] = {
        "severity": "high",
        "confidence": "high",
        "category": "correctness",
        "file": "src/foo.py",
        "start_line": 10,
        "end_line": 10,
        "description": "boom",
        "sha": "abc",
    }
    rest: dict[str, Any] = {}
    for key, value in overrides.items():
        if key == "id":
            kwargs["finding_id"] = value
        elif key in construct_keys:
            kwargs[key] = value
        else:
            rest[key] = value
    finding = new_finding(**kwargs)
    if rest:
        finding.update(rest)  # type: ignore[typeddict-item]
    return finding


@pytest.fixture(autouse=True)
def _isolate_publish_review_pr_state() -> Iterator[None]:
    with (
        patch(
            "openswe.tools.publish_review.get_settings",
            AsyncMock(return_value=Settings({})),
        ),
        patch("openswe.tools.publish_review.PullRequest.link_review", AsyncMock()),
        patch("openswe.tools.publish_review.fetch_pr_review_threads", AsyncMock(return_value=[])),
        patch("openswe.tools.publish_review.replace_findings", AsyncMock()),
        patch("openswe.tools.publish_review.open_swe_review_exists", AsyncMock(return_value=False)),
        patch("openswe.tools.publish_review.clear_review_started_comment", AsyncMock()),
        patch.object(ApprovalWithdrawal, "attempt", autospec=True, return_value="a" * 40),
        patch.object(ApprovalWithdrawal, "queue", autospec=True),
        patch("openswe.review.approval_withdrawal.queue.cancel", AsyncMock()),
        patch("openswe.tools.publish_review._withdraw_open_swe_change_requests", AsyncMock()),
        patch("openswe.tools.publish_review.fetch_pr_diff", AsyncMock(return_value=None)),
        patch(
            "openswe.github.pull_request_status.PullRequestClient.head_sha",
            AsyncMock(return_value=""),
        ),
        patch.object(RepoClient, "blob_oids", AsyncMock(return_value={})),
        patch(
            "openswe.tools.publish_review.resolve_review_head_sha",
            AsyncMock(
                side_effect=lambda thread_id, configurable: configurable.get("head_sha") or ""
            ),
        ),
    ):
        yield


def _eval_config(**configurable: object) -> dict[str, object]:
    return {
        "configurable": {
            "thread_id": "tid",
            "repo": {"owner": "o", "name": "r"},
            "pr_number": 7,
            "head_sha": "sha",
            "reviewer_eval": True,
            **configurable,
        },
        "metadata": {},
    }


@pytest.mark.parametrize(
    ("ranking", "missing", "unknown", "duplicates"),
    [
        (["f_one"], ["f_two"], [], []),
        (["f_one", "f_two", "f_nope"], [], ["f_nope"], []),
        (["f_one", "f_two", "f_one"], [], [], ["f_one"]),
    ],
)
async def test_publish_review_rejects_a_ranking_that_is_not_a_total_order(
    ranking: list[str], missing: list[str], unknown: list[str], duplicates: list[str]
) -> None:
    from openswe.tools.publish_review import publish_review

    findings = [
        _f(id="f_one", severity="high", file="a.py", start_line=1, end_line=1),
        _f(id="f_two", severity="low", file="b.py", start_line=2, end_line=2),
    ]
    with (
        patch("openswe.tools.publish_review.get_config", return_value=_eval_config()),
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
        patch("openswe.tools.publish_review.list_findings_async", AsyncMock(return_value=findings)),
        patch("openswe.tools.publish_review.mutate_findings", AsyncMock()) as mutate,
        patch("openswe.tools.publish_review.set_reviewer_thread_metadata", AsyncMock()) as set_meta,
    ):
        result = await publish_review(ranking=ranking)

    assert result["success"] is False
    assert result["expected_finding_ids"] == ["f_one", "f_two"]
    assert (result["missing"], result["unknown"], result["duplicates"]) == (
        missing,
        unknown,
        duplicates,
    )
    mutate.assert_not_awaited()
    set_meta.assert_not_awaited()


async def test_a_run_for_a_deployed_preview_ranks_only_the_findings_it_added() -> None:
    from openswe.tools.publish_review import publish_review

    head = "b" * 40
    # The code review recorded one at this head and left it unpublished.
    findings = [
        _f(id="f_review", sha=head, file="a.py", start_line=1, end_line=1),
        _f(id="f_visual", sha=head, file="b.py", start_line=2, end_line=2),
    ]
    with (
        patch(
            "openswe.tools.publish_review.get_config",
            return_value=_eval_config(reviewer_event="preview_ready", head_sha=head),
        ),
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
        patch("openswe.tools.publish_review.list_findings_async", AsyncMock(return_value=findings)),
    ):
        result = await publish_review(
            ranking=[], state={"review_earlier_finding_ids": ["f_review"]}
        )

    assert result["expected_finding_ids"] == ["f_visual"]


@pytest.mark.parametrize(
    "capture",
    [
        "findings",
        "complete",
        "lost-response",
        "published",
        "paged-published",
        "missing",
        "stale",
        "unknown",
        "unknown-with-findings",
    ],
)
async def test_a_run_for_a_deployed_preview_comments_its_findings_and_changes_nothing_else(
    monkeypatch: pytest.MonkeyPatch, capture: str
) -> None:
    from openswe.tools.publish_review import _publish_review_async

    head = "a" * 40
    findings = [
        _f(id="f_review", sha=head, file="a.py", start_line=1, end_line=1),
        _f(id="f_visual", sha=head, file="b.py", start_line=2, end_line=2),
    ]
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://robin.example")
    app = ReviewApp(
        uuid4(),
        uuid4(),
        "design-qa",
        "Design QA",
        ReviewStep(instructions="Capture.", path="/{repository}/{number}"),
    )
    saved = ReviewAppResult(
        app, "o/r", 7, head if capture != "stale" else "b" * 40, "captures", "pulls/7/capture"
    )
    reviews = AsyncMock(return_value=[{"body": saved.render()}] if capture == "published" else [])
    if capture in ("unknown", "unknown-with-findings"):
        reviews.return_value = [{"body": "Other review"}] * 100
    if capture == "paged-published":
        reviews.side_effect = [[{"body": "Older review"}] * 100, [{"body": saved.render()}]]
    repository = RepoClient(Mock(), "o", "r")
    monkeypatch.setattr(RepoClient, "get", reviews)
    monkeypatch.setattr(
        "openswe.github.pull_request_status.PullRequestClient.pull",
        AsyncMock(return_value={"state": "open", "head": {"sha": head}}),
    )
    github = MagicMock()
    github.__aenter__.return_value = Mock(spec=GitHubClient)
    github.__aenter__.return_value.repo.return_value = repository
    monkeypatch.setattr(GitHubClient, "connect", Mock(return_value=github))
    if capture not in ("findings", "unknown-with-findings"):
        findings = findings[:1]
    post_review = AsyncMock(
        return_value={"_error": "Timeout after sending review"}
        if capture == "lost-response"
        else {"id": 99}
    )
    with (
        patch("openswe.run_config.get_config", return_value={"configurable": {"thread_id": "tid"}}),
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
        patch("openswe.tools.publish_review.list_findings_async", AsyncMock(return_value=findings)),
        patch("openswe.tools.publish_review.post_pull_request_review", post_review),
        patch("openswe.tools.publish_review.fetch_review_comments", AsyncMock(return_value=[])),
        patch("openswe.tools.publish_review._record_review_publication", AsyncMock()),
        patch(
            "openswe.tools.publish_review._resolve_threads_for_resolved_findings",
            AsyncMock(return_value=0),
        ),
        patch("openswe.tools.publish_review._store_thread_ids_on_findings", AsyncMock()),
        patch("openswe.tools.publish_review.set_reviewer_thread_metadata", AsyncMock()) as recorded,
        patch.object(ApprovalWithdrawal, "attempt", AsyncMock()) as withdrawn,
        patch(
            "openswe.tools.publish_review.PullRequestApproval.record_auto_approval", AsyncMock()
        ) as approval,
        patch("openswe.tools.publish_review.settle_review_check_run", AsyncMock()) as settled,
        patch("openswe.tools.publish_review.PullRequest.link_review", AsyncMock()) as linked,
    ):
        result = await _publish_review_async(
            owner="o",
            repo="r",
            pr_number=7,
            head_sha=head,
            token="t",
            is_re_review=True,
            assessment=_assessment(head),
            apps_only=True,
            app_results=(saved,) if capture not in ("findings", "missing") else (),
            state={
                "review_approval_policy": "Docs only",
                # The code review's to act on, not the preview run's.
                "review_config_errors": ["`.open-swe/settings.json` is not valid JSON"],
                "review_earlier_finding_ids": ["f_review"],
            },
        )

    for untouched in (withdrawn, approval, settled, linked, recorded):
        untouched.assert_not_awaited()
    assert reviews.await_count <= 2
    if capture not in ("findings", "unknown-with-findings", "complete", "lost-response"):
        post_review.assert_not_awaited()
        assert result["success"] is True
        return
    if capture == "lost-response":
        assert result["success"] is False
    else:
        assert result["review_id"] == 99
    assert post_review.await_args is not None
    kwargs = post_review.await_args.kwargs
    assert kwargs["event"] == "COMMENT"
    assert [comment["path"] for comment in kwargs["inline_comments"]] == (
        ["b.py"] if capture in ("findings", "unknown-with-findings") else []
    )
    if capture in ("complete", "lost-response"):
        assert saved.url in kwargs["body"] and saved.marker in kwargs["body"]
        assert "reviewed this PR" not in kwargs["body"]
        reviews.return_value = [{"body": kwargs["body"]}]
        with (
            patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
            patch(
                "openswe.tools.publish_review.list_findings_async", AsyncMock(return_value=findings)
            ),
            patch("openswe.tools.publish_review.post_pull_request_review", post_review),
        ):
            retry = await _publish_review_async(
                owner="o",
                repo="r",
                pr_number=7,
                head_sha=head,
                token="t",
                is_re_review=True,
                apps_only=True,
                app_results=(saved,),
                state={"review_earlier_finding_ids": ["f_review"]},
            )
        assert retry["skipped_empty_re_review"] is True
        assert post_review.await_count == 1
    # The code review's verdict, approvals, check and recorded commit stay its own.
    for untouched in (withdrawn, approval, settled, linked, recorded):
        untouched.assert_not_awaited()


@pytest.mark.parametrize("failure", ["discovery", "results"])
async def test_app_result_loading_failure_does_not_block_code_review(failure: str) -> None:
    from openswe.tools.publish_review import publish_review

    apps = Mock()
    apps.results = AsyncMock(side_effect=RuntimeError("App store unavailable"))
    with (
        patch(
            "openswe.tools.publish_review.get_config",
            return_value=_eval_config(reviewer_eval=False, run_id=str(uuid4())),
        ),
        patch("openswe.tools.publish_review._record_ranking", AsyncMock(return_value=None)),
        patch(
            "openswe.tools.publish_review.resolve_thread_github_token", AsyncMock(return_value="t")
        ),
        patch(
            "openswe.tools.publish_review.ReviewApps.of",
            AsyncMock(
                return_value=apps,
                side_effect=RuntimeError("App discovery unavailable")
                if failure == "discovery"
                else None,
            ),
        ),
        patch("openswe.tools.publish_review.ReviewEvents.from_config", return_value=None),
        patch(
            "openswe.tools.publish_review._publish_review_async",
            AsyncMock(return_value={"success": True}),
        ) as published,
    ):
        result = await publish_review(ranking=[])

    assert result["success"] is True
    assert published.await_args.kwargs["app_results"] == ()


async def test_eval_run_publishes_the_findings_it_recorded_without_postgres() -> None:
    from openswe.review.findings import (
        REVIEWER_EVAL_PUBLICATION_KEY,
        append_finding,
        start_run_scoped_findings,
    )
    from openswe.tools.publish_review import publish_review

    # Run-scoped findings outlive the test in this process; another thread id keeps them
    # out of the PostgreSQL findings tests that use "tid".
    start_run_scoped_findings("eval-tid")
    await append_finding(
        "eval-tid", _f(id="f_one", severity="high", file="a.py", start_line=1, end_line=1)
    )
    with (
        patch(
            "openswe.tools.publish_review.get_config",
            return_value=_eval_config(base_sha="base-commit"),
        ),
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="eval-tid"),
        patch("openswe.tools.publish_review.set_reviewer_thread_metadata", AsyncMock()) as set_meta,
    ):
        result = await publish_review(ranking=["f_one"])

    assert result["surfaced_count"] == 1
    assert set_meta.await_args.kwargs["last_reviewed_base_sha"] == "base-commit"
    publication = set_meta.await_args.kwargs["extra"][REVIEWER_EVAL_PUBLICATION_KEY]
    assert [finding["id"] for finding in publication["findings"]] == ["f_one"]


@pytest.mark.asyncio
async def test_post_pull_request_review_non_dict_body_surfaces_status_and_excerpt() -> None:
    """A non-dict GitHub response body must surface status code + body excerpt
    via ``_error`` rather than collapsing to a bare ``None`` (which the
    user-facing tool would render as the unhelpful ``Failed to POST PR review``)."""
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = ["unexpected", "list", "body"]
    response.text = '["unexpected", "list", "body"]'
    response.raise_for_status.return_value = None

    client_cm = AsyncMock()
    client_cm.__aenter__.return_value = client_cm
    client_cm.request = AsyncMock(return_value=response)

    with patch("openswe.github.http.httpx2.AsyncClient", return_value=client_cm):
        result = await post_pull_request_review(
            owner="o",
            repo="r",
            pr_number=1,
            head_sha="sha",
            body="b",
            inline_comments=[],
            token="t",
        )

    assert isinstance(result, dict)
    assert "_error" in result
    err = result["_error"]
    assert "HTTP 200" in err
    assert "non-dict" in err
    assert "unexpected" in err
    # The bare legacy string must not be the only signal anymore.
    assert err != "Failed to POST PR review"


@pytest.mark.asyncio
@pytest.mark.parametrize("app_history_unavailable", [False, True])
async def test_publish_review_skips_findings_already_published(
    app_history_unavailable: bool,
) -> None:
    """Re-runs must not re-post findings that already carry a review comment id."""
    from openswe.tools.publish_review import _publish_review_async

    findings = [
        _f(id="f_old", severity="high", file="a.py", github_review_comment_ids=[42]),
        _f(id="f_new", severity="high", file="b.py"),
    ]

    list_async = AsyncMock(return_value=findings)
    post_review = AsyncMock(return_value={"id": 999})
    fetch_comments = AsyncMock(return_value=[])
    set_metadata = AsyncMock()
    saved = ReviewAppResult(
        ReviewApp(uuid4(), uuid4(), "design-qa", "Design QA", ReviewStep(instructions="Capture.")),
        "o/r",
        7,
        "sha",
        "captures",
        "pulls/7/capture",
    )
    github = MagicMock()
    github.__aenter__.return_value = Mock(spec=GitHubClient)
    github.__aenter__.return_value.repo.return_value.pull_request.return_value.published_app_results = AsyncMock(
        side_effect=ValueError("PR review pagination budget exceeded")
    )

    with (
        patch.object(GitHubClient, "connect", return_value=github),
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
        patch("openswe.tools.publish_review.list_findings_async", list_async),
        patch("openswe.tools.publish_review.post_pull_request_review", post_review),
        patch("openswe.tools.publish_review.fetch_review_comments", fetch_comments),
        patch(
            "openswe.tools.publish_review._resolve_threads_for_resolved_findings",
            new_callable=AsyncMock,
            return_value=0,
        ),
        patch("openswe.tools.publish_review.set_reviewer_thread_metadata", set_metadata),
        patch(
            "openswe.tools.publish_review._maybe_post_slack_completion_reply",
            new_callable=AsyncMock,
        ),
    ):
        result = await _publish_review_async(
            owner="o",
            repo="r",
            pr_number=7,
            head_sha="sha",
            token="t",
            is_re_review=False,
            app_results=(saved,) if app_history_unavailable else (),
        )

    assert result["success"] is True
    assert any(
        call.kwargs.get("last_reviewed_sha") == "sha" for call in set_metadata.await_args_list
    )
    assert result["surfaced_count"] == 1
    assert post_review.await_args is not None
    posted = post_review.await_args.kwargs["inline_comments"]
    paths = {c["path"] for c in posted}
    assert paths == {"b.py"}


@pytest.mark.asyncio
@pytest.mark.parametrize("assessment_mode", [None, "dry_run", "approve"])
async def test_published_review_registry_failure_does_not_complete_or_invite_duplicate(
    assessment_mode: str | None,
) -> None:
    from openswe.tools.publish_review import _publish_review_async

    with (
        patch(
            "openswe.github.pull_request_status.PullRequestClient.files",
            AsyncMock(return_value=[{"filename": "docs/guide.md"}]),
        ),
        patch(
            "openswe.tools.publish_review.approval_mode_for",
            AsyncMock(return_value=assessment_mode),
        ),
        patch(
            "openswe.tools.publish_review.approval_allowed_for_diff", AsyncMock(return_value=True)
        ),
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
        patch("openswe.tools.publish_review.list_findings_async", AsyncMock(return_value=[])),
        patch(
            "openswe.tools.publish_review.open_swe_review_exists",
            AsyncMock(side_effect=[False, True]),
        ),
        patch(
            "openswe.tools.publish_review.post_pull_request_review",
            AsyncMock(return_value={"id": 999}),
        ) as post,
        patch(
            "openswe.tools.publish_review.PullRequest.link_review",
            AsyncMock(side_effect=[RuntimeError("Storage unavailable"), None]),
        ) as completion,
        patch(
            "openswe.tools.publish_review._resolve_threads_for_resolved_findings",
            AsyncMock(return_value=0),
        ),
        patch("openswe.tools.publish_review.set_reviewer_thread_metadata", AsyncMock()) as metadata,
        patch("openswe.tools.publish_review.settle_review_check_run", AsyncMock()) as settle,
        patch(
            "openswe.tools.publish_review._maybe_post_slack_completion_reply", AsyncMock()
        ) as notify,
        patch("openswe.tools.publish_review._record_reviewer_usage", AsyncMock()),
    ):

        async def publish() -> dict[str, object]:
            return await _publish_review_async(
                owner="o",
                repo="r",
                pr_number=7,
                head_sha="a" * 40,
                token="t",
                is_re_review=False,
                assessment=_assessment("a" * 40) if assessment_mode else None,
                state={"review_approval_policy": "Docs only"},
            )

        if assessment_mode:
            result = await publish()
            assert result["success"] is True
            assert result["review_id"] == 999
            assert result["completion_recorded"] is False
            assert "merge remains blocked" in str(result["warning"])
            post.assert_awaited_once()
            assert post.await_args is not None
            assert post.await_args.kwargs["event"] == (
                "APPROVE" if assessment_mode == "approve" else "COMMENT"
            )
        else:
            with pytest.raises(RuntimeError, match="Storage unavailable"):
                await publish()
        completion.assert_awaited_once_with(
            reviewer_thread_id="tid",
            github_review_id=999,
            head_sha="a" * 40,
            finding_count=0,
        )
        assert not any("last_reviewed_sha" in call.kwargs for call in metadata.await_args_list)
        settle.assert_not_awaited()
        notify.assert_not_awaited()

        if assessment_mode:
            return
        result = await publish()
        assert result["success"] is True
        assert result["skipped_empty_re_review"] is True
        post.assert_awaited_once()
        metadata.assert_awaited_once_with(
            "tid", last_reviewed_sha="a" * 40, last_reviewed_base_sha="", last_reviewed_run_id=None
        )
        settle.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("storage_fails", "skills_unavailable"), [(False, False), (True, False), (False, True)]
)
async def test_publish_review_skips_post_on_re_review_with_no_new_findings(
    storage_fails: bool,
    skills_unavailable: bool,
) -> None:
    """An empty re-review only posts if there is a skill-loading warning."""
    from openswe.tools.publish_review import _publish_review_async

    # All findings already carry a review comment id from the prior publish
    # (so none are "unpublished"), plus one previously-resolved finding whose
    # thread still needs to be resolved on GitHub.
    findings = [
        {
            "id": "f_old",
            "severity": "high",
            "category": "correctness",
            "file": "a.py",
            "start_line": 1,
            "end_line": 1,
            "side": "RIGHT",
            "description": "x",
            "suggestion": None,
            "status": "resolved",
            "first_seen_sha": "s",
            "last_confirmed_sha": "s",
            "github_review_comment_ids": [100],
        },
    ]
    list_async = AsyncMock(return_value=findings)
    post_review = AsyncMock(return_value={"id": 101})
    set_metadata = AsyncMock()
    resolve_threads = AsyncMock(return_value=1)
    completion = AsyncMock(
        side_effect=RuntimeError("Storage unavailable") if storage_fails else None
    )
    settle_check = AsyncMock()

    with (
        patch("openswe.tools.publish_review.PullRequest.link_review", completion),
        patch("openswe.tools.publish_review.PullRequestApproval.record_auto_approval", AsyncMock()),
        patch("openswe.tools.publish_review._record_reviewer_usage", AsyncMock()),
        patch("openswe.tools.publish_review.settle_review_check_run", settle_check),
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
        patch("openswe.tools.publish_review.list_findings_async", list_async),
        patch("openswe.tools.publish_review.post_pull_request_review", post_review),
        patch(
            "openswe.tools.publish_review._resolve_threads_for_resolved_findings",
            resolve_threads,
        ),
        patch("openswe.tools.publish_review.set_reviewer_thread_metadata", set_metadata),
        patch(
            "openswe.tools.publish_review._maybe_post_slack_completion_reply",
            new_callable=AsyncMock,
        ),
    ):

        async def publish() -> dict[str, object]:
            return await _publish_review_async(
                owner="o",
                repo="r",
                pr_number=7,
                head_sha="newsha",
                token="t",
                is_re_review=True,
                state={"review_skills_unavailable": skills_unavailable},
            )

        if storage_fails:
            with pytest.raises(RuntimeError, match="Storage unavailable"):
                await publish()
            set_metadata.assert_not_awaited()
            settle_check.assert_not_awaited()
            post_review.assert_not_awaited()
            return
        result = await publish()

    completion.assert_awaited_once_with(
        reviewer_thread_id="tid",
        head_sha="newsha",
        finding_count=0,
        **({"github_review_id": 101} if skills_unavailable else {}),
    )
    settle_check.assert_awaited_once()
    assert settle_check.await_args is not None
    assert settle_check.await_args.kwargs["conclusion"] == "success"
    if skills_unavailable:
        post_review.assert_awaited_once()
        assert post_review.await_args is not None
        assert "> [!WARNING]" in post_review.await_args.kwargs["body"]
    else:
        post_review.assert_not_called()
    resolve_threads.assert_awaited_once()
    set_metadata.assert_awaited_once()
    assert result["success"] is True
    assert result["review_id"] == (101 if skills_unavailable else None)
    assert result["surfaced_count"] == 0
    assert result["resolved_thread_count"] == 1
    assert result.get("skipped_empty_re_review", False) is not skills_unavailable


@pytest.mark.asyncio
async def test_publish_review_does_not_surface_out_of_diff_finding() -> None:
    """Out-of-diff findings are disabled: a finding anchored outside the diff is
    never surfaced on the PR. On a re-review with nothing else to post, it is
    treated as an empty re-review."""
    from openswe.tools.publish_review import _publish_review_async

    findings = [
        _f(
            id="f_ood",
            file="caller.py",
            in_diff=False,
            first_seen_sha="newsha",
        )
    ]
    post_review = AsyncMock(return_value={"id": 555})

    with (
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
        patch("openswe.tools.publish_review.list_findings_async", AsyncMock(return_value=findings)),
        patch(
            "openswe.tools.publish_review.PullRequestApproval.record_auto_approval", AsyncMock()
        ) as recorded,
        patch("openswe.tools.publish_review.post_pull_request_review", post_review),
        patch(
            "openswe.tools.publish_review._open_swe_already_reviewed",
            AsyncMock(return_value=True),
        ),
        patch(
            "openswe.tools.publish_review._resolve_threads_for_resolved_findings",
            AsyncMock(return_value=0),
        ),
        patch("openswe.tools.publish_review.set_reviewer_thread_metadata", AsyncMock()),
        patch("openswe.tools.publish_review.clear_review_started_comment", AsyncMock()),
        patch("openswe.tools.publish_review.settle_review_check_run", AsyncMock()),
        patch("openswe.tools.publish_review._maybe_post_slack_completion_reply", AsyncMock()),
        patch(
            "openswe.tools.publish_review._resolve_review_trace_url", AsyncMock(return_value=None)
        ),
    ):
        result = await _publish_review_async(
            owner="o",
            repo="r",
            pr_number=7,
            head_sha="newsha",
            token="t",
            is_re_review=True,
        )

    recorded.assert_awaited_once_with("o", "r", 7, "")
    post_review.assert_not_called()
    assert result["success"] is True
    assert result["review_id"] is None
    assert result["surfaced_count"] == 0
    assert "out_of_diff_count" not in result
    assert result["skipped_empty_re_review"] is True


@pytest.mark.asyncio
async def test_publish_review_dedup_keys_off_durable_last_reviewed_sha() -> None:
    """A non-empty ``last_reviewed_sha`` on thread metadata means this thread
    already published once. The empty-summary guard must trust that durable
    signal and suppress without ever hitting the reviews API."""
    from openswe.tools.publish_review import _publish_review_async

    review_exists = AsyncMock(return_value=False)
    post_review = AsyncMock()

    with (
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
        patch("openswe.tools.publish_review.list_findings_async", AsyncMock(return_value=[])),
        patch(
            "openswe.tools.publish_review.get_thread_metadata",
            AsyncMock(return_value={"last_reviewed_sha": "oldsha"}),
        ),
        patch("openswe.tools.publish_review.open_swe_review_exists", review_exists),
        patch("openswe.tools.publish_review.post_pull_request_review", post_review),
        patch(
            "openswe.tools.publish_review._resolve_threads_for_resolved_findings",
            new_callable=AsyncMock,
            return_value=0,
        ),
        patch("openswe.tools.publish_review.set_reviewer_thread_metadata", new_callable=AsyncMock),
    ):
        result = await _publish_review_async(
            owner="o",
            repo="r",
            pr_number=7,
            head_sha="newsha",
            token="t",
            is_re_review=False,
        )

    review_exists.assert_not_called()
    post_review.assert_not_called()
    assert result["skipped_empty_re_review"] is True


@pytest.mark.asyncio
async def test_re_review_backfills_and_resolves_duplicate_existing_threads() -> None:
    from openswe.tools.publish_review import _publish_review_async

    finding = _f(
        id="f_old",
        first_seen_sha="oldsha",
        status="resolved",
        resolution_note="The duplicate threads are fixed by the latest commit.",
    )
    findings = [finding]

    async def mutate(_thread_id: str, update: Callable[[list[Finding]], bool]) -> list[Finding]:
        update(findings)
        return findings

    threads = [
        {
            "id": "THREAD_1",
            "is_resolved": False,
            "is_outdated": False,
            "comments": [
                {
                    "id": 101,
                    "author": "open-swe[bot]",
                    "body": render_inline_comment_body(finding),
                    "created_at": "2026-05-27T10:00:00Z",
                }
            ],
        },
        {
            "id": "THREAD_2",
            "is_resolved": False,
            "is_outdated": False,
            "comments": [
                {
                    "id": 102,
                    "author": "open-swe[bot]",
                    "body": render_inline_comment_body(finding),
                    "created_at": "2026-05-27T10:01:00Z",
                }
            ],
        },
    ]
    resolve_thread = AsyncMock(return_value=True)
    reply_comment = AsyncMock(return_value={"id": 555})

    with (
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
        patch(
            "openswe.tools.publish_review.fetch_pr_review_threads", AsyncMock(return_value=threads)
        ),
        patch("openswe.tools.publish_review.list_findings_async", AsyncMock(return_value=findings)),
        patch("openswe.review.reconcile.mutate_findings", side_effect=mutate),
        patch("openswe.tools.publish_review.post_pull_request_review", AsyncMock()),
        patch("openswe.tools.publish_review.resolve_review_thread", resolve_thread),
        patch(
            "openswe.tools.publish_review.fetch_review_thread_id_for_comment",
            AsyncMock(return_value=None),
        ),
        patch("openswe.tools.publish_review.reply_to_review_comment", reply_comment),
        patch("openswe.tools.publish_review.set_reviewer_thread_metadata", new_callable=AsyncMock),
    ):
        result = await _publish_review_async(
            owner="o",
            repo="r",
            pr_number=7,
            head_sha="newsha",
            token="t",
            is_re_review=True,
        )

    assert result["success"] is True
    assert result["review_id"] is None
    assert result["resolved_thread_count"] == 2
    assert resolve_thread.await_count == 2
    assert reply_comment.await_count == 2
    assert (
        reply_comment.await_args_list[0].kwargs["body"]
        == "The duplicate threads are fixed by the latest commit."
    )
    assert findings[0]["github_review_comment_ids"] == [101, 102]
    assert findings[0]["github_review_thread_ids"] == ["THREAD_1", "THREAD_2"]
    assert findings[0]["github_resolved_thread_ids"] == ["THREAD_1", "THREAD_2"]
    assert findings[0]["github_posted_resolution_comment_ids"] == [101, 102]
    assert findings[0]["surface_state"] == "resolved"


@pytest.mark.asyncio
async def test_publish_review_backfills_from_threads_when_review_comments_are_empty() -> None:
    from openswe.tools.publish_review import _publish_review_async

    finding = _f(id="f_new", first_seen_sha="sha")
    findings = [finding]

    async def mutate(_thread_id: str, update: Callable[[list[Finding]], bool]) -> list[Finding]:
        update(findings)
        return findings

    thread = {
        "id": "THREAD_1",
        "is_resolved": False,
        "is_outdated": False,
        "comments": [
            {
                "id": 202,
                "author": "open-swe[bot]",
                "body": render_inline_comment_body(finding),
                "created_at": "2026-05-27T10:00:00Z",
            }
        ],
    }
    fetch_threads = AsyncMock(side_effect=[[], [thread]])

    with (
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
        patch("openswe.tools.publish_review.fetch_pr_review_threads", fetch_threads),
        patch("openswe.tools.publish_review.list_findings_async", AsyncMock(return_value=findings)),
        patch("openswe.review.reconcile.mutate_findings", side_effect=mutate),
        patch(
            "openswe.tools.publish_review.post_pull_request_review",
            AsyncMock(return_value={"id": 999}),
        ),
        patch("openswe.tools.publish_review.fetch_review_comments", AsyncMock(return_value=[])),
        patch(
            "openswe.tools.publish_review._resolve_threads_for_resolved_findings",
            new_callable=AsyncMock,
            return_value=0,
        ),
        patch("openswe.tools.publish_review.set_reviewer_thread_metadata", new_callable=AsyncMock),
        patch(
            "openswe.tools.publish_review._maybe_post_slack_completion_reply",
            new_callable=AsyncMock,
        ),
    ):
        result = await _publish_review_async(
            owner="o",
            repo="r",
            pr_number=7,
            head_sha="sha",
            token="t",
            is_re_review=False,
        )

    assert result["success"] is True
    assert result["review_id"] == 999
    assert fetch_threads.await_count == 2
    assert findings[0]["github_review_id"] == 999
    assert findings[0]["github_review_comment_ids"] == [202]
    assert findings[0]["github_review_thread_ids"] == ["THREAD_1"]


@pytest.mark.asyncio
async def test_re_review_posts_new_and_unchanged_carried_over_findings() -> None:
    from openswe.tools.publish_review import _publish_review_async

    posted = _f(id="f_posted", first_seen_sha="oldsha", file="posted.py", github_review_id=500)
    shifted = _f(id="f_shifted", first_seen_sha="oldsha", file="shifted.py")
    left_old = _f(id="f_left", first_seen_sha="oldsha", side="LEFT", file="carried.py")
    reconfirmed = _f(
        id="f_reconfirmed", first_seen_sha="oldsha", last_confirmed_sha="newsha", file="shifted.py"
    )
    carried = _f(id="f_carried", first_seen_sha="oldsha", file="carried.py")
    new = _f(id="f_new", first_seen_sha="newsha", file="new.py")
    findings = [posted, shifted, left_old, reconfirmed, carried, new]
    post_review = AsyncMock(return_value={"id": 888})
    fetch_comments = AsyncMock(
        return_value=[
            {
                "id": 301,
                "path": "shifted.py",
                "line": 10,
                "body": render_inline_comment_body(reconfirmed),
            },
            {
                "id": 302,
                "path": "carried.py",
                "line": 10,
                "body": render_inline_comment_body(carried),
            },
            {"id": 303, "path": "new.py", "line": 10, "body": render_inline_comment_body(new)},
        ]
    )
    oids = {
        ("oldsha", "carried.py"): "same-blob",
        ("newsha", "carried.py"): "same-blob",
        ("oldsha", "shifted.py"): "old-blob",
        ("newsha", "shifted.py"): "new-blob",
    }

    with (
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
        patch("openswe.tools.publish_review.list_findings_async", AsyncMock(return_value=findings)),
        patch("openswe.tools.publish_review.post_pull_request_review", post_review),
        patch("openswe.tools.publish_review.fetch_review_comments", fetch_comments),
        patch.object(RepoClient, "blob_oids", AsyncMock(return_value=oids)),
        patch(
            "openswe.tools.publish_review._resolve_threads_for_resolved_findings",
            new_callable=AsyncMock,
            return_value=0,
        ),
        patch("openswe.tools.publish_review.set_reviewer_thread_metadata", new_callable=AsyncMock),
    ):
        result = await _publish_review_async(
            owner="o",
            repo="r",
            pr_number=7,
            head_sha="newsha",
            token="t",
            is_re_review=True,
        )

    assert result["success"] is True
    assert result["surfaced_count"] == 3
    assert post_review.await_args is not None
    inline_comments = post_review.await_args.kwargs["inline_comments"]
    assert [comment["path"] for comment in inline_comments] == [
        "carried.py",
        "new.py",
        "shifted.py",
    ]
    assert shifted["github_review_id"] is None
    assert left_old["github_review_id"] is None
    assert reconfirmed["github_review_comment_ids"] == [301]
    assert carried["github_review_comment_ids"] == [302]
    assert new["github_review_comment_ids"] == [303]


@pytest.mark.asyncio
async def test_publish_review_matches_comment_ids_by_marker_not_path_line_body() -> None:
    """Two findings on the same path/line with identical rendered bodies must
    each get their OWN comment id, matched via the embedded marker. The old
    ``(path, line, body)`` fallback collided here and cached one comment id on
    both findings, breaking resolve-on-fix."""
    from openswe.tools.publish_review import _publish_review_async

    f1 = _f(id="f_one", file="dup.py", start_line=5, end_line=5, description="same text")
    f2 = _f(id="f_two", file="dup.py", start_line=5, end_line=5, description="same text")
    findings = [f1, f2]
    post_review = AsyncMock(return_value={"id": 700})
    # GitHub returns one comment per finding; the only thing that distinguishes
    # them is the marker embedded in each body.
    fetch_comments = AsyncMock(
        return_value=[
            {"id": 901, "path": "dup.py", "line": 5, "body": render_inline_comment_body(f1)},
            {"id": 902, "path": "dup.py", "line": 5, "body": render_inline_comment_body(f2)},
        ]
    )

    with (
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
        patch("openswe.tools.publish_review.list_findings_async", AsyncMock(return_value=findings)),
        patch("openswe.tools.publish_review.post_pull_request_review", post_review),
        patch("openswe.tools.publish_review.fetch_review_comments", fetch_comments),
        patch(
            "openswe.tools.publish_review._resolve_threads_for_resolved_findings",
            new_callable=AsyncMock,
            return_value=0,
        ),
        patch("openswe.tools.publish_review._store_thread_ids_on_findings", new_callable=AsyncMock),
        patch("openswe.tools.publish_review.set_reviewer_thread_metadata", new_callable=AsyncMock),
        patch("openswe.tools.publish_review._maybe_post_slack_completion_reply", AsyncMock()),
    ):
        result = await _publish_review_async(
            owner="o",
            repo="r",
            pr_number=7,
            head_sha="sha",
            token="t",
            is_re_review=False,
        )

    assert result["success"] is True
    by_id = {f["id"]: f for f in findings}
    assert by_id["f_one"]["github_review_comment_ids"] == [901]
    assert by_id["f_two"]["github_review_comment_ids"] == [902]


@pytest.mark.asyncio
async def test_publish_review_drops_unresolvable_findings_and_retries_once(
    registry_db: None,
) -> None:
    """When GitHub rejects the batch with an ``unresolved_anchor`` 422, the
    tool must filter the bad findings against the PR diff_line_set, re-POST
    with only the valid ones, return ``success=True``, and report the dropped
    finding ids via ``unresolvable_findings`` plus a corrective hint."""
    from openswe.tools.publish_review import _publish_review_async

    findings = [
        _f(id="f_good", severity="high", file="in_diff.py", start_line=10, end_line=10),
        _f(id="f_bad", severity="high", file="not_in_diff.py", start_line=99, end_line=99),
    ]
    # The PR diff only covers in_diff.py:10. f_bad anchors to a file/line not
    # in the diff, so it must be dropped on retry.
    diff_line_set = {"in_diff.py": {"RIGHT": {10}, "LEFT": set()}}

    first_response = {
        "_error": "HTTP 422: ...",
        "_error_kind": "unresolved_anchor",
        "_raw_errors": ["Path could not be resolved"],
        "_status": 422,
    }
    retry_response = {"id": 7777}
    post_review = AsyncMock(side_effect=[first_response, retry_response])
    fetch_comments = AsyncMock(return_value=[])
    set_metadata = AsyncMock()

    with (
        patch(
            "openswe.run_config.get_config",
            return_value={
                "configurable": {
                    "thread_id": "tid",
                    "diff_line_set": diff_line_set,
                },
            },
        ),
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
        patch(
            "openswe.tools.publish_review.list_findings_async",
            AsyncMock(return_value=findings),
        ),
        patch("openswe.tools.publish_review.post_pull_request_review", post_review),
        patch("openswe.tools.publish_review.fetch_review_comments", fetch_comments),
        patch(
            "openswe.tools.publish_review._resolve_threads_for_resolved_findings",
            new_callable=AsyncMock,
            return_value=0,
        ),
        patch(
            "openswe.tools.publish_review._store_thread_ids_on_findings",
            new_callable=AsyncMock,
        ),
        patch("openswe.tools.publish_review.set_reviewer_thread_metadata", set_metadata),
        patch(
            "openswe.tools.publish_review._maybe_post_slack_completion_reply",
            new_callable=AsyncMock,
        ),
    ):
        result = await _publish_review_async(
            owner="o",
            repo="r",
            pr_number=7,
            head_sha="a" * 40,
            token="t",
            is_re_review=False,
            assessment=_assessment(),
            state={"review_approval_policy": "Docs only"},
        )

    assert post_review.await_count == 2
    assert "Risk: 1/5" in post_review.await_args_list[0].kwargs["body"]
    assert "Risk:" not in post_review.await_args_list[1].kwargs["body"]
    # Retry must contain only the in-diff finding.
    retry_inline = post_review.await_args_list[1].kwargs["inline_comments"]
    assert {c["path"] for c in retry_inline} == {"in_diff.py"}
    assert result["success"] is True
    assert result["review_id"] == 7777
    assert await PublishedAssessment.get(7777) is None
    assert result["surfaced_count"] == 1
    assert result["unresolvable_findings"] == ["f_bad"]
    assert "update_finding" in result["hint"]


@pytest.mark.asyncio
async def test_publish_review_reports_unresolvable_when_retry_still_fails() -> None:
    """If even the filtered retry fails, the tool surfaces
    ``success=False`` plus the offending finding ids and a hint — it must
    NOT collapse into the opaque retry-with-same-args loop."""
    from openswe.tools.publish_review import _publish_review_async

    findings = [
        _f(id="f_good", severity="high", file="in_diff.py", start_line=10, end_line=10),
        _f(id="f_bad", severity="high", file="not_in_diff.py", start_line=99, end_line=99),
    ]
    diff_line_set = {"in_diff.py": {"RIGHT": {10}, "LEFT": set()}}

    first_response = {
        "_error": "HTTP 422: ...",
        "_error_kind": "unresolved_anchor",
        "_raw_errors": ["Path could not be resolved"],
        "_status": 422,
    }
    retry_response = {"_error": "HTTP 500: boom"}
    post_review = AsyncMock(side_effect=[first_response, retry_response])

    with (
        patch(
            "openswe.run_config.get_config",
            return_value={
                "configurable": {
                    "thread_id": "tid",
                    "diff_line_set": diff_line_set,
                },
            },
        ),
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
        patch(
            "openswe.tools.publish_review.list_findings_async",
            AsyncMock(return_value=findings),
        ),
        patch("openswe.tools.publish_review.post_pull_request_review", post_review),
        patch(
            "openswe.tools.publish_review._resolve_threads_for_resolved_findings",
            new_callable=AsyncMock,
            return_value=0,
        ),
        patch("openswe.tools.publish_review.set_reviewer_thread_metadata", new_callable=AsyncMock),
    ):
        result = await _publish_review_async(
            owner="o",
            repo="r",
            pr_number=7,
            head_sha="sha",
            token="t",
            is_re_review=False,
        )

    assert result["success"] is False
    assert result["unresolvable_findings"] == ["f_bad"]
    assert "update_finding" in result["hint"]


@pytest.mark.asyncio
async def test_publish_review_does_not_retry_when_no_findings_can_be_dropped() -> None:
    """When the unresolved_anchor 422 fires but the diff_line_set rules out
    no findings (e.g., diff data unavailable), the tool must NOT retry — it
    must surface the structured error so the agent stops looping."""
    from openswe.tools.publish_review import _publish_review_async

    findings = [
        _f(id="f_only", severity="high", file="in_diff.py", start_line=10, end_line=10),
    ]
    # No cached diff_line_set, and the on-demand fetch fails — no way to tell
    # which finding is bad.
    first_response = {
        "_error": "HTTP 422: ...",
        "_error_kind": "unresolved_anchor",
        "_raw_errors": ["Path could not be resolved"],
        "_status": 422,
    }
    post_review = AsyncMock(return_value=first_response)

    with (
        patch(
            "openswe.run_config.get_config",
            return_value={"configurable": {"thread_id": "tid"}},
        ),
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
        patch(
            "openswe.tools.publish_review.list_findings_async",
            AsyncMock(return_value=findings),
        ),
        patch("openswe.tools.publish_review.post_pull_request_review", post_review),
        patch(
            "openswe.tools.publish_review._resolve_diff_line_set",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "openswe.tools.publish_review._resolve_threads_for_resolved_findings",
            new_callable=AsyncMock,
            return_value=0,
        ),
        patch("openswe.tools.publish_review.set_reviewer_thread_metadata", new_callable=AsyncMock),
    ):
        result = await _publish_review_async(
            owner="o",
            repo="r",
            pr_number=7,
            head_sha="sha",
            token="t",
            is_re_review=False,
        )

    # Only one attempt — never retry blindly.
    assert post_review.await_count == 1
    assert result["success"] is False
    assert result["unresolvable_findings"] == []
    assert "update_finding" in result["hint"]


async def test_publish_review_tool_returns_structured_error_when_thread_missing() -> None:
    """A missing reviewer thread surfaces as a do-not-retry tool result instead
    of an exception the middleware swallows into an empty tool message."""
    from openswe.review.findings import ReviewerThreadMissingError
    from openswe.tools.publish_review import publish_review

    publish_async = AsyncMock(
        side_effect=ReviewerThreadMissingError("tid", RuntimeError("thread tid not found"))
    )
    with (
        patch(
            "openswe.tools.publish_review.get_config",
            return_value={
                "configurable": {
                    "thread_id": "tid",
                    "repo": {"owner": "o", "name": "r"},
                    "pr_number": 7,
                    "head_sha": "sha",
                },
                "metadata": {},
            },
        ),
        patch("openswe.tools.publish_review.resolve_thread_github_token", return_value="token"),
        patch("openswe.tools.publish_review._publish_review_async", publish_async),
        patch("openswe.tools.publish_review._record_ranking", AsyncMock(return_value=None)),
    ):
        result = await publish_review(ranking=[])

    assert result["success"] is False
    assert result["error"] == "thread_not_found"
    assert result["thread_id"] == "tid"
    assert "Do not retry" in result["note"]


@pytest.mark.parametrize(
    "prepared_policy,mode,current_head,expected_event,has_assessment,conditional_enabled,live_head,files",
    [
        (None, "approve", True, "COMMENT", False, None, "a" * 40, []),
        ("Docs only", "off", True, "COMMENT", False, None, "a" * 40, []),
        ("Docs only", "dry_run", True, "COMMENT", True, None, "a" * 40, []),
        ("Docs only", "approve", False, "COMMENT", True, None, "a" * 40, []),
        ("Docs only", "approve", True, "APPROVE", True, None, "a" * 40, []),
        ("Docs only", "approve", True, "APPROVE", True, None, "b" * 40, []),
        ("Docs only", "approve", True, "APPROVE", True, None, None, []),
        ("Docs only", "approve", True, "COMMENT", True, True, "a" * 40, []),
        (
            "Docs only",
            "approve",
            True,
            "COMMENT",
            True,
            None,
            "a" * 40,
            [
                {
                    "filename": "open-swe/openswe/resources/prompts/system/shared-base.md",
                    "status": "modified",
                    "additions": 2,
                }
            ],
        ),
        (
            "Docs only",
            "approve",
            True,
            "COMMENT",
            True,
            True,
            "a" * 40,
            [
                {
                    "filename": "docs/old-routing.md",
                    "previous_filename": "open-swe/mda/prompts/phase-routing.md.jinja",
                    "status": "renamed",
                }
            ],
        ),
    ],
    ids=[
        "no-policy",
        "switched-off",
        "dry-run",
        "head-moved",
        "approve",
        "head-moved-while-approving",
        "withdrawal-unconfirmed",
        "conditional",
        "two-line-prompt-edit",
        "conditional-prompt-rename",
    ],
)
async def test_publication_respects_the_base_policy_and_current_mode(
    prepared_policy: str | None,
    mode: str,
    current_head: bool,
    expected_event: str,
    has_assessment: bool,
    conditional_enabled: bool | None,
    live_head: str | None,
    files: list[dict[str, str | int]],
    registry_db: None,
) -> None:
    from openswe.tools.publish_review import _publish_review_async

    withdrawals: list[ApprovalWithdrawal] = []

    async def attempt(self: ApprovalWithdrawal, *, token: str | None = None) -> str | None:
        withdrawals.append(self)
        return live_head

    with (
        patch(
            "openswe.github.pull_request_status.PullRequestClient.files",
            AsyncMock(return_value=files or [{"filename": "open-swe/docs/DEVELOPMENT.md"}]),
        ),
        patch(
            "openswe.github.pull_request_status.PullRequestClient.pull",
            AsyncMock(return_value={"user": {"login": "pr-author"}}),
        ),
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
        patch("openswe.tools.publish_review.approval_mode_for", AsyncMock(return_value=mode)),
        patch(
            "openswe.tools.publish_review.approval_allowed_for_diff",
            AsyncMock(return_value=current_head),
        ),
        patch("openswe.tools.publish_review.list_findings_async", AsyncMock(return_value=[])),
        patch(
            "openswe.tools.publish_review.post_pull_request_review",
            AsyncMock(return_value={"id": 77}),
        ) as post,
        patch(
            "openswe.tools.publish_review._resolve_review_trace_url", AsyncMock(return_value=None)
        ),
        patch(
            "openswe.tools.publish_review._resolve_threads_for_resolved_findings",
            AsyncMock(return_value=0),
        ),
        patch("openswe.tools.publish_review.set_reviewer_thread_metadata", AsyncMock()),
        patch("openswe.tools.publish_review._record_reviewer_usage", AsyncMock()),
        patch("openswe.tools.publish_review.settle_review_check_run", AsyncMock()),
        patch.object(ApprovalWithdrawal, "attempt", attempt),
        patch(
            "openswe.tools.publish_review.PullRequestApproval.record_auto_approval", AsyncMock()
        ) as recorded,
    ):
        result = await _publish_review_async(
            owner="o",
            repo="r",
            pr_number=7,
            head_sha="a" * 40,
            token="t",
            is_re_review=False,
            assessment=(
                _assessment()
                if conditional_enabled is None
                else ReviewAssessment(
                    head_sha="a" * 40,
                    risk_score=1,
                    decision="would_approve_conditionally",
                    approval_condition="Remove the legacy exporter",
                    auto_approved="Documentation changes covered by Docs only",
                    explanation="Implementation is covered; human approval of the removal is needed.",
                )
            ),
            state={"review_approval_policy": prepared_policy},
        )
    assert result["success"] is True
    assert post.await_args is not None
    assert post.await_args.kwargs["event"] == expected_event
    # Only approvals of the live head survive, and only an approving publish keeps any.
    [withdrawal] = withdrawals
    assert withdrawal.keep_head is (expected_event == "APPROVE")
    # Scoped to this publish's own review so a sibling deployment's approval stands.
    assert withdrawal.review_id == 77
    # An approval is recorded only once its head is confirmed to still be the live one.
    approval_stands = expected_event == "APPROVE" and live_head == "a" * 40
    recorded.assert_awaited_once_with("o", "r", 7, "a" * 40 if approval_stands else "")
    body = post.await_args.kwargs["body"]
    assert "React 👍 or 👎" not in body
    assert "#assessment-feedback" not in body
    assert ("Risk:" in body) is has_assessment
    assert ("(dry run)" in body) is (has_assessment and mode == "dry_run")
    saved = await PublishedAssessment.get(77)
    assert (saved is not None) is has_assessment
    if saved is not None:
        assert saved.dry_run is (mode == "dry_run")
        assert saved.approved is approval_stands

        if files:
            assert saved.decision == "needs_human_review"
            assert saved.approval_condition is None
        elif conditional_enabled is not None:
            assert saved.decision == "would_approve_conditionally"
            assert saved.approval_condition


@pytest.mark.parametrize("findings", [[], [_f(in_diff=False)]])
async def test_publish_without_a_verdict_keeps_approval_only_without_new_findings(
    findings: list[Finding],
) -> None:
    from openswe.tools.publish_review import _publish_review_async

    withdrawals: list[ApprovalWithdrawal] = []

    async def attempt(self: ApprovalWithdrawal, *, token: str | None = None) -> str | None:
        withdrawals.append(self)
        return "a" * 40

    with (
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
        patch("openswe.tools.publish_review.list_findings_async", AsyncMock(return_value=findings)),
        patch(
            "openswe.tools.publish_review._open_swe_already_reviewed",
            AsyncMock(return_value=False),
        ),
        patch(
            "openswe.tools.publish_review.post_pull_request_review",
            AsyncMock(return_value={"id": 78}),
        ),
        patch(
            "openswe.tools.publish_review._resolve_review_trace_url", AsyncMock(return_value=None)
        ),
        patch(
            "openswe.tools.publish_review._resolve_threads_for_resolved_findings",
            AsyncMock(return_value=0),
        ),
        patch("openswe.tools.publish_review.PullRequest.link_review", AsyncMock()),
        patch("openswe.tools.publish_review.set_reviewer_thread_metadata", AsyncMock()),
        patch("openswe.tools.publish_review._record_reviewer_usage", AsyncMock()),
        patch("openswe.tools.publish_review._maybe_post_slack_completion_reply", AsyncMock()),
        patch("openswe.tools.publish_review.settle_review_check_run", AsyncMock()),
        patch.object(ApprovalWithdrawal, "attempt", attempt),
        patch(
            "openswe.tools.publish_review.PullRequestApproval.record_auto_approval", AsyncMock()
        ) as recorded,
    ):
        result = await _publish_review_async(
            owner="o", repo="r", pr_number=7, head_sha="a" * 40, token="t", is_re_review=False
        )

    assert result["success"] is True
    [withdrawal] = withdrawals
    assert withdrawal.keep_head is (not findings)
    if findings:
        recorded.assert_awaited_once_with("o", "r", 7, "")
    else:
        recorded.assert_not_awaited()


@pytest.mark.parametrize(
    ("base_sha", "head_sha", "state", "draft", "expected"),
    [
        ("base", "head", "open", False, True),
        ("different-base", "head", "open", False, False),
        (None, "head", "open", False, False),
        ("base", "different-head", "open", False, False),
        ("base", "head", "open", True, False),
        ("base", "head", "closed", False, False),
    ],
)
async def test_approval_requires_the_reviewed_diff_and_a_ready_pr(
    base_sha: str | None, head_sha: str, state: str, draft: bool, expected: bool
) -> None:
    from openswe.review.publish import approval_allowed_for_diff

    response = MagicMock()
    response.json.return_value = {
        "state": state,
        "draft": draft,
        "base": {"sha": base_sha},
        "head": {"sha": head_sha},
    }
    with patch("openswe.review.publish.github_request", AsyncMock(return_value=response)):
        assert (
            await approval_allowed_for_diff(
                owner="o", repo="r", pr_number=7, base_sha="base", head_sha="head", token="t"
            )
            is expected
        )


async def test_approved_review_posts_approve_event_for_reviewed_commit() -> None:
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {"id": 77, "state": "APPROVED"}
    with patch(
        "openswe.review.publish.github_request", AsyncMock(return_value=response)
    ) as request:
        await post_pull_request_review(
            owner="o",
            repo="r",
            pr_number=7,
            head_sha="a" * 40,
            token="t",
            body="Approved",
            inline_comments=[],
            event="APPROVE",
        )
    assert request.await_args is not None
    payload = request.await_args.kwargs["json"]
    assert payload["event"] == "APPROVE"
    assert payload["commit_id"] == "a" * 40


@pytest.mark.parametrize(
    "status,error_body,retry,succeeds",
    [
        (422, {"errors": ["Can not approve your own pull request"]}, True, True),
        (422, {"message": "Can not approve your own pull request"}, True, True),
        (422, {"errors": [{"message": "Can not approve your own pull request"}]}, True, True),
        (422, {"errors": ["Review body is too long"]}, False, False),
        (500, {"message": "Can not approve your own pull request"}, False, False),
        (422, {"errors": ["Can not approve your own pull request"]}, True, False),
    ],
)
async def test_approval_publication_handles_github_rejections(
    status: int, error_body: dict[str, object], retry: bool, succeeds: bool, registry_db: None
) -> None:
    import httpx2

    from openswe.tools.publish_review import _publish_review_async

    request = httpx2.Request("POST", "https://api.github.com/repos/o/r/pulls/7/reviews")
    responses = [httpx2.Response(status, json=error_body, request=request)]
    if retry:
        responses.append(
            httpx2.Response(
                200 if succeeds else 422,
                json={"id": 77} if succeeds else error_body,
                request=request,
            )
        )
    schedule = ApprovalWithdrawal.queue
    with (
        patch("openswe.review.approval_withdrawal.queue.cancel", AsyncMock()) as cancel,
        patch(
            "openswe.github.pull_request_status.PullRequestClient.files",
            AsyncMock(return_value=[{"filename": "docs/guide.md"}]),
        ),
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
        patch("openswe.tools.publish_review.approval_mode_for", AsyncMock(return_value="approve")),
        patch(
            "openswe.tools.publish_review.approval_allowed_for_diff", AsyncMock(return_value=True)
        ),
        patch("openswe.tools.publish_review.list_findings_async", AsyncMock(return_value=[])),
        patch("openswe.review.publish.github_request", AsyncMock(side_effect=responses)) as post,
        patch(
            "openswe.tools.publish_review._resolve_review_trace_url", AsyncMock(return_value=None)
        ),
        patch(
            "openswe.tools.publish_review._resolve_threads_for_resolved_findings",
            AsyncMock(return_value=0),
        ),
        patch("openswe.tools.publish_review.set_reviewer_thread_metadata", AsyncMock()) as metadata,
        patch("openswe.tools.publish_review._record_reviewer_usage", AsyncMock()),
        patch("openswe.tools.publish_review.settle_review_check_run", AsyncMock()) as settle_check,
    ):
        result = await _publish_review_async(
            owner="o",
            repo="r",
            pr_number=7,
            head_sha="a" * 40,
            token="t",
            is_re_review=False,
            assessment=_assessment(),
            state={"review_approval_policy": "Docs only"},
        )
    assert result["success"] is succeeds
    payloads = [call.kwargs["json"] for call in post.await_args_list]
    assert [payload["event"] for payload in payloads] == (
        ["APPROVE", "COMMENT"] if retry else ["APPROVE"]
    )
    publication = schedule.await_args.args[0]
    assert payloads[0]["body"].endswith(publication.publication_marker)
    if status == 422:
        cancel.assert_awaited_once_with(schedule.return_value.id)
    else:
        cancel.assert_not_awaited()
    if retry:
        assert publication.publication_marker not in payloads[1]["body"]
        assert payloads[1]["commit_id"] == "a" * 40
        assert "Would approve" in payloads[1]["body"]
        assert "Approved" not in payloads[1]["body"]
    saved = await PublishedAssessment.get(77)
    if succeeds:
        assert saved is not None
        assert saved.approved is False
        assert saved.decision == "would_approve"
        assert saved.head_sha == "a" * 40
        metadata.assert_any_await(
            "tid", last_reviewed_sha="a" * 40, last_reviewed_base_sha="", last_reviewed_run_id=None
        )
        settle_check.assert_awaited_once()
    else:
        assert saved is None
        assert "Failed to POST PR review" in result["error"]
        metadata.assert_not_awaited()
        settle_check.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("live_head", ["sha", "moved_sha"])
async def test_publish_review_fetches_live_diff_and_detects_moved_head_on_422(
    live_head: str,
) -> None:
    from openswe.tools.publish_review import _publish_review_async

    findings = [
        _f(id="f_good", severity="high", file="in_diff.py", start_line=10, end_line=10),
        _f(id="f_bad", severity="high", file="not_in_diff.py", start_line=99, end_line=99),
    ]
    stale_state = {
        "diff_line_set": {
            "in_diff.py": {"RIGHT": {10}, "LEFT": set()},
            "not_in_diff.py": {"RIGHT": {99}, "LEFT": set()},
        }
    }
    first_response = {
        "_error": "HTTP 422: ...",
        "_error_kind": "unresolved_anchor",
        "_raw_errors": ["Path could not be resolved"],
        "_status": 422,
    }
    post_review = AsyncMock(side_effect=[first_response, {"id": 9999}])
    pr_diff = (
        "diff --git a/in_diff.py b/in_diff.py\n"
        "--- a/in_diff.py\n"
        "+++ b/in_diff.py\n"
        "@@ -1,1 +10,1 @@\n"
        "+touched\n"
    )

    with (
        patch("openswe.run_config.get_config", return_value={"configurable": {"thread_id": "tid"}}),
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
        patch("openswe.tools.publish_review.list_findings_async", AsyncMock(return_value=findings)),
        patch("openswe.tools.publish_review.post_pull_request_review", post_review),
        patch("openswe.tools.publish_review.fetch_pr_diff", AsyncMock(return_value=pr_diff)),
        patch(
            "openswe.github.pull_request_status.PullRequestClient.head_sha",
            AsyncMock(return_value=live_head),
        ),
        patch("openswe.tools.publish_review.fetch_review_comments", AsyncMock(return_value=[])),
        patch(
            "openswe.tools.publish_review._resolve_threads_for_resolved_findings",
            AsyncMock(return_value=0),
        ),
        patch("openswe.tools.publish_review._store_thread_ids_on_findings", AsyncMock()),
        patch("openswe.tools.publish_review.set_reviewer_thread_metadata", AsyncMock()),
        patch("openswe.tools.publish_review._maybe_post_slack_completion_reply", AsyncMock()),
    ):
        result = await _publish_review_async(
            owner="o",
            repo="r",
            pr_number=7,
            head_sha="sha",
            token="t",
            is_re_review=False,
            state=stale_state,
        )

    assert result["unresolvable_findings"] == ["f_bad"]
    if live_head == "sha":
        assert post_review.await_count == 2
        assert {c["path"] for c in post_review.await_args_list[1].kwargs["inline_comments"]} == {
            "in_diff.py"
        }
        assert result["success"] is True
    else:
        assert post_review.await_count == 1
        assert result["success"] is False
        assert result["error_kind"] == "head_superseded"
        assert result["live_head_sha"] == "moved_sha"


class _GitHubWithPendingReview:
    """GitHub's review endpoints for o/r#7, where Robin's token holds pending review 55."""

    def __init__(self, *, list_status: int, delete_status: int, retry_status: int) -> None:
        self.list_status = list_status
        self.delete_status = delete_status
        self.retry_status = retry_status
        self.posts: list[dict[str, object]] = []
        self.deletes: list[str] = []

    async def __call__(
        self, client: object, method: str, url: str, **kwargs: Any
    ) -> httpx2.Response:
        reviews = "https://api.github.com/repos/o/r/pulls/7/reviews"
        request = httpx2.Request(method, url)
        pending = {"errors": ["User can only have one pending review per pull request"]}
        if method == "POST" and url == reviews:
            self.posts.append(kwargs["json"])
            if len(self.posts) == 1:
                return httpx2.Response(422, json=pending, request=request)
            ok = self.retry_status == 200
            return httpx2.Response(
                self.retry_status,
                json={"id": 77} if ok else pending if self.retry_status == 422 else {},
                request=request,
            )
        if method == "GET" and url == reviews:
            if self.list_status != 200:
                return httpx2.Response(self.list_status, json={}, request=request)
            if kwargs["params"]["page"] == "1":
                submitted = {"id": 1, "node_id": "R1", "state": "COMMENTED", "user": {"login": "a"}}
                return httpx2.Response(
                    200,
                    json=[submitted] * 100,
                    headers={"Link": f'<{reviews}?page=2>; rel="next"'},
                    request=request,
                )
            mine = {"id": 55, "node_id": "R55", "state": "PENDING", "user": {"login": "robin"}}
            return httpx2.Response(200, json=[mine], request=request)
        if method == "DELETE" and url.startswith(f"{reviews}/"):
            self.deletes.append(url.removeprefix(f"{reviews}/"))
            return httpx2.Response(self.delete_status, json={}, request=request)
        raise AssertionError(f"unexpected GitHub call {method} {url}")


@pytest.mark.parametrize(
    ("list_status", "delete_status", "retry_status", "deleted", "pending_review_id"),
    [
        (200, 200, 200, ["55"], None),
        (200, 403, 200, ["55"], 55),
        (200, 200, 422, ["55"], None),
        (200, 200, 500, ["55"], None),
        (500, 200, 200, [], None),
    ],
    ids=["recovered", "delete-fails", "pending-on-retry", "server-error-on-retry", "listing-fails"],
)
async def test_a_pending_review_of_robins_own_is_cleared_once_before_one_retry(
    list_status: int,
    delete_status: int,
    retry_status: int,
    deleted: list[str],
    pending_review_id: int | None,
    registry_db: None,
) -> None:
    from openswe.tools.publish_review import _publish_review_async

    github = _GitHubWithPendingReview(
        list_status=list_status, delete_status=delete_status, retry_status=retry_status
    )
    with (
        patch("openswe.tools.publish_review.get_thread_id_from_runtime", return_value="tid"),
        patch("openswe.tools.publish_review.list_findings_async", AsyncMock(return_value=[])),
        patch("openswe.review.publish.github_request", github),
        patch("openswe.github.http.github_request", github),
        patch(
            "openswe.tools.publish_review._resolve_review_trace_url", AsyncMock(return_value=None)
        ),
        patch(
            "openswe.tools.publish_review._resolve_threads_for_resolved_findings",
            AsyncMock(return_value=0),
        ),
        patch("openswe.tools.publish_review.set_reviewer_thread_metadata", AsyncMock()),
        patch("openswe.tools.publish_review._record_reviewer_usage", AsyncMock()),
        patch("openswe.tools.publish_review.settle_review_check_run", AsyncMock()),
        patch("openswe.tools.publish_review.replace_status_comment", AsyncMock()) as notice,
    ):
        result = await _publish_review_async(
            owner="o",
            repo="r",
            pr_number=7,
            head_sha="a" * 40,
            token="t",
            is_re_review=False,
        )

    assert github.deletes == deleted
    recovered = retry_status == 200 and delete_status == 200 and list_status == 200
    assert len(github.posts) == (2 if deleted and delete_status == 200 else 1)
    assert all(payload == github.posts[0] for payload in github.posts)
    if recovered:
        assert result["success"] is True
        assert result["review_id"] == 77
        notice.assert_not_awaited()
    else:
        assert result["success"] is False
        assert result["published"] is False
        assert result["pending_review_id"] == pending_review_id
        assert "do not call publish_review again" in result["hint"].lower()
        body = notice.await_args.kwargs["body"]
        assert "couldn't publish" in body
        if retry_status != 200:
            assert result["error_kind"] == "publish_retry_failed"
            assert f"HTTP {retry_status}" in result["error"]
            assert "must submit or delete" not in result["hint"]
            assert "retry failed after Robin deleted its draft review" in body
            assert "pending review 55" not in body
        else:
            assert result["error_kind"] == "pending_review"
            assert "must submit or delete" in result["hint"]


async def test_a_refused_review_fails_the_publish_review_call() -> None:
    import json

    from openswe.tools.publish_review import ReviewNotPublished, publish_review

    refused = {"success": False, "published": False, "error": "Failed to POST PR review: 422"}
    with (
        patch(
            "openswe.tools.publish_review.get_config",
            return_value={
                "configurable": {
                    "thread_id": "tid",
                    "repo": {"owner": "o", "name": "r"},
                    "pr_number": 7,
                    "head_sha": "sha",
                },
                "metadata": {},
            },
        ),
        patch("openswe.tools.publish_review.resolve_thread_github_token", return_value="token"),
        patch(
            "openswe.tools.publish_review._publish_review_async", AsyncMock(return_value=refused)
        ),
        patch("openswe.tools.publish_review._record_ranking", AsyncMock(return_value=None)),
        pytest.raises(ReviewNotPublished) as raised,
    ):
        await publish_review(ranking=[])

    assert json.loads(str(raised.value)) == refused
