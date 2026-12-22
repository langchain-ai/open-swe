"""Publish advisory team results against the matching primary review."""

import hashlib
import logging
import re
from collections import Counter
from collections.abc import Mapping
from typing import ClassVar

from pydantic import BaseModel
from runtime_api.team_review import TeamFinding, TeamReviewPublication

from openswe import event_claims
from openswe.github.http import GitHubError
from openswe.github.org_membership import OPEN_SWE_GITHUB_LOGINS
from openswe.github.pull_request_status import PullRequestClient
from openswe.github.pull_requests import PullRequest
from openswe.jobs import queue
from openswe.jobs.queue import Job
from openswe.review.diff import parse_unified_diff
from openswe.review.findings import get_thread_metadata
from openswe.review.team_agents import TeamAgentRegistry
from openswe.review.team_review import TeamReviewPlanner
from openswe.run_config import RunConfig

logger = logging.getLogger(__name__)

_CATEGORIES = {
    "authentication": "Authentication",
    "authorization": "Authorization",
    "tenant_isolation": "Tenant isolation",
    "sensitive_data": "Sensitive data exposure",
}
_RESULTS = {
    "failed": "Review failed.",
    "timed_out": "Review timed out.",
    "cancelled": "Review did not finish before the run ended.",
}


class TeamPublication(BaseModel):
    owner: str
    repo: str
    number: int
    thread_id: str
    base_sha: str
    result: TeamReviewPublication

    JOB: ClassVar[str] = "team_review_publication"

    @staticmethod
    def marker(thread_id: str, run_id: str) -> str:
        identity = hashlib.sha256(f"{thread_id}/{run_id}".encode()).hexdigest()
        return f"<!-- robin-team-review:{identity} -->"

    @classmethod
    async def enqueue(cls, thread_id: str, cfg: RunConfig, result: TeamReviewPublication) -> None:
        if (
            not TeamReviewPlanner.eligible(cfg)
            or not cfg.repo
            or not cfg.pr_number
            or not cfg.base_sha
            or not result.run_id
            or cfg.head_sha != result.head_sha
        ):
            return
        if not await event_claims.held("team_review_dispatch", f"{thread_id}:{cfg.invocation_id}"):
            return
        publication = cls(
            owner=cfg.repo.owner,
            repo=cfg.repo.name,
            number=cfg.pr_number,
            thread_id=thread_id,
            base_sha=cfg.base_sha,
            result=result,
        )
        await queue.schedule(
            cls.JOB,
            publication.model_dump(mode="json"),
            key=publication.marker(thread_id, result.run_id),
            replace=False,
        )

    @classmethod
    async def retry(cls, job: Job) -> None:
        publication = cls.model_validate(job.payload)
        async with PullRequestClient.as_app(
            publication.owner, publication.repo, publication.number
        ) as pull:
            await publication.publish(pull)

    async def current(self, pull: PullRequestClient) -> bool:
        data = await pull.pull()
        head, base = data.get("head"), data.get("base")
        if not isinstance(head, dict) or not isinstance(base, dict):
            return False
        base_repo, head_repo = base.get("repo"), head.get("repo")
        if not isinstance(base_repo, dict) or not isinstance(head_repo, dict):
            return False
        return (
            data.get("state") == "open"
            and head.get("sha") == self.result.head_sha
            and base_repo.get("private") is True
            and base_repo.get("full_name") == head_repo.get("full_name") == pull.repo.full_name
        )

    async def primary_skipped(self) -> bool:
        metadata = await get_thread_metadata(self.thread_id)
        if (
            metadata.get("last_reviewed_run_id") != self.result.run_id
            or metadata.get("last_reviewed_sha") != self.result.head_sha
        ):
            return False
        pr = await PullRequest.get(self.owner, self.repo, self.number)
        return pr is not None and any(
            review.reviewer_thread_id == self.thread_id
            and review.head_sha == self.result.head_sha
            and review.github_review_id is None
            and review.finding_count == 0
            for review in pr.reviews
        )

    @staticmethod
    def authored(record: Mapping[str, object]) -> bool:
        user = record.get("user") or {}
        return (
            isinstance(user, dict) and str(user.get("login", "")).lower() in OPEN_SWE_GITHUB_LOGINS
        )

    @staticmethod
    def changed_line(patch: str, finding: TeamFinding) -> bool:
        for file in parse_unified_diff(f"diff --git a/file b/file\n{patch}"):
            for hunk in file.hunks:
                line = hunk.new_start if finding.side == "RIGHT" else hunk.old_start
                change = "+" if finding.side == "RIGHT" else "-"
                for text in hunk.body.split("\n")[1:]:
                    if text.startswith(change) and line == finding.line:
                        return True
                    if text.startswith((change, " ")):
                        line += 1
        return False

    async def publish(self, pull: PullRequestClient) -> None:
        if not self.result.run_id or not await self.current(pull):
            return
        marker = self.marker(self.thread_id, self.result.run_id)
        settled = marker.replace("robin-team-review", "robin-team-review-results")
        review_id = self.result.primary_review_id
        fallback = review_id is None
        body = ""
        if review_id is not None:
            review = await pull.review(review_id)
            if (
                not isinstance(review, dict)
                or not self.authored(review)
                or review.get("commit_id") != self.result.head_sha
                or not isinstance(body := review.get("body"), str)
                or marker not in body
                or settled in body
            ):
                return
        elif not await self.primary_skipped() or any(
            settled in row["body"] and self.authored(row)
            for row in await pull.review_publications(findings=False)
        ):
            return

        registry = await TeamAgentRegistry.from_default_branch(pull.repo)
        eligible = {agent.name: agent for agent in registry.agents if agent.config.mode == "shadow"}
        if registry.sha != self.result.definition_sha:
            pinned = await TeamAgentRegistry.from_commit(pull.repo, self.result.definition_sha)
            eligible = {
                agent.name: agent
                for agent in pinned.agents
                if agent.name in eligible and eligible[agent.name].config == agent.config
            }
        if not eligible.keys() & {result.name for result in self.result.results}:
            return
        comparison = await pull.repo.compare(self.base_sha, self.result.head_sha)
        if len(comparison.files) >= 300:
            return

        lines = ["- **Robin · Active** — No new issues reported."] if fallback else []
        comments: dict[str, dict[str, object]] = {}
        owners: dict[str, str] = {}
        statuses: dict[str, str] = {}
        for result in sorted(self.result.results, key=lambda item: item.name):
            name = result.name
            if name in statuses or (agent := eligible.get(name)) is None:
                continue
            if TeamReviewPlanner.assignment(agent, comparison.files) is None:
                continue
            if result.status != "completed":
                statuses[name] = _RESULTS[result.status]
                continue
            statuses[name] = "Completed; no findings." if not result.findings else "Completed."
            for finding in result.findings:
                file = next(
                    (file for file in comparison.files if file.get("filename") == finding.path),
                    None,
                )
                if file is None:
                    continue
                paths = [
                    path
                    for key in ("filename", "previous_filename")
                    if isinstance(path := file.get(key), str)
                ]
                patch = file.get("patch")
                if (
                    not isinstance(patch, str)
                    or not any(map(agent.config.includes, paths))
                    or any(map(agent.config.excludes, paths))
                ):
                    continue
                if not self.changed_line(patch, finding):
                    continue
                tag = hashlib.sha256(
                    f"{marker}/{name}/{finding.path}/{finding.side}/{finding.line}/{finding.category}".encode()
                ).hexdigest()
                tag = f"<!-- robin-team-finding:{tag} -->"
                label = name.replace("_", r"\_").title()
                comments[tag] = {
                    "body": f"**{label} · Shadow — {_CATEGORIES[finding.category]}**\n\n"
                    "Check the security boundary at this line and verify the expected controls.\n\n"
                    f"{tag}",
                    "commit_id": self.result.head_sha,
                    "path": finding.path,
                    "line": finding.line,
                    "side": finding.side,
                }
                owners[tag] = name

        if not statuses:
            return
        existing = await pull.review_publications(findings=True) if comments else []
        expected = {
            item.name: len({f.model_dump_json() for f in item.findings})
            for item in self.result.results
        }
        posted: Counter[str] = Counter()
        for tag, comment in comments.items():
            if any(tag in row["body"] and self.authored(row) for row in existing):
                posted[owners[tag]] += 1
                continue
            if not await self.current(pull):
                return
            try:
                await pull.add_review_comment(comment)
            except GitHubError as exc:
                if exc.response.status_code != 422 or exc.rate_limited:
                    raise
                logger.warning("GitHub rejected an advisory finding anchor")
            else:
                posted[owners[tag]] += 1
        for name, status in statuses.items():
            if status == "Completed.":
                if not posted[name]:
                    status = "Completed; findings could not be posted."
                elif posted[name] < expected[name]:
                    status = "Some findings reported separately; others could not be posted."
                else:
                    status = "Findings reported separately."
            label = name.replace("_", r"\_").title()
            lines.append(f"- **{label} · Shadow** — {status}")
        if not await self.current(pull):
            return
        summary = "\n".join(lines)
        if review_id is None:
            await pull.create_review(
                {
                    "commit_id": self.result.head_sha,
                    "event": "COMMENT",
                    "body": f"## Robin Review\n\n{summary}\n\n{settled}",
                }
            )
            return

        await pull.edit_review(review_id, f"{self.with_summary(body, summary)}\n\n{settled}")

    @staticmethod
    def with_summary(body: str, summary: str) -> str:
        if count_marker := re.search(r"^<!-- robin-primary-findings:([0-9]+) -->$", body, re.M):
            count = int(count_marker[1])
            result = (
                f"{count} potential {'issue' if count == 1 else 'issues'} reported."
                if count
                else "No issues reported."
            )
            return body.replace(count_marker[0], f"- **Robin · Active** — {result}\n{summary}", 1)
        start, boundary, tail = body.partition("\n- **Robin · Active**")
        if boundary:
            line, newline, rest = tail.partition("\n")
            return f"{start}{boundary}{line}\n{summary}{newline}{rest}"
        return f"{body}\n\n{summary}"
