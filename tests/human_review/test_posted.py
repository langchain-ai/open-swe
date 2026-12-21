import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from openswe.database import postgres
from openswe.expedited_review.eligibility import ChangedFile
from openswe.expedited_review.readiness import PullRequestSnapshot, Readiness
from openswe.github.codeowners import CodeOwners
from openswe.github.pull_request_status import PullRequestClient
from openswe.github.pull_requests import PullRequest, PullRequestPayload
from openswe.human_review import lifecycle, posted, standard, supplementary
from openswe.human_review.lifecycle import ReviewCard
from openswe.human_review.requests import HumanReviewRequest
from openswe.jobs import queue
from openswe.jobs.worker import JobWorker
from openswe.slack.pr_links import linked_pull_requests
from openswe.users import User, UserIdentity
from tests.support.slack_api import SlackAPI


def test_links_resolve_and_deduplicate_only_on_our_dashboard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DASHBOARD_BASE_URL", "https://openswe.example.com")
    monkeypatch.setenv("DASHBOARD_ALLOWED_ORIGINS", "")
    refs = linked_pull_requests(
        "<https://github.com/lc/repo/pull/7|lc/repo#7> "
        "https://github.com/LC/repo/pull/7/files "
        "<https://openswe.example.com/agents/reviews/lc/repo/7|review> "
        "https://openswe.example.com/agents/reviews/lc/repo/8?tab=files "
        "https://untrusted.example.com/agents/reviews/lc/repo/9 "
        "https://user@openswe.example.com/agents/reviews/lc/repo/10 "
        "https://[malformed"
    )
    assert {ref.url.lower() for ref in refs} == {
        "https://github.com/lc/repo/pull/7",
        "https://github.com/lc/repo/pull/8",
    }


async def test_external_authors_are_not_watched(
    monkeypatch: pytest.MonkeyPatch, github_app: AsyncMock
) -> None:
    monkeypatch.setattr(posted, "skip_on_preview", lambda _: False)
    monkeypatch.setattr(User, "for_identity", AsyncMock(return_value=User()))
    monkeypatch.setattr(User, "for_login", AsyncMock(return_value=None))
    monkeypatch.setattr(HumanReviewRequest, "active_for", AsyncMock(return_value=None))
    details = PullRequestPayload.model_validate({"user": {"login": "external"}, "state": "open"})
    monkeypatch.setattr(
        posted,
        "record_pull_request",
        AsyncMock(return_value=(PullRequest(owner="lc", repo="repo", number=7), details)),
    )
    save = AsyncMock()
    monkeypatch.setattr(HumanReviewRequest, "save", save)
    await posted.watch_post("C1", "1.0", "U1", "https://github.com/lc/repo/pull/7")
    save.assert_not_called()


async def test_blocked_reactions_track_an_approved_posts_current_head(
    registry_db: None, slack_api: SlackAPI, monkeypatch: pytest.MonkeyPatch, github_app: AsyncMock
) -> None:
    pr = await PullRequest(owner="lc", repo="repo", number=7).save()
    request = await HumanReviewRequest(
        pull_request_id=pr.id,
        head_sha="abc",
        kind="posted",
        slack_channel_id="C1",
        slack_message_ts="1.0",
    ).save()
    snapshot = PullRequestSnapshot(
        state="open",
        merged=False,
        draft=False,
        head_sha="abc",
        title="Fix",
        author="ada",
        mergeable=None,
        mergeable_state="unknown",
        check_state="pending",
        unresolved_threads=0,
        review_states={"grace": "APPROVED"},
    )
    assess = AsyncMock(return_value=None)
    monkeypatch.setattr(Readiness, "assess", assess)
    queue_status = AsyncMock(return_value=True)
    monkeypatch.setattr(PullRequestClient, "in_merge_queue", queue_status)

    assert not await standard.settle(request)
    assert any(
        method == "reactions.add" and params["name"] == "pr-queued"
        for method, params in slack_api.calls
    )
    queue_status.return_value = False
    assert not await standard.settle(request)
    assert any(
        method == "reactions.remove" and params["name"] == "pr-queued"
        for method, params in slack_api.calls
    )
    assess.return_value = Readiness(snapshot, [])

    async def settle_with_reactions(expected: set[str]) -> None:
        start = len(slack_api.calls)
        assert await standard.settle(request)
        reactions = {
            params["name"]
            for method, params in slack_api.calls[start:]
            if method == "reactions.add"
        }
        assert reactions == expected
        removed = {
            params["name"]
            for method, params in slack_api.calls[start:]
            if method == "reactions.remove"
        }
        assert removed == ({"warning", "construction", "pencil2", "pr-queued"} - expected) | {
            "x",
            "white_check_mark",
        }
        assert all(
            params["channel"] == "C1" and params["timestamp"] == "1.0"
            for _, params in slack_api.calls[start:]
        )

    monkeypatch.setattr(User, "for_login", AsyncMock(return_value=User()))
    monkeypatch.setattr(CodeOwners, "fetch", AsyncMock(return_value=CodeOwners.parse("* @ada")))
    monkeypatch.setattr(
        ChangedFile, "of_pull", AsyncMock(return_value=[ChangedFile(filename="app.py")])
    )
    await settle_with_reactions(set())
    stored = await HumanReviewRequest.get(request.id)
    assert stored is not None and stored.approved_at is None
    monkeypatch.setattr(CodeOwners, "fetch", AsyncMock(return_value=CodeOwners.parse("* @grace")))
    await settle_with_reactions(set())
    stored = await HumanReviewRequest.get(request.id)
    assert stored is not None and stored.approved_at is not None

    async def unreadable(*_: object, strict: bool = False) -> None:
        if strict:
            raise standard.RepoFileUnreadableError("unreadable")

    monkeypatch.setattr(CodeOwners, "fetch", unreadable)
    await settle_with_reactions(set())
    stored = await HumanReviewRequest.get(request.id)
    assert stored is not None and stored.approved_at is None
    monkeypatch.setattr(CodeOwners, "fetch", AsyncMock(return_value=None))
    await settle_with_reactions(set())
    stored = await HumanReviewRequest.get(request.id)
    assert stored is not None and stored.approved_at is not None
    monkeypatch.setattr(CodeOwners, "fetch", AsyncMock(return_value=CodeOwners.parse("* @ada")))
    await settle_with_reactions(set())

    snapshot.check_state = "failure"
    await settle_with_reactions(set())
    snapshot.mergeable = False
    snapshot.mergeable_state = "dirty"
    await settle_with_reactions({"construction"})
    snapshot.mergeable = True
    snapshot.mergeable_state = "clean"
    await settle_with_reactions(set())
    snapshot.check_state = "failure"
    snapshot.merged = True
    snapshot.state = "closed"
    await settle_with_reactions({"merged"})
    stored = await HumanReviewRequest.get(request.id)
    assert stored is not None and stored.state == "merged"


async def test_rate_limited_reaction_removal_retries_with_current_pr_state(
    registry_db: None, slack_api: SlackAPI
) -> None:
    pr = await PullRequest(owner="lc", repo="repo", number=7).save()
    request = await HumanReviewRequest(
        pull_request_id=pr.id,
        head_sha="abc",
        kind="posted",
        slack_channel_id="C1",
        slack_message_ts="1.0",
    ).save()
    card = ReviewCard(request)
    reactions: set[str] = set()
    throttle_removal = True
    removal_attempts = 0

    def slack_response(
        method: str, params: dict[str, str], _headers: object
    ) -> tuple[int, dict[str, object], dict[str, str]]:
        nonlocal removal_attempts
        emoji = params["name"]
        if method == "reactions.add":
            reactions.add(emoji)
        elif method == "reactions.remove":
            if emoji == "pr-queued":
                removal_attempts += 1
                if throttle_removal:
                    return 429, {"ok": False, "error": "ratelimited"}, {"Retry-After": "45"}
            if emoji not in reactions:
                return 200, {"ok": False, "error": "no_reaction"}, {}
            reactions.remove(emoji)
        return 200, {"ok": True}, {}

    slack_api.handler = slack_response
    worker = JobWorker()
    worker.register(lifecycle.POST_REACTION_JOB)(ReviewCard.retry_post_reactions)
    await card.update_post_reactions(in_merge_queue=True)
    assert reactions == {"pr-queued"}

    before = datetime.now(UTC)
    await card.update_post_reactions(in_merge_queue=False)
    await card.mark_merged()
    assert reactions == {"pr-queued"}
    assert removal_attempts == 1
    assert await worker.run_due() == 0
    jobs = await queue.find({})
    (job,) = [job for job in jobs if job.kind == lifecycle.POST_REACTION_JOB]
    assert job.key is not None and job.due_at >= before + timedelta(seconds=45)

    await queue.run_now(job.key)
    before = datetime.now(UTC)
    assert await worker.run_due() == 1
    retry = await queue.get(job.key)
    assert retry is not None and retry.due_at >= before + timedelta(seconds=45)
    assert reactions == {"pr-queued"}

    throttle_removal = False
    await queue.run_now(job.key)
    assert await worker.run_due() == 1
    assert reactions == {"merged"}
    assert await queue.get(job.key) is None


async def test_multiple_prs_clear_approval_reactions_but_keep_blockers(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = User(identities=[UserIdentity(provider="slack", external_id="U1")])
    async with postgres.session() as session:
        session.add(user)
    urls = [f"https://github.com/lc/repo/pull/{number}" for number in (7, 8)]
    requests: list[HumanReviewRequest] = []
    for number in (7, 8):
        pr = await PullRequest(owner="lc", repo="repo", number=number).save()
        requests.append(
            await HumanReviewRequest(
                pull_request_id=pr.id,
                head_sha="abc",
                kind="posted",
                requested_by_user_id=user.id,
                slack_channel_id="C1",
                slack_message_ts="1.0",
                run_config={"posted_pr_urls": urls},
            ).save()
        )
    reactions: set[str] = set()

    async def add(
        channel: str, timestamp: str, emoji: str, *, defer_on_rate_limit: bool = False
    ) -> bool:
        reactions.add(emoji)
        return True

    async def remove(
        channel: str, timestamp: str, emoji: str, *, defer_on_rate_limit: bool = False
    ) -> bool:
        reactions.discard(emoji)
        return True

    monkeypatch.setattr(lifecycle, "add_slack_reaction", add)
    monkeypatch.setattr(lifecycle, "remove_slack_reaction", remove)
    first, second = map(ReviewCard, requests)
    reactions.update({"x", "white_check_mark"})
    await first.mark_approved()
    assert "x" not in reactions
    assert "white_check_mark" not in reactions
    await second.mark_approved()
    assert "white_check_mark" not in reactions
    snapshot = PullRequestSnapshot(
        state="open",
        merged=False,
        draft=False,
        head_sha="abc",
        title="Fix",
        author="ada",
        mergeable=False,
        mergeable_state="dirty",
        check_state="failure",
        failing_checks=["unit tests"],
        unresolved_threads=0,
    )
    await first.update_blocked_reactions(snapshot)
    assert "construction" in reactions
    assert "warning" not in reactions
    snapshot.mergeable = True
    snapshot.mergeable_state = "clean"
    snapshot.check_state = "success"
    await second.update_blocked_reactions(snapshot)
    assert "construction" in reactions
    await first.update_blocked_reactions(snapshot)
    assert "construction" not in reactions
    async with HumanReviewRequest.locked(requests[1].id) as (_, row):
        assert row is not None
        row.approved_at = None
    await second.update_post_reactions()
    assert "white_check_mark" not in reactions
    snapshot.draft = True
    await second.update_blocked_reactions(snapshot)
    assert "pencil2" in reactions
    snapshot.draft = False
    await first.update_blocked_reactions(snapshot)
    assert "pencil2" in reactions
    await second.update_blocked_reactions(snapshot)
    assert "pencil2" not in reactions

    snapshot.in_merge_queue = True
    await first.update_blocked_reactions(snapshot)
    assert "pr-queued" not in reactions
    await second.update_blocked_reactions(snapshot)
    assert "pr-queued" in reactions

    snapshot.in_merge_queue = None
    await second.update_blocked_reactions(snapshot)
    assert "pr-queued" in reactions

    snapshot.in_merge_queue = False
    await second.update_blocked_reactions(snapshot)
    assert "pr-queued" not in reactions
    snapshot.in_merge_queue = True
    await second.update_blocked_reactions(snapshot)
    await first.mark_merged()
    assert "pr-queued" in reactions and "merged" not in reactions
    await second.mark_merged()
    assert "pr-queued" not in reactions and "merged" in reactions


@pytest.mark.parametrize(
    ("text", "review_channel", "watched"),
    [
        ("We’re profiling first ({link}), and I’ll follow up here.", False, False),
        ("Please review {link} when you have time.", True, True),
        ("{link}", False, True),
    ],
)
async def test_watching_a_post_requires_review_context(
    registry_db: None,
    monkeypatch: pytest.MonkeyPatch,
    github_app: AsyncMock,
    text: str,
    review_channel: bool,
    watched: bool,
) -> None:
    user = User()
    async with postgres.session() as session:
        session.add(user)
    pr = await PullRequest(owner="lc", repo="repo", number=7).save()
    details = PullRequestPayload.model_validate({"state": "open", "head": {"sha": "abc"}})
    monkeypatch.setattr(User, "for_identity", AsyncMock(return_value=user))
    monkeypatch.setattr(User, "for_login", AsyncMock(return_value=user))
    monkeypatch.setattr(posted, "in_review_channel", AsyncMock(return_value=review_channel))
    monkeypatch.setattr(posted, "record_pull_request", AsyncMock(return_value=(pr, details)))
    monkeypatch.setattr(posted.SupplementaryReviews, "start", AsyncMock())
    monkeypatch.setattr(posted, "settle", AsyncMock())

    await posted.watch_post("C1", "1.0", "U1", text.format(link=f"<{pr.url}|#7>"))

    active = await HumanReviewRequest.active_for("lc", "repo", 7)
    if watched:
        assert active is not None and active.kind == "posted"
    else:
        assert active is None


@pytest.mark.parametrize("skip", ["external_author", "already_watched"])
async def test_skipped_links_do_not_block_registered_posts_positive_reactions(
    registry_db: None, monkeypatch: pytest.MonkeyPatch, github_app: AsyncMock, skip: str
) -> None:
    monkeypatch.setattr(
        supplementary.SupplementaryReviews,
        "policies",
        AsyncMock(side_effect=RuntimeError("repository settings unavailable")),
    )
    user = User()
    async with postgres.session() as session:
        session.add(user)
    pulls = {
        number: await PullRequest(owner="lc", repo="repo", number=number).save()
        for number in (7, 8, 9)
    }
    if skip == "already_watched":
        await HumanReviewRequest(
            pull_request_id=pulls[8].id,
            head_sha="abc",
            kind="posted",
            slack_channel_id="C2",
            slack_message_ts="2.0",
        ).save()
    monkeypatch.setattr(User, "for_identity", AsyncMock(return_value=user))
    monkeypatch.setattr(
        User, "for_login", AsyncMock(side_effect=lambda _, login: user if login == "ada" else None)
    )

    async def record(pull: PullRequestClient) -> tuple[PullRequest, PullRequestPayload]:
        return pulls[pull.number], PullRequestPayload.model_validate(
            {
                "user": {"login": "external" if pull.number == 8 else "ada"},
                "state": "open",
                "head": {"sha": "abc"},
            }
        )

    monkeypatch.setattr(posted, "record_pull_request", record)
    reactions: set[str] = set()

    async def add(
        channel: str, timestamp: str, emoji: str, *, defer_on_rate_limit: bool = False
    ) -> bool:
        reactions.add(emoji)
        return True

    async def remove(
        channel: str, timestamp: str, emoji: str, *, defer_on_rate_limit: bool = False
    ) -> bool:
        reactions.discard(emoji)
        return True

    monkeypatch.setattr(lifecycle, "add_slack_reaction", add)
    monkeypatch.setattr(lifecycle, "remove_slack_reaction", remove)
    requests: list[HumanReviewRequest] = []
    approved_after_settle: list[bool] = []

    async def settle(request: HumanReviewRequest) -> bool:
        requests.append(request)
        await ReviewCard(request).mark_approved()
        approved_after_settle.append("white_check_mark" in reactions)
        return True

    monkeypatch.setattr(posted, "settle", settle)
    await posted.watch_post("C1", "1.0", "U1", " ".join(pr.url for pr in pulls.values()))
    assert [request.pull_request.number for request in requests] == [7, 9]
    assert approved_after_settle == [False, False]
    await ReviewCard(requests[0]).mark_merged()
    assert "merged" not in reactions
    await ReviewCard(requests[1]).mark_merged()
    assert "merged" in reactions


async def test_each_owned_path_needs_an_approval_including_team_owners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openswe.github import codeowners

    monkeypatch.setattr(codeowners, "team_members", AsyncMock(return_value=["Grace"]))
    owners = CodeOwners.parse("* @ada\n/api/ @lc/backend @bob\n/docs/\n")
    paths = ["app.py", "api/routes.py", "docs/guide.md"]
    assert not await owners.approved_by(paths, {"ada"})
    assert not await owners.approved_by(paths, {"grace"})
    assert await owners.approved_by(paths, {"ADA", "grace"})
    assert await owners.approved_by(paths, {"ada", "bob"})


async def test_retirement_clears_in_flight_and_stale_blockers(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    pr = await PullRequest(owner="lc", repo="repo", number=7).save()
    request = await HumanReviewRequest(
        pull_request_id=pr.id,
        head_sha="abc",
        kind="posted",
        slack_channel_id="C1",
        slack_message_ts="1.0",
    ).save()
    snapshot = PullRequestSnapshot(
        state="open",
        merged=False,
        draft=False,
        head_sha="abc",
        title="Fix",
        author="ada",
        mergeable=False,
        mergeable_state="dirty",
        check_state="failure",
        unresolved_threads=0,
    )
    adding = asyncio.Event()
    release = asyncio.Event()
    retiring = asyncio.Event()
    reactions: set[str] = set()

    async def add(
        channel: str, timestamp: str, emoji: str, *, defer_on_rate_limit: bool = False
    ) -> bool:
        adding.set()
        await release.wait()
        reactions.add(emoji)
        return True

    async def remove(
        channel: str, timestamp: str, emoji: str, *, defer_on_rate_limit: bool = False
    ) -> bool:
        reactions.discard(emoji)
        return True

    async def retire() -> None:
        retiring.set()
        await ReviewCard(request).retire("merged", "merged")

    monkeypatch.setattr(lifecycle, "add_slack_reaction", add)
    monkeypatch.setattr(lifecycle, "remove_slack_reaction", remove)
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(ReviewCard(request).update_blocked_reactions(snapshot))
        await asyncio.wait_for(adding.wait(), timeout=5)
        tasks.create_task(retire())
        await retiring.wait()
        release.set()
    assert not reactions & {"warning", "construction"}
    await ReviewCard(request).update_blocked_reactions(snapshot)
    assert not reactions & {"warning", "construction"}


async def test_a_new_request_is_saved_without_reading_it_back_first(
    registry_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    pr = await PullRequest(owner="lc", repo="repo", number=7, author="ada").save()
    events: list[str] = []

    async def log_event(_: HumanReviewRequest, event_type: str, **details: object) -> None:
        events.append(event_type)

    monkeypatch.setattr(HumanReviewRequest, "log_event", log_event)
    get = AsyncMock(wraps=HumanReviewRequest.get)
    monkeypatch.setattr(HumanReviewRequest, "get", get)

    request = await HumanReviewRequest(
        pull_request_id=pr.id, head_sha="abc", kind="standard"
    ).save()
    get.assert_not_awaited()
    request.slack_message_ts = "1.0"
    await request.save()

    # A stored one is still compared with what is stored, to log what changed.
    get.assert_awaited_once()
    assert events == ["request.created", "request.updated"]
