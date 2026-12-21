"""Which of the backend's own jobs a GitHub delivery starts.

MDA's GitHub channel hands every delivery to the backend (``/mda/github/deliveries``),
and the backend picks its work here, from the delivery's event, its action and what
Open SWE knows about its repository: reviews, walkthroughs, human review, the merge
queue, CI and the pull request state the dashboard shows. The channel decides only
what starts an agent run there (``mda/rt/github_routes.py``).
"""

import re
from collections.abc import Mapping, Sequence
from typing import Final

from runtime_api.github import GitHubDeliveryFacts, GitHubWorkName

from openswe.merge_queue.validation_contract import ValidationDispatch
from openswe.webhooks.common import (
    GH_PR_AGENT_STATE_ACTIONS,
    GH_PR_FIRST_REVIEW_ACTIONS,
    GH_PR_WATCH_TOGGLE_ACTIONS,
    GITHUB_CI_EVENTS,
    SUPPORTED_GH_COMMENT_ACTIONS,
)

# GitHub sends these to every App: it was installed, removed or suspended, or its
# repositories changed.
INSTALLATION_EVENTS: Final = frozenset({"installation", "installation_repositories"})
# The actions after which a person may reach other repositories through an installation
# they keep, by event (every action when ``None``): org and team membership, a team's
# repositories or permission on them, collaborators, and a repository's name, owner,
# visibility or existence. Edits to anything else, such as a description, keep the listings.
ACCESS_ACTIONS: Final[Mapping[str, frozenset[str] | None]] = {
    # A renamed org renames every repository in it.
    "organization": frozenset({"member_added", "member_removed", "renamed"}),
    "membership": None,
    "member": None,
    "team": frozenset({"added_to_repository", "removed_from_repository", "edited", "deleted"}),
    "repository": frozenset(
        {
            "created",
            "deleted",
            "renamed",
            "transferred",
            "publicized",
            "privatized",
            "archived",
            "unarchived",
        }
    ),
}
# Pull request actions after which the walkthrough plans the pull request, drafts included.
PR_WALKTHROUGH_ACTIONS: Final = frozenset({"opened", "reopened", "ready_for_review", "synchronize"})
# Pull request actions that can change who may approve it, or the base whose rules apply.
APPROVAL_POLICY_ACTIONS: Final = frozenset(
    {"opened", "reopened", "synchronize", "ready_for_review", "edited"}
)
REVIEW_THREAD_ACTIONS: Final = frozenset({"resolved", "unresolved"})


def delivery_work(
    event: str, payload: Mapping[str, object], facts: GitHubDeliveryFacts
) -> tuple[GitHubWorkName, ...]:
    """The backend's work a delivery of ``event`` starts, in the order it runs."""
    if not facts.allowed:
        # The repository allowlist doesn't take it.
        return ()
    action = str(payload.get("action") or "")
    if event in INSTALLATION_EVENTS or (
        event in ACCESS_ACTIONS
        and ((actions := ACCESS_ACTIONS[event]) is None or action in actions)
    ):
        # About the installation or who reaches what, so no workspace owns it.
        return ("forget_cached_repos",)
    if event in ACCESS_ACTIONS:
        return ()
    if not facts.routable:
        return ()
    if event == "merge_group":
        return ("wake_merge_queue",)
    work: list[GitHubWorkName] = []
    if event in {"push", "pull_request", "pull_request_review"} or (
        ValidationDispatch.matches_completion(event, payload)
    ):
        work.append("wake_merge_queue")
    if event == "pull_request":
        return (*work, *_pull_request(action, facts))
    if event == "push":
        if facts.auto_review:
            work.append("review_push")
    elif event in GITHUB_CI_EVENTS:
        work.append("ci_event")
        if event == "check_run" and action == "completed":
            # It may say a pull request's preview is deployed (``PreviewReady``).
            work.append("review_apps_on_preview")
    elif event == "pull_request_review_thread":
        if action in REVIEW_THREAD_ACTIONS:
            work.append("sync_review_thread")
    elif event == "pull_request_review" and action in {"submitted", "dismissed"}:
        # Any reviewer's verdict can complete a review request, Open SWE's own included.
        work.append("settle_human_reviews")
        if action == "submitted":
            work.append("record_completed_review")
        work.append("evaluate_approval_policy")
    if _auto_fix_comment(event, action, payload, facts.tags):
        work.append("auto_fix_comment")
    return tuple(work)


def _auto_fix_comment(
    event: str, action: str, payload: Mapping[str, object], tags: Sequence[str]
) -> bool:
    if action not in SUPPORTED_GH_COMMENT_ACTIONS.get(event, ()):
        return False
    if event == "pull_request_review":
        item = payload.get("review")
    elif event == "pull_request_review_comment":
        item = payload.get("comment")
        if not isinstance(item, Mapping) or item.get("in_reply_to_id") is not None:
            return False
    elif event == "issue_comment":
        issue = payload.get("issue")
        if not isinstance(issue, Mapping) or issue.get("pull_request") is None:
            return False
        item = payload.get("comment")
    else:
        return False
    if not isinstance(item, Mapping):
        return False
    body = str(item.get("body") or "")
    if not body or not tags:
        return True
    escaped = (re.escape(tag) for tag in sorted(tags, key=len, reverse=True))
    return (
        re.search(r"(?<![\w.@-])(?:" + "|".join(escaped) + r")(?![\w-])", body, re.IGNORECASE)
        is None
    )


def _pull_request(action: str, facts: GitHubDeliveryFacts) -> list[GitHubWorkName]:
    if facts.gated:
        # The public-repo gate turned the sender away.
        return []
    work: list[GitHubWorkName] = []
    if action in PR_WALKTHROUGH_ACTIONS:
        work.append("walkthrough_pull_request")
        if facts.auto_review:
            work.append("review_apps_on_preview")
    if action in {"opened", "edited"} or action in GH_PR_AGENT_STATE_ACTIONS:
        work.append("track_pull_request_state")
    if action == "synchronize":
        # Not gated on automatic review: an approval outlives turning review off.
        work += ["withdraw_superseded_approvals", "review_fork_push"]
    if action == "opened" or action in GH_PR_AGENT_STATE_ACTIONS:
        work.append("track_pull_request_usage")
    if action in APPROVAL_POLICY_ACTIONS:
        work.append("evaluate_approval_policy")
    if action == "closed":
        work += [
            "settle_review_on_close",
            "stop_preview_runs_on_close",
            "delete_app_documents_on_close",
            "delete_review_sandboxes_on_close",
        ]
    elif action in GH_PR_AGENT_STATE_ACTIONS or action in {"enqueued", "dequeued"}:
        work.append("settle_human_reviews")
    if action == "reopened":
        work.append("delete_review_sandboxes_on_close")
    if action in {
        "synchronize",
        "closed",
        "ready_for_review",
        "enqueued",
        "dequeued",
        "auto_merge_enabled",
        "auto_merge_disabled",
        "converted_to_draft",
    }:
        work.append("update_baby_sit_watch")
    if action in GH_PR_WATCH_TOGGLE_ACTIONS:
        work.append("update_reviewer_watch")
    elif action in GH_PR_FIRST_REVIEW_ACTIONS and facts.auto_review:
        work.append("review_pull_request")
    return work
