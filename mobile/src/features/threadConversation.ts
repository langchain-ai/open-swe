import * as Crypto from "expo-crypto"
import { useStream, useSubmissionQueue } from "@langchain/react"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"

import {
  followUpConfigurable,
  promptMessage,
  type ModelChoice,
} from "@/core/agentService"
import { APIError, type LangGraphConnection } from "@/core/apiClient"
import type { DemoAgentService } from "@/core/demoAgentService"
import {
  isObject,
  messageText,
  stringAt,
  type AgentThread,
  type BranchDiff,
} from "@/core/models"
import { TranscriptBuilder, type TranscriptItem } from "@/core/transcript"
import type { AgentStore, PendingMessage } from "@/state/agentStore"

/** What the thread screen shows of one agent, and how it talks to it. */
export interface ThreadConversation {
  /** Null until the thread first loads. */
  items: TranscriptItem[] | null
  isRunning: boolean
  /** Why the last run did not finish, when it did not. */
  failure: string | null
  diff: BranchDiff | null
  /**
   * Send a follow-up; while the agent works, it waits for the run to end.
   * `model` switches the thread to a model changed in the composer; null
   * keeps the one it runs.
   */
  send(text: string, model: ModelChoice | null): Promise<void>
  /**
   * Stop the live run and the follow-ups queued behind it. Resolves with the
   * text of those this device sent, for the composer to take back, as the
   * dashboard does; null when there were none or the stop failed.
   */
  stop(): Promise<string | null>
}

/** The agent each run starts with. */
const AGENT_ASSISTANT_ID = "agent"

/** Re-reads of a thread listed as running, waiting for its run to show: 1s doubling to 15s. */
const JOIN_RETRY_BASE_MS = 1_000
const JOIN_RETRY_MAX_MS = 15_000

/**
 * A live thread, through the Agent Server's thread stream: `useStream` reads
 * the thread, joins its running run and streams every later one. A null
 * `threadID` is a new thread before its first message, which reads nothing;
 * when it gets its id, the same stream starts following it.
 */
export function useStreamConversation(
  store: AgentStore,
  { client, fetch, trackRunAcceptance }: LangGraphConnection,
  threadID: string | null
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
  const { entries, cancel: cancelQueued } = useSubmissionQueue(stream)
  // Follow-ups sent from this screen, the only queued ones a stop hands back.
  const sentIDs = useRef(new Set<string>())

  const pending = store.pendingMessages(threadID)
  // Every message id the thread shows itself: the stream's, whose own
  // optimistic copy of a submit carries the id minted here, and the queue's.
  const shownIDs = useMemo(() => {
    const ids = new Set<string>()
    for (const message of stream.messages) if (message.id) ids.add(message.id)
    for (const entry of entries) {
      const id = queuedMessage(entry.values)?.id
      if (id) ids.add(id)
    }
    return ids
  }, [stream.messages, entries])
  useEffect(() => {
    if (threadID) store.removePending(threadID, shownIDs)
  }, [store, threadID, shownIDs])

  const loading = stream.isThreadLoading && stream.messages.length === 0
  const items = useMemo(() => {
    // What was just sent shows at once, even before the thread first loads.
    if (loading && pending.length === 0) return null
    const builder = new TranscriptBuilder(threadID).messages(
      loading ? [] : stream.messages
    )
    for (const entry of entries) {
      const message = queuedMessage(entry.values)
      if (message) builder.user(message.id ?? entry.id, message.text, true)
    }
    for (const message of pending) {
      if (shownIDs.has(message.id)) continue
      builder.user(message.id, message.text, false, message.failed)
    }
    return builder.finish()
  }, [threadID, loading, stream.messages, entries, pending, shownIDs])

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

  /**
   * The message shows in the transcript at once. Only a delivery failure takes
   * it back and restores the composer, not an accepted run's failure.
   */
  const send = async (text: string, model: ModelChoice | null) => {
    if (!threadID) throw new Error("A new thread starts through its draft.")
    const message = promptMessage(text)
    sentIDs.current.add(message.id)
    store.addPending(threadID, {
      id: message.id,
      text: message.content[0].text,
    })
    const accepted = trackRunAcceptance(message.id)
    const errors: unknown[] = []
    try {
      await stream.submit(
        { messages: [message] },
        {
          config: { configurable: followUpConfigurable(model) },
          multitaskStrategy: "enqueue",
          onError: (error: unknown) => errors.push(error),
        }
      )
    } catch (error) {
      errors.push(error)
    }
    if (!(await accepted()) && errors.length) {
      store.removePending(threadID, new Set([message.id]))
      throw errors[0]
    }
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
    stop: async () => {
      if (!threadID) return null
      const queued = entries.flatMap((entry) => {
        const message = queuedMessage(entry.values)
        return message ? [{ entry, message }] : []
      })
      // The thread's own cancel also stops its workers and withdraws the
      // queued runs, so it goes first; the stream stops showing the run, and
      // the queue lets go of its entries, only once the server agreed.
      if (!(await store.stop(threadID))) return null
      await stream.disconnect()
      // The SDK has no local-only removal: dropping an entry cancels its run
      // again, which the server may refuse as already withdrawn.
      await Promise.allSettled(
        queued.map(({ entry }) => cancelQueued(entry.id))
      )
      const own = queued
        .filter(({ message }) => message.id && sentIDs.current.has(message.id))
        .map(({ message }) => message.text)
      return own.length ? own.join("\n\n") : null
    },
  }
}

const NO_ITEMS: TranscriptItem[] = []

function pendingItems(pending: readonly PendingMessage[]): TranscriptItem[] {
  const builder = new TranscriptBuilder()
  for (const message of pending)
    builder.user(message.id, message.text, false, message.failed)
  return builder.finish()
}

/** The prompt a queued submission carries. */
function queuedMessage(
  input: unknown
): { id: string | undefined; text: string } | null {
  const last =
    isObject(input) && Array.isArray(input.messages)
      ? input.messages.at(-1)
      : undefined
  return isObject(last)
    ? { id: stringAt(last, "id"), text: messageText(last.content) }
    : null
}

/** A sample agent of the demo workspace, which has no Agent Server. */
export function useSampleConversation(
  store: AgentStore,
  service: DemoAgentService,
  threadID: string | null
): ThreadConversation {
  const detail = useThreadDetail(store, threadID)
  const [items, setItems] = useState<TranscriptItem[] | null>(null)
  const [revision, setRevision] = useState(0)
  useEffect(() => {
    if (!threadID) return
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

  // A new thread has nothing to load yet.
  const loaded = threadID ? items : NO_ITEMS
  // What was just sent shows at once, until the transcript has it.
  const pending = store.pendingMessages(threadID)
  useEffect(() => {
    if (loaded && threadID)
      store.removePending(threadID, new Set(loaded.map((item) => item.id)))
  }, [store, threadID, loaded])
  const shown = useMemo(() => {
    if (!loaded) return pending.length ? pendingItems(pending) : null
    const ids = new Set(loaded.map((item) => item.id))
    return [...loaded, ...pendingItems(pending.filter((m) => !ids.has(m.id)))]
  }, [loaded, pending])

  const isRunning = detail.thread?.status === "running"
  return {
    items: shown,
    isRunning,
    failure: isRunning ? null : statusFailure(detail.thread),
    diff: detail.diff,
    send: async (text) => {
      if (!threadID) throw new Error("A new thread starts through its draft.")
      const messageID = Crypto.randomUUID().toLowerCase()
      store.addPending(threadID, { id: messageID, text })
      try {
        await service.sendMessage(threadID, messageID, text)
      } catch (error) {
        store.removePending(threadID, new Set([messageID]))
        throw error
      }
      setRevision((value) => value + 1)
    },
    stop: async () => {
      if (threadID && (await store.stop(threadID)))
        setRevision((value) => value + 1)
      return null
    },
  }
}

/** The thread's listed row and its branch's changes, refreshed on request; nothing for a new thread. */
function useThreadDetail(store: AgentStore, threadID: string | null) {
  const [diff, setDiff] = useState<BranchDiff | null>(null)
  const [diffRevision, setDiffRevision] = useState(0)
  useEffect(() => {
    if (!threadID) return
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
    if (!threadID) return
    try {
      store.upsert(await store.service.thread(threadID))
    } catch (error) {
      if (!(error instanceof APIError && error.status === 404))
        store.report(error)
    }
  }, [store, threadID])

  useEffect(() => {
    if (!threadID) return
    store.markViewed(threadID)
    refresh()
  }, [store, threadID, refresh])

  return {
    thread: threadID ? store.thread(threadID) : undefined,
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
