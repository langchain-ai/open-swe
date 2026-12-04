import { useEffect, useState } from "react"

import type { AgentThread } from "@/features/agents/lib/types"
import { showRunNotification } from "@/lib/notifications"

const TERMINAL_STATUSES = new Set(["finished", "error", "interrupted"])

interface ThreadRuns {
  /** When each run was first seen ending, on the sidebar's observation clock. */
  ended: Map<string, number>
  /** Runs announced, or skipped because their thread was on screen. */
  handled: Set<string>
  running: Set<string>
}

/** What every list in a sidebar has seen of each thread's runs. */
class SidebarRuns {
  private clock = 0
  private threads = new Map<string, ThreadRuns>()

  tick(): number {
    return ++this.clock
  }

  of(threadId: string): ThreadRuns {
    let runs = this.threads.get(threadId)
    if (!runs) {
      runs = { ended: new Map(), handled: new Set(), running: new Set() }
      this.threads.set(threadId, runs)
    }
    return runs
  }
}

/**
 * The runs every list in a sidebar has seen running, seen ending and
 * announced, so a thread listed twice announces each run once, and a copy of
 * a run already seen ending (stale, optimistic, or a refused send's local
 * error) announces nothing.
 */
export class RunCompletions {
  private runs = new SidebarRuns()

  /** A view for one list, which remembers what that list last showed. */
  listing(): RunListing {
    return new RunListing(this.runs)
  }
}

/** One sidebar list's view of its threads' runs. */
export class RunListing {
  /** When this list started showing each thread running, and under which run. */
  private last = new Map<string, { runId?: string; at: number } | null>()

  constructor(private runs: SidebarRuns) {}

  /**
   * The threads this list shows a run ending, once per run. A finish counts
   * when this list started showing the thread running before any list first
   * saw that run end, or, if this list didn't show it running, when another
   * list saw that run running.
   */
  ended(threads: ReadonlyArray<AgentThread>): Array<AgentThread> {
    const ended: Array<AgentThread> = []
    for (const thread of threads) {
      const running =
        thread.status === "running" || Boolean(thread.waitingForDelegatedWork)
      const settled = !running && TERMINAL_STATUSES.has(thread.status)
      const runId = thread.latestRunId ?? undefined
      const runs = this.runs.of(thread.id)
      const at = this.runs.tick()
      const last = this.last.get(thread.id)
      if (running) {
        if (runId && !runs.ended.has(runId)) runs.running.add(runId)
        if (!last || last.runId !== runId)
          this.last.set(thread.id, { runId, at })
        continue
      }
      this.last.set(thread.id, null)
      if (!settled) continue
      const id = runId ?? last?.runId
      if (id && runs.handled.has(id)) continue
      const endedAt = id ? runs.ended.get(id) : undefined
      const announce = runId
        ? last
          ? endedAt === undefined || endedAt > last.at
          : runs.running.has(runId)
        : Boolean(last)
      if (id && endedAt === undefined) runs.ended.set(id, at)
      if (!announce) continue
      ended.push(thread)
      if (id) {
        runs.handled.add(id)
        runs.running.delete(id)
      }
    }
    return ended
  }
}

/** Notifies on completion outside the visible thread, except Slack threads and workers. */
export function useRunCompletionNotifier(
  completions: RunCompletions,
  threads: Array<AgentThread> | undefined,
  activeThreadId: string | undefined,
  openThread: (threadId: string) => void
) {
  const [listing] = useState(() => completions.listing())

  useEffect(() => {
    if (!threads) return
    const isViewingThread =
      !!activeThreadId && document.visibilityState === "visible"
    for (const thread of listing.ended(threads)) {
      if (
        thread.source !== "slack" &&
        thread.taskMembership?.role !== "worker" &&
        !(isViewingThread && thread.id === activeThreadId)
      ) {
        showRunNotification(thread, openThread)
      }
    }
  }, [listing, threads, activeThreadId, openThread])
}
