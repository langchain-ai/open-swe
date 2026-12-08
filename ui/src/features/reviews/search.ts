import { parseScrollAnchor } from "./lib/scrollAnchor"

export type ReviewSort = "updatedAt" | "createdAt"
export const reviewStatuses = [
  "Draft",
  "Queued",
  "Conflicted",
  "Failing",
  "Blocked",
  "Pending",
  "Behind",
  "Reviewable",
  "Approved",
  "Changes Requested",
] as const
export type ReviewStatus = (typeof reviewStatuses)[number]
export interface ReviewsSearch extends ReviewQueueSearch {
  tab?: "mine" | "to-review" | "all"
  github?: boolean
  repo?: string[]
  q?: string
  status?: ReviewStatus[]
  sort?: ReviewSort
  direction?: "asc" | "desc"
  page?: number
  // The open pull request, as `owner/repo#number` — the same shape as
  // `pullRequestKey`, so a row can put its own key straight into the URL.
  pr?: string
  /** Files expanded in the open pull request's preview. */
  files?: string[]
  /** The preview's scroll position, as `offset@path`. */
  at?: string
}

const prSelectionPattern = /^[\w.-]+\/[\w.-]+#\d+$/

/** The most pull requests one review queue carries, so its URL stays bounded. */
export const REVIEW_QUEUE_LIMIT = 100

export interface ReviewQueueSearch {
  /** The pull requests being worked through one by one, as `pullRequestKey`s, in order. */
  queue?: string[]
}

export function validateReviewQueueSearch(
  search: Record<string, unknown>
): ReviewQueueSearch {
  const queue = [
    ...new Set(
      (Array.isArray(search.queue) ? search.queue : []).filter(
        (value): value is string =>
          typeof value === "string" && parsePullRequestSelection(value) !== null
      )
    ),
  ].slice(0, REVIEW_QUEUE_LIMIT)
  return { queue: queue.length ? queue : undefined }
}

export function parsePullRequestSelection(
  value: unknown
): { owner: string; repo: string; number: number } | null {
  if (typeof value !== "string" || !prSelectionPattern.test(value)) return null
  const [fullName, rawNumber] = value.split("#")
  const [owner, repo] = fullName!.split("/")
  const number = Number(rawNumber)
  if (!Number.isSafeInteger(number) || number <= 0) return null
  return { owner: owner!, repo: repo!, number }
}

const pullRequestUrlPattern =
  /github\.com\/([\w.-]+)\/([\w.-]+)\/pulls?\/(\d+)/i
const pullRequestRefPattern = /([\w.-]+)\/([\w.-]+)#(\d+)/

/** The pull request a pasted GitHub URL or `owner/repo#number` names, ignoring surrounding text. */
export function parsePullRequestReference(
  text: string
): { owner: string; repo: string; number: number } | null {
  const match =
    pullRequestUrlPattern.exec(text) ?? pullRequestRefPattern.exec(text)
  if (!match) return null
  const [, owner, repo, rawNumber] = match
  return { owner: owner!, repo: repo!, number: Number(rawNumber) }
}

export function validateReviewsSearch(
  search: Record<string, unknown>
): ReviewsSearch {
  const page = Number(search.page)
  const selectedStatuses = Array.isArray(search.status)
    ? search.status
    : [search.status]
  const status = reviewStatuses.filter((value) =>
    selectedStatuses.includes(value)
  )
  const selectedRepos = Array.isArray(search.repo) ? search.repo : [search.repo]
  const repo = [
    ...new Set(
      selectedRepos.filter(
        (value): value is string =>
          typeof value === "string" && value.length > 0 && value.length <= 140
      )
    ),
  ]
  const expandedFiles = (Array.isArray(search.files) ? search.files : [])
    .filter(
      (value): value is string =>
        typeof value === "string" && value.length > 0 && value.length <= 500
    )
    .slice(0, 100)
  return {
    ...validateReviewQueueSearch(search),
    tab:
      search.tab === "mine" ||
      search.tab === "all" ||
      search.tab === "to-review"
        ? search.tab
        : undefined,
    github:
      search.github === true || search.github === "true" ? true : undefined,
    repo: repo.length ? repo : undefined,
    q: typeof search.q === "string" ? search.q.slice(0, 200) : undefined,
    status: status.length ? status : undefined,
    sort: (["updatedAt", "createdAt"] as const).find(
      (sort) => sort === search.sort
    ),
    direction:
      search.direction === "asc" || search.direction === "desc"
        ? search.direction
        : undefined,
    page: Number.isInteger(page) && page > 0 && page <= 50 ? page : undefined,
    pr:
      typeof search.pr === "string" && parsePullRequestSelection(search.pr)
        ? search.pr
        : undefined,
    files: expandedFiles.length ? expandedFiles : undefined,
    at:
      typeof search.at === "string" &&
      search.at.length <= 520 &&
      parseScrollAnchor(search.at)
        ? search.at
        : undefined,
  }
}
