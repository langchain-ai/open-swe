from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import HumanMessage
from runtime_api.provenance import Provenance

from openswe.github.pull_request_status import PullRequestClient
from openswe.review.reviews import PendingReview
from openswe.run_auth import RunAuth, RunOwner, RunPerson
from openswe.tools.add_review_comment import add_review_comment

ALICE = "11111111-1111-4111-8111-111111111111"
BOB = "22222222-2222-4222-8222-222222222222"


def _config(review_page: str | None = "https://github.com/acme/app/pull/7") -> dict[str, object]:
    return {
        "configurable": {
            "thread_id": "thread-1",
            "github_login": "alice",
            "repo": {"owner": "acme", "name": "app"},
            "pr_number": 7,
            "review_page_message_id": "review-message",
            **({"review_page_pr_url": review_page} if review_page else {}),
        }
    }


def _signed(*, sender: str | None = ALICE) -> RunAuth:
    return RunAuth(
        thread_id="thread-1",
        person=RunPerson(user_id=ALICE, github_login="alice"),
        owner=RunOwner(type="user", user_id=BOB),
        sender_user_id=sender,
    )


def _message(sender: str, message_id: str) -> HumanMessage:
    return HumanMessage(
        id=message_id,
        content="Review feedback",
        additional_kwargs=Provenance.received("human", f"user:{sender}", "web").stamp(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("review_page", [None, "https://github.com/acme/app/pull/8"])
async def test_acts_only_on_a_message_from_the_pull_requests_review_page(
    review_page: str | None,
) -> None:
    as_user = AsyncMock()
    with (
        patch("openswe.run_config.get_config", return_value=_config(review_page)),
        patch("openswe.tools.add_review_comment.GitHubClient.as_user", as_user),
        RunAuth.bind(_signed()),
    ):
        result = await add_review_comment(
            file="a.py", line=3, body="Nit", messages=[_message(ALICE, "review-message")]
        )

    assert result["added"] is False
    assert "review page" in str(result["error"])
    as_user.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("signed", [None, _signed(sender=BOB), _signed(sender=None)])
async def test_never_comments_as_anyone_but_the_messages_sender(signed: RunAuth | None) -> None:
    as_user = AsyncMock()
    with (
        patch("openswe.run_config.get_config", return_value=_config()),
        patch("openswe.tools.add_review_comment.GitHubClient.as_user", as_user),
        RunAuth.bind(signed),
    ):
        result = await add_review_comment(
            file="a.py", line=3, body="Nit", messages=[_message(ALICE, "review-message")]
        )

    assert result["added"] is False
    assert "propose_review_comment" in str(result["error"])
    as_user.assert_not_called()


@pytest.mark.asyncio
async def test_never_drafts_a_review_as_robin_when_the_person_has_no_github_token() -> None:
    create_review = AsyncMock()
    with (
        patch("openswe.run_config.get_config", return_value=_config()),
        patch("openswe.tools.add_review_comment.require_repo_access_for_user", AsyncMock()),
        patch("openswe.dashboard.profiles.get_valid_access_token", AsyncMock(return_value=None)),
        patch.object(PullRequestClient, "create_review", create_review),
        RunAuth.bind(_signed()),
    ):
        result = await add_review_comment(
            file="a.py", line=3, body="Nit", messages=[_message(ALICE, "review-message")]
        )

    assert result["added"] is False
    assert "alice must sign in" in str(result["error"])
    create_review.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("follow_up_sender", [None, BOB, ALICE])
async def test_review_comment_requires_the_original_review_page_message(
    follow_up_sender: str | None,
) -> None:
    messages = [_message(ALICE, "review-message")]
    if follow_up_sender is not None:
        messages.append(_message(follow_up_sender, "steered-message"))
    add = AsyncMock(return_value=PendingReview(id=1, node_id="review"))
    with (
        patch("openswe.run_config.get_config", return_value=_config()),
        patch("openswe.tools.add_review_comment.require_repo_access_for_user", AsyncMock()),
        patch("openswe.dashboard.profiles.get_valid_access_token", AsyncMock(return_value="token")),
        patch.object(PendingReview, "add_comment", add),
        RunAuth.bind(_signed()),
    ):
        result = await add_review_comment(file="a.py", line=3, body="Nit", messages=messages)

    if follow_up_sender is None:
        assert result["added"] is True
        assert result["login"] == "alice"
    else:
        assert result["added"] is False
        assert "propose_review_comment" in str(result["error"])
        add.assert_not_awaited()
