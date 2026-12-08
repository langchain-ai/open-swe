import { expect, it } from "vitest"

import type { OpenPullRequest } from "@/lib/api"
import { canAttemptMerge, mergesLater, statusLabels } from "./status"

const pr = (fields: Partial<OpenPullRequest>) =>
  ({
    draft: false,
    mergeable: true,
    mergeState: "clean",
    ci: "passing",
    reviewRequired: false,
    reviewDecision: "none",
    requiredChecksPassing: true,
    missingChecks: [],
    statusAvailable: true,
    ...fields,
  }) as OpenPullRequest

it.each([
  [
    { inMergeQueue: true, reviewDecision: "approved" as const },
    ["Queued", "Approved"],
  ],
  [{ mergeState: "behind" }, ["Behind"]],
  [{ mergeState: "blocked" }, ["Blocked"]],
  [
    { mergeState: "blocked", reviewDecision: "approved" as const },
    ["Blocked", "Approved"],
  ],
  [{ mergeState: "blocked", reviewRequired: true }, ["Approval required"]],
  [{ missingChecks: ["E2E"] }, ["Blocked"]],
  [{ mergeState: "blocked", ci: "pending" as const }, ["Pending", "Blocked"]],
  [
    {
      mergeState: "blocked",
      ci: "pending" as const,
      requiredChecksPassing: false,
    },
    ["Pending"],
  ],
  [{ mergeState: "clean" }, ["Reviewable"]],
])("labels %o as %o", (fields, labels) => {
  expect(statusLabels(pr(fields))).toEqual(labels)
})

it.each([
  [{}, false],
  [{ reviewRequired: true }, true],
  [{ requiredChecksPassing: false }, true],
  [{ requiredChecksPassing: null }, true],
  [{ mergeState: "blocked", ci: "pending" as const }, true],
  [{ mergeState: "blocked" }, false],
])("merges %o later: %s", (fields, later) => {
  expect(mergesLater(pr(fields))).toBe(later)
})

it.each([
  [{ reviewRequired: true }, true],
  [{ draft: true }, false],
  [{ mergeable: false }, false],
  [{ mergeState: "dirty" }, false],
])("offers a merge for %o: %s", (fields, offered) => {
  expect(canAttemptMerge(pr(fields))).toBe(offered)
})
