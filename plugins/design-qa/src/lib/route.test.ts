import { describe, expect, it } from "vitest"

import { parseRoute, routePath, type Route } from "./route"

describe("the People tab's route", () => {
  it.each<[string, Route]>([
    ["/people", { page: "inbox", scope: "people", index: 0 }],
    [
      "/people/nick-kim",
      { page: "inbox", scope: "people", index: 0, person: "nick-kim" },
    ],
    [
      "/people/nick-kim/3",
      { page: "inbox", scope: "people", index: 2, person: "nick-kim" },
    ],
  ])("reads %s and writes it back", (path, route) => {
    expect(parseRoute(path)).toEqual(route)
    expect(routePath(route)).toBe(path)
  })

  it("wins over a pull request in a repository owned by people", () => {
    expect(parseRoute("/people/app/12")).toEqual({
      page: "inbox",
      scope: "people",
      index: 11,
      person: "app",
    })
  })
})

describe("saved run findings links", () => {
  const path = "/owner/repo/23/runs/my-run"
  const savedRun = {
    page: "pull" as const,
    pr: { owner: "owner", repo: "repo", number: 23 },
    run: "my-run",
  }

  it("opens both severity filters and the unfiltered findings tab on the saved run", () => {
    expect(parseRoute(`${path}/findings/error`)).toEqual({
      ...savedRun,
      findings: "error",
    })
    expect(routePath({ ...savedRun, findings: "error" })).toBe(
      `${path}/findings/error`
    )
    expect(parseRoute(`${path}/findings/warning`)).toEqual({
      ...savedRun,
      findings: "warning",
    })
    expect(routePath({ ...savedRun, findings: "warning" })).toBe(
      `${path}/findings/warning`
    )
    expect(parseRoute(`${path}/findings`)).toEqual({
      ...savedRun,
      findings: "all",
    })
    expect(routePath({ ...savedRun, findings: "all" })).toBe(`${path}/findings`)
  })

  it("keeps old saved-run URLs and PR links on comparisons", () => {
    expect(parseRoute(path)).toEqual(savedRun)
    expect(parseRoute("/owner/repo/23?run=my-run")).toEqual(savedRun)
    expect(parseRoute("/owner/repo/23")).toEqual({ ...savedRun, run: null })
    expect(routePath(savedRun)).toBe(path)
  })

  it("rejects unknown findings filters", () => {
    expect(parseRoute(`${path}/findings/info`).page).toBe("inbox")
  })
})
