import type { DiffLine } from "./diffLines"
import { isObject, stringAt } from "./models"

/**
 * The dashboard's review page data for a pull request (`/reviews/{owner}/{repo}/{number}`
 * and its `/conversation`), and the dashboard's rules for reading it: the
 * walkthrough's steps over the diff, and the discussion as a timeline.
 */

/** Which pull request a review is about. */
export interface PullRequestRef {
  owner: string
  repo: string
  number: number
}

/** The pull request a GitHub URL names, such as `https://github.com/o/r/pull/12`. */
export function pullRequestRef(url: string): PullRequestRef | null {
  const match = /github\.com\/([^/]+)\/([^/]+)\/pull\/(\d+)/.exec(url)
  if (!match) return null
  return { owner: match[1], repo: match[2], number: Number(match[3]) }
}

/** Inclusive `[start, end]` line numbers. */
export type LineRange = [number, number]

/** A step's lines of one file: added lines by head number, deleted by base number. */
export interface WalkthroughFile {
  path: string
  added: LineRange[]
  deleted: LineRange[]
}

export interface WalkthroughStep {
  title: string
  summary: string
  /** The step for what the others left out. */
  other: boolean
  files: WalkthroughFile[]
}

export interface ReviewDetail {
  steps: WalkthroughStep[]
  /** Robin is writing the walkthrough for this head. */
  walkthroughRunning: boolean
  walkthroughError: string | null
  /** Review threads that mirror Robin's own findings, which the dashboard lists with the findings instead. */
  mirroredThreadIDs: Set<number>
  author: string | null
  /** The pull request's description, in GitHub markdown. */
  body: string
}

const ranges = (value: unknown): LineRange[] =>
  Array.isArray(value)
    ? value.flatMap((range): LineRange[] =>
        Array.isArray(range) &&
        typeof range[0] === "number" &&
        typeof range[1] === "number"
          ? [[range[0], range[1]]]
          : []
      )
    : []

export function decodeReviewDetail(value: unknown): ReviewDetail {
  const walkthrough = isObject(value) ? value.walkthrough : null
  const steps =
    isObject(walkthrough) && Array.isArray(walkthrough.steps)
      ? walkthrough.steps.flatMap((step): WalkthroughStep[] => {
          if (!isObject(step)) return []
          return [
            {
              title: stringAt(step, "title") ?? "",
              summary: stringAt(step, "summary") ?? "",
              other: step.other === true,
              files: Array.isArray(step.files)
                ? step.files.flatMap((file): WalkthroughFile[] => {
                    const path = stringAt(file, "path")
                    return path && isObject(file)
                      ? [
                          {
                            path,
                            added: ranges(file.added),
                            deleted: ranges(file.deleted),
                          },
                        ]
                      : []
                  })
                : [],
            },
          ]
        })
      : []
  const findings =
    isObject(value) && Array.isArray(value.findings) ? value.findings : []
  const pr = isObject(value) ? value.pr : null
  return {
    steps,
    walkthroughRunning: isObject(value) && value.walkthrough_running === true,
    walkthroughError:
      (isObject(value) && stringAt(value, "walkthrough_error")) || null,
    mirroredThreadIDs: new Set(
      findings.flatMap((finding) =>
        isObject(finding) &&
        typeof finding.github_review_comment_id === "number"
          ? [finding.github_review_comment_id]
          : []
      )
    ),
    author:
      (isObject(pr) && isObject(pr.author) && stringAt(pr.author, "login")) ||
      null,
    body: (isObject(pr) && stringAt(pr, "body")) || "",
  }
}

// Walkthrough steps over the diff

/** A step's slice of one file: its lines with a little context, or the whole file. */
export interface StepFile {
  path: string
  /** Null when the step holds every changed line of the file: show it whole. */
  lines: DiffLine[] | null
  additions: number
  deletions: number
}

/** A step as the changes show it, numbered in reading order. */
export interface StepGroup {
  index: number
  count: number
  title: string
  summary: string
  files: StepFile[]
}

const CONTEXT_LINES = 3

const lineCount = (list: LineRange[]): number =>
  list.reduce((total, [from, to]) => total + to - from + 1, 0)

const holds = (list: LineRange[], line: number): boolean =>
  list.some(([from, to]) => from <= line && line <= to)

/**
 * The diff of one file cut down to a step's lines and a little context, as the
 * dashboard cuts it: a run never crosses a changed line the step does not
 * hold. Null when the step holds all of the file's changes, or none.
 */
export function stepLines(
  all: DiffLine[],
  lines: WalkthroughFile
): DiffLine[] | null {
  if (lines.added.length === 0 && lines.deleted.length === 0) return null
  const mine = (line: DiffLine) =>
    line.kind === "added"
      ? holds(lines.added, line.new)
      : line.kind === "removed" && holds(lines.deleted, line.old)
  const changed = all.filter(
    (line) => line.kind === "added" || line.kind === "removed"
  )
  const held = changed.filter(mine).length
  if (held === 0 || held === changed.length) return null

  // Each run as its [start, end) indices in `all`.
  const runs: [number, number][] = []
  let from = 0
  for (let i = 0; i <= all.length; i++) {
    const line = all[i]
    if (line && (line.kind === "context" || mine(line))) continue
    const span = all.slice(from, i)
    const first = span.findIndex((row) => row.kind !== "context")
    if (first >= 0) {
      let last = span.length - 1
      while (span[last].kind === "context") last--
      runs.push([
        from + Math.max(0, first - CONTEXT_LINES),
        from + Math.min(span.length, last + 1 + CONTEXT_LINES),
      ])
    }
    from = i + 1
  }
  // Only a gap with no change in it can be filled in from the head file.
  const unchanged = (start: number, end: number) =>
    all
      .slice(start, end)
      .every((row) => row.kind === "context" || row.kind === "gap")

  // Runs are apart, so a gap row says how many lines lie between them, when
  // both sides have a head line number to tell; 0 when they do not.
  const result: DiffLine[] = []
  let shownThrough: number | null = null
  let previousEnd = 0
  for (const [runStart, runEnd] of runs) {
    const run = all.slice(runStart, runEnd)
    const clean = unchanged(previousEnd, runStart)
    previousEnd = runEnd
    let start: number | null = null
    for (const row of run)
      if (row.kind === "added" || row.kind === "context") {
        start = row.new
        break
      }
    if (result.length > 0)
      result.push(
        start !== null && shownThrough !== null
          ? {
              kind: "gap",
              count: Math.max(0, start - shownThrough - 1),
              ...(clean && { start: shownThrough + 1 }),
            }
          : { kind: "gap", count: 0 }
      )
    else if (start !== null && start > 1)
      result.push({ kind: "gap", count: start - 1, ...(clean && { start: 1 }) })
    result.push(...run)
    for (const row of run)
      if (row.kind === "added" || row.kind === "context") shownThrough = row.new
  }
  return result
}

/**
 * The walkthrough's steps over the files the diff has, in reading order. A
 * file a step holds whole is not repeated under "other changes", and files no
 * step names go there, or to a last "Everything else" step.
 */
export function stepGroups<
  F extends { path: string; additions: number; deletions: number },
>(
  steps: WalkthroughStep[],
  files: F[],
  linesOf: (file: F) => DiffLine[]
): StepGroup[] {
  const byPath = new Map(files.map((file) => [file.path, file]))
  const seen = new Set<string>()
  const shownWhole = new Set<string>()
  const groups: Omit<StepGroup, "index" | "count">[] = []
  let other: Omit<StepGroup, "index" | "count"> | null = null

  for (const step of steps) {
    const entries: StepFile[] = []
    for (const lines of step.files) {
      const file = byPath.get(lines.path)
      if (!file) continue
      if (step.other && shownWhole.has(file.path)) continue
      seen.add(file.path)
      const sliced = stepLines(linesOf(file), lines)
      if (!sliced) {
        shownWhole.add(file.path)
        entries.push({
          path: file.path,
          lines: null,
          additions: file.additions,
          deletions: file.deletions,
        })
        continue
      }
      entries.push({
        path: file.path,
        lines: sliced,
        additions: lineCount(lines.added),
        deletions: lineCount(lines.deleted),
      })
    }
    if (entries.length === 0) continue
    const group = { title: step.title, summary: step.summary, files: entries }
    if (step.other) other = group
    groups.push(group)
  }

  const leftover = files
    .filter((file) => !seen.has(file.path))
    .map((file) => ({
      path: file.path,
      lines: null,
      additions: file.additions,
      deletions: file.deletions,
    }))
  if (leftover.length > 0) {
    if (other) other.files.push(...leftover)
    else groups.push({ title: "Everything else", summary: "", files: leftover })
  }
  return groups.map((group, index) => ({
    ...group,
    index: index + 1,
    count: groups.length,
  }))
}

// The discussion

export type ReviewState =
  | "APPROVED"
  | "CHANGES_REQUESTED"
  | "COMMENTED"
  | "DISMISSED"

export interface Author {
  login: string
  bot: boolean
}

export interface Said {
  kind: "comment" | "review"
  id: number
  author: Author | null
  createdAt: Date
  body: string
  url: string
  state?: ReviewState
}

export interface Commit {
  kind: "commit"
  sha: string
  author: Author | null
  createdAt: Date
  message: string
  url: string
}

export interface ThreadComment {
  id: number
  author: Author | null
  createdAt: Date
  body: string
  url: string
  reviewID: number | null
}

/** An inline review thread: where its first comment was left, then every reply. */
export interface ReviewThread {
  id: number
  path: string
  line: number | null
  outdated: boolean
  resolved: boolean
  comments: ThreadComment[]
}

export interface Conversation {
  items: (Said | Commit)[]
  threads: ReviewThread[]
}

const REVIEW_STATES: ReviewState[] = [
  "APPROVED",
  "CHANGES_REQUESTED",
  "COMMENTED",
  "DISMISSED",
]

function decodeAuthor(value: unknown): Author | null {
  const login = stringAt(value, "login")
  return login && isObject(value) ? { login, bot: value.bot === true } : null
}

const date = (value: unknown) => new Date(typeof value === "string" ? value : 0)

export function decodeConversation(value: unknown): Conversation {
  const items = (
    isObject(value) && Array.isArray(value.items) ? value.items : []
  ).flatMap((item): (Said | Commit)[] => {
    if (!isObject(item)) return []
    if (item.kind === "commit") {
      const sha = stringAt(item, "sha")
      return sha
        ? [
            {
              kind: "commit",
              sha,
              author: decodeAuthor(item.author),
              createdAt: date(item.created_at),
              message: stringAt(item, "message") ?? "",
              url: stringAt(item, "html_url") ?? "",
            },
          ]
        : []
    }
    if (
      (item.kind !== "comment" && item.kind !== "review") ||
      typeof item.id !== "number"
    )
      return []
    const state = REVIEW_STATES.find((candidate) => candidate === item.state)
    return [
      {
        kind: item.kind,
        id: item.id,
        author: decodeAuthor(item.author),
        createdAt: date(item.created_at),
        body: stringAt(item, "body") ?? "",
        url: stringAt(item, "html_url") ?? "",
        ...(item.kind === "review" ? { state: state ?? "COMMENTED" } : {}),
      },
    ]
  })
  const threads = (
    isObject(value) && Array.isArray(value.threads) ? value.threads : []
  ).flatMap((thread): ReviewThread[] => {
    if (!isObject(thread) || typeof thread.id !== "number") return []
    const comments = (
      Array.isArray(thread.comments) ? thread.comments : []
    ).flatMap((comment): ThreadComment[] =>
      isObject(comment) && typeof comment.id === "number"
        ? [
            {
              id: comment.id,
              author: decodeAuthor(comment.author),
              createdAt: date(comment.created_at),
              body: stringAt(comment, "body") ?? "",
              url: stringAt(comment, "html_url") ?? "",
              reviewID:
                typeof comment.review_id === "number"
                  ? comment.review_id
                  : null,
            },
          ]
        : []
    )
    if (comments.length === 0) return []
    const line =
      typeof thread.line === "number"
        ? thread.line
        : typeof thread.original_line === "number"
          ? thread.original_line
          : null
    return [
      {
        id: thread.id,
        path: stringAt(thread, "path") ?? "",
        line,
        outdated: thread.outdated === true,
        resolved: thread.resolved === true,
        comments,
      },
    ]
  })
  return { items, threads }
}

/** "routes.py:53": where a thread was left. */
export function threadLocation(thread: ReviewThread): string {
  const name = thread.path.split("/").pop() ?? thread.path
  return thread.line !== null ? `${name}:${thread.line}` : name
}

/** Threads still waiting on someone, newest reply first, without the copies of Robin's findings. */
export function openConversations(
  threads: ReviewThread[],
  mirrored: ReadonlySet<number>
): ReviewThread[] {
  return threads
    .filter((thread) => !thread.resolved && !mirrored.has(thread.id))
    .sort(
      (a, b) =>
        (b.comments.at(-1)?.createdAt.getTime() ?? 0) -
        (a.comments.at(-1)?.createdAt.getTime() ?? 0)
    )
}

/** A reply someone left in a thread another review opened. */
export interface Reply {
  thread: ReviewThread
  comment: ThreadComment
}

export type Block =
  | { kind: "commits"; key: string; commits: Commit[] }
  | {
      kind: "item"
      key: string
      item: Said
      /** The same words said before by the same bot. */
      earlier: Said[]
      started: ReviewThread[]
      replies: Reply[]
    }
  | {
      kind: "replies"
      key: string
      author: Author | null
      replies: Reply[]
    }

/** The first line of a comment as plain text, for a folded bot comment. */
export function plainFirstLine(body: string): string {
  for (const line of body.replace(/<[^>]*>/g, "").split("\n")) {
    const text = line
      .replace(/!?\[([^\]]*)\]\([^)]*\)/g, "$1")
      .replace(/[*_`#>~|]/g, "")
      .replace(/^\s*[-+]\s+/, "")
      .trim()
    if (text) return text
  }
  return ""
}

/**
 * The dashboard's timeline, newest first: every thread appears once, under the
 * review that opened it; reviews by one person that only replied in threads
 * run together; pushes merge; and a bot repeating itself folds into its latest
 * say.
 */
export function timeline({ items, threads }: Conversation): Block[] {
  const started = new Map<number, ReviewThread[]>()
  const replied = new Map<number, Reply[]>()
  for (const thread of threads)
    thread.comments.forEach((comment, index) => {
      if (comment.reviewID === null) return
      if (index === 0)
        started.set(comment.reviewID, [
          ...(started.get(comment.reviewID) ?? []),
          thread,
        ])
      else
        replied.set(comment.reviewID, [
          ...(replied.get(comment.reviewID) ?? []),
          { thread, comment },
        ])
    })

  const blocks: Block[] = []
  for (const item of items) {
    const last = blocks.at(-1)
    if (item.kind === "commit") {
      if (last?.kind === "commits") last.commits.push(item)
      else
        blocks.push({ kind: "commits", key: `c-${item.sha}`, commits: [item] })
      continue
    }
    const opened = item.kind === "review" ? (started.get(item.id) ?? []) : []
    const replies = item.kind === "review" ? (replied.get(item.id) ?? []) : []
    const body = item.body.trim()
    if (item.kind === "review" && !body && !opened.length && replies.length) {
      if (last?.kind === "replies" && last.author?.login === item.author?.login)
        last.replies.push(...replies)
      else
        blocks.push({
          kind: "replies",
          key: `r-${item.id}`,
          author: item.author,
          replies: [...replies],
        })
      continue
    }
    const inThreads = opened.length > 0 || replies.length > 0
    const index =
      item.author?.bot && body && !inThreads
        ? blocks.findLastIndex(
            (block) =>
              block.kind === "item" &&
              !block.started.length &&
              !block.replies.length &&
              block.item.author?.login === item.author?.login &&
              block.item.kind === item.kind &&
              plainFirstLine(block.item.body) === plainFirstLine(item.body)
          )
        : -1
    const folded =
      index >= 0
        ? (blocks.splice(index, 1)[0] as Extract<Block, { kind: "item" }>)
        : null
    blocks.push({
      kind: "item",
      key: `${item.kind}-${item.id}`,
      item,
      earlier: folded ? [...folded.earlier, folded.item] : [],
      started: opened,
      replies,
    })
  }
  return blocks
    .reduce<Block[]>((merged, block) => {
      const previous = merged.at(-1)
      if (block.kind === "commits" && previous?.kind === "commits")
        previous.commits.push(...block.commits)
      else merged.push(block)
      return merged
    }, [])
    .reverse()
}

/** What a review submitted from the app does, in GitHub's words. */
export type ReviewEvent = "APPROVE" | "REQUEST_CHANGES" | "COMMENT"

export const REVIEW_STATE_WORDS: Record<ReviewState, string> = {
  APPROVED: "approved",
  CHANGES_REQUESTED: "requested changes",
  COMMENTED: "reviewed",
  DISMISSED: "had a review dismissed",
}
