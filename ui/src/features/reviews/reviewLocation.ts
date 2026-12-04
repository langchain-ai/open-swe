import type { LocationRewrite } from "@tanstack/react-router"

import { parsePullRequestSelection } from "./search"

const publicPattern = /^\/reviews\/([^/]+)\/([^/]+)\/pull\/(\d+)\/?$/
const publicListPattern = /^\/reviews\/?$/
const legacyPathPattern = /^\/agents\/reviews\/([^/]+)\/([^/]+)\/(\d+)\/?$/
const listPathPattern = /^\/agents\/reviews\/?$/

/** The paths `reviewLocationRewrite` serves that no file route declares, in route-tree syntax, so the desktop shell opens links to them in the app. */
export const reviewPublicRoutes = [
  "/reviews",
  "/reviews/$owner/$repo/pull/$number",
]

function decode(segment: string): string | null {
  try {
    return decodeURIComponent(segment)
  } catch {
    return null
  }
}

/** The `owner/repo#number` the route's `pr` search param carries, or null if the segments don't name a pull request. */
function selectionOf(owner: string, repo: string, number: string) {
  const key = `${decode(owner)}/${decode(repo)}#${number}`
  return parsePullRequestSelection(key) ? key : null
}

/**
 * Shows the pull request list at `/reviews` and a pull request's review page at
 * `/reviews/<owner>/<repo>/pull/<number>`, while the app keeps routing them as
 * `/agents/reviews` and `/agents/reviews?pr=<owner>/<repo>#<number>`.
 * Links to the old forms still resolve; `isLegacyHref` tells the page to swap them.
 */
export const reviewLocationRewrite: LocationRewrite = {
  input: ({ url }) => {
    if (publicListPattern.test(url.pathname)) {
      url.pathname = "/agents/reviews/"
      return url
    }
    const match = publicPattern.exec(url.pathname)
    const key = match && selectionOf(match[1]!, match[2]!, match[3]!)
    if (!key) return url
    url.pathname = "/agents/reviews/"
    url.searchParams.set("pr", key)
    return url
  },
  output: ({ url }) => {
    const legacy = legacyPathPattern.exec(url.pathname)
    if (legacy) {
      if (selectionOf(legacy[1]!, legacy[2]!, legacy[3]!)) {
        url.pathname = `/reviews/${legacy[1]}/${legacy[2]}/pull/${legacy[3]}`
      }
      return url
    }
    if (!listPathPattern.test(url.pathname)) return url
    const selection = parsePullRequestSelection(url.searchParams.get("pr"))
    if (!selection) {
      url.pathname = "/reviews"
      return url
    }
    url.searchParams.delete("pr")
    url.pathname = reviewPagePath(
      selection.owner,
      selection.repo,
      selection.number
    )
    return url
  },
}

/** The address a pull request's review page is shared at. */
export function reviewPagePath(
  owner: string,
  repo: string,
  number: number | string
): string {
  return `/reviews/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/pull/${number}`
}

/** Whether a browser URL is under `/agents/reviews`, or still carries the pull request in `?pr=`, rather than the clean path. */
export function isLegacyReviewHref(
  publicHref: string,
  basepath: string
): boolean {
  const { pathname, searchParams } = new URL(publicHref, "http://localhost")
  const base = basepath.replace(/\/$/, "")
  const path =
    base && pathname.startsWith(base) ? pathname.slice(base.length) : pathname
  return /^\/agents\/reviews(\/|$)/.test(path) || searchParams.has("pr")
}
