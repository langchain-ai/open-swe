import { describe, expect, it } from "vitest"
import type { OpenPullRequest, ReviewDetail } from "@/lib/api"
import { statusLabels } from "@/features/reviews/lib/status"
import { pullRequestStanding } from "./pullRequestStanding"

const detail = {
  pr: {
    state: "open",
    merged_at: null,
    base_ref: "main",
    author: { login: "a" },
    requested_reviewers: [],
  },
  findings: [],
} as unknown as ReviewDetail

const status = (mergeState: string) =>
  ({
    draft: false,
    mergeable: true,
    mergeState,
    ci: "passing",
    failingChecks: [],
    missingChecks: [],
    reviewRequired: false,
    reviewDecision: "approved",
    statusAvailable: true,
    unresolvedThreads: 0,
  }) as unknown as OpenPullRequest

describe("pullRequestStanding", () => {
  it("says ready only when GitHub reports a clean merge state", () => {
    expect(
      pullRequestStanding(detail, status("clean"), "a", null).headline
    ).toBe("Approved and ready to merge.")
  })

  it("shows the queue only after GitHub confirms the PR is in it", () => {
    const ready = { ...status("clean"), mergeQueueEnabled: true }
    expect(pullRequestStanding(detail, ready, "a", null).headline).toBe(
      "Approved and ready to merge."
    )
    const queued = { ...ready, inMergeQueue: true }
    expect(pullRequestStanding(detail, queued, "a", null).headline).toBe(
      "In merge queue."
    )
    expect(
      pullRequestStanding(detail, { ...queued, ci: "pending" }, "a", null)
        .headline
    ).toBe("In merge queue.")
  })

  it("takes its tone from the first status pill", () => {
    const pending = {
      ...status("blocked"),
      ci: "pending",
      reviewRequired: true,
      reviewDecision: "none",
    } as OpenPullRequest
    expect(statusLabels(pending)[0]).toBe("Approval required")
    const standing = pullRequestStanding(detail, pending, "a", null)
    expect(standing.tone).toBe("waiting")
    expect(standing.headline).toBe("Waiting on an approval.")
    const unreadable = { ...status("clean"), statusAvailable: false }
    expect(pullRequestStanding(detail, unreadable, "a", null).tone).toBe(
      "unknown"
    )
  })

  it("does not claim readiness while GitHub blocks the merge", () => {
    const standing = pullRequestStanding(detail, status("blocked"), "a", null)
    expect(standing.tone).toBe("blocked")
    expect(standing.headline).toBe(
      "Approved, but GitHub is blocking the merge."
    )
  })
})
