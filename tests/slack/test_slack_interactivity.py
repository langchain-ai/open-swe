import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from fastapi import BackgroundTasks, HTTPException, Request

from openswe.mcp import cards
from openswe.mcp.choices import McpChoice
from openswe.prompts import prompt
from openswe.slack import mcp_choices, retry, workflow_approval
from openswe.slack import routes as slack_routes
from openswe.slack.blocks import option_actions
from openswe.slack.payloads import SlackBlockAction, SlackChannelContext, SlackInteraction
from openswe.slack.webhook import SlackAuthorization
from openswe.threads.identity import ThreadIdentity
from openswe.users import User
from tests.conftest import MemoryEventClaims
from tests.mcp_helpers import memory_mcp_choices

pytestmark = pytest.mark.usefixtures("registry_db")


@pytest.fixture(autouse=True)
def _backend_acts_on_clicks(monkeypatch: pytest.MonkeyPatch) -> None:
    """These drive the backend's own handling of a click, which ``act_on_slack_click``
    runs for each click MDA's Slack channel hands it."""
    monkeypatch.setattr(slack_routes, "_answers_slack", lambda _interaction: True)


def _request(payload: dict[str, Any]) -> Request:
    body = urlencode({"payload": json.dumps(payload)}).encode()

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/webhooks/slack/interactivity",
            "headers": [],
        },
        receive,
    )


@pytest.mark.asyncio
async def test_explain_shortcut_preserves_selected_message_and_private_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(slack_routes.common, "verify_slack_signature", lambda **_kwargs: True)
    process = AsyncMock()
    monkeypatch.setattr(slack_routes, "process_slack_ask", process)
    background = BackgroundTasks()
    payload = {
        "type": "message_action",
        "callback_id": "open_swe_explain",
        "trigger_id": "trigger-1",
        "response_url": "https://hooks.slack.com/actions/T1/1/x",
        "team": {"id": "T1"},
        "channel": {"id": "C1"},
        "user": {"id": "U1"},
        "message": {"ts": "2.0", "thread_ts": "1.0", "text": "Ship the migration"},
    }

    assert await slack_routes.slack_interactivity(_request(payload), background) == {}
    await background()

    selected = process.await_args.args[0]
    assert selected.selected_message == "Ship the migration"
    assert selected.user_id == "U1"
    assert selected.response_url == payload["response_url"]
    assert selected.message_ts == "2.0"
    assert not selected.by_the_way


def _option_payload() -> dict[str, Any]:
    action = {
        "action_id": "open_swe_option_select_1",
        "action_ts": "3.0",
        "text": {"type": "plain_text", "text": "Option B"},
        "value": json.dumps({"type": "open_swe_option", "response": "Option B"}),
    }
    return {
        "actions": [action],
        "channel": {"id": "C1"},
        "message": {
            "ts": "2.0",
            "thread_ts": "1.0",
            "text": "Pick one",
            "blocks": [
                {"type": "section", "text": {"type": "mrkdwn", "text": "Pick one"}},
                {"type": "actions", "elements": [action]},
                {
                    "type": "context",
                    "elements": [{"type": "mrkdwn", "text": "Open in Robin"}],
                },
            ],
        },
        "user": {"id": "U1"},
    }


@pytest.mark.asyncio
async def test_selected_option_updates_original_message(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = _option_payload()
    update = AsyncMock(return_value=None)
    monkeypatch.setattr(slack_routes.common, "update_slack_message", update)

    await slack_routes._update_selected_option_message(
        SlackInteraction.model_validate(payload),
        SlackBlockAction.model_validate(payload["actions"][0]),
        "Option B",
    )

    update.assert_awaited_once_with(
        "C1",
        "2.0",
        "Pick one",
        blocks=[
            {"type": "section", "text": {"type": "mrkdwn", "text": "Pick one"}},
            {
                "type": "context",
                "elements": [{"type": "plain_text", "text": "Selected: Option B"}],
            },
            {
                "type": "context",
                "elements": [{"type": "mrkdwn", "text": "Open in Robin"}],
            },
        ],
    )


@pytest.mark.asyncio
async def test_external_channel_interaction_is_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _option_payload()
    lookup = AsyncMock(return_value="thread-1")
    monkeypatch.setattr(slack_routes.common, "verify_slack_signature", lambda **_kwargs: True)
    monkeypatch.setattr(slack_routes.common, "lookup_slack_thread_id", lookup)
    monkeypatch.setattr(
        slack_routes.common,
        "resolve_slack_channel_context",
        AsyncMock(return_value=SlackChannelContext(is_ext_shared=True)),
    )
    background_tasks = BackgroundTasks()

    result = await slack_routes.slack_interactivity(_request(payload), background_tasks)

    assert result == {"status": "ignored", "reason": "Slack channel is not eligible"}
    assert background_tasks.tasks == []
    lookup.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("recipient", [None, "U1", "U2"])
async def test_option_interaction_schedules_update_only_for_authorized_actor(
    monkeypatch: pytest.MonkeyPatch,
    recipient: str | None,
) -> None:
    payload = _option_payload()
    response = "Option B (K7M)" if recipient else "Option B"
    actions = option_actions(
        ["Option B"], user_id=recipient, responses={"Option B": response} if recipient else None
    )
    action = actions[0]["elements"][0]
    payload["actions"][0]["value"] = action["value"]
    payload["message"]["blocks"][1]["elements"][0]["value"] = action["value"]
    notify = AsyncMock()
    repo = AsyncMock(return_value={"owner": "langchain-ai", "name": "open-swe"})
    monkeypatch.setattr(slack_routes.common, "post_slack_ephemeral_message", notify)
    update = AsyncMock()
    process = AsyncMock()
    monkeypatch.setattr(slack_routes.common, "verify_slack_signature", lambda **_kwargs: True)
    monkeypatch.setattr(
        slack_routes.common, "lookup_slack_thread_id", AsyncMock(return_value="thread-1")
    )
    monkeypatch.setattr(
        slack_routes.common,
        "resolve_slack_channel_context",
        AsyncMock(
            return_value=SlackChannelContext(
                name="proj-open-swe", is_ext_shared=False, is_pending_ext_shared=False
            )
        ),
    )
    monkeypatch.setattr(slack_routes.common, "get_slack_repo_config", repo)
    monkeypatch.setattr(slack_routes, "_update_selected_option_message", update)
    monkeypatch.setattr(slack_routes.service, "process_slack_mention", process)
    background_tasks = BackgroundTasks()

    result = await slack_routes.slack_interactivity(_request(payload), background_tasks)

    if recipient == "U2":
        assert result == {
            "status": "ignored",
            "reason": "Only the choice recipient can select an option",
        }
        assert background_tasks.tasks == []
        repo.assert_not_awaited()
        update.assert_not_awaited()
        process.assert_not_awaited()
        notify.assert_awaited_once_with(
            "C1", "U1", "This choice is for someone else. No action was taken.", thread_ts="1.0"
        )
        return
    notify.assert_not_awaited()
    assert result == {"status": "accepted", "message": "Slack option queued"}
    assert [task.func for task in background_tasks.tasks] == [update, process]
    await background_tasks()
    update.assert_awaited_once_with(
        SlackInteraction.model_validate(payload),
        SlackBlockAction.model_validate(payload["actions"][0]),
        "Option B",
    )
    process.assert_awaited_once()
    request = process.await_args.args[0]
    assert (request.user_id, request.text, request.thread_id) == ("U1", response, "thread-1")
    assert request.option_selection is True
    assert repo.await_args.kwargs["slack_user_id"] == "U1"


@pytest.mark.parametrize(
    "channel_id,thread_ts,message_ts",
    [("C1", "1.0", "1.5"), ("C1", "0", "1.5"), ("D1", "0", "1.5"), ("C1", "1.0", "")],
)
async def test_retry_is_channel_scoped_and_dispatches_only_once(
    monkeypatch: pytest.MonkeyPatch,
    memory_event_claims: MemoryEventClaims,
    channel_id: str,
    thread_ts: str,
    message_ts: str,
) -> None:
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "retry-test-secret-at-least-32-bytes")
    context = SlackChannelContext(is_ext_shared=False, is_pending_ext_shared=False)
    monkeypatch.setattr(slack_routes.common, "verify_slack_signature", lambda **_kwargs: True)
    monkeypatch.setattr(
        slack_routes.common, "resolve_slack_channel_context", AsyncMock(return_value=context)
    )
    monkeypatch.setattr(
        slack_routes.common, "resolve_slack_thread_id", AsyncMock(return_value="thread-1")
    )
    repo = AsyncMock(return_value=None)
    monkeypatch.setattr(slack_routes.common, "get_slack_repo_config", repo)
    monkeypatch.setattr(retry, "is_listening_channel", AsyncMock(return_value=False))
    update = AsyncMock()
    monkeypatch.setattr(slack_routes.common, "update_slack_message", update)
    notify = AsyncMock()
    monkeypatch.setattr(retry, "post_slack_ephemeral_message", notify)
    fetch = AsyncMock(return_value={"user": "U1", "text": "Fix the bug", "ts": message_ts})
    monkeypatch.setattr(retry, "fetch_slack_thread_message_by_ts", fetch)
    monkeypatch.setattr(retry, "fetch_slack_message_by_ts", fetch)
    process = AsyncMock()
    monkeypatch.setattr(slack_routes.service, "process_slack_mention", process)
    retry_request = retry.SlackRetry(
        channel_id=channel_id,
        thread_ts=thread_ts,
        user_id="U1",
        message_ts=message_ts,
        nonce="failure-1",
    )
    blocks = retry_request.blocks("Unexpected error")
    assert blocks is not None
    payload = _option_payload()
    payload["channel"]["id"] = "C-other"
    payload["actions"][0]["value"] = blocks[1]["elements"][0]["value"]
    payload["message"]["blocks"] = blocks
    payload["user"]["id"] = "U2"
    background = BackgroundTasks()
    assert (await slack_routes.slack_interactivity(_request(payload), background)).get(
        "status"
    ) == "ignored"
    assert not background.tasks
    update.assert_not_awaited()
    notify.assert_awaited_once()

    payload["channel"]["id"] = channel_id
    assert (await slack_routes.slack_interactivity(_request(payload), background)).get(
        "status"
    ) == "accepted"
    await background()
    assert process.await_args is not None
    request = process.await_args.args[0]
    assert request.user_id == "U2"
    assert request.target.user_id == "U1"
    assert repo.await_args.kwargs["slack_user_id"] == "U2"
    assert request.thread_ts == thread_ts
    assert request.text == ("Fix the bug" if message_ts else "Retry")
    assert request.turn_context == ("" if message_ts else retry.prompt("runs/slack-retry").strip())
    assert request.event_ts != message_ts
    assert request.original_message_ts == message_ts
    assert request.source_message_ts == message_ts
    assert request.explicit_request
    assert request.concierge_mode == (channel_id.startswith("D") and thread_ts == "0")
    assert (await slack_routes.slack_interactivity(_request(payload), BackgroundTasks())).get(
        "status"
    ) == "ignored"
    process.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("location", "identity", "state", "approved"),
    [
        ("coordinator", "owner", "pending", True),
        ("legacy", "owner", "pending", True),
        ("dm", "owner", "pending", True),
        # An earlier approval's retry is still queued and pushes this one too.
        ("queued", "owner", "pending", True),
        ("dm-reject", "owner", "pending", False),
        ("unrelated", "owner", "pending", False),
        ("unmapped", "owner", "pending", False),
        ("wrong-dm", "owner", "pending", False),
        ("coordinator", "other", "pending", False),
        ("coordinator", "unlinked", "pending", False),
        ("coordinator", "revoked", "pending", False),
        ("dm-reject", "revoked", "pending", False),
        # Cancelling needs no GitHub token; approving still does.
        ("dm-reject", "tokenless", "pending", False),
        ("coordinator", "tokenless", "pending", False),
        ("bot", "owner", "pending", False),
        ("coordinator", "owner", "approved", False),
        ("coordinator", "owner", "rejected", False),
    ],
)
async def test_workflow_approval_requires_owner_and_authorized_card_location(
    monkeypatch: pytest.MonkeyPatch,
    location: str,
    identity: str,
    state: str,
    approved: bool,
) -> None:
    payload = _option_payload()
    is_dm = location in {"dm", "dm-reject", "wrong-dm"}
    target = "coordinator" if location in {"legacy", "queued"} else "worker"
    button = {
        "type": "workflow_push_approval",
        "action": "reject" if location == "dm-reject" else "approve",
        "fingerprint": "fp",
    }
    if location != "legacy":
        button["thread_id"] = target
    payload["actions"][0]["value"] = json.dumps(button)
    metadata = {"source": "slack", "owner_login": "owner", "visibility": "private"}
    if location == "bot":
        metadata["trigger_kind"] = "slack_bot"
    decide = AsyncMock(return_value=({"status": "approved" if approved else "rejected"}, True))
    dispatch = AsyncMock()
    confirm = AsyncMock()
    note = AsyncMock()
    update = AsyncMock()
    monkeypatch.setattr(slack_routes.common, "verify_slack_signature", lambda **_kwargs: True)
    monkeypatch.setattr(
        slack_routes.common,
        "resolve_slack_channel_context",
        AsyncMock(
            return_value=SlackChannelContext(
                is_im=is_dm, is_ext_shared=False, is_pending_ext_shared=False
            )
        ),
    )
    monkeypatch.setattr(User, "concierge_mode_for_slack", AsyncMock(return_value=is_dm))
    monkeypatch.setattr(
        SlackAuthorization,
        "resolve",
        AsyncMock(
            return_value=SlackAuthorization("U1", User(), None, "revoked")
            if identity == "revoked"
            else SlackAuthorization("U1", None, None, "unlinked")
            if identity == "unlinked"
            else SlackAuthorization("U1", User(), ThreadIdentity("owner"), github_available=False)
            if identity == "tokenless"
            else SlackAuthorization("U1", User(), ThreadIdentity(identity))
        ),
    )
    monkeypatch.setattr(
        workflow_approval,
        "lookup_slack_thread_id",
        AsyncMock(
            return_value=None
            if location == "unmapped"
            else "unrelated"
            if location == "unrelated"
            else "coordinator"
        ),
    )
    monkeypatch.setattr(
        workflow_approval, "fetch_thread_metadata", AsyncMock(return_value=metadata)
    )
    monkeypatch.setattr(
        workflow_approval,
        "open_dm",
        AsyncMock(return_value="wrong" if location == "wrong-dm" else "C1"),
    )
    monkeypatch.setattr(
        workflow_approval.TaskMembership,
        "context_for_thread",
        AsyncMock(
            return_value=SimpleNamespace(
                task=SimpleNamespace(
                    coordinator_thread_id=None if location == "unmapped" else "coordinator"
                )
            )
        ),
    )
    monkeypatch.setattr(
        workflow_approval,
        "get_workflow_push_approvals",
        AsyncMock(return_value={"fp": {"status": state}}),
    )
    monkeypatch.setattr(workflow_approval, "decide_workflow_push_approval", decide)
    monkeypatch.setattr(workflow_approval, "dispatch_followup", dispatch)
    queued = AsyncMock(return_value=location == "queued")
    monkeypatch.setattr(
        workflow_approval,
        "RUNTIMES",
        SimpleNamespace(
            mda_runtime_of=AsyncMock(return_value=SimpleNamespace(has_queued_run=queued))
        ),
    )
    monkeypatch.setattr(workflow_approval, "post_slack_ephemeral_message", confirm)
    monkeypatch.setattr(workflow_approval, "note_for_concierge", note)
    monkeypatch.setattr(workflow_approval, "update_slack_message", update)
    background = BackgroundTasks()

    result = await slack_routes.slack_interactivity(_request(payload), background)
    await background()

    accepted = approved or (location == "dm-reject" and identity in {"owner", "tokenless"})
    assert result["status"] == ("accepted" if accepted else "ignored")
    if not accepted:
        decide.assert_not_awaited()
        dispatch.assert_not_awaited()
        update.assert_not_awaited()
        return
    worker = target != "coordinator"
    decide.assert_awaited_once_with(
        target, "fp", approved=approved, actor="owner", queue_worker_retry=worker
    )
    assert confirm.await_args.args[:2] == ("C1", "U1")
    if is_dm:
        note.assert_awaited_once()
    if location == "queued" or worker:
        dispatch.assert_not_awaited()
    elif approved:
        assert dispatch.await_args.args[:2] == (target, metadata)
        assert dispatch.await_args.kwargs == {
            "github_login": "owner",
            "multitask_strategy": "enqueue",
        }
    else:
        dispatch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("clicker", ["unlinked", "tokenless", "no_repo_access", "linked"])
async def test_pr_handoff_opens_the_draft_as_a_linked_clicker_once(
    monkeypatch: pytest.MonkeyPatch, memory_event_claims: MemoryEventClaims, clicker: str
) -> None:
    from openswe.slack import pr_handoff

    context = SlackChannelContext(is_ext_shared=False, is_pending_ext_shared=False)
    monkeypatch.setattr(slack_routes.common, "verify_slack_signature", lambda **_kwargs: True)
    monkeypatch.setattr(
        slack_routes.common, "resolve_slack_channel_context", AsyncMock(return_value=context)
    )
    monkeypatch.setattr(
        slack_routes.common, "resolve_slack_thread_id", AsyncMock(return_value="thread-1")
    )
    monkeypatch.setattr(slack_routes.common, "get_slack_repo_config", AsyncMock(return_value=None))
    monkeypatch.setattr(pr_handoff, "is_listening_channel", AsyncMock(return_value=True))
    update = AsyncMock()
    monkeypatch.setattr(slack_routes.common, "update_slack_message", update)
    notify = AsyncMock()
    monkeypatch.setattr(pr_handoff, "post_slack_ephemeral_message", notify)
    link_prompt = AsyncMock()
    monkeypatch.setattr(slack_routes.service.common, "post_account_link_prompt", link_prompt)
    monkeypatch.setattr(
        SlackAuthorization,
        "resolve",
        AsyncMock(
            return_value=SlackAuthorization("U2", None, None, "unlinked")
            if clicker == "unlinked"
            else SlackAuthorization("U2", User(), ThreadIdentity("bob"), github_available=False)
            if clicker == "tokenless"
            else SlackAuthorization("U2", User(), ThreadIdentity("bob"))
        ),
    )
    monkeypatch.setattr(
        pr_handoff.PrHandoff,
        "visible_to",
        AsyncMock(return_value=clicker != "no_repo_access"),
    )
    process = AsyncMock()
    monkeypatch.setattr(slack_routes.service, "process_slack_mention", process)
    handoff = pr_handoff.PrHandoff(
        channel_id="C1",
        thread_ts="1.0",
        owner="langchain-ai",
        repo="langchainplus",
        head="robin/fix",
        base="main",
        nonce="n1",
    )
    blocks = handoff.blocks()
    payload = _option_payload()
    payload["actions"][0] = blocks[1]["elements"][0] | {"action_ts": "3.0"}
    payload["message"]["blocks"] = blocks
    payload["user"]["id"] = "U2"
    payload["team"] = {"id": "T1"}

    background = BackgroundTasks()
    response = await slack_routes.slack_interactivity(_request(payload), background)

    if clicker != "linked":
        assert response.get("status") == "ignored"
        assert not background.tasks
        update.assert_not_awaited()
        assert (link_prompt.await_count, notify.await_count) == (
            (1, 0) if clicker == "unlinked" else (0, 1)
        )
        assert not memory_event_claims.held
        return
    assert response.get("status") == "accepted"
    await background()
    request = process.await_args.args[0]
    assert request.user_id == "U2"
    assert request.option_selection and request.explicit_request
    assert request.thread_ts == "1.0" and request.team_id == "T1"
    assert "langchain-ai/langchainplus:robin/fix" in request.text
    assert "<@U2>" in request.turn_context
    assert request.pr_handoff is not None
    assert request.pr_handoff.allows(
        owner="langchain-ai", repo="langchainplus", head="robin/fix", base="main"
    )
    assert not [b for b in update.await_args.kwargs["blocks"] if b.get("type") == "actions"]
    second = await slack_routes.slack_interactivity(_request(payload), BackgroundTasks())
    assert second.get("status") == "ignored"
    process.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "approver",
        "someone_else",
        "forged",
        "unpostable",
        "moved",
        "external",
        "private",
        "unlinked",
        "unlinked_removed",
        "unlinked_left_channel",
    ],
)
async def test_thread_reply_posts_once_verbatim_for_its_approver(
    monkeypatch: pytest.MonkeyPatch, memory_event_claims: MemoryEventClaims, case: str
) -> None:
    from openswe.slack import thread_reply
    from openswe.slack.tools import offer_thread_reply

    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "test-secret")
    context = SlackChannelContext(is_ext_shared=False, is_pending_ext_shared=False)
    monkeypatch.setattr(slack_routes.common, "verify_slack_signature", lambda **_kwargs: True)
    destination_channel = SlackChannelContext(
        is_ext_shared=case == "external",
        is_pending_ext_shared=False,
        is_private=case == "private",
    )
    monkeypatch.setattr(
        slack_routes.common,
        "resolve_slack_channel_context",
        AsyncMock(
            side_effect=lambda channel, **_: destination_channel if channel == "C9" else context
        ),
    )
    approver = User(id="00000000-0000-0000-0000-000000000001")
    clicker, login = (
        (User(id="00000000-0000-0000-0000-000000000002"), "eve")
        if case == "someone_else"
        else (approver, "mdrxy")
    )
    monkeypatch.setattr(
        SlackAuthorization,
        "resolve",
        AsyncMock(return_value=SlackAuthorization("U1", clicker, ThreadIdentity(login))),
    )
    location = {"channel_id": "C9", "thread_ts": "9.5" if case == "moved" else "9.0"}
    destination = SimpleNamespace(
        metadata={"source": "slack", "source_context": {"slack_thread": location}}
    )
    monkeypatch.setattr(thread_reply.THREADS, "get", AsyncMock(return_value=destination))
    postable = AsyncMock(side_effect=HTTPException(403) if case == "unpostable" else None)
    monkeypatch.setattr(thread_reply, "assert_thread_postable", postable)
    monkeypatch.setattr(thread_reply, "update_slack_message", AsyncMock())
    notify = AsyncMock()
    monkeypatch.setattr(thread_reply, "post_slack_ephemeral_message", notify)
    monkeypatch.setattr(slack_routes.common, "post_slack_ephemeral_message", notify)
    post = AsyncMock(return_value=True)
    has_member = AsyncMock(return_value=False)
    monkeypatch.setattr(thread_reply.SlackChannel, "has_member", has_member)
    monkeypatch.setattr(thread_reply, "post_slack_thread_reply", post)
    concierge = AsyncMock()
    monkeypatch.setattr(thread_reply, "note_for_concierge", concierge)
    text = "Hi <@U9>, add /model:perf to **ship** it."
    unlinked = case.startswith("unlinked")
    thread_ts = "1797000000.000001" if unlinked else "9.0"
    if unlinked:
        root_url = "https://example.slack.com/archives/C9/p1797000000000001"
        reply_ts = "1797000000.000002"
        forwarded_url = "https://example.slack.com/archives/C9/p1797000000000002"
        if case != "unlinked":
            forwarded_url += "?thread_ts=" + thread_ts
        lookup = AsyncMock(return_value=None)
        monkeypatch.setattr(thread_reply, "lookup_slack_thread_id", lookup)
        monkeypatch.setattr(offer_thread_reply, "lookup_slack_thread_id", lookup)
        monkeypatch.setattr(offer_thread_reply, "get_config", lambda: {})
        monkeypatch.setattr(
            offer_thread_reply,
            "resolve_thread_actor",
            AsyncMock(return_value=SimpleNamespace(login=login)),
        )
        monkeypatch.setattr(
            ThreadIdentity,
            "user",
            AsyncMock(return_value=SimpleNamespace(id=approver.id, slack_user_id="U1")),
        )
        monkeypatch.setattr(
            offer_thread_reply, "get_slack_permalink", AsyncMock(return_value=root_url)
        )
        monkeypatch.setattr(
            offer_thread_reply,
            "fetch_slack_thread_message_by_ts",
            AsyncMock(return_value={"ts": reply_ts, "thread_ts": thread_ts}),
        )
        parent = AsyncMock(return_value={"ts": thread_ts, "thread_ts": thread_ts})
        monkeypatch.setattr(thread_reply, "fetch_slack_thread_message_by_ts", parent)
        has_member.return_value = True
        preview = AsyncMock(return_value={"success": True})
        monkeypatch.setattr(offer_thread_reply, "send_slack_reply", preview)
        with monkeypatch.context() as patch:
            slack = AsyncMock()
            slack.conversations_replies.return_value = {
                "messages": [{"ts": reply_ts, "thread_ts": thread_ts}]
            }
            bot = AsyncMock()
            bot.__aenter__.return_value = slack
            patch.setattr(offer_thread_reply.SlackClient, "bot", lambda: bot)
            result = await offer_thread_reply.slack_offer_thread_reply(forwarded_url, text)
        assert result["success"] and result["original_thread_url"] == root_url
        post.assert_not_awaited()
        blocks = preview.await_args.kwargs["blocks"]
        assert f"<{root_url}|the original thread> in <#C9>" in blocks[0]["text"]["text"]
        if case == "unlinked_removed":
            parent.return_value = None
        if case == "unlinked_left_channel":
            has_member.return_value = False
    else:
        reply = thread_reply.ThreadReply.new(
            thread_reply.Destination(thread_id="thread-9", channel_id="C9", thread_ts=thread_ts),
            text,
            user_id=str(approver.id),
        )
        if case == "forged":
            reply = reply.model_copy(update={"text": "Something else entirely."})
        blocks = reply.blocks("U1", None)
    payload = _option_payload()
    payload["actions"][0] = blocks[2]["elements"][0] | {"action_ts": "3.0"}
    payload["message"]["blocks"] = blocks

    background = BackgroundTasks()
    response = await slack_routes.slack_interactivity(_request(payload), background)
    await background()

    if case not in {"approver", "unlinked"}:
        post.assert_not_awaited()
        notify.assert_awaited_once()
        assert not memory_event_claims.held
        if case == "unpostable":
            assert postable.await_args.args[1] == "mdrxy"
        return
    assert response.get("status") == "accepted"
    assert post.await_args.args == ("C9", thread_ts, text)
    assert post.await_args.kwargs["agent_thread_id"] == (None if unlinked else "thread-9")
    posted_blocks = post.await_args.kwargs["blocks"]
    assert posted_blocks[0] == {"type": "markdown", "text": text}
    assert posted_blocks[-1]["block_id"] == post.await_args.kwargs["notice"].block_id
    concierge.assert_awaited_once()
    again = await slack_routes.slack_interactivity(_request(payload), BackgroundTasks())
    assert again.get("status") == "ignored"
    post.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("clicker", ["owner", "someone_else"])
async def test_only_the_owner_answers_an_mcp_choice_and_their_answer_starts_a_run(
    monkeypatch: pytest.MonkeyPatch, clicker: str
) -> None:
    threads = memory_mcp_choices(monkeypatch)
    pending = {
        "status": "pending",
        "tool": "mcp_google_read_inbox",
        "message": "Read 5 emails from outside your organization?",
        "options": [["ALLOW_ONCE", "Allow once"], ["DENY_ONCE", "Don't allow"]],
    }
    threads.metadata["t1"] = {"mcp_choices": {"fp": pending}}
    card = McpChoice(
        "mcp_google_read_inbox",
        pending["message"],
        "approval_choice",
        (("ALLOW_ONCE", "Allow once"), ("DENY_ONCE", "Don't allow")),
        "fp",
    ).blocks("t1")
    allow_once = card[1]["elements"][0]
    payload = _option_payload()
    payload["actions"] = [allow_once]
    payload["message"]["blocks"] = card
    metadata = {"source": "slack", "owner_login": "owner", "visibility": "private"}
    monkeypatch.setattr(slack_routes.common, "verify_slack_signature", lambda **_kwargs: True)
    monkeypatch.setattr(
        slack_routes.common,
        "resolve_slack_channel_context",
        AsyncMock(
            return_value=SlackChannelContext(is_ext_shared=False, is_pending_ext_shared=False)
        ),
    )
    monkeypatch.setattr(User, "concierge_mode_for_slack", AsyncMock(return_value=False))
    monkeypatch.setattr(
        SlackAuthorization,
        "resolve",
        AsyncMock(return_value=SlackAuthorization("U1", User(), ThreadIdentity(clicker))),
    )
    monkeypatch.setattr(cards, "fetch_thread_metadata", AsyncMock(return_value=metadata))
    refuse = AsyncMock()
    update = AsyncMock()
    dispatch = AsyncMock()
    monkeypatch.setattr(mcp_choices, "post_slack_ephemeral_message", refuse)
    monkeypatch.setattr(mcp_choices, "update_slack_message", update)
    monkeypatch.setattr(cards, "dispatch_agent_run", dispatch)
    background = BackgroundTasks()

    result = await slack_routes.slack_interactivity(_request(payload), background)
    await background()

    stored = threads.metadata["t1"]["mcp_choices"]["fp"]
    if clicker != "owner":
        assert result["status"] == "ignored"
        assert stored["status"] == "pending"
        refuse.assert_awaited_once()
        dispatch.assert_not_awaited()
        return
    assert result["status"] == "accepted"
    assert (stored["status"], stored["choice"]) == ("chosen", "ALLOW_ONCE")
    closed = update.await_args.kwargs["blocks"]
    assert [block["type"] for block in closed] == ["section", "context"]
    assert dispatch.await_args.args[:2] == (
        "t1",
        prompt("runs/mcp-choice-made", tool="mcp_google_read_inbox"),
    )
    # The server wrote the option titles, so none reach the run's system message.
    assert "Allow once" not in dispatch.await_args.args[1]
    assert dispatch.await_args.kwargs["multitask_strategy"] == "enqueue"


@pytest.mark.asyncio
@pytest.mark.parametrize("linked", [False, True])
async def test_thread_reply_offer_hides_private_messages_from_nonmembers(
    monkeypatch: pytest.MonkeyPatch, linked: bool
) -> None:
    from openswe.slack import thread_reply
    from openswe.slack.tools import offer_thread_reply

    monkeypatch.setenv("DASHBOARD_JWT_SECRET", "test-secret")
    private = SlackChannelContext(is_ext_shared=False, is_pending_ext_shared=False, is_private=True)
    contexts = {"C9": private, "D9": SlackChannelContext(is_im=True)}
    monkeypatch.setattr(
        thread_reply.common,
        "resolve_slack_channel_context",
        AsyncMock(side_effect=lambda channel, **_: contexts.get(channel, SlackChannelContext())),
    )
    monkeypatch.setattr(thread_reply.SlackChannel, "has_member", AsyncMock(return_value=False))
    monkeypatch.setattr(offer_thread_reply, "get_config", lambda: {})
    monkeypatch.setattr(
        offer_thread_reply,
        "resolve_thread_actor",
        AsyncMock(return_value=SimpleNamespace(login="eve")),
    )
    monkeypatch.setattr(
        ThreadIdentity,
        "user",
        AsyncMock(
            return_value=SimpleNamespace(
                id="00000000-0000-0000-0000-000000000002", slack_user_id="U2"
            )
        ),
    )
    lookup = AsyncMock(return_value="thread-9" if linked else None)
    monkeypatch.setattr(offer_thread_reply, "lookup_slack_thread_id", lookup)
    threads = AsyncMock()
    monkeypatch.setattr(offer_thread_reply.THREADS, "get", threads)
    fetch = AsyncMock()
    monkeypatch.setattr(offer_thread_reply, "fetch_slack_thread_message_by_ts", fetch)
    monkeypatch.setattr(thread_reply, "fetch_slack_thread_message_by_ts", fetch)
    preview = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(offer_thread_reply, "send_slack_reply", preview)

    results = []
    for exists in (True, False):
        slack = AsyncMock()
        slack.conversations_replies.return_value = {
            "messages": [{"ts": "1797000000.000002", "thread_ts": "1797000000.000001"}]
            if exists
            else []
        }
        fetch.return_value = {"ts": "1797000000.000001"} if exists else None
        bot = AsyncMock()
        bot.__aenter__.return_value = slack
        with monkeypatch.context() as patch:
            patch.setattr(offer_thread_reply.SlackClient, "bot", lambda bot=bot: bot)
            for url in (
                "https://example.slack.com/archives/C9/p1797000000000002",
                "https://example.slack.com/archives/C9/p1797000000000002"
                "?thread_ts=1797000000.000001",
                "https://example.slack.com/archives/D9/p1797000000000002",
                "https://example.slack.com/archives/C404/p1797000000000002",
            ):
                results.append(await offer_thread_reply.slack_offer_thread_reply(url, "Hi"))
        slack.conversations_replies.assert_not_awaited()

    assert results == [{"success": False, "error": thread_reply.NO_CHANNEL_ACCESS}] * len(results)
    lookup.assert_not_awaited()
    threads.assert_not_awaited()
    fetch.assert_not_awaited()
    preview.assert_not_awaited()
