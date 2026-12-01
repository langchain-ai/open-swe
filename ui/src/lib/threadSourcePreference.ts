import { useSyncExternalStore } from "react"

/**
 * Where a thread view's data comes from, as `ThreadSource.kind`:
 * - `stream`: the SDK's `useStream`, on the Agent Server's thread state and run stream.
 * - `use_transcript`: the SDK's `useTranscript`, on the Agent Server's Transcript API.
 */
export type ThreadSourceKind = "stream" | "use_transcript"

export const THREAD_SOURCE_STORAGE_KEY = "open-swe.thread-source"
export const THREAD_SOURCE_DEFAULT: ThreadSourceKind = "stream"
const CHANGE_EVENT = "open-swe-thread-source"

/**
 * The preference from its stored value. Anything but `use_transcript` reads as
 * `useStream`, including the retired Robin transcript (`transcript`). The head
 * script inlines it with `toString()`, so it may not reference imports or
 * module scope.
 */
export function resolveThreadSourcePreference(
  stored: string | null
): ThreadSourceKind {
  return stored === "use_transcript" ? "use_transcript" : "stream"
}

export function readThreadSourcePreference(): ThreadSourceKind {
  if (typeof window === "undefined") return THREAD_SOURCE_DEFAULT
  const stored = window.localStorage.getItem(THREAD_SOURCE_STORAGE_KEY)
  const kind = resolveThreadSourcePreference(stored)
  // Rewrite a retired or unknown value, so the stored setting says what loads.
  if (stored !== null && stored !== kind) {
    try {
      window.localStorage.setItem(THREAD_SOURCE_STORAGE_KEY, kind)
    } catch {
      // Unwritable storage still reads as the resolved kind.
    }
  }
  return kind
}

function subscribe(listener: () => void): () => void {
  window.addEventListener("storage", listener)
  window.addEventListener(CHANGE_EVENT, listener)
  return () => {
    window.removeEventListener("storage", listener)
    window.removeEventListener(CHANGE_EVENT, listener)
  }
}

export function setThreadSourcePreference(kind: ThreadSourceKind): void {
  window.localStorage.setItem(THREAD_SOURCE_STORAGE_KEY, kind)
  window.dispatchEvent(new Event(CHANGE_EVENT))
}

export function useThreadSourcePreference(): ThreadSourceKind {
  // A server render can't read the setting and renders the default.
  return useSyncExternalStore(
    subscribe,
    readThreadSourcePreference,
    () => THREAD_SOURCE_DEFAULT
  )
}
