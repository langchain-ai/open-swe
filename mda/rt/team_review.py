"""One tool-free call per matched shadow reviewer."""

import asyncio
import logging

import httpx2
from langsmith import trace
from pydantic import BaseModel, Field
from runtime_api.endpoint import call
from runtime_api.models import (
    GATEWAY_MODEL_ROUTE_HEADER,
    GATEWAY_SERVICE_HEADER,
    GATEWAY_SERVICE_NAME,
    gateway_base_url,
)
from runtime_api.operations import RunRequest
from runtime_api.team_review import (
    TEAM_REVIEW_ASSIGNMENTS,
    TEAM_REVIEW_MAX_OUTPUT_TOKENS,
    TeamReviewAssignment,
)

from rt.backend import OpenSweBackend
from rt.gateway import GATEWAY_BEARER

logger = logging.getLogger(__name__)

_PARALLELISM = 8
_CALL_TIMEOUT_SECONDS = 120


class _Block(BaseModel):
    type: str
    text: str = ""


class _Message(BaseModel):
    model: str
    content: list[_Block] = Field(max_length=32)


class TeamReview:
    @classmethod
    async def run(cls, backend: OpenSweBackend, run_id: str | None) -> None:
        try:
            plan = await call(backend, TEAM_REVIEW_ASSIGNMENTS, RunRequest(run_id=run_id))
            if not plan.assignments:
                return
            headers = httpx2.Headers(
                {
                    "anthropic-version": "2023-06-01",
                    GATEWAY_SERVICE_HEADER: GATEWAY_SERVICE_NAME,
                    GATEWAY_MODEL_ROUTE_HEADER: "default",
                }
            )
            async with asyncio.timeout(15):
                await GATEWAY_BEARER.authorize(headers)
            async with httpx2.AsyncClient(
                base_url=gateway_base_url(),
                follow_redirects=False,
                transport=httpx2.AsyncHTTPTransport(retries=0),
                timeout=httpx2.Timeout(_CALL_TIMEOUT_SECONDS, connect=10),
                headers=headers,
            ) as client:
                slots = asyncio.Semaphore(_PARALLELISM)
                async with asyncio.TaskGroup() as group:
                    for assignment in plan.assignments:
                        group.create_task(
                            cls.review(
                                client,
                                slots,
                                assignment,
                                plan.definition_sha,
                                plan.head_sha,
                            )
                        )
        except Exception as exc:
            logger.warning(
                "Team shadow review unavailable", extra={"error_type": type(exc).__name__}
            )

    @classmethod
    async def review(
        cls,
        client: httpx2.AsyncClient,
        slots: asyncio.Semaphore,
        assignment: TeamReviewAssignment,
        definition_sha: str,
        head_sha: str,
    ) -> None:
        async with (
            slots,
            trace(
                "team_reviewer.shadow",
                run_type="chain",
                metadata={
                    "team_reviewer": assignment.name,
                    "requested_model": assignment.model,
                    "definition_sha": definition_sha,
                    "head_sha": head_sha,
                },
            ) as span,
        ):
            try:
                async with asyncio.timeout(_CALL_TIMEOUT_SECONDS):
                    result = await cls.dispatch(client, assignment)
            except (TimeoutError, httpx2.HTTPError, ValueError) as exc:
                logger.warning(
                    "Team shadow reviewer call unavailable",
                    extra={"error_type": type(exc).__name__},
                )
                result = {"status": "unavailable"}
            span.end(outputs=result)

    @staticmethod
    async def dispatch(
        client: httpx2.AsyncClient, assignment: TeamReviewAssignment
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
        return {
            "status": "completed",
            "returned_model": message.model,
            "findings": findings[:16000],
        }
