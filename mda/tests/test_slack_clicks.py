"""MDA's Slack channel decides who may click the agent's buttons, and the backend builds the run."""

import asyncio
import dataclasses
import json
import uuid
from typing import Any, Literal, cast

import pytest
import rt.slack_clicks as clicks
from managed_deepagents import (
    SlackActivityEvent,
    SlackActor,
    SlackChannelThread,
    SlackInteractionEvent,
)
from managed_deepagents._channels.http.types import ChannelName
from managed_deepagents._channels.run_input import RunChannel, normalize_run_inputs
from managed_deepagents._channels.slack.api import SlackApiError  # noqa: PLC2701
from pydantic import BaseModel
from runtime_api.endpoint import Endpoint
from runtime_api.slack import (
    ACT_ON_SLACK_CLICK,
    PLAN_SLACK_CLICK,
    ActOnSlackClick,
    OptionClick,
    PlanSlackClick,
    RetryClick,
    SlackClickActed,
    SlackClickStart,
    SlackTurnRun,
    WorkflowPushClick,
)

_THREAD = SlackChannelThread(
    id=str(uuid.uuid4()),
    source_thread_key="slack:v1:A1:T1:C1:171.1",
    channel=ChannelName(name="slack"),
)
_RUN = SlackTurnRun(
    input={"messages": [{"role": "human", "content": "Option B"}]},
    context={"__run_token": "signed"},
    metadata={"channel": "slack"},
)
_RESPONSE_URL = "https://hooks.slack.com/actions/T1/1/abc"
_BUTTONS = {
    "type": "actions",
    "elements": [
        {"type": "button", "action_id": "open_swe_option_select_0", "text": {"text": "Option A"}},
        {"type": "button", "action_id": "open_swe_option_select_1", "text": {"text": "Option B"}},
    ],
}
_MESSAGE = {
    "ts": "171.5",
    "text": "Which one?",
    "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "Which one?"}}, _BUTTONS],
}


def _options(result: object) -> dict[str, Any]:
    """The one run a handler started, with its options: a list, as a dict alone would be state."""
    assert isinstance(result, list)
    [run] = cast(list[dict[str, Any]], result)
    return run


def _click(
    value: dict[str, Any],
    *,
    clicker: str = "U1",
    response_url: str = _RESPONSE_URL,
    include_action_text: bool = True,
) -> SlackInteractionEvent:
    return SlackInteractionEvent(
        delivery_id="delivery-1",
        action_id="open_swe_option_select_1",
        channel_id="C1",
        thread_ts="171.1",
        message_ts="171.5",
        value=json.dumps(value),
        user_id=clicker,
        actor=SlackActor(id=clicker, team_id="T1"),
        payload={
            "type": "block_actions",
            "team": {"id": "T1"},
            "response_url": response_url,
            "message": _MESSAGE,
            "actions": [
                {
                    "action_id": "open_swe_option_select_1",
                    "action_ts": "171.6",
                    **(
                        {"text": {"type": "plain_text", "text": "Option B"}}
                        if include_action_text
                        else {}
                    ),
                }
            ],
        },
    )


class _Slack:
    """The backend and Slack's ``response_url``, in the order the handler used them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, start: SlackClickStart) -> None:
        self.calls: list[tuple[str, Any]] = []

        async def backend(
            endpoint: Endpoint[BaseModel, BaseModel], request: BaseModel, *, msg_id: str
        ) -> BaseModel:
            assert msg_id == "msg_delivery-1"
            if endpoint is ACT_ON_SLACK_CLICK:
                self.calls.append(("act", request))
                return SlackClickActed()
            assert endpoint is PLAN_SLACK_CLICK
            self.calls.append(("backend", request))
            return start

        async def respond(_click: object, body: dict[str, object]) -> None:
            self.calls.append(("slack", body))

        async def bot_token() -> str:
            return "xoxb-test"

        async def api(_token: str, method: str, body: dict[str, object]) -> dict[str, object]:
            self.calls.append((method, body))
            if self.refuse:
                raise SlackApiError(method, "channel_not_found")
            return {"ok": True}

        self.refuse = False
        monkeypatch.setattr(clicks, "ask_backend", backend)
        monkeypatch.setattr(clicks._Click, "_respond", respond)
        monkeypatch.setattr(clicks.slack, "installation_token", bot_token)
        monkeypatch.setattr(clicks, "slack_api", api)

    @property
    def asked(self) -> list[PlanSlackClick]:
        return [cast(PlanSlackClick, request) for kind, request in self.calls if kind == "backend"]

    @property
    def posted(self) -> list[dict[str, Any]]:
        return [body for kind, body in self.calls if kind == "slack"]

    @property
    def acted(self) -> list[ActOnSlackClick]:
        return [cast(ActOnSlackClick, request) for kind, request in self.calls if kind == "act"]

    @property
    def told(self) -> list[dict[str, Any]]:
        return [body for kind, body in self.calls if kind == "chat.postEphemeral"]


def _option(user_id: str | None = "U1") -> dict[str, Any]:
    return {
        "type": "open_swe_option",
        "response": "Option B",
        **({"user_id": user_id} if user_id is not None else {}),
    }


@pytest.mark.parametrize(("recipient", "clicker"), [("U1", "U1"), (None, "U2")])
def test_an_option_runs_as_the_clicker(
    monkeypatch: pytest.MonkeyPatch, recipient: str | None, clicker: str
) -> None:
    slack = _Slack(monkeypatch, SlackClickStart(run=_RUN, interrupts=False))

    response = "Option B (K7M)" if recipient else "Option B"
    value = _option(recipient)
    if recipient:
        value.update(response=response, label="Option B")
    event = _click(value, clicker=clicker, include_action_text=recipient is None)
    result = asyncio.run(clicks.start_click(event, _THREAD))

    assert _options(result)["input"] == _RUN.input
    # A click waits behind the work in progress, as the person's message would.
    assert _options(result)["multitask_strategy"] == "enqueue"
    # MDA starts it on the click's conversation.
    [run] = normalize_run_inputs(
        result, RunChannel(name="slack", provider="slack", conversation_thread_id=_THREAD.id)
    )
    assert "thread" not in run
    [asked] = slack.asked
    assert asked.click == OptionClick(text=response)
    assert (asked.user_id, asked.message_ts, asked.action_ts, asked.team_id) == (
        clicker,
        "171.5",
        "171.6",
        "T1",
    )
    [replaced] = slack.posted
    assert replaced["replace_original"] is True
    assert replaced["blocks"] == [
        _MESSAGE["blocks"][0],
        {"type": "context", "elements": [{"type": "plain_text", "text": "Selected: Option B"}]},
    ]


def test_an_option_for_someone_else_starts_nothing_and_tells_only_the_clicker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slack = _Slack(monkeypatch, SlackClickStart(run=_RUN))

    result = asyncio.run(clicks.start_click(_click(_option("U1"), clicker="U2"), _THREAD))

    assert result is None
    assert slack.asked == []
    assert slack.posted == []
    assert slack.told == [
        {
            "channel": "C1",
            "user": "U2",
            "thread_ts": "171.1",
            "text": "This choice is for someone else. No action was taken.",
        }
    ]


def test_a_note_slack_refuses_in_the_thread_goes_through_the_response_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slack = _Slack(monkeypatch, SlackClickStart(run=_RUN))
    slack.refuse = True

    asyncio.run(clicks.start_click(_click(_option("U1"), clicker="U2"), _THREAD))

    [told] = slack.posted
    assert told["response_type"] == "ephemeral"
    assert told["replace_original"] is False


def test_a_second_click_on_a_message_starts_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    slack = _Slack(monkeypatch, SlackClickStart(acted=False))

    assert asyncio.run(clicks.start_click(_click(_option()), _THREAD)) is None
    assert slack.posted == []


def test_a_concierge_dms_click_runs_on_the_dms_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    dm_thread = uuid.uuid4()
    _Slack(monkeypatch, SlackClickStart(run=_RUN, thread_id=dm_thread))

    result = asyncio.run(clicks.start_click(_click(_option()), _THREAD))

    assert _options(result)["thread"] == {"mode": "persistent", "id": str(dm_thread)}


@pytest.mark.parametrize(
    ("action", "status", "starts"),
    [("approve", "approved", True), ("reject", "rejected", False)],
)
def test_a_workflow_push_is_decided_and_an_approval_retries_the_push(
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    status: Literal["approved", "rejected"],
    starts: bool,
) -> None:
    start = SlackClickStart(run=_RUN if starts else None, workflow_push=status)
    slack = _Slack(monkeypatch, start)
    value: dict[str, Any] = {
        "type": "workflow_push_approval",
        "action": action,
        "fingerprint": "f1",
        "thread_id": "w1",
    }

    result = asyncio.run(clicks.start_click(_click(value, clicker="U9"), _THREAD))

    assert (result is not None) is starts
    [asked] = slack.asked
    assert asked.click == WorkflowPushClick(
        fingerprint="f1", approved=action == "approve", thread_id="w1"
    )
    [replaced] = slack.posted
    assert replaced["blocks"][-1]["elements"][0]["text"].startswith(f"Push {status}")


@pytest.mark.parametrize(
    ("start", "told"),
    [
        (SlackClickStart(workflow_push=None), clicks._NO_WORKFLOW_PUSH),
        (SlackClickStart(acted=False, refusal="Only the owner."), "Only the owner."),
    ],
)
def test_a_workflow_push_click_that_changes_nothing_tells_only_the_clicker(
    monkeypatch: pytest.MonkeyPatch, start: SlackClickStart, told: str
) -> None:
    slack = _Slack(monkeypatch, start)
    value: dict[str, Any] = {
        "type": "workflow_push_approval",
        "action": "approve",
        "fingerprint": "f1",
    }

    assert asyncio.run(clicks.start_click(_click(value), _THREAD)) is None
    [note] = slack.told
    assert (note["thread_ts"], note["text"]) == ("171.1", told)
    assert slack.posted == []


def _retry(user_id: str = "U1", **fields: object) -> dict[str, Any]:
    return {
        "type": "slack_retry",
        "channel_id": "C1",
        "thread_ts": "171.1",
        "user_id": user_id,
        "message_ts": "171.2",
        "reply_thread_ts": "",
        "nonce": "n1",
        "expires_at": 0,
        **fields,
    }


@pytest.mark.parametrize("clicker", ["U1", "U2"])
def test_a_retry_removes_its_button_before_it_sends_the_request_again(
    monkeypatch: pytest.MonkeyPatch,
    clicker: str,
) -> None:
    slack = _Slack(monkeypatch, SlackClickStart(run=_RUN, interrupts=True))
    retry_message = {
        **_MESSAGE,
        "blocks": [
            {"type": "section", "text": {"type": "mrkdwn", "text": "Something went wrong"}},
            {
                "type": "actions",
                "elements": [{"type": "button", "action_id": "open_swe_option_select_retry"}],
            },
        ],
    }
    event = _click(_retry(), clicker=clicker)
    event.payload["message"] = retry_message

    result = asyncio.run(clicks.start_click(event, _THREAD))

    assert _options(result)["multitask_strategy"] == "interrupt"
    assert [kind for kind, _ in slack.calls] == ["slack", "backend"]
    assert slack.posted[0]["blocks"][-1]["elements"][0]["text"] == "Retrying…"
    assert slack.asked[0].user_id == clicker
    assert slack.asked[0].click == RetryClick(
        original_user_id="U1", thread_ts="171.1", message_ts="171.2"
    )


@pytest.mark.parametrize(
    "value",
    [
        _retry(user_id=""),
        _retry(channel_id="C2"),
        _retry(expires_at=1.0),
    ],
    ids=["missing original sender", "another channel's", "expired"],
)
def test_an_invalid_retry_starts_nothing(
    monkeypatch: pytest.MonkeyPatch, value: dict[str, Any]
) -> None:
    slack = _Slack(monkeypatch, SlackClickStart(run=_RUN))

    assert asyncio.run(clicks.start_click(_click(value), _THREAD)) is None
    assert slack.asked == []
    [told] = slack.told
    assert told["thread_ts"] == "171.1"


def test_a_click_without_a_verified_clicker_starts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slack = _Slack(monkeypatch, SlackClickStart(run=_RUN))
    event = _click(_option())
    unverified = dataclasses.replace(event, actor=None)

    assert asyncio.run(clicks.start_click(unverified, _THREAD)) is None
    assert slack.calls == []


def test_only_slacks_response_url_is_posted_to() -> None:
    assert clicks._response_url(_RESPONSE_URL) == _RESPONSE_URL
    assert clicks._response_url("https://evil.example/actions") is None
    assert clicks._response_url("http://hooks.slack.com/actions") is None


@pytest.mark.parametrize(
    "value",
    [
        {"type": "expedited_review", "action": "approve", "fingerprint": "r1"},
        {"type": "human_review", "action": "review", "fingerprint": "r1"},
        {"type": "act_as", "action": "approve", "fingerprint": "f1", "thread_id": "t1"},
        {"type": "slack_retry", "response": "a.signed.token"},
        {"run_id": "run-1", "rating": "up"},
    ],
    ids=["expedited review", "human review", "act as", "token retry", "feedback"],
)
def test_every_other_click_is_the_backends_as_the_verified_clicker(
    monkeypatch: pytest.MonkeyPatch, value: dict[str, Any]
) -> None:
    slack = _Slack(monkeypatch, SlackClickStart(run=_RUN))
    event = _click(value, clicker="U7")

    assert asyncio.run(clicks.start_click(event, _THREAD)) is None

    assert slack.asked == []
    assert slack.posted == []
    [acted] = slack.acted
    assert (acted.user_id, acted.channel_id, acted.thread_ts) == ("U7", "C1", "171.1")
    assert acted.payload == event.payload


def test_an_option_in_the_backends_conversation_is_the_backends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slack = _Slack(monkeypatch, SlackClickStart(acted=False, backend=True))

    assert asyncio.run(clicks.start_click(_click(_option()), _THREAD)) is None

    # The backend updates the message itself, as it always has.
    assert slack.posted == []
    assert [kind for kind, _ in slack.calls] == ["backend", "act"]


def test_a_submitted_modal_is_the_backends(monkeypatch: pytest.MonkeyPatch) -> None:
    slack = _Slack(monkeypatch, SlackClickStart())
    submission = SlackInteractionEvent(
        delivery_id="delivery-1",
        action_id="mda_modal::human_review_snooze:r1",
        channel_id="D1",
        thread_ts="171.5",
        value={"choice": {"choice": {"selected_option": {"value": "1 hour"}}}},
        user_id="U1",
        actor=SlackActor(id="U1", team_id="T1"),
        payload={"type": "view_submission", "view": {"callback_id": "mda_modal::x:1"}},
    )

    assert asyncio.run(clicks.start_click(submission, _THREAD)) is None

    [acted] = slack.acted
    assert (acted.channel_id, acted.thread_ts) == ("D1", "171.5")


def test_a_message_shortcut_is_the_backends_as_the_person_who_used_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slack = _Slack(monkeypatch, SlackClickStart())
    shortcut = SlackActivityEvent(
        key="shortcut",
        delivery_id="delivery-1",
        channel_id="C1",
        message_ts="171.2",
        thread_ts="171.1",
        text="What does this do?",
        payload={"type": "message_action", "callback_id": "open_swe_explain"},
        user_id="U3",
        action_id="open_swe_explain",
        actor=SlackActor(id="U3", team_id="T1"),
    )

    asyncio.run(clicks.start_shortcut(shortcut, _THREAD))

    [acted] = slack.acted
    assert (acted.user_id, acted.channel_id, acted.thread_ts) == ("U3", "C1", "171.1")
    assert acted.payload["callback_id"] == "open_swe_explain"
