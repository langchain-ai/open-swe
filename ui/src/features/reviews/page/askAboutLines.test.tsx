/** @vitest-environment jsdom */

import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { act, cleanup, renderHook } from "@testing-library/react"
import { afterEach, beforeEach, expect, it, vi } from "vitest"

import { api, type ReviewDiffFile } from "@/lib/api"
import { useAskAboutLines } from "./askAboutLines"
import { reviewQueries } from "./queries"
import { useReviewPage } from "./store"

const pr = { owner: "acme", repo: "app", number: 7 }
const totals = { total_additions: 1, total_deletions: 1, truncated: false }
const file: ReviewDiffFile = {
  path: "src/a.ts",
  previousPath: null,
  baseSha: "a".repeat(40),
  headSha: "b".repeat(40),
  status: "modified",
  additions: 1,
  deletions: 1,
  patch: null,
}

beforeEach(() => {
  useReviewPage.getState().open({ ...pr, number: 8 }, null)
  useReviewPage.getState().open(pr, file.headSha)
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

it("keeps a multiline substring instead of widening to the selected lines", async () => {
  vi.spyOn(api, "getReviewFileContents").mockResolvedValue({
    originalContent: "old",
    modifiedContent: "before\nconst first = one;\nconst second = two;\nafter",
  })
  const client = new QueryClient()
  client.setQueryData(reviewQueries.diff(pr).queryKey, {
    ...totals,
    files: [file],
  })
  const { result } = renderHook(() => useAskAboutLines(pr), {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  })

  await act(() =>
    result.current(
      file.path,
      { start: 2, end: 3, side: "additions" },
      { selection: "one;\nconst second" }
    )
  )

  expect(useReviewPage.getState().chatReplies).toEqual([
    {
      source: "pull_request",
      part: "diff on src/a.ts:R2-3",
      before: "before\nconst first = ",
      selection: "one;\nconst second",
      after: " = two;\nafter",
      comment: "",
    },
  ])
  expect(useReviewPage.getState().chatExcerpts).toEqual([])
})

it("quotes deleted text against the old revision", async () => {
  vi.spyOn(api, "getReviewFileContents").mockResolvedValue({
    originalContent: "old context\nconst previous = value;\nold ending",
    modifiedContent: "new context\nconst previous = other;\nnew ending",
  })
  const client = new QueryClient()
  client.setQueryData(reviewQueries.diff(pr).queryKey, {
    ...totals,
    files: [{ ...file, headSha: "deletion" }],
  })
  const { result } = renderHook(() => useAskAboutLines(pr), {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  })

  await act(() =>
    result.current(
      file.path,
      { start: 2, end: 2, side: "deletions" },
      { selection: "previous" }
    )
  )

  expect(useReviewPage.getState().chatReplies[0]).toMatchObject({
    part: "diff on src/a.ts:L2",
    before: "old context\nconst ",
    selection: "previous",
    after: " = value;\nold ending",
  })
})

it("preserves selected words and both sides of a mixed range without file metadata", async () => {
  const client = new QueryClient()
  const { result } = renderHook(() => useAskAboutLines(pr), {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  })

  await act(() =>
    result.current(
      file.path,
      { start: 40, end: 47, side: "deletions", endSide: "additions" },
      { selection: "old word\nnew word" }
    )
  )

  expect(useReviewPage.getState().chatReplies[0]).toMatchObject({
    part: "diff on src/a.ts:L40-R47",
    selection: "old word\nnew word",
    before: "",
    after: "",
  })
})

it("still attaches whole-line excerpts for gutter selections", async () => {
  vi.spyOn(api, "getReviewFileContents").mockResolvedValue({
    originalContent: "old",
    modifiedContent: "before\nconst whole = value;\nafter",
  })
  const client = new QueryClient()
  client.setQueryData(reviewQueries.diff(pr).queryKey, {
    ...totals,
    files: [{ ...file, headSha: "gutter" }],
  })
  const { result } = renderHook(() => useAskAboutLines(pr), {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  })

  await act(() =>
    result.current(file.path, { start: 2, end: 2, side: "additions" })
  )

  expect(useReviewPage.getState().chatReplies).toEqual([])
  expect(useReviewPage.getState().chatExcerpts[0]?.snippet).toContain(
    "> 2 | const whole = value;"
  )
})
