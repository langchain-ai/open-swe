"""The reviewer runtime's one-shot read of scoped team review assignments."""

from typing import Literal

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
