import { workspaceKey, workspaceName, type AgentThread } from "./models"

/**
 * How the sidebar lays out recent threads, as on the dashboard: by when they
 * were last active, or by repository.
 */
export type SidebarOrganize = "date" | "repo"

export const ORGANIZE_TITLES: Record<SidebarOrganize, string> = {
  date: "Date",
  repo: "Repository",
}

/** A titled run of sidebar rows, which folds under its header. */
export interface SidebarGroup {
  key: string
  label: string
  threads: AgentThread[]
}

/** What a sidebar row shows beside its title, as the dashboard's rows do. */
export type ThreadIndicator = "running" | "error" | "unread"

export function threadIndicator(
  thread: AgentThread
): ThreadIndicator | undefined {
  if (thread.status === "running") return "running"
  if (thread.status === "error") return "error"
  if (!thread.viewed) return "unread"
  return undefined
}

function byRecency(left: AgentThread, right: AgentThread): number {
  return (
    right.updatedAt.getTime() - left.updatedAt.getTime() ||
    right.createdAt.getTime() - left.createdAt.getTime() ||
    left.id.localeCompare(right.id)
  )
}

interface Range {
  key: string
  label: string
  cutoff: number
  /** Older ranges with few threads fold into the next one. */
  mergable?: boolean
}

/**
 * The dashboard's recency sections: the past seven calendar days stay
 * separate, and older activity falls into broader ranges that merge when they
 * hold fewer than three threads.
 */
export function recencyGroups(
  threads: readonly AgentThread[],
  now: Date = new Date()
): SidebarGroup[] {
  let remaining = [...threads].sort(byRecency)
  const updated = (thread: AgentThread) => thread.updatedAt.getTime()
  const today = new Date(now).setHours(0, 0, 0, 0)
  const last12Hours = now.getTime() - 12 * 60 * 60 * 1000
  const ranges: Range[] = []

  if (
    last12Hours > today &&
    remaining.some((thread) => updated(thread) >= last12Hours) &&
    remaining.some(
      (thread) => updated(thread) >= today && updated(thread) < last12Hours
    )
  )
    ranges.push({
      key: "last-12-hours",
      label: "Last 12 hours",
      cutoff: last12Hours,
    })

  ranges.push(
    { key: "today", label: "Today", cutoff: today },
    {
      key: "yesterday",
      label: "Yesterday",
      cutoff: new Date(today).setDate(now.getDate() - 1),
    }
  )
  for (let offset = 2; offset <= 6; offset++) {
    const day = new Date(today)
    day.setDate(day.getDate() - offset)
    ranges.push({
      key: `day:${day.getFullYear()}-${day.getMonth() + 1}-${day.getDate()}`,
      label: day.toLocaleDateString(undefined, {
        weekday: "short",
        month: "short",
        day: "numeric",
        year: day.getFullYear() === now.getFullYear() ? undefined : "numeric",
      }),
      cutoff: day.getTime(),
    })
  }
  const weekStart = new Date(today)
  weekStart.setDate(weekStart.getDate() - ((now.getDay() + 6) % 7))
  ranges.push(
    {
      key: "last-week",
      label: "Last week",
      cutoff: new Date(weekStart).setDate(weekStart.getDate() - 7),
      mergable: true,
    },
    {
      key: "last-14-days",
      label: "Last 14 days",
      cutoff: new Date(today).setDate(now.getDate() - 13),
      mergable: true,
    },
    { key: "older", label: "Older", cutoff: -Infinity, mergable: true }
  )

  const groups: (SidebarGroup & { mergable?: boolean })[] = []
  for (const range of ranges) {
    const items = remaining.filter((thread) => updated(thread) >= range.cutoff)
    if (!items.length) continue
    if (range.mergable) {
      if (items.length < 3 && items.length < remaining.length) continue
      const previous = groups.at(-1)
      if (items.length < 3 && previous?.mergable) {
        groups.pop()
        items.unshift(...previous.threads)
      }
    }
    groups.push({
      key: range.key,
      label: range.label,
      threads: items,
      mergable: range.mergable,
    })
    remaining = remaining.filter((thread) => updated(thread) < range.cutoff)
    if (!remaining.length) break
  }
  if (groups.length === 1 && groups[0].key === "older")
    groups[0].label = "Recents"
  return groups.map(({ key, label, threads: items }) => ({
    key,
    label,
    threads: items,
  }))
}

/**
 * One section per repository, the most recently active first, with threads
 * outside any repository last.
 */
export function repoGroups(threads: readonly AgentThread[]): SidebarGroup[] {
  const groups = new Map<string, AgentThread[]>()
  for (const thread of [...threads].sort(byRecency)) {
    const key = workspaceKey(thread)
    groups.set(key, [...(groups.get(key) ?? []), thread])
  }
  return [...groups.entries()]
    .sort(([left], [right]) => (left ? 0 : 1) - (right ? 0 : 1))
    .map(([key, items]) => ({
      key: `repo:${key || "none"}`,
      label: key ? workspaceName(items[0]) : "No Repo",
      threads: items,
    }))
}

/** Threads whose title, repository or branch contains `query`. */
export function searchThreads(
  threads: readonly AgentThread[],
  query: string
): AgentThread[] {
  const needle = query.trim().toLowerCase()
  if (!needle) return [...threads]
  return threads.filter(
    (thread) =>
      thread.title.toLowerCase().includes(needle) ||
      thread.repoFullName.toLowerCase().includes(needle) ||
      thread.branch.toLowerCase().includes(needle)
  )
}
