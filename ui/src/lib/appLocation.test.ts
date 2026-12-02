/** @vitest-environment jsdom */

import { beforeEach, describe, expect, it } from "vitest"

import {
  getLastAppLocation,
  getLastSectionLocation,
  rememberAppLocation,
} from "./appLocation"

beforeEach(() => {
  window.sessionStorage.clear()
})

describe("app location", () => {
  it.each([
    "/agents/thread-1?view=diff#latest",
    "/assistant",
    "/assistant?noRepo=true",
    "/assistant/thread-1",
  ])("restores the last app location: %s", (href) => {
    rememberAppLocation(href)

    expect(getLastAppLocation()).toBe(href)
  })

  it.each([
    "/my-settings",
    "/assistant-external",
    "https://example.com/assistant",
  ])("ignores locations outside the app: %s", (href) => {
    rememberAppLocation("/agents/thread-1")
    rememberAppLocation(href)

    expect(getLastAppLocation()).toBe("/agents/thread-1")
  })

  it("defaults to the app home", () => {
    expect(getLastAppLocation()).toBe("/agents")
  })
})

describe("section location", () => {
  it("restores the last location within each section", () => {
    rememberAppLocation("/agents/reviews?tab=all&page=2")
    rememberAppLocation("/agents/skills?tab=mine")
    rememberAppLocation("/agents/thread-1")

    expect(getLastSectionLocation("/agents/reviews")).toBe(
      "/agents/reviews?tab=all&page=2"
    )
    expect(getLastSectionLocation("/agents/skills")).toBe(
      "/agents/skills?tab=mine"
    )
  })

  it.each([
    [
      "/agents/reviews?tab=mine&repo=%5B%22acme%2Fapi%22%5D&pr=acme%2Fapi%2342&queue=%5B%22acme%2Fapi%2342%22%5D&files=%5B%22a.ts%22%5D&at=12%40a.ts#assessment-feedback",
      "/agents/reviews?tab=mine&repo=%5B%22acme%2Fapi%22%5D",
    ],
    ["/agents/reviews/acme/api/42?tab=mine", "/agents/reviews?tab=mine"],
  ])(
    "returns to the pull request list rather than the last pull request: %s",
    (href, list) => {
      rememberAppLocation(href)

      expect(getLastSectionLocation("/agents/reviews")).toBe(list)
      expect(getLastAppLocation()).toBe(href)
    }
  )

  it("defaults to the section root", () => {
    rememberAppLocation("/agents/reviews-external")

    expect(getLastSectionLocation("/agents/reviews")).toBe("/agents/reviews")
  })
})
