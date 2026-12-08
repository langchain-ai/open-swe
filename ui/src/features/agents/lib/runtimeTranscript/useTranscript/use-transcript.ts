/**
 * useTranscript: a prototype of a React hook for the Agent Server's Transcript
 * API, meant to become an open-source hook in a LangChain library.
 *
 * The original lives on the langchainplus branch `rich/use-transcript`, in
 * `ui/app/lib/use-transcript/`, where it's tested against a real server. Apps
 * trying it, such as Robin, hold copies of its `.ts` files: change the original
 * and copy them over again rather than editing a copy.
 */
import {
  Client,
  type ClientConfig,
  type Config,
  type Metadata,
  type RunsInvokePayload,
} from "@langchain/langgraph-sdk"
import { useEffect, useEffectEvent, useReducer, useRef } from "react"

import { follow, type Following } from "./follow"
import {
  currentRequest,
  initialState,
  threadKeyOf,
  reducer,
  type Action,
  type TranscriptStatus,
} from "./reducer"
import type { InputItem, TranscriptEvent, Turn } from "./types"
import { apiUrlOf, readPage, toError, type TranscriptError } from "./requests"

export interface UseTranscriptOptions {
  /** An existing thread. Creating it is the app's job. */
  threadId: string
  /** Sent as `assistant_id` by the writes. Reading works without it. */
  assistantId?: string
  /**
   * The SDK's `ClientConfig`, used for every request. Only an `apiUrl` change
   * resets and reloads; other fields apply from the next request.
   */
  clientOptions?: ClientConfig
  /** Turns per page, sent as `limit` on every read. Defaults to 20. */
  pageSize?: number
  /**
   * Called with each `transcript` stream event as it arrives, for side effects
   * such as timing runs or showing `custom` events. The latest callback is the
   * one called, and a new one never reconnects.
   *
   * - It runs before the hook applies the event, so `turns` doesn't hold it yet.
   * - It gets what the server sends, and only that: a `reset` with its reason,
   *   but nothing for the rereads the hook starts itself.
   * - A reconnect can repeat records, text and `custom` events. Records replace
   *   by id and deltas land at their offset, so applying them twice is safe. A
   *   counter can skip a text delta that ends within text it has seen for that
   *   block (`item_id` and `index`).
   * - The hook doesn't store `custom` events. They aren't in `/transcript`, so
   *   they don't come back after a reload or a reset.
   * - If it throws, the error goes to `reportError`, and the event still applies.
   */
  onEvent?: (event: TranscriptEvent) => void
}

export interface SubmitOptions {
  config?: Config
  metadata?: Metadata
  /** Defaults to `"enqueue"`: a new message queues behind a running turn. */
  multitaskStrategy?: RunsInvokePayload["multitaskStrategy"]
}

export interface EditOptions {
  config?: Config
  /** `replaces_turn` is always the hook's. */
  metadata?: Metadata
}

/** The page before the oldest turn held, and loading it. */
export interface PreviousPage {
  /** Whether the request for this page is in flight. One sent for an earlier list or cursor doesn't count. */
  isLoading: boolean
  /** Why the last `load` failed. The next call clears it. */
  error: TranscriptError | undefined
  /**
   * Load the page and add it before the oldest turn held. Safe to call in
   * bursts: calls made before the next render send one request. Never
   * rejects; failures go to `error`.
   */
  load(): Promise<void>
}

export type UseTranscriptResult = TranscriptStatus & {
  /** Oldest first. */
  turns: Turn[]
  /**
   * The page before the oldest turn held, or `null` when there's none: the
   * oldest turn held is the thread's first, or the first page hasn't arrived.
   */
  previousPage: PreviousPage | null
  /**
   * Start a run on the thread with `input`. Resolves once the server accepts
   * it; the turn itself arrives on the stream.
   */
  submit(input: unknown, options?: SubmitOptions): Promise<{ runId: string }>
  /**
   * Answer the pending interrupt with `value`, or the one with `interruptId`
   * (an `interrupt` item's `id`). The paused turn resumes in place.
   */
  respond(
    value: unknown,
    options?: { interruptId?: string }
  ): Promise<{ runId: string }>
  /**
   * Cancel the newest run of a turn: by default the running turn, or else the
   * oldest queued one. Does nothing for a turn that's paused or finished. The
   * change arrives on the stream.
   */
  cancel(turnId?: string): Promise<void>
  /**
   * Replace a turn and every later one with a run of `input` from the turn's
   * `edit_from`, stopping a live run. Rejects if the turn has no `edit_from`.
   */
  edit(
    turnId: string,
    input: unknown,
    options?: EditOptions
  ): Promise<{ runId: string }>
  /** `edit` with the turn's own inputs. Rejects if one was truncated. */
  regenerate(turnId: string, options?: EditOptions): Promise<{ runId: string }>
}

/** A turn whose newest run hasn't finished. A paused turn's run ended at its interrupt. */
function isActive(turn: Turn) {
  return turn.status === "queued" || turn.status === "running"
}

/** What `cancel()` stops: the running turn, or else the oldest queued one. */
function stopTarget(turns: Turn[]) {
  return (
    turns.find((t) => t.status === "running") ??
    turns.find((t) => t.status === "queued")
  )
}

type RunInput = NonNullable<RunsInvokePayload["input"]>

/** Without ids: the server would put messages under their old ids back in the replaced turn. */
function resentInputs(turn: Turn): {
  messages: Pick<InputItem, "role" | "content">[]
} {
  const truncated = turn.inputs.some((input) =>
    input.content.some(
      (block) => "truncated" in block && block.truncated === true
    )
  )
  if (truncated) {
    throw new Error(
      `useTranscript: turn ${turn.id} has an input too long to re-send.`
    )
  }
  return {
    messages: turn.inputs.map((input) => ({
      role: input.role,
      content: input.content,
    })),
  }
}

/** What a run must stream for the transcript to show it. */
const RUN_STREAM_MODES = ["messages-tuple", "updates", "custom"] as const

export function useTranscript({
  threadId,
  assistantId,
  clientOptions,
  pageSize = 20,
  onEvent,
}: UseTranscriptOptions): UseTranscriptResult {
  const apiUrl = apiUrlOf(clientOptions)
  const threadKey = threadKeyOf(apiUrl, threadId)
  const [state, dispatch] = useReducer(reducer, threadKey, initialState)
  if (state.threadKey !== threadKey) {
    // A new thread or server: drop the old one's state before anything renders.
    dispatch({ threadKey, type: "threadChanged" })
  }

  const readOptions = { ...clientOptions, apiUrl }
  const settings = useEffectEvent(() => ({
    clientOptions: readOptions,
    pageSize,
  }))
  /**
   * `onEvent` from the latest render, for a connection to `from`. Between a
   * switch's commit and the old Effect's cleanup, the old connection can
   * still deliver an event, and it mustn't reach the new thread's handler.
   */
  const emitEvent = useEffectEvent((event: TranscriptEvent, from: string) => {
    if (from === threadKey) onEvent?.(event)
  })
  /** The current connection, for `loadPreviousPage`'s signal and its 410. */
  const following = useRef<Following | null>(null)
  /** The previous-page request in flight, so a burst sends one request. */
  const previousPageInFlight = useRef<string | null>(null)

  // The connection: the first read, the stream, reconnects and resets. Only
  // the thread and the server restart it.
  useEffect(() => {
    const connection = follow({
      threadId,
      dispatch: (action) => dispatch({ ...action, threadKey } as Action),
      settings: () => {
        const latest = settings()
        // The connection stays on the server it was opened for.
        return {
          ...latest,
          clientOptions: { ...latest.clientOptions, apiUrl },
        }
      },
      onEvent: (event) => emitEvent(event, threadKey),
    })
    following.current = connection
    return () => {
      connection.stop()
      if (following.current === connection) following.current = null
    }
    // `threadKey` changes exactly when `threadId` or `apiUrl` does.
  }, [threadId, apiUrl, threadKey])

  /** `previousPage.load`. */
  async function loadPreviousPage() {
    const request = currentRequest(state)
    const connection = following.current
    if (!request || !connection) return
    // Keyed by list and cursor, so a reset never leaves it stuck.
    const id = `${request.generation} ${request.cursor}`
    if (previousPageInFlight.current === id) return
    previousPageInFlight.current = id
    dispatch({ threadKey, type: "previousPageRequested", request })
    try {
      const page = await readPage(readOptions, threadId, {
        limit: pageSize,
        cursor: request.cursor,
        signal: connection.signal,
      })
      dispatch({ threadKey, type: "previousPageLoaded", request, page })
    } catch (cause) {
      if (connection.signal.aborted) return
      const error = toError(cause)
      if (error.status === 410) {
        // The cursor's turn left the branch: start over, as after a reset.
        connection.reread()
        dispatch({ threadKey, type: "previousPageAbandoned", request })
      } else {
        dispatch({ threadKey, type: "previousPageFailed", request, error })
      }
    } finally {
      if (previousPageInFlight.current === id)
        previousPageInFlight.current = null
    }
  }

  function client() {
    return new Client(clientOptions)
  }

  /** Start a run as the transcript needs it: with its stream modes, resumable. */
  async function startRun(
    payload: Pick<
      RunsInvokePayload,
      | "input"
      | "command"
      | "config"
      | "metadata"
      | "multitaskStrategy"
      | "checkpointId"
    >
  ) {
    if (!assistantId)
      throw new Error("useTranscript: pass `assistantId` to start a run.")
    const run = await client().runs.create(threadId, assistantId, {
      ...payload,
      streamMode: [...RUN_STREAM_MODES],
      streamResumable: true,
    })
    return { runId: run.run_id }
  }

  function submit(input: unknown, options: SubmitOptions = {}) {
    return startRun({
      input: input as RunsInvokePayload["input"],
      config: options.config,
      metadata: options.metadata,
      multitaskStrategy: options.multitaskStrategy ?? "enqueue",
    })
  }

  function respond(
    value: unknown,
    { interruptId }: { interruptId?: string } = {}
  ) {
    return startRun({
      command: {
        resume: interruptId === undefined ? value : { [interruptId]: value },
      },
      multitaskStrategy: "enqueue",
    })
  }

  async function cancel(turnId?: string) {
    const turn =
      turnId === undefined
        ? stopTarget(state.turns)
        : state.turns.find((t) => t.id === turnId)
    // A turn spans a run per resume, and only its newest can be active. The
    // turn's own id is its first run's, so it isn't the one to cancel.
    const runId = turn && isActive(turn) ? turn.run_ids.at(-1) : undefined
    if (runId) await client().runs.cancel(threadId, runId)
  }

  function replaceable(turnId: string) {
    const turn = state.turns.find((t) => t.id === turnId)
    if (!turn) throw new Error(`useTranscript: no turn ${turnId}.`)
    if (turn.edit_from === undefined) {
      throw new Error(`useTranscript: turn ${turnId} has no \`edit_from\`.`)
    }
    return { turn, checkpointId: turn.edit_from }
  }

  function replace(
    turn: Turn,
    checkpointId: string,
    input: RunInput,
    options: EditOptions
  ) {
    return startRun({
      input,
      config: options.config,
      metadata: { ...options.metadata, replaces_turn: turn.id },
      checkpointId,
      multitaskStrategy: "interrupt",
    })
  }

  async function edit(
    turnId: string,
    input: unknown,
    options: EditOptions = {}
  ) {
    const { turn, checkpointId } = replaceable(turnId)
    return replace(turn, checkpointId, input as RunInput, options)
  }

  async function regenerate(turnId: string, options: EditOptions = {}) {
    const { turn, checkpointId } = replaceable(turnId)
    return replace(turn, checkpointId, resentInputs(turn), options)
  }

  const status: TranscriptStatus =
    state.status === "error"
      ? { status: "error", error: state.error }
      : { status: state.status, error: undefined }
  return {
    ...status,
    turns: state.turns,
    previousPage: state.previousPage && {
      isLoading: state.previousPage.isLoading,
      error: state.previousPage.error,
      load: loadPreviousPage,
    },
    submit,
    respond,
    cancel,
    edit,
    regenerate,
  }
}
