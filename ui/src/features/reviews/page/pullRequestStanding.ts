import type { OpenPullRequest, ReviewDetail } from "@/lib/api"
import { sameLogin } from "@/features/reviews/lib/logins"
import {
  canAttemptMerge,
  canUpdateBranch,
  conditionTone,
  pullRequestConditions,
  type ConditionTone,
} from "@/features/reviews/lib/status"
import { openFindingCounts } from "./findings"
import { plural } from "./text"

export type StandingTone = ConditionTone | "merged" | "closed"

export type NextStep =
  | { kind: "merge" }
  | { kind: "mark-ready" }
  | { kind: "request-review" }
  | { kind: "update-branch" }
  | { kind: "agent" }

/** A supporting fact, and what clicking it opens. */
export interface StandingDetail {
  text: string
  opens: "findings" | "conversations"
}

export interface Standing {
  tone: StandingTone
  headline: string
  details: Array<StandingDetail>
  /** Null when there's nothing to do but review, which the header's Approve button always offers. */
  next: NextStep | null
}

/** Still open on GitHub, as a draft or ready for review. */
export function isLive(detail: ReviewDetail): boolean {
  return detail.pr.state === "open" || detail.pr.state === "draft"
}

/** One sentence on where the pull request stands, and the single thing to do next. */
export function pullRequestStanding(
  detail: ReviewDetail,
  status: OpenPullRequest | null | undefined,
  viewer: string | undefined,
  open: { current: number; outdated: number } | null
): Standing {
  if (detail.pr.merged_at)
    return { tone: "merged", headline: "Merged.", details: [], next: null }
  if (detail.pr.state === "closed")
    return {
      tone: "closed",
      headline: "Closed without merging.",
      details: [],
      next: null,
    }
  const details: Array<StandingDetail> = []
  const { bugs, flags } = openFindingCounts(detail.findings)
  if (bugs > 0)
    details.push({
      text: `Robin flagged ${plural(bugs, "bug")}`,
      opens: "findings",
    })
  else if (flags > 0)
    details.push({
      text: `Robin flagged ${plural(flags, "thing")} to look into`,
      opens: "findings",
    })
  if (!status)
    return {
      tone: "unknown",
      headline:
        status === undefined
          ? "Checking where this stands…"
          : "Open. Couldn't load its status from GitHub.",
      details,
      next: null,
    }
  const isAuthor = sameLogin(detail.pr.author?.login, viewer)
  const conversations = open ?? {
    current: status.unresolvedThreads ?? 0,
    outdated: 0,
  }
  if (conversations.current)
    details.push({
      text: plural(conversations.current, "open conversation"),
      opens: "conversations",
    })
  if (conversations.outdated)
    details.push({
      text: `${plural(conversations.outdated, "outdated conversation")} still unresolved`,
      opens: "conversations",
    })

  const [first] = pullRequestConditions(status)
  const tone = first ? conditionTone(first) : "ready"
  switch (first) {
    case "draft":
      return {
        tone,
        headline: "Still a draft.",
        details,
        next: { kind: "mark-ready" },
      }
    case "queued":
      return {
        tone,
        headline: "In merge queue.",
        details,
        next: canAttemptMerge(status) ? { kind: "merge" } : null,
      }
    case "conflicted":
      return {
        tone,
        headline: `Conflicts with ${detail.pr.base_ref}.`,
        details,
        next: { kind: "agent" },
      }
    case "failing":
      return {
        tone,
        headline: `${plural(status.failingChecks.length || 1, "check")} failing.`,
        details,
        next: { kind: "agent" },
      }
    case "changesRequested":
      return {
        tone,
        headline: "Changes requested.",
        details,
        next: isAuthor && conversations.current > 0 ? { kind: "agent" } : null,
      }
    case "checksMissing":
      return {
        tone,
        headline: `${plural(status.missingChecks.length, "required check")} never reported.`,
        details,
        next: null,
      }
    case "approvalRequired": {
      const askedOfViewer = detail.pr.requested_reviewers.some((reviewer) =>
        sameLogin(reviewer.login, viewer)
      )
      return {
        tone,
        headline: askedOfViewer
          ? "Waiting on your review."
          : "Waiting on an approval.",
        details,
        next: isAuthor ? { kind: "request-review" } : null,
      }
    }
    case "pending":
      return {
        tone,
        headline: "Checks are running.",
        details,
        next: canAttemptMerge(status) ? { kind: "merge" } : null,
      }
    case "behind":
      return {
        tone,
        headline: `Behind ${detail.pr.base_ref}.`,
        details,
        next: canUpdateBranch(status) ? { kind: "update-branch" } : null,
      }
    case "blocked":
      return {
        tone,
        headline: `${status.reviewDecision === "approved" ? "Approved, but" : "Open, but"} GitHub is blocking the merge.`,
        details,
        next: canAttemptMerge(status) ? { kind: "merge" } : null,
      }
    case "unavailable":
      return {
        tone,
        headline: "Open. Some of its status couldn't be read from GitHub.",
        details,
        next: canAttemptMerge(status) ? { kind: "merge" } : null,
      }
  }
  if (!canAttemptMerge(status))
    return { tone: "unknown", headline: "Open.", details, next: null }
  // GitHub would merge it, but someone still has something to say about it.
  const outstanding =
    bugs > 0
      ? plural(bugs, "bug")
      : flags > 0
        ? plural(flags, "flag")
        : conversations.current > 0
          ? plural(conversations.current, "open conversation")
          : null
  const approved = first === "approved"
  return {
    tone: outstanding ? "waiting" : "ready",
    headline: outstanding
      ? `${approved ? "Approved" : "Mergeable"}, with ${outstanding} still open.`
      : approved
        ? "Approved and ready to merge."
        : "Ready to merge.",
    details,
    next: { kind: "merge" },
  }
}
