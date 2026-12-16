import asyncio
import json
import logging
from collections.abc import Callable, Coroutine

import httpx2
import pytest
from langchain_core.messages import HumanMessage
from runtime_api.agent_access_tokens import AGENT_ACCESS_TOKEN_HEADER, AgentAccessToken

from openswe.agent_api.run_state import as_messages
from openswe.dashboard.options import available_requested_models
from openswe.input_messages import human_input
from openswe.model_request import ModelRequestIntent, infer_requested_model
from openswe.utils.jev import JEV, Jev, JevDecision

type ResponseHandler = (
    Callable[[httpx2.Request], httpx2.Response]
    | Callable[[httpx2.Request], Coroutine[None, None, httpx2.Response]]
)
type InstallTransport = Callable[[ResponseHandler], None]


def _said(text: str) -> HumanMessage:
    """What a person wrote, as the backend builds it."""
    [message] = as_messages(
        [human_input(text, {"sender_id": "github:alice", "surface": "web", "kind": "human"})]
    )
    assert isinstance(message, HumanMessage)
    return message


@pytest.fixture
def transport(
    monkeypatch: pytest.MonkeyPatch,
) -> InstallTransport:
    for name in ("LANGSMITH_GATEWAY_API_KEY", "LANGSMITH_API_KEY", "LANGCHAIN_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LANGSMITH_GATEWAY_API_KEY", "test-key")
    monkeypatch.setenv("LANGSMITH_GATEWAY_BASE_URL", "https://gateway.example.com/")
    client = httpx2.AsyncClient

    def install(handler: ResponseHandler) -> None:
        monkeypatch.setattr(
            httpx2,
            "AsyncClient",
            lambda **kw: client(**{**kw, "transport": httpx2.MockTransport(handler)}),
        )

    return install


async def classify(
    decision: JevDecision | None = None, *, min_confidence: float = 0.6
) -> str | None:
    return await JEV.choose_one(
        "Fix the bug",
        question="route",
        instructions="Choose a route",
        criteria={"fast": "Small task"},
        decision=decision,
        min_confidence=min_confidence,
    )


@pytest.mark.parametrize(
    ("choice", "confidence", "status", "expected", "min_confidence"),
    [
        ("fast", 0.95, 200, "fast", 0.6),
        ("fast", 0.6, 200, "fast", 0.6),
        ("fast", 0.56, 200, "fast", 0.5),
        ("fast", 0.5, 200, "fast", 0.5),
        ("fast", 0.49, 200, None, 0.5),
        ("fast", 0.59, 200, None, 0.6),
        ("fast", -0.1, 200, None, 0.5),
        ("fast", 1.1, 200, None, 0.5),
        ("unknown", 0.95, 200, None, 0.5),
        ("fast", 0.95, 503, None, 0.6),
    ],
)
async def test_classification_accepts_only_confident_valid_answers(
    transport: InstallTransport,
    choice: str,
    confidence: float,
    status: int,
    expected: str | None,
    min_confidence: float,
) -> None:
    def handle(request: httpx2.Request) -> httpx2.Response:
        assert request.url == "https://gateway.example.com/v1/systemone"
        assert request.headers["Authorization"] == "Bearer test-key"
        assert request.headers["X-Gateway-Service"] == "robin"
        assert request.headers["X-Gateway-Model-Route"] == "default"
        payload = json.loads(request.read())
        assert payload["state"] == "Fix the bug"
        assert payload["model"] == "typesafe/jev-1.13.0"
        return httpx2.Response(
            status,
            json={
                "model": "jev-1.13.0",
                "answers": {
                    "route": {
                        "type": "choice",
                        "choice": choice,
                        "confidence": confidence,
                        "probabilities": {choice: 1.0},
                    }
                },
            },
        )

    transport(handle)
    decision = JevDecision()
    assert await classify(decision, min_confidence=min_confidence) == expected
    valid_response = status == 200 and 0 <= confidence <= 1
    assert decision.choice == (choice if valid_response and choice == "fast" else None)
    assert decision.confidence == (confidence if valid_response else None)
    assert decision.outcome == (
        "accepted"
        if expected
        else "low_confidence"
        if valid_response and confidence < min_confidence
        else "classifier_failure"
    )
    if not valid_response or choice == "unknown":
        assert decision.reason == ("classifier_error" if not valid_response else "invalid_choice")


async def test_missing_credentials_skips_classification(
    monkeypatch: pytest.MonkeyPatch, transport: InstallTransport
) -> None:
    monkeypatch.delenv("LANGSMITH_GATEWAY_API_KEY")

    def handle(request: httpx2.Request) -> httpx2.Response:
        pytest.fail("Classification must not send a request without credentials")

    transport(handle)
    decision = JevDecision()
    assert await classify(decision) is None
    assert decision == JevDecision(outcome="classifier_failure", reason="missing_credentials")


@pytest.mark.parametrize("has_token", [True, False, "named"])
async def test_a_run_jev_calls_with_its_runs_credential_not_the_deployment_key(
    transport: InstallTransport, has_token: bool | str
) -> None:
    """Jev working for a run bills whoever the run's model calls bill: it sends the run's
    bearer, or alone the agent access token naming its person, never the deployment key,
    and asks nothing when the run has none."""
    sent: list[str] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        named = request.headers.get(AGENT_ACCESS_TOKEN_HEADER)
        sent.append(f"token {named}" if named else request.headers["Authorization"])
        assert not (named and "Authorization" in request.headers)
        return httpx2.Response(
            200,
            json={
                "model": "jev-1.13.0",
                "answers": {
                    "route": {
                        "type": "choice",
                        "choice": "fast",
                        "confidence": 0.95,
                        "probabilities": {"fast": 1.0},
                    }
                },
            },
        )

    async def token() -> str | AgentAccessToken:
        if not has_token:
            raise RuntimeError("The run's person must sign in again")
        return AgentAccessToken("minted") if has_token == "named" else "person-token"

    transport(handle)
    decision = JevDecision()
    choice = await Jev(token=token).choose_one(
        "Fix the bug",
        question="route",
        instructions="Choose a route",
        criteria={"fast": "Small task"},
        decision=decision,
    )

    if has_token == "named":
        assert (choice, sent) == ("fast", ["token minted"])
    elif has_token:
        assert (choice, sent) == ("fast", ["Bearer person-token"])
    else:
        assert (choice, sent) == (None, [])
        assert decision == JevDecision(outcome="classifier_failure", reason="missing_credentials")


async def test_classifier_deadline_cancels_stalled_request(
    monkeypatch: pytest.MonkeyPatch, transport: InstallTransport
) -> None:
    monkeypatch.setattr("runtime_api.classifier.JEV_TIMEOUT_SECONDS", 0.01)
    cancelled = asyncio.Event()

    async def handle(request: httpx2.Request) -> httpx2.Response:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        raise AssertionError("Request should have been cancelled")

    transport(handle)
    decision = JevDecision()
    assert await asyncio.wait_for(classify(decision), timeout=1) is None
    assert decision.outcome == "classifier_failure"
    assert cancelled.is_set()


@pytest.mark.parametrize("status", [401, 403])
async def test_rejected_credentials_report_all_decisions(
    transport: InstallTransport, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    requests: list[httpx2.Request] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(status)

    transport(handle)
    model_decision, effort_decision = JevDecision(), JevDecision()
    with caplog.at_level(logging.ERROR):
        assert (
            await infer_requested_model(
                messages=[_said("Use Opus with max reasoning effort")],
                requested_models=available_requested_models(fable_enabled=False),
                decision=model_decision,
                effort_decision=effort_decision,
            )
            is None
        )
    assert len(requests) == 1
    for decision in (model_decision, effort_decision):
        assert decision.outcome == "classifier_failure"
        assert decision.reason == "classifier_auth_failure"
    (record,) = caplog.records
    assert record.levelno == logging.ERROR
    assert record.message == "Jev classifier credential rejected"
    assert record.__dict__["status_code"] == status
    assert record.__dict__["questions"] == ["runtime_model", "runtime_effort"]
    assert "test-key" not in caplog.text


@pytest.mark.parametrize("failed_question", [None, "runtime_model", "runtime_effort"])
@pytest.mark.parametrize("failure", ["low_confidence", "missing"])
async def test_opening_model_and_effort_share_one_request_with_independent_decisions(
    transport: InstallTransport, failed_question: str | None, failure: str
) -> None:
    requests: list[httpx2.Request] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        payload = json.loads(request.read())
        assert set(payload["questions"]) == {"runtime_model", "runtime_effort"}
        return httpx2.Response(
            200,
            json={
                "model": "jev-1.13.0",
                "answers": {
                    question: {
                        "type": "choice",
                        "choice": choice,
                        "confidence": 0.5 if question == failed_question else 0.95,
                        "probabilities": {choice: 1.0},
                    }
                    for question, choice in {
                        "runtime_model": "anthropic:claude-opus-5-5",
                        "runtime_effort": "max",
                    }.items()
                    if question != failed_question or failure != "missing"
                },
            },
        )

    transport(handle)
    model_decision, effort_decision = JevDecision(), JevDecision()
    intent = await infer_requested_model(
        messages=[_said("Use Opus with max reasoning effort")],
        requested_models=available_requested_models(fable_enabled=False),
        decision=model_decision,
        effort_decision=effort_decision,
    )
    assert len(requests) == 1
    assert intent == (
        None
        if failed_question == "runtime_model"
        else ModelRequestIntent(
            requested_model="anthropic:claude-opus-5-5",
            requested_effort=None if failed_question == "runtime_effort" else "max",
        )
    )
    for question, decision in {
        "runtime_model": model_decision,
        "runtime_effort": effort_decision,
    }.items():
        assert decision.outcome == (
            ("low_confidence" if failure == "low_confidence" else "classifier_failure")
            if question == failed_question
            else "accepted"
        )
