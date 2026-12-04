import json
from dataclasses import replace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks

from openswe.github.pull_request_status import PullRequestClient
from openswe.github.pull_requests import PullRequest
from openswe.human_review import offer
from openswe.human_review.offer import GET_REVIEWED
from openswe.human_review.requests import HumanReviewRequest
from openswe.slack import events as slack_events
from openswe.slack import suggested_actions
from openswe.slack.client import GitHubPrRef
from openswe.slack.payloads import SlackButtonValue, SlackChannelContext, SlackInteraction
from openswe.slack.request import SlackRequest
from openswe.users import User
from openswe.webhooks import common


@pytest.mark.parametrize("poster", ["author", "other", "unlinked"])
async def test_review_suggestion_only_for_the_linked_prs_author(
    monkeypatch: pytest.MonkeyPatch, github_app: AsyncMock, poster: str
) -> None:
    author_id = uuid4()
    monkeypatch.setattr(offer, "skip_on_preview", lambda _: False)
    monkeypatch.setattr(
        User,
        "for_identity",
        AsyncMock(
            return_value=None
            if poster == "unlinked"
            else User(id=author_id if poster == "author" else uuid4())
        ),
    )
    monkeypatch.setattr(User, "for_login", AsyncMock(return_value=User(id=author_id)))
    monkeypatch.setattr(HumanReviewRequest, "active_for", AsyncMock(return_value=None))
    monkeypatch.setattr(PullRequest, "get", AsyncMock(return_value=None))
    monkeypatch.setattr(
        PullRequestClient,
        "pull",
        AsyncMock(
            return_value={
                "user": {"login": "ada"},
                "state": "open",
                "draft": False,
                "head": {"sha": "abc"},
            }
        ),
    )
    monkeypatch.setattr(PullRequestClient, "reviews", AsyncMock(return_value=[]))
    send = AsyncMock()
    monkeypatch.setattr(suggested_actions, "post_slack_ephemeral_message", send)
    ref = GitHubPrRef("lc", "repo", 7, "https://github.com/lc/repo/pull/7")

    await offer.offer_review("C1", "100.000001", "", "U1", ref)

    if poster == "author":
        send.assert_awaited_once()
        assert send.await_args.args[:2] == ("C1", "U1")
        assert ref.url in send.await_args.args[2]
    else:
        send.assert_not_awaited()


class _Tasks:
    def __init__(self) -> None:
        self.tasks: list[tuple[Any, tuple[Any, ...]]] = []

    def add_task(self, func: Any, *args: Any) -> None:
        self.tasks.append((func, args))


@pytest.mark.parametrize("stale", [False, True])
async def test_accepting_a_suggestion_asks_the_slack_threads_agent_once(
    monkeypatch: pytest.MonkeyPatch, stale: bool
) -> None:
    monkeypatch.setitem(
        suggested_actions._ACTIONS,
        GET_REVIEWED.kind,
        replace(
            GET_REVIEWED,
            unavailable_reason=AsyncMock(return_value="Already reviewed." if stale else None),
        ),
    )
    slack_events.reset_slack_event_claims()
    monkeypatch.setattr(slack_events, "_claim_remotely", AsyncMock(return_value=True))
    respond = AsyncMock(return_value=True)
    monkeypatch.setattr(suggested_actions, "respond_to_slack_interaction", respond)
    monkeypatch.setattr(suggested_actions, "is_listening_channel", AsyncMock(return_value=False))
    monkeypatch.setattr(
        common, "resolve_slack_channel_context", AsyncMock(return_value=SlackChannelContext())
    )
    monkeypatch.setattr(common, "resolve_slack_thread_id", AsyncMock(return_value="t1"))
    monkeypatch.setattr(common, "get_slack_repo_config", AsyncMock(return_value=None))
    value = {
        "type": suggested_actions.BUTTON_TYPE,
        "action": "accept",
        "kind": GET_REVIEWED.kind,
        "thread_ts": "100.000001",
        "subject": "https://github.com/lc/repo/pull/7",
    }
    interaction = cast(
        SlackInteraction,
        SlackInteraction.parse(
            {
                "type": "block_actions",
                "response_url": "https://hooks.slack.com/actions/T/1/x",
                "channel": {"id": "C1"},
                "user": {"id": "U1"},
                "container": {"type": "message", "is_ephemeral": True},
                "actions": [{"action_id": "x", "value": json.dumps(value), "action_ts": "200.5"}],
            }
        ),
    )
    button = cast(SlackButtonValue, SlackButtonValue.parse(value))
    tasks = _Tasks()

    for _ in range(2):
        await suggested_actions.handle_button(interaction, button, cast(BackgroundTasks, tasks))

    assert respond.await_args.args[1]["blocks"] == []
    if stale:
        assert tasks.tasks == []
        assert respond.await_args.args[1]["text"] == "Already reviewed."
        return
    assert len(tasks.tasks) == 1
    request = cast(SlackRequest, tasks.tasks[0][1][0])
    assert (request.channel_id, request.thread_ts, request.thread_id) == ("C1", "100.000001", "t1")
    assert request.event_ts == "200.5"
    assert request.text == "Get https://github.com/lc/repo/pull/7 reviewed."
    assert "<@U1>" in request.turn_context
