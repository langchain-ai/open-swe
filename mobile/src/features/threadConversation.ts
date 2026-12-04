import { useStream, useSubmissionQueue } from "@langchain/react"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"

import { promptMessage } from "../core/agentService"
import { APIError, type LangGraphConnection } from "../core/apiClient"
import type { DemoAgentService } from "../core/demoAgentService"
import {
  isObject,
  messageText,
  stringAt,
  type AgentThread,
  type BranchDiff,
} from "../core/models"
import { TranscriptBuilder, type TranscriptItem } from "../core/transcript"
import type { AgentStore } from "../state/agentStore"

/** What the thread screen shows of one agent, and how it talks to it. */
export interface ThreadConversation {
  /** Null until the thread first loads. */
  items: TranscriptItem[] | null
  isRunning: boolean
  /** Why the last run did not finish, when it did not. */
  failure: string | null
  diff: BranchDiff | null
  /** Send a follow-up; while the agent works, it waits for the run to end. */
  send(text: string): Promise<void>
}

/** The agent each run starts with. */
const AGENT_ASSISTANT_ID = "agent"

/** Re-reads of a thread listed as running, waiting for its run to show: 1s doubling to 15s. */
const JOIN_RETRY_BASE_MS = 1_000
const JOIN_RETRY_MAX_MS = 15_000

/**
 * A live thread, through the Agent Server's thread stream: `useStream` reads
 * the thread, joins its running run and streams every later one.
 */
export function useStreamConversation(
  store: AgentStore,
  { client, fetch, trackRunAcceptance }: LangGraphConnection,
  threadID: string
): ThreadConversation {
  const detail = useThreadDetail(store, threadID)
  const stream = useStream({
    client,
    // The event stream reads tokens through nitro-fetch, with the session.
    fetch,
    assistantId: AGENT_ASSISTANT_ID,
    threadId: threadID,
    // A message sent during a run waits in the server's queue as a run of its own.
    queue: "server",
    // The transcript reads only messages, so the agent's large state keys stay unread.
    stateKeys: [],
    onCreated: detail.refresh,
    onCompleted: () => {
      detail.refresh()
      detail.refreshDiff()
    },
  })
  const { entries } = useSubmissionQueue(stream)

  const loading = stream.isThreadLoading && stream.messages.length === 0
  const items = useMemo(() => {
    if (loading) return null
    const builder = new TranscriptBuilder().messages(stream.messages)
    for (const entry of entries) {
      const input = entry.values
      const last =
        isObject(input) && Array.isArray(input.messages)
          ? input.messages.at(-1)
          : undefined
      if (isObject(last))
        builder.user(
          stringAt(last, "id") ?? entry.id,
          messageText(last.content),
          true
        )
    }
    return builder.finish()
  }, [loading, stream.messages, entries])

  // The listed status also covers a run the stream has not joined yet, such
  // as one still waiting to start.
  const listedRunning = detail.thread?.status === "running"
  const isRunning = stream.isLoading || listedRunning

  // The stream joins a run only when the thread it reads is already running,
  // and otherwise waits for a run submitted here. A run started elsewhere (a
  // new agent opened before its first checkpoint, Slack, the dashboard) is
  // joined by reading the thread again, until the stream or the listed status
  // shows it.
  const awaitingRun =
    listedRunning && !stream.isLoading && !stream.isThreadLoading
  const hydrate = useRef(stream.hydrate)
  useEffect(() => {
    hydrate.current = stream.hydrate
  })
  const joinAttempts = useRef(0)
  useEffect(() => {
    if (stream.isLoading) joinAttempts.current = 0
  }, [stream.isLoading])
  const refreshDetail = detail.refresh
  useEffect(() => {
    if (!awaitingRun) return
    const delay = Math.min(
      JOIN_RETRY_BASE_MS * 2 ** joinAttempts.current,
      JOIN_RETRY_MAX_MS
    )
    const timer = setTimeout(() => {
      joinAttempts.current += 1
      refreshDetail()
      hydrate.current()
    }, delay)
    return () => clearTimeout(timer)
  }, [awaitingRun, refreshDetail])

  const listedRevision = detail.thread?.updatedAt.getTime()
  const observed = useRef({ threadID, revision: listedRevision })
  useEffect(() => {
    if (observed.current.threadID !== threadID) {
      observed.current = { threadID, revision: listedRevision }
      return
    }
    if (
      listedRevision == null ||
      stream.isLoading ||
      stream.isThreadLoading ||
      listedRunning ||
      observed.current.revision === listedRevision
    )
      return
    observed.current.revision = listedRevision
    hydrate.current().catch((error: unknown) => store.report(error))
  }, [
    threadID,
    listedRevision,
    listedRunning,
    stream.isLoading,
    stream.isThreadLoading,
    store,
  ])

  /** Only a delivery failure restores the composer, not an accepted run's failure. */
  const send = async (text: string) => {
    const message = promptMessage(text)
    const accepted = trackRunAcceptance(message.id)
    const errors: unknown[] = []
    try {
      await stream.submit(
        { messages: [message] },
        {
          multitaskStrategy: "enqueue",
          onError: (error: unknown) => errors.push(error),
        }
      )
    } catch (error) {
      errors.push(error)
    }
    if (!(await accepted()) && errors.length) throw errors[0]
  }

  return {
    items,
    isRunning,
    failure:
      stream.error != null
        ? APIError.describe(stream.error)
        : isRunning
          ? null
          : statusFailure(detail.thread),
    diff: detail.diff,
    send,
  }
}

/** A sample agent of the demo workspace, which has no Agent Server. */
export function useSampleConversation(
  store: AgentStore,
  service: DemoAgentService,
  threadID: string
): ThreadConversation {
  const detail = useThreadDetail(store, threadID)
  const [items, setItems] = useState<TranscriptItem[] | null>(null)
  const [revision, setRevision] = useState(0)
  useEffect(() => {
    let current = true
    service.transcript(threadID).then(
      (loaded) => {
        if (current) setItems(loaded)
      },
      (error: unknown) => {
        if (!current) return
        setItems((shown) => shown ?? [])
        store.report(error)
      }
    )
    return () => {
      current = false
    }
  }, [service, store, threadID, revision])

  const isRunning = detail.thread?.status === "running"
  return {
    items,
    isRunning,
    failure: isRunning ? null : statusFailure(detail.thread),
    diff: detail.diff,
    send: async (text) => {
      await service.sendMessage(threadID, text)
      setRevision((value) => value + 1)
    },
  }
}

/** The thread's listed row and its branch's changes, refreshed on request. */
function useThreadDetail(store: AgentStore, threadID: string) {
  const [diff, setDiff] = useState<BranchDiff | null>(null)
  const [diffRevision, setDiffRevision] = useState(0)
  useEffect(() => {
    let current = true
    store.service.branchDiff(threadID).then(
      (loaded) => {
        if (current) setDiff(loaded)
      },
      // The changes card stays hidden.
      (error: unknown) => console.debug("Branch diff unavailable", error)
    )
    return () => {
      current = false
    }
  }, [store, threadID, diffRevision])

  /** A thread that was just started may not be listed yet; its seeded row stands in. */
  const refresh = useCallback(async () => {
    try {
      store.upsert(await store.service.thread(threadID))
    } catch (error) {
      if (!(error instanceof APIError && error.status === 404))
        store.report(error)
    }
  }, [store, threadID])

  useEffect(() => {
    store.markViewed(threadID)
    refresh()
  }, [store, threadID, refresh])

  return {
    thread: store.thread(threadID),
    diff,
    refresh,
    refreshDiff: () => setDiffRevision((value) => value + 1),
  }
}

function statusFailure(thread: AgentThread | undefined): string | null {
  switch (thread?.status) {
    case "error":
      return "The last run failed."
    case "interrupted":
      return "The last run was stopped."
    default:
      return null
  }
}
