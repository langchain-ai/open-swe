"""The reviewer runtime's one-shot read of scoped team review assignments."""

from enum import StrEnum
from typing import Literal

import httpx2
from pydantic import BaseModel, Field

from runtime_api.endpoint import Endpoint
from runtime_api.operations import RunRequest

TEAM_REVIEW_MAX_OUTPUT_TOKENS = 2048

TeamReviewModel = Literal[
    "anthropic:claude-haiku-4-5-20251001",
    "anthropic:claude-sonnet-4-5-20250929",
    "anthropic:claude-sonnet-4-6",
    "anthropic:claude-sonnet-5",
    "anthropic:claude-opus-4-5-20251101",
    "anthropic:claude-opus-4-6",
    "anthropic:claude-opus-4-7",
    "anthropic:claude-opus-4-8",
    "anthropic:claude-opus-5",
]


class TeamReviewAssignment(BaseModel):
    name: str
    model: TeamReviewModel
    instructions: str
    changes: str


class TeamReviewAssignments(BaseModel):
    definition_sha: str = ""
    head_sha: str = ""
    assignments: list[TeamReviewAssignment] = Field(default_factory=list, max_length=16)


TEAM_REVIEW_ASSIGNMENTS = Endpoint(
    "team_review_assignments", RunRequest, TeamReviewAssignments, seconds=15
)


class IncompleteResponseReason(StrEnum):
    OUTPUT_TOKEN_LIMIT = "output_token_limit"
    UNEXPECTED_STOP = "unexpected_stop"
    OUTPUT_SIZE_LIMIT = "output_size_limit"


class IncompleteTeamReview(ValueError):
    def __init__(self, reason: IncompleteResponseReason) -> None:
        super().__init__("Team reviewer response was incomplete")
        self.reason = reason


class _Block(BaseModel):
    type: str
    text: str = ""


class _Message(BaseModel):
    model: str
    stop_reason: str | None = None
    content: list[_Block] = Field(max_length=32)


async def dispatch_team_review(
    client: httpx2.AsyncClient, assignment: TeamReviewAssignment, *, require_complete: bool = False
) -> dict[str, str]:
    reply = await client.post(
        "/anthropic/v1/messages",
        json={
            "model": assignment.model.removeprefix("anthropic:"),
            "max_tokens": TEAM_REVIEW_MAX_OUTPUT_TOKENS,
            "system": assignment.instructions,
            "messages": [{"role": "user", "content": assignment.changes}],
        },
    )
    reply.raise_for_status()
    message = _Message.model_validate_json(reply.content)
    findings = "\n".join(block.text for block in message.content if block.type == "text")
    if require_complete:
        if message.stop_reason == "max_tokens":
            raise IncompleteTeamReview(IncompleteResponseReason.OUTPUT_TOKEN_LIMIT)
        if message.stop_reason != "end_turn":
            raise IncompleteTeamReview(IncompleteResponseReason.UNEXPECTED_STOP)
        if len(findings) > 16000:
            raise IncompleteTeamReview(IncompleteResponseReason.OUTPUT_SIZE_LIMIT)
    return {
        "status": "completed",
        "returned_model": message.model,
        "findings": findings[:16000],
    }
