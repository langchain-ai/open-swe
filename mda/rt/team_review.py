"""One tool-free call per matched shadow reviewer."""

import asyncio
import logging
import re

import httpx2
from langsmith import trace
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
    TEAM_REVIEW_PUBLICATION,
    TeamFindings,
    TeamResult,
    TeamReviewAssignment,
    TeamReviewAssignments,
    TeamReviewPublication,
    dispatch_team_review,
)

from rt.backend import OpenSweBackend, RunLocal
from rt.gateway import GATEWAY_BEARER

logger = logging.getLogger(__name__)

_PARALLELISM = 8
_CALL_TIMEOUT_SECONDS = 120


def parse_findings(text: str) -> TeamFindings:
    match = re.fullmatch(
        r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", text.strip(), re.DOTALL | re.IGNORECASE
    )
    return TeamFindings.model_validate_json(match[1] if match else text)


class TeamReview:
    _runs = RunLocal(dict[str, "TeamReview"])

    def __init__(self) -> None:
        self.plan = TeamReviewAssignments()
        self.attempts: dict[str, TeamResult] = {}
        self.primary: tuple[str, int | None] | None = None

    @classmethod
    def of(cls, backend: OpenSweBackend, run_id: str) -> "TeamReview":
        return cls._runs.get(backend.run).setdefault(run_id, cls())

    def record_primary(self, result: object) -> None:
        if not isinstance(result, dict) or result.get("success") is not True:
            return
        head = result.get("reviewed_head_sha")
        review_id = result.get("review_id")
        if isinstance(head, str) and (
            type(review_id) is int or result.get("skipped_empty_re_review") is True
        ):
            self.primary = (head, review_id if type(review_id) is int else None)

    @classmethod
    async def publish(cls, backend: OpenSweBackend, run_id: str) -> None:
        review = cls._runs.get(backend.run).pop(run_id, None)
        if review is None or not review.attempts or review.primary is None:
            return
        head, review_id = review.primary
        if head != review.plan.head_sha:
            return
        try:
            await call(
                backend,
                TEAM_REVIEW_PUBLICATION,
                TeamReviewPublication(
                    run_id=run_id,
                    definition_sha=review.plan.definition_sha,
                    head_sha=head,
                    primary_review_id=review_id,
                    results=list(review.attempts.values()),
                ),
            )
        except Exception as exc:
            logger.warning(
                "Could not enqueue team review publication",
                extra={"error_type": type(exc).__name__},
            )

    @classmethod
    async def run(cls, backend: OpenSweBackend, run_id: str) -> None:
        try:
            plan = await call(backend, TEAM_REVIEW_ASSIGNMENTS, RunRequest(run_id=run_id))
            review = cls.of(backend, run_id)
            review.plan = plan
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
                            review.review(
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

    async def review(
        self,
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
            status = TeamResult(name=assignment.name, status="cancelled", findings=[])
            if assignment.publish_to_github:
                self.attempts[assignment.name] = status
            try:
                async with asyncio.timeout(_CALL_TIMEOUT_SECONDS):
                    result = await dispatch_team_review(
                        client, assignment, require_complete=assignment.publish_to_github
                    )
                if assignment.publish_to_github:
                    findings = parse_findings(result["findings"]).findings
                    status = TeamResult(name=assignment.name, status="completed", findings=findings)
            except TimeoutError:
                status = TeamResult(name=assignment.name, status="timed_out", findings=[])
                result = {"status": "timed_out"}
            except (httpx2.HTTPError, ValueError) as exc:
                logger.warning(
                    "Team shadow reviewer call unavailable",
                    extra={"error_type": type(exc).__name__},
                )
                status = TeamResult(name=assignment.name, status="failed", findings=[])
                result = {"status": "unavailable"}
            if assignment.publish_to_github:
                self.attempts[assignment.name] = status
            span.end(outputs=result)
