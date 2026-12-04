/** @vitest-environment jsdom */
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  redirect,
} from "@tanstack/react-router"
import { expect, it } from "vitest"

import { isLegacyReviewHref, reviewLocationRewrite } from "./reviewLocation"
import { validateReviewsSearch } from "./search"

async function openRouter(href: string, basepath = "/") {
  const root = createRootRoute()
  const list = createRoute({
    getParentRoute: () => root,
    path: "agents/reviews",
    validateSearch: validateReviewsSearch,
    beforeLoad: ({ search, location }) => {
      if (isLegacyReviewHref(location.publicHref, basepath))
        throw redirect({
          to: "/agents/reviews",
          search,
          hash: location.hash,
          replace: true,
        })
    },
  })
  const legacy = createRoute({
    getParentRoute: () => root,
    path: "agents/reviews/$owner/$repo/$number",
    beforeLoad: ({ params }) => {
      throw redirect({
        to: "/agents/reviews",
        search: { pr: `${params.owner}/${params.repo}#${params.number}` },
        replace: true,
      })
    },
  })
  const githubSwap = createRoute({
    getParentRoute: () => root,
    path: "$owner/$repo/pull/$number",
  })
  const router = createRouter({
    isServer: false,
    routeTree: root.addChildren([list, legacy, githubSwap]),
    history: createMemoryHistory({ initialEntries: [href] }),
    rewrite: reviewLocationRewrite,
    basepath,
  })
  await router.load()
  return router
}

it("serves a pull request's review at /reviews/<owner>/<repo>/pull/<number>", async () => {
  const router = await openRouter("/reviews/acme/api/pull/12?tab=mine#files")
  const location = router.state.location
  expect(location.pathname).toBe("/agents/reviews/")
  expect(location.search).toMatchObject({ pr: "acme/api#12", tab: "mine" })
  expect(location.publicHref).toBe("/reviews/acme/api/pull/12?tab=mine#files")
  expect(router.state.matches.map((match) => match.routeId)).toContain(
    "/agents/reviews"
  )
})

it("moves a legacy ?pr= URL to the clean path", async () => {
  const router = await openRouter(
    "/agents/reviews?pr=acme%2Fapi%2312&tab=mine#files"
  )
  expect(router.state.location.search.pr).toBe("acme/api#12")
  expect(router.state.location.publicHref).toBe(
    "/reviews/acme/api/pull/12?tab=mine#files"
  )
})

it("moves a legacy /agents/reviews/<owner>/<repo>/<number> URL to the clean path", async () => {
  const router = await openRouter("/agents/reviews/acme/api/12")
  expect(router.state.location.search.pr).toBe("acme/api#12")
  expect(router.state.location.publicHref).toBe("/reviews/acme/api/pull/12")
})

it("serves the list at /reviews and moves /agents/reviews to it", async () => {
  const clean = await openRouter("/reviews?tab=all")
  expect(clean.state.location.pathname).toBe("/agents/reviews/")
  expect(clean.state.location.publicHref).toBe("/reviews?tab=all")
  const legacy = await openRouter("/agents/reviews?tab=all")
  expect(legacy.state.location.publicHref).toBe("/reviews?tab=all")
  const slash = await openRouter("/agents/reviews/")
  expect(slash.state.location.publicHref).toBe("/reviews")
  const based = await openRouter("/dash/agents/reviews", "/dash")
  expect(based.state.location.publicHref).toBe("/dash/reviews")
})

it("does not mistake a repo named agents/reviews for a legacy URL", async () => {
  const router = await openRouter("/reviews/agents/reviews/pull/1")
  expect(router.state.location.search.pr).toBe("agents/reviews#1")
  expect(router.state.location.publicHref).toBe(
    "/reviews/agents/reviews/pull/1"
  )
})

it("builds clean links for the page's internal destinations", async () => {
  const router = await openRouter("/agents/reviews?tab=mine")
  expect(
    router.buildLocation({
      to: "/agents/reviews",
      search: { pr: "acme/api#3", tab: "mine" },
    }).publicHref
  ).toBe("/reviews/acme/api/pull/3?tab=mine")
  expect(
    router.buildLocation({
      to: "/agents/reviews/$owner/$repo/$number",
      params: { owner: "acme", repo: "api", number: "3" },
    }).publicHref
  ).toBe("/reviews/acme/api/pull/3")
  expect(
    router.buildLocation({ to: "/agents/reviews", search: { tab: "all" } })
      .publicHref
  ).toBe("/reviews?tab=all")
})

it("works under a basepath", async () => {
  const router = await openRouter("/dash/reviews/acme/api/pull/12", "/dash")
  expect(router.state.location.search.pr).toBe("acme/api#12")
  const legacy = await openRouter(
    "/dash/agents/reviews?pr=acme%2Fapi%2312",
    "/dash"
  )
  expect(legacy.state.location.publicHref).toBe(
    "/dash/reviews/acme/api/pull/12"
  )
})

it("leaves GitHub-style pull request links and other paths alone", async () => {
  const swap = await openRouter("/acme/api/pull/12")
  expect(swap.state.location.pathname).toBe("/acme/api/pull/12")
  expect(swap.state.matches.map((match) => match.routeId)).toContain(
    "/$owner/$repo/pull/$number"
  )
  const malformed = await openRouter("/reviews/acme/api/pull/abc")
  expect(malformed.state.location.pathname).toBe("/reviews/acme/api/pull/abc")
})
