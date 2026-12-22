"""Dashboard review selection without an agent run or pre-existing PR record."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
from fastapi import HTTPException

from openswe.dashboard.settings import Settings
from openswe.expedited_review.eligibility import ChangedFile, diff_fingerprint
from openswe.expedited_review.nomination import ExpeditedReviewNomination, PulledRequest
from openswe.github.codeowners import CodeOwners
from openswe.github.http import GitHubClient, RepoFileUnreadableError
from openswe.github.pull_request_status import PullRequestClient
from openswe.github.pull_requests import PullRequest, PullRequestPayload
from openswe.github.repo_files import RepoSettings
from openswe.human_review import lifecycle, routes, standard
from openswe.human_review.dashboard import DashboardReviewRequest
from openswe.human_review.lifecycle import ReviewCard
from openswe.human_review.people import Outcome
from openswe.human_review.requests import HumanReviewRequest
from openswe.human_review.standard import Origin, RequestResult
from openswe.review.assessment_feedback import PublishedAssessment
from openswe.slack.channels import ChannelLookupUnavailable, SlackChannel
from openswe.slack.client import GitHubPrRef
from openswe.slack.diff_image import HostedDiff, SlackDiffImage
from openswe.slack.http import SlackRequestError
from openswe.users import User
from openswe.users.models import UserIdentity
from openswe.utils.json_types import JsonObject


@pytest.mark.parametrize("expedited", [True, False])
@pytest.mark.parametrize("unavailable", [True, False])
async def test_review_channel_lookup_failure_is_actionable(
    monkeypatch: pytest.MonkeyPatch, expedited: bool, unavailable: bool
) -> None:
    monkeypatch.setattr(User, "for_login", AsyncMock(return_value=User()))
    monkeypatch.setattr(routes, "require_repo_access_for_user", AsyncMock(return_value="token"))
    monkeypatch.setattr(HumanReviewRequest, "active_for", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "openswe.human_review.dashboard.get_settings",
        AsyncMock(return_value=Settings({"expedited_review_enabled": expedited})),
    )
    monkeypatch.setattr(PullRequestPayload, "read", AsyncMock(return_value=PullRequestPayload()))
    monkeypatch.setattr(PulledRequest, "read", AsyncMock(return_value=PulledRequest({}, [])))
    monkeypatch.setattr(
        "openswe.human_review.dashboard.review_blockers", AsyncMock(return_value=[])
    )
    monkeypatch.setattr("openswe.human_review.standard.review_blockers", AsyncMock(return_value=[]))
    monkeypatch.setattr("openswe.human_review.standard.EventLog.append", AsyncMock())
    monkeypatch.setattr(
        SlackChannel,
        "resolve",
        AsyncMock(side_effect=ChannelLookupUnavailable(30))
        if unavailable
        else AsyncMock(return_value=None),
    )
    with (
        patch.object(GitHubClient, "as_app", return_value=GitHubClient.connect(token="token")),
        pytest.raises(HTTPException) as raised,
    ):
        await routes.api_request_human_review(
            "lc", "repo", 7, routes.HumanReviewRequestBody(channel="reviews"), {"sub": "alice"}
        )

    assert raised.value.status_code == (503 if unavailable else 409)
    if unavailable:
        assert raised.value.headers == {"Retry-After": "30"}
        assert "30 seconds" in raised.value.detail
        assert "not found" not in raised.value.detail
    else:
        assert "'reviews'" in raised.value.detail
        assert "make sure Robin has access" in raised.value.detail


async def test_nomination_keeps_card_posted_by_concurrent_settlement(
    registry_db: None, github_app: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALLOWED_GITHUB_USERS", "alice")
    await User.sign_in("github", "1", login="alice")
    pr = GitHubPrRef(owner="lc", repo="repo", number=7, url="https://github.com/lc/repo/pull/7")
    files = [ChangedFile(filename="app.py", additions=1, patch="+x")]
    nomination = ExpeditedReviewNomination(
        pr,
        Origin(),
        "token",
        pulled=PulledRequest(
            {"state": "open", "head": {"sha": "abc"}, "user": {"login": "alice"}}, files
        ),
    )
    monkeypatch.setattr(
        "openswe.expedited_review.nomination.latest_review_states", AsyncMock(return_value={})
    )
    monkeypatch.setattr(RepoSettings, "cached", AsyncMock(return_value=RepoSettings()))
    monkeypatch.setattr(ChangedFile, "of_pull", AsyncMock(return_value=files))
    monkeypatch.setattr(
        SlackDiffImage,
        "upload",
        AsyncMock(
            side_effect=lambda tags: HostedDiff(
                "F-kept" if "human_review.request_id" in tags else "F-unused", ready=True
            )
        ),
    )
    delete_unused = AsyncMock()
    monkeypatch.setattr(SlackDiffImage, "delete_unused", delete_unused)
    monkeypatch.setattr(lifecycle, "channel_choices", AsyncMock(return_value=[]))
    monkeypatch.setattr(lifecycle, "own_choices", AsyncMock(return_value=[]))
    channel = SlackChannel(id="C1", name="reviews")
    monkeypatch.setattr(SlackChannel, "load", AsyncMock(return_value=channel))
    post = AsyncMock(side_effect=["1.0", "2.0"])
    monkeypatch.setattr(SlackChannel, "post", post)

    save = HumanReviewRequest.save

    async def save_and_settle(row: HumanReviewRequest) -> HumanReviewRequest:
        stored = await save(row)
        if stored.unpublished:
            # A webhook sees the committed request before nomination records a message.
            assert await standard.settle(stored)
        return stored

    monkeypatch.setattr(HumanReviewRequest, "save", save_and_settle)
    assert (await nomination.start(channel.id))["success"] is True

    request = await HumanReviewRequest.active_for(pr.owner, pr.repo, pr.number)
    assert request is not None
    assert request.slack_message_ts == request.slack_thread_ts == "1.0"
    assert request.slack_diff_file_id == "F-kept"
    post.assert_awaited_once()
    delete_unused.assert_awaited_once_with("F-unused")


@pytest.mark.parametrize(
    "case",
    [
        "eligible",
        "record_failed",
        "request_cancelled",
        "request_removed",
        "post_failed",
        "custom_summary",
        "large",
        "unregistered",
        "disabled",
        "draft",
        "active",
        "active_ready",
        "active_ready_unposted",
        "active_ready_closed",
        "active_send_failed",
        "active_changed",
        "active_post_failed",
        "active_save_failed",
        "active_timestamp_failed",
        "active_cleanup_failed",
        "active_other_user",
        "active_pending_other_user",
        "active_unposted",
        "reviews_unavailable",
        "pull_unavailable",
        "files_unavailable",
        "codeowners_unreadable",
        "already_reviewed",
    ],
)
async def test_dashboard_selects_review_workflow(
    case: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    uploads: list[asyncio.Future[HostedDiff | None]] = []

    def hosting(_: SlackDiffImage, tags: dict[str, object]) -> asyncio.Future[HostedDiff | None]:
        """A diff image upload that is still running."""
        uploads.append(asyncio.get_running_loop().create_future())
        return uploads[-1]

    monkeypatch.setattr(SlackDiffImage, "upload", hosting)
    pr_ref = GitHubPrRef(owner="lc", repo="repo", number=7, url="https://github.com/lc/repo/pull/7")
    requester = User(identities=[UserIdentity(provider="slack", external_id="U1")])
    pr = PullRequest(owner="lc", repo="repo", number=7, author_user_id=requester.id)
    approval = HumanReviewRequest(
        pull_request_id=pr.id,
        head_sha="abc",
        kind="expedited",
        slack_channel_id="C1",
        slack_message_ts="1.0",
    )
    if case == "active_pending_other_user":
        pr.author_user_id = User().id
    approval.requested_by_user_id = (
        User().id if case in {"active_other_user", "active_pending_other_user"} else requester.id
    )
    delete = AsyncMock(return_value=case != "active_cleanup_failed")
    monkeypatch.setattr("openswe.expedited_review.nomination.delete_slack_message", delete)
    discard = AsyncMock()
    reopen = AsyncMock()
    monkeypatch.setattr(ExpeditedReviewNomination, "discard", discard)
    monkeypatch.setattr(ReviewCard, "reopen", reopen)
    monkeypatch.setattr(PublishedAssessment, "latest", AsyncMock(return_value=None))
    approval.pull_request = pr
    approval.diff_fingerprint = diff_fingerprint(
        [
            ChangedFile(
                filename="app.py",
                additions=1,
                patch="+old"
                if case
                in {
                    "active_changed",
                    "active_post_failed",
                    "active_save_failed",
                    "active_timestamp_failed",
                    "active_cleanup_failed",
                }
                else "+x",
            )
        ]
    )
    approval.awaiting_ready = case in {
        "active_ready",
        "active_ready_unposted",
        "active_ready_closed",
        "active_send_failed",
        "active_pending_other_user",
    }
    if approval.awaiting_ready or case == "active_unposted":
        approval.slack_message_ts = ""
    if approval.awaiting_ready:
        approval.slack_dm_channel_id = "D1"
        approval.slack_dm_message_ts = "4.0"
    monkeypatch.setattr(ReviewCard, "refresh", AsyncMock())
    monkeypatch.setattr(ReviewCard, "retire", AsyncMock(return_value=approval))
    monkeypatch.setattr(
        "openswe.human_review.requests.get_slack_permalink",
        AsyncMock(return_value="https://slack/dm"),
    )
    monkeypatch.setattr(SlackChannel, "name_for", AsyncMock(return_value="reviews"))
    monkeypatch.setattr(HumanReviewRequest, "log_event", AsyncMock())

    async def sending(request: HumanReviewRequest, **_: object) -> Outcome:
        """The author's Send click, which undrafts the PR and posts their card."""
        if case == "active_send_failed":
            return Outcome("GitHub did not mark the pull request ready: nope")
        request.awaiting_ready = False
        if case != "active_ready_unposted":
            request.slack_message_ts = "1.0"
        if case == "active_ready_closed":
            request.state = "cancelled"
        return Outcome("Confirmed.", dm_card_success=True)

    send = AsyncMock(side_effect=sending)
    monkeypatch.setattr("openswe.human_review.dashboard.handle_vote", send)

    saved: dict[UUID, HumanReviewRequest] = {}

    async def save_request(row: HumanReviewRequest) -> HumanReviewRequest:
        if case == "active_save_failed":
            raise RuntimeError("save failed")
        saved[row.id] = row
        if uploads:
            uploads[0].set_result(None)
        return row

    @asynccontextmanager
    async def locked(request_id: UUID) -> AsyncIterator[tuple[None, HumanReviewRequest | None]]:
        row = saved[request_id]
        if case == "request_cancelled":
            row.state = "cancelled"
        yield None, None if case == "request_removed" else row
        if case in {"active_timestamp_failed", "active_cleanup_failed"}:
            raise RuntimeError("save failed")

    monkeypatch.setattr(HumanReviewRequest, "locked", locked)
    files_started = asyncio.Event()

    async def read_pull() -> JsonObject | None:
        if case in {
            "active_ready",
            "active_ready_unposted",
            "active_ready_closed",
            "active_send_failed",
            "active_other_user",
            "active_pending_other_user",
        }:
            raise AssertionError("Retrieval must not nominate or read GitHub")
        if case == "eligible":
            await asyncio.wait_for(files_started.wait(), timeout=1)
        if case == "pull_unavailable":
            return None
        return {
            "state": "open",
            "head": {"sha": "abc"},
            "base": {"ref": "main"},
            "user": {"login": "alice"},
            "title": "Manual PR",
            "body": "<!-- hidden -->\nThe PR description.\nWith more context.",
        }

    async def read_files(pull: PullRequestClient, *, max_pages: int) -> list[ChangedFile] | None:
        files_started.set()
        if case == "files_unavailable":
            return None
        return [ChangedFile(filename="app.py", additions=30 if case == "large" else 1, patch="+x")]

    target = SlackChannel(id="C1", name="reviews")
    client = GitHubClient.connect
    for method in ("broadcast_configured", "remove_superseded"):
        monkeypatch.setattr(ReviewCard, method, AsyncMock())
    monkeypatch.setattr(ReviewCard, "prompt_author_ready", AsyncMock(return_value=""))
    monkeypatch.setattr(PullRequestPayload, "read", AsyncMock(return_value=PullRequestPayload()))
    monkeypatch.setattr(
        CodeOwners,
        "fetch",
        AsyncMock(side_effect=RepoFileUnreadableError("unreadable"))
        if case == "codeowners_unreadable"
        else AsyncMock(return_value=None),
    )
    with (
        patch(
            "openswe.human_review.dashboard.get_settings",
            AsyncMock(return_value=Settings({"expedited_review_enabled": case != "disabled"})),
        ),
        patch.object(
            HumanReviewRequest,
            "active_for",
            AsyncMock(return_value=approval if case.startswith("active") else None),
        ),
        patch.object(
            GitHubClient, "connect", side_effect=lambda **_: client(token="token")
        ) as as_requester,
        patch.object(GitHubClient, "as_app", side_effect=lambda *_, **__: client(token="token")),
        patch(
            "openswe.human_review.dashboard.review_blockers",
            AsyncMock(return_value=["it is a draft"] if case == "draft" else []),
        ),
        patch("openswe.human_review.dashboard.target_channel", AsyncMock(return_value=target)),
        patch(
            "openswe.human_review.dashboard.request_review",
            AsyncMock(return_value=RequestResult(success=True, request_id="standard")),
        ) as standard,
        patch.object(PullRequestClient, "pull", AsyncMock(side_effect=read_pull)) as pulls,
        patch.object(ChangedFile, "of_pull", AsyncMock(side_effect=read_files)),
        patch(
            "openswe.expedited_review.nomination.latest_review_states",
            AsyncMock(
                return_value=None
                if case == "reviews_unavailable"
                else {"bob": "APPROVED"}
                if case in {"codeowners_unreadable", "already_reviewed"}
                else {}
            ),
        ),
        patch.object(
            User, "for_login", AsyncMock(return_value=None if case == "unregistered" else User())
        ),
        patch.object(RepoSettings, "cached", AsyncMock(return_value=RepoSettings())),
        patch.object(PullRequest, "load", AsyncMock(return_value=pr)),
        patch.object(
            PullRequest,
            "save",
            AsyncMock(
                return_value=pr,
                side_effect=RuntimeError("record failed") if case == "record_failed" else None,
            ),
        ),
        patch.object(
            HumanReviewRequest,
            "save",
            autospec=True,
            side_effect=save_request,
        ) as save,
        patch.object(HumanReviewRequest, "get", AsyncMock(return_value=approval)),
        patch.object(
            ReviewCard,
            "post_expedited",
            AsyncMock(
                return_value="1.0",
                side_effect=SlackRequestError("post_failed")
                if case in {"active_post_failed", "post_failed"}
                else None,
            ),
        ) as post,
        patch(
            "openswe.slack.client.get_slack_permalink", AsyncMock(return_value="https://slack/card")
        ),
        patch("openswe.slack.dm.post_dm", AsyncMock()) as dm,
    ):
        if case == "record_failed":
            with pytest.raises(RuntimeError, match="record failed"):
                await DashboardReviewRequest(pr_ref, Origin(requester=requester), "token").request()
            # Hosting the diff image begins only once the request is about to be saved.
            assert uploads == []
            return
        if case in {"active_save_failed", "active_timestamp_failed", "active_cleanup_failed"}:
            with pytest.raises(RuntimeError, match="save failed"):
                await DashboardReviewRequest(pr_ref, Origin(requester=requester), "token").request()
            # A failed initial save cancels the upload before it completes.
            assert [upload.cancelled() for upload in uploads] == [case == "active_save_failed"]
            discard.assert_awaited_once()
            reopen.assert_awaited_once()
            if case == "active_save_failed":
                delete.assert_not_awaited()
            else:
                delete.assert_awaited_once_with("C1", "1.0")
            if case == "active_cleanup_failed":
                assert "Failed to remove orphaned expedited review card" in caplog.text
            return
        result = await DashboardReviewRequest(pr_ref, Origin(requester=requester), "token").request(
            channel="C1", inline_summary="Custom summary." if case == "custom_summary" else None
        )
    # Never the requester's own token: their dashboard tabs may have pushed it over
    # GitHub's secondary rate limit, which would hold the request up for a minute.
    as_requester.assert_not_called()
    if case == "active_post_failed":
        assert not result.success
        assert "post_failed" in result.error
        discard.assert_awaited_once()
        reopen.assert_awaited_once()
        standard.assert_not_awaited()
        return
    if case == "active_send_failed":
        assert not result.success
        assert result.error == "GitHub did not mark the pull request ready: nope"
        return
    if case == "active_ready_unposted":
        # Without its card, the only link would be the author's own DM.
        assert not result.success
        assert "has not posted to Slack yet" in result.error
        assert not result.permalink
        return
    if case == "active_ready_closed":
        assert not result.success
        assert result.error == "This review request is no longer open."
        return
    if case in {"request_cancelled", "request_removed"}:
        assert not result.success
        assert "changed before its card was posted" in result.error
        post.assert_not_awaited()
        standard.assert_not_awaited()
        return
    if case == "post_failed":
        assert result.success
        assert result.request_id == "standard"
        standard.assert_awaited_once()
        return
    if case == "active_unposted":
        assert not result.success
        assert "not posted yet" in result.error
        standard.assert_not_awaited()
        return
    assert result.success
    dm.assert_not_awaited()
    if case in {"eligible", "custom_summary", "active_changed"}:
        assert result.channel == "C1"
        assert result.permalink == "https://slack/card"
        post.assert_awaited_once()
        # The card is handed the diff image's upload, begun before the request was saved.
        assert len(uploads) == 1 and post.call_args.kwargs["diff_image"] is uploads[0]
        standard.assert_not_awaited()
        saved = save.call_args_list[0].args[0]
        assert saved.tldr == (
            "Custom summary."
            if case == "custom_summary"
            else "<!-- hidden -->\nThe PR description.\nWith more context."
        )
        assert saved.kind == "expedited"
        assert saved.requested_by_user_id == requester.id
        assert saved.thread_id == ""
        assert saved.run_config == {"expedited_review_channel": ""}
    elif case == "active_ready":
        # The author's own click sends their draft card, as its DM button does.
        send.assert_awaited_once_with(approval, decision="ready", user=requester)
        assert result.request_id == str(approval.id)
        assert not result.reused
        assert (result.channel, result.channel_name) == ("C1", "reviews")
        post.assert_not_awaited()
        standard.assert_not_awaited()
    elif case in {"active", "active_other_user", "active_pending_other_user"}:
        assert result.request_id == str(approval.id)
        assert result.reused
        assert result.channel == "C1"
        assert result.permalink == (
            "" if case == "active_pending_other_user" else "https://slack/card"
        )
        if case == "active_pending_other_user":
            # Only the author can send a draft's card.
            assert approval.awaiting_ready
            assert not approval.slack_message_ts
        send.assert_not_awaited()
        post.assert_not_awaited()
        standard.assert_not_awaited()
    else:
        assert result.request_id == "standard"
        post.assert_not_awaited()
        standard.assert_awaited_once()
    if case in {"eligible", "large"}:
        # Expedited review, and the standard review it falls back to, use the one read.
        pulls.assert_awaited_once()
    if case == "large":
        assert standard.call_args.kwargs["snapshot"] is not None
