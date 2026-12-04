import { useSyncExternalStore } from "react"

import { formatRelativeTime } from "@/lib/utils"

/** One shared timer for every relative label, running only while one is mounted. */
class RelativeTimeClock {
  private readonly listeners = new Set<() => void>()
  private timer: ReturnType<typeof setTimeout> | undefined

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener)
    this.timer ??= setTimeout(this.tick, 1000)
    return () => {
      this.listeners.delete(listener)
      if (this.listeners.size > 0) return
      clearTimeout(this.timer)
      this.timer = undefined
    }
  }

  private tick = () => {
    this.timer = setTimeout(this.tick, 1000)
    for (const notify of this.listeners) notify()
  }
}

const clock = new RelativeTimeClock()

export function useRelativeTime(timestamp: number | null): string | null {
  const read = () => (timestamp === null ? null : formatRelativeTime(timestamp))
  return useSyncExternalStore(clock.subscribe, read, read)
}
