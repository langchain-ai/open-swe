"""Build a paid shadow review's inputs from immutable GitHub objects."""

import asyncio
import json
import re
from collections.abc import Mapping, Sequence
from datetime import timedelta
from enum import StrEnum

from runtime_api.team_review import TeamReviewAssignment, TeamReviewAssignments

from openswe import event_claims
from openswe.github.http import GitHubClient
from openswe.prompts import prompt
from openswe.review.team_agents import TeamAgent, TeamAgentRegistry
from openswe.run_config import RunConfig

_SHA = re.compile(r"[0-9a-f]{40}")
_MAX_PATCH_BYTES = 100_000


class AssignmentRejection(StrEnum):
    REVIEWER_DISABLED = "reviewer_disabled"
    INVALID_CHANGED_FILE = "invalid_changed_file"
    NO_ELIGIBLE_PATCHES = "no_eligible_patches"
    PATCH_BUDGET_EXCEEDED = "patch_budget_exceeded"


class TeamReviewPlanner:
    @classmethod
    async def plan(cls, thread_id: str, cfg: RunConfig) -> TeamReviewAssignments:
        base, head = cfg.base_sha, cfg.head_sha
        if not cls.eligible(cfg) or not cfg.repo or not base or not head:
            return TeamReviewAssignments()
        from openswe.reviewer import ensure_reviewer_github_token

        async with asyncio.timeout(12):
            token = await ensure_reviewer_github_token(thread_id, cfg)
            if not token:
                return TeamReviewAssignments()
            async with GitHubClient.connect(token=token) as github:
                repo = github.repo(cfg.repo.owner, cfg.repo.name)
                registry = await TeamAgentRegistry.from_default_branch(repo)
                shadow = [agent for agent in registry.agents if agent.config.mode == "shadow"]
                if not shadow:
                    return TeamReviewAssignments()
                comparison = await repo.compare(base, head)
            if len(comparison.files) >= 300:
                return TeamReviewAssignments()
            assignments = [
                work
                for agent in shadow
                if (work := cls.assignment(agent, comparison.files)) is not None
            ]
            if not assignments or not await event_claims.claim(
                "team_review_dispatch", f"{thread_id}:{cfg.invocation_id}", ttl=timedelta(days=30)
            ):
                return TeamReviewAssignments()
            return TeamReviewAssignments(
                definition_sha=registry.sha, head_sha=head, assignments=assignments
            )

    @staticmethod
    def eligible(cfg: RunConfig) -> bool:
        return bool(
            cfg.source
            and not cfg.is_eval
            and not cfg.review_shadow
            and not cfg.finding_reply_id
            and cfg.reviewer_event not in {"finding_reply", "preview_ready"}
            and cfg.repo
            and cfg.pr_number
            and cfg.invocation_id
            and cfg.base_sha
            and cfg.head_sha
            and _SHA.fullmatch(cfg.base_sha)
            and _SHA.fullmatch(cfg.head_sha)
        )

    @classmethod
    def assignment(
        cls, agent: TeamAgent, files: Sequence[Mapping[str, object]], *, replay: bool = False
    ) -> TeamReviewAssignment | None:
        result = cls.build_assignment(agent, files, replay=replay)
        return result if isinstance(result, TeamReviewAssignment) else None

    @staticmethod
    def build_assignment(
        agent: TeamAgent, files: Sequence[Mapping[str, object]], *, replay: bool = False
    ) -> TeamReviewAssignment | AssignmentRejection:
        if agent.config.mode != "shadow" or agent.config.model is None:
            return AssignmentRejection.REVIEWER_DISABLED
        changes: list[dict[str, str]] = []
        for file in files:
            name, old_name = file.get("filename"), file.get("previous_filename")
            if not isinstance(name, str) or (
                file.get("status") == "renamed" and not isinstance(old_name, str)
            ):
                return AssignmentRejection.INVALID_CHANGED_FILE
            paths = (old_name, name) if isinstance(old_name, str) else (name,)
            if not replay and not any(agent.config.includes(path) for path in paths):
                continue
            if any(agent.config.excludes(path) for path in paths):
                continue
            patch = file.get("patch")
            if not isinstance(patch, str) or not patch:
                continue
            changes.append({"path": name, "previous_path": paths[0], "patch": patch})
        payload = json.dumps(changes, ensure_ascii=False)
        if not changes:
            return AssignmentRejection.NO_ELIGIBLE_PATCHES
        if len(payload.encode()) > _MAX_PATCH_BYTES:
            return AssignmentRejection.PATCH_BUDGET_EXCEEDED
        if agent.context:
            payload = json.dumps(
                {"patches": changes, "reference_material": dict(agent.context)}, ensure_ascii=False
            )
        publish = not replay
        instructions = prompt(
            "reviewer/team-shadow", instructions=agent.instructions, publish=publish
        )
        return TeamReviewAssignment(
            name=agent.name,
            model=agent.config.model,
            instructions=instructions,
            publish_to_github=publish,
            changes=payload,
        )
