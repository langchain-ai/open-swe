/** @vitest-environment jsdom */
import { afterEach, expect, it } from "vitest"

import { reviewFilterMemory } from "./reviewFilters"

afterEach(() => window.sessionStorage.clear())

it("fills in what the URL leaves out from this session's choices", () => {
  expect(reviewFilterMemory.resolve({})).toEqual({ tab: "mine" })
  reviewFilterMemory.rememberTab("to-review")
  reviewFilterMemory.rememberRepos(["acme/app"])
  expect(reviewFilterMemory.resolve({})).toEqual({
    tab: "to-review",
    repo: ["acme/app"],
  })
  expect(
    reviewFilterMemory.resolve({ tab: "all", repo: ["acme/web"] })
  ).toEqual({ tab: "all", repo: ["acme/web"] })
})

it("forgets a cleared repository filter and discards a corrupt one", () => {
  reviewFilterMemory.rememberRepos(["acme/app"])
  reviewFilterMemory.rememberRepos(undefined)
  expect(reviewFilterMemory.repos()).toBeUndefined()
  window.sessionStorage.setItem("open-swe.reviews.repo", "{")
  expect(reviewFilterMemory.repos()).toBeUndefined()
  expect(window.sessionStorage.getItem("open-swe.reviews.repo")).toBeNull()
})
