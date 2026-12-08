import type { BadgeProps } from "@langchain/macaw-components/Badge"

import type { OpenPullRequest } from "@/lib/api"

export function pullRequestKey(pr: { repo: string; number: number }) {
  return `${pr.repo}#${pr.number}`
}

/** How far a condition holds the PR back from merging. */
export type ConditionTone = "ready" | "blocked" | "waiting" | "unknown"

/** Everything a status pill, the status dot and the status sentence can say about an open PR, most urgent first. */
const conditions = {
  draft: { label: "Draft", color: "secondary", tone: "waiting" },
  queued: { label: "Queued", color: "warning", tone: "waiting" },
  conflicted: { label: "Conflicted", color: "error", tone: "blocked" },
  failing: { label: "Failing", color: "error", tone: "blocked" },
  changesRequested: {
    label: "Changes Requested",
    color: "error",
    tone: "blocked",
  },
  checksMissing: { label: "Blocked", color: "error", tone: "blocked" },
  approvalRequired: {
    label: "Approval required",
    color: "warning",
    tone: "waiting",
  },
  pending: { label: "Pending", color: "warning", tone: "waiting" },
  behind: { label: "Behind", color: "warning", tone: "waiting" },
  blocked: { label: "Blocked", color: "error", tone: "blocked" },
  unavailable: {
    label: "Status unavailable",
    color: "warning",
    tone: "unknown",
  },
  approved: { label: "Approved", color: "success", tone: "ready" },
} as const satisfies Record<
  string,
  { label: string; color: BadgeProps["color"]; tone: ConditionTone }
>

export type Condition = keyof typeof conditions

/** The conditions an open PR is in, in the order the status sentence weighs them. */
export function pullRequestConditions(pr: OpenPullRequest): Condition[] {
  const holds: Record<Condition, boolean> = {
    draft: pr.draft === true,
    queued: pr.inMergeQueue === true,
    conflicted: isConflicted(pr),
    failing: hasFailingChecks(pr),
    changesRequested: pr.reviewDecision === "changes_requested",
    checksMissing: pr.missingChecks.length > 0,
    approvalRequired: pr.reviewRequired && !pr.draft,
    pending: pr.ci === "pending",
    behind: pr.mergeState === "behind",
    blocked: false,
    // Nothing known to be wrong is not the same as known to be fine.
    unavailable:
      !pr.statusAvailable ||
      (pr.ci === "unknown" && pr.reviewDecision === null),
    approved: pr.reviewDecision === "approved" && !pr.reviewRequired,
  }
  // Optional checks can fail or run without being why GitHub refuses the merge.
  const checksExplain = pr.requiredChecksPassing !== true
  const explained = (Object.keys(holds) as Condition[]).some(
    (condition) =>
      holds[condition] &&
      !["unavailable", "approved"].includes(condition) &&
      (checksExplain || (condition !== "failing" && condition !== "pending"))
  )
  // GitHub blocks the merge for a reason nothing else names, such as a ruleset.
  holds.blocked = pr.mergeState === "blocked" && !explained
  return (Object.keys(conditions) as Condition[]).filter(
    (condition) => holds[condition]
  )
}

/** One pill per condition the PR is in; Reviewable only when none applies. */
export function statusLabels(pr: OpenPullRequest): string[] {
  if (pr.detailsLoading) return ["Loading…"]
  if (pr.detailsError) return ["Could not load status"]
  const labels = [
    ...new Set(
      pullRequestConditions(pr).map((condition) => conditions[condition].label)
    ),
  ]
  return labels.length ? labels : ["Reviewable"]
}

/** The tone of a condition, for the status dot. */
export function conditionTone(condition: Condition): ConditionTone {
  return conditions[condition].tone
}

/** What a compact row adds under its pills: the specifics no pill names. */
export function statusDetail(pr: OpenPullRequest): string | null {
  if (pr.detailsLoading || pr.detailsError) return null
  if (pr.missingChecks.length)
    return pr.missingChecks.length === 1
      ? `${pr.missingChecks[0]} not reported`
      : `${pr.missingChecks.length} required checks not reported`
  if (pr.pendingChecks.length)
    return pr.pendingChecks.length === 1
      ? `${pr.pendingChecks[0]} running`
      : `${pr.pendingChecks.length} checks running`
  return null
}

export const statusColors: Record<string, BadgeProps["color"]> = {
  ...Object.fromEntries(
    Object.values(conditions).map(({ label, color }) => [label, color])
  ),
  Reviewable: "primary",
}

export function isConflicted(pr: OpenPullRequest) {
  return pr.mergeable === false || pr.mergeState === "dirty"
}

export function hasFailingChecks(pr: OpenPullRequest) {
  return pr.ci === "failing"
}

// An unreadable count must not hide the action: the conversations may well be
// there.
export function hasUnresolvedConversations(pr: OpenPullRequest) {
  return pr.unresolvedThreads === null || pr.unresolvedThreads > 0
}

/** Whether the PR has something for the Fix up button to look at. */
export function needsFixUp(pr: OpenPullRequest): boolean {
  return (
    isConflicted(pr) || hasFailingChecks(pr) || hasUnresolvedConversations(pr)
  )
}

// A conflicted branch cannot be updated by GitHub; Fix up covers it.
export function canUpdateBranch(pr: OpenPullRequest) {
  return (
    Boolean(pr.headSha) && pr.mergeable !== false && pr.mergeState !== "dirty"
  )
}

/** GitHub can't merge it yet, so the merge button queues auto-merge instead. */
export function mergesLater(pr: OpenPullRequest) {
  return (
    pr.reviewRequired ||
    pr.requiredChecksPassing !== true ||
    (pr.mergeState === "blocked" && pr.ci === "pending")
  )
}

export function canAttemptMerge(pr: OpenPullRequest) {
  if (pr.draft === true) return false
  return pr.mergeable !== false && pr.mergeState !== "dirty"
}
