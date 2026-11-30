import { useSyncExternalStore } from "react"

/**
 * Where a thread view's data comes from, as `ThreadSource.kind`:
 * - `transcript`: Robin transcript, Robin's own append-only transcript.
 * - `stream`: the SDK's `useStream`, on the Agent Server's thread state and run stream.
 * - `use_transcript`: the SDK's `useTranscript`, on the Agent Server's Transcript API.
 */
export type ThreadSourceKind = "transcript" | "stream" | "use_transcript"

export const THREAD_SOURCE_STORAGE_KEY = "open-swe.thread-source"
/** The "SDK useStream" switch this setting replaced, read until the new key is set. */
export const LEGACY_USE_STREAM_STORAGE_KEY = "open-swe.streaming.use-stream.v2"
export const THREAD_SOURCE_DEFAULT: ThreadSourceKind = "stream"
const CHANGE_EVENT = "open-swe-thread-source"

/**
 * The preference from the two stored values. The head script inlines it with
 * `toString()`, so it may not reference imports or module scope.
 */
export function resolveThreadSourcePreference(
  stored: string | null,
  legacyUseStream: string | null
): ThreadSourceKind {
  if (
    stored === "transcript" ||
    stored === "stream" ||
    stored === "use_transcript"
  )
    return stored
  if (stored !== null) return "stream"
  return legacyUseStream === "false" ? "transcript" : "stream"
}

export function readThreadSourcePreference(): ThreadSourceKind {
  if (typeof window === "undefined") return "transcript"
  return resolveThreadSourcePreference(
    window.localStorage.getItem(THREAD_SOURCE_STORAGE_KEY),
    window.localStorage.getItem(LEGACY_USE_STREAM_STORAGE_KEY)
  )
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
  // A server render can't read the setting and renders Robin transcript,
  // whatever the default. Rendered as another source, a page set to Robin
  // transcript would start that source's reads while it hydrates, before the
  // setting is read.
  return useSyncExternalStore(
    subscribe,
    readThreadSourcePreference,
    () => "transcript"
  )
}

/**
 * The source a thread opens in. `transcript` is the thread's own field:
 * `"v2"` when Robin transcript recorded it.
 */
export function threadSourceFor(
  preference: ThreadSourceKind,
  transcript: "v2" | undefined
): ThreadSourceKind {
  if (preference !== "transcript") return preference
  return transcript === "v2" ? "transcript" : "stream"
}
