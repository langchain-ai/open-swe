import { useSyncExternalStore } from "react"

import { formatRelativeTime, relativeTimeChangesAt } from "@/lib/utils"

const DAY = 86_400_000

/** setTimeout overflows past ~24.8 days, so far-off changes are rechecked daily. */
function nextWake(timestamp: number, now: number): number {
  return Math.min(relativeTimeChangesAt(timestamp, now), now + DAY)
}

/** One shared timer for every relative label, waking only when the soonest label can change. */
class RelativeTimeClock {
  private readonly listeners = new Map<() => void, number>()
  private timer: ReturnType<typeof setTimeout> | undefined
  private due = Infinity

  subscribe = (timestamp: number, listener: () => void): (() => void) => {
    this.listeners.set(listener, timestamp)
    this.wakeBy(nextWake(timestamp, Date.now()))
    return () => {
      this.listeners.delete(listener)
      if (this.listeners.size > 0) return
      clearTimeout(this.timer)
      this.due = Infinity
    }
  }

  private wakeBy(due: number) {
    if (due >= this.due) return
    clearTimeout(this.timer)
    this.due = due
    this.timer = setTimeout(this.tick, due - Date.now())
  }

  private tick = () => {
    this.due = Infinity
    const now = Date.now()
    this.wakeBy(
      Array.from(this.listeners.values()).reduce(
        (soonest, timestamp) => Math.min(soonest, nextWake(timestamp, now)),
        Infinity
      )
    )
    for (const notify of this.listeners.keys()) notify()
  }
}

const clock = new RelativeTimeClock()
const subscribeNever = () => () => {}

export function useRelativeTime(timestamp: number | null): string | null {
  const read = () => (timestamp === null ? null : formatRelativeTime(timestamp))
  const subscribe =
    timestamp === null
      ? subscribeNever
      : (notify: () => void) => clock.subscribe(timestamp, notify)
  return useSyncExternalStore(subscribe, read, read)
}
