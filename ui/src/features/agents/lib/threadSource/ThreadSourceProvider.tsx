import { createContext, useContext } from "react"

import { useThreadSourcePreference } from "@/lib/threadSourcePreference"

import { useAgentStreamSource } from "./useAgentStreamSource"
import { useRuntimeTranscriptSource } from "./useRuntimeTranscriptSource"
import type { ReactNode } from "react"
import type { ThreadSource } from "./types"

const ThreadSourceContext = createContext<ThreadSource | null>(null)
const RefreshThreadSourceContext = createContext<(() => void) | null>(null)

/** Read the thread again, and join its run, after one is started outside the thread source. */
export function useRefreshThreadSource(): (() => void) | null {
  return useContext(RefreshThreadSourceContext)
}

/**
 * The thread's transcript and run controls, whichever backend serves them.
 * Everything under a thread page reads the thread through this, so the
 * backends differ in exactly one place: which provider the page mounts.
 */
export function useThreadSource(): ThreadSource {
  const source = useOptionalThreadSource()
  if (!source)
    throw new Error("useThreadSource requires a ThreadSourceProvider")
  return source
}

/** For UI shared with pages that mount no provider, such as local threads. */
export function useOptionalThreadSource(): ThreadSource | null {
  return useContext(ThreadSourceContext)
}

function StreamSource({
  threadId,
  children,
}: {
  threadId: string
  children: ReactNode
}) {
  const source = useAgentStreamSource(threadId)
  const hydrate = source.stream.hydrate
  return (
    <RefreshThreadSourceContext.Provider value={() => void hydrate()}>
      <ThreadSourceContext.Provider value={source}>
        {children}
      </ThreadSourceContext.Provider>
    </RefreshThreadSourceContext.Provider>
  )
}

function RuntimeTranscriptSource({
  threadId,
  children,
}: {
  threadId: string
  children: ReactNode
}) {
  const source = useRuntimeTranscriptSource(threadId)
  return (
    <ThreadSourceContext.Provider value={source}>
      {children}
    </ThreadSourceContext.Provider>
  )
}

/**
 * Picks the thread's source. The component identity differs per kind, so each
 * implementation owns its own hooks and none runs for another's threads: a
 * `useTranscript` thread never opens an SDK stream, because only `StreamSource`
 * mounts one.
 */
export function ThreadSourceProvider({
  threadId,
  children,
}: {
  threadId: string
  children: ReactNode
}) {
  if (useThreadSourcePreference() === "use_transcript") {
    return (
      <RuntimeTranscriptSource threadId={threadId}>
        {children}
      </RuntimeTranscriptSource>
    )
  }

  return <StreamSource threadId={threadId}>{children}</StreamSource>
}
