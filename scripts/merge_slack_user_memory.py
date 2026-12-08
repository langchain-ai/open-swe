"""One-time migration: merge MDA user memory from people's Slack principals into their Robin ones.

Slack links imported from the legacy Store user mappings have no ``team_id``, so
``/mda/resolve-user`` never maps their senders to a Robin user and their Slack runs
keep user memory under their own Slack principal. Web and desktop runs use the
Robin principal, so the same person sees two memories. Run this before and after
backfilling those links' ``team_id``, which moves their Slack runs to the Robin
principal.

For each ``user_id,slack_user_id`` row of the CSV, files only in the Slack
principal's repo are added to the Robin principal's repo, ones whose Slack copy
the Robin file already holds are skipped, a differing ``AGENTS.md`` gets the
Slack copy appended, and any other differing file keeps the Robin copy and is
reported. The Slack repos are never changed.

Agent Auth only resolves principals get-or-create, so the dry run may create a
principal for someone who has none yet; their first run would create the same one.

Usage:
    uv run python scripts/merge_slack_user_memory.py --csv users.csv \\
        --workspace-id <MDA workspace> --slack-team-id <T…> \\
        --deploy-handle <deployment repo> --deployment-id <host project id>
    ... --apply

Reads ``LANGSMITH_API_KEY`` and ``LANGSMITH_ENDPOINT``.
"""

import argparse
import csv
import json
import logging
import os
import urllib.request
from dataclasses import dataclass, field

from langsmith import Client
from langsmith.schemas import FileEntry
from langsmith.utils import LangSmithNotFoundError

# MDA's own repo naming and agent linking, so the merged repos are the ones its runs mount.
from managed_deepagents._memory.agent_link import _link as link_repo_to_agent  # noqa: PLC2701
from managed_deepagents._memory.user_memory import user_memory_repo_handle  # noqa: PLC2701

logger = logging.getLogger(__name__)

AGENTS_FILE = "AGENTS.md"
SLACK_SEPARATOR = "\n\n## From Slack\n\n"


@dataclass
class MergePlan:
    """What merging one Slack repo's files into a Robin repo would change."""

    writes: dict[str, str] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)


def merge_files(source: dict[str, str], target: dict[str, str]) -> MergePlan:
    """The writes that bring ``source``'s files into ``target`` without losing either side."""
    plan = MergePlan()
    for path, content in sorted(source.items()):
        existing = target.get(path)
        if existing is None:
            plan.writes[path] = content
        elif content.strip() in existing:
            plan.skipped.append(path)
        elif path == AGENTS_FILE:
            plan.writes[path] = existing.rstrip() + SLACK_SEPARATOR + content.strip() + "\n"
        else:
            plan.conflicts.append(path)
    return plan


class Migration:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.endpoint = os.environ["LANGSMITH_ENDPOINT"].rstrip("/")
        self.api_key = os.environ["LANGSMITH_API_KEY"]
        self.client = Client(api_url=self.endpoint, api_key=self.api_key)

    def principal(self, provider: str, issuer: str, subject: str) -> tuple[str, bool]:
        """The principal for an identity, and whether this call created it."""
        request = urllib.request.Request(
            f"{self.endpoint}/v1/agent-auth/principals",
            method="POST",
            data=json.dumps({"provider": provider, "issuer": issuer, "subject": subject}).encode(),
            headers={
                "x-api-key": self.api_key,
                "x-tenant-id": self.args.workspace_id,
                "content-type": "application/json",
            },
        )
        with urllib.request.urlopen(request) as response:
            return json.load(response)["principal"]["id"], response.status == 201

    def files(self, handle: str) -> tuple[dict[str, str], str | None]:
        """A repo's files and head commit; a repo never written has neither."""
        try:
            context = self.client.pull_agent(handle)
        except LangSmithNotFoundError:
            return {}, None
        files = {p: e.content for p, e in context.files.items() if isinstance(e, FileEntry)}
        return files, context.commit_hash

    def migrate(self, user_id: str, slack_user_id: str) -> str:
        slack, created = self.principal("slack", self.args.slack_team_id, slack_user_id)
        if created:
            return "skip: never used Slack on MDA"
        source, _ = self.files(user_memory_repo_handle(self.args.deploy_handle, slack))
        if not source:
            return "skip: no Slack memory"
        robin, _ = self.principal("trusted_backend", self.args.workspace_id, user_id)
        target_handle = user_memory_repo_handle(self.args.deploy_handle, robin)
        target, head = self.files(target_handle)
        plan = merge_files(source, target)
        summary = (
            f"write {sorted(plan.writes)} skip {plan.skipped} conflicts {plan.conflicts}"
            f" (Robin repo {'has ' + str(len(target)) + ' files' if target else 'empty'})"
        )
        if not plan.writes:
            return "noop: " + summary
        if not self.args.apply:
            return "plan: " + summary
        self.client.push_agent(
            target_handle,
            files={p: FileEntry(type="file", content=c) for p, c in plan.writes.items()},
            parent_commit=head,
        )
        link_repo_to_agent(target_handle, "user", self.args.deployment_id, lambda: self.client)
        return "merged: " + summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--csv", required=True, help="rows of user_id,slack_user_id")
    parser.add_argument("--workspace-id", required=True)
    parser.add_argument("--slack-team-id", required=True)
    parser.add_argument("--deploy-handle", required=True)
    parser.add_argument("--deployment-id", required=True)
    parser.add_argument("--apply", action="store_true", help="write; the default is a dry run")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    migration = Migration(args)
    with open(args.csv, newline="") as handle:
        rows = list(csv.DictReader(handle))
    failures = 0
    for row in rows:
        user_id, slack_user_id = row["user_id"].strip(), row["slack_user_id"].strip()
        try:
            outcome = migration.migrate(user_id, slack_user_id)
        except Exception as error:  # noqa: BLE001 - report every user, then the failures
            failures += 1
            outcome = f"FAILED: {error!r}"
        logger.info("%s %s %s", user_id, slack_user_id, outcome)
    logger.info(
        "%d users, %d failed, %s", len(rows), failures, "applied" if args.apply else "dry run"
    )


if __name__ == "__main__":
    main()
