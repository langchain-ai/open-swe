/**
 * The connection: the first read, the stream, reconnects and resets. It's a
 * plain async loop that only dispatches; the hook's Effect starts it and
 * stops it.
 *
 * - One stream stays open while the thread is idle, so runs started anywhere
 *   arrive on it.
 * - The position starts as the page's and moves only on events that carry an
 *   SSE id. Reconnects send it as `Last-Event-ID` (and as `after`).
 * - Any close that isn't a `reset` is a drop, a clean end of body included:
 *   proxies cut streams that way. Drops reconnect after a backoff.
 * - A `reset`, a 422, or a delta that doesn't fit the text held rereads the
 *   first page, replaces the turns with it and connects from its position.
 *   Never with the old id: the server prefers `Last-Event-ID` and would reset
 *   again.
 * - Five connections in a row that receive nothing give up, whether they
 *   dropped or reset. Anything received clears the count, heartbeats included.
 * - Each event goes to `onEvent` as it arrives, before it's applied: a `reset`
 *   and a delta that doesn't fit included, the hook's own rereads not.
 */
import type { ClientConfig } from "@langchain/langgraph-sdk"
import { BytesLineDecoder, SSEDecoder } from "@langchain/langgraph-sdk/utils"

import type { Action } from "./reducer"
import type { Delta, Page, StreamEvents, TranscriptEvent } from "./types"
import {
  httpError,
  openStream,
  readPage,
  toError,
  type TranscriptError,
} from "./requests"

/** One parsed SSE event. The SDK doesn't export the type. */
export type StreamPart =
  ReturnType<typeof SSEDecoder> extends TransformStream<Uint8Array, infer Part>
    ? Part
    : never

type DistributiveOmit<T, K extends PropertyKey> = T extends unknown
  ? Omit<T, K>
  : never
type Dispatch = (action: DistributiveOmit<Action, "threadKey">) => void

export interface FollowArgs {
  threadId: string
  dispatch: Dispatch
  /** The latest options. Read on every request, so changes apply to the next one. */
  settings: () => { clientOptions: ClientConfig; pageSize: number }
  /** Called with each event as it arrives, before it's applied. */
  onEvent: (event: TranscriptEvent) => void
}

export interface Following {
  /** Aborted once the hook leaves the thread. Requests made for the thread use it. */
  signal: AbortSignal
  /** Reread the page and reconnect from it, as after a `reset`. */
  reread(): void
  stop(): void
}

/** Give up after this many connections in a row that receive nothing, resets included. */
const MAX_EMPTY_CONNECTIONS = 5

/**
 * How a connection ended. `heard`: whether it received anything before that,
 * heartbeats included and the `reset` itself not.
 */
type Ending =
  | { type: "drop"; heard: boolean; error: TranscriptError }
  | { type: "reset"; heard: boolean }
  | { type: "fatal"; error: TranscriptError }

export function follow({
  threadId,
  dispatch,
  settings,
  onEvent,
}: FollowArgs): Following {
  const stopped = new AbortController()
  const signal = stopped.signal
  /** Interrupts the current connection or wait, for `reread`. */
  let wake = new AbortController()
  let rereadRequested = false

  // Once stopped, nothing more reaches the reducer.
  const send: Dispatch = (action) => {
    if (!signal.aborted) dispatch(action)
  }

  async function run() {
    let position = ""
    /** Connecting from a page just read: send no `Last-Event-ID`. */
    let fresh = true
    /** Connections in a row that received nothing, whether they dropped or reset. */
    let empty = 0
    let previous: Ending["type"] | undefined
    let reread = true

    while (!signal.aborted) {
      if (reread) {
        const page = await firstPage()
        if (!page) return
        send({ type: "firstPageLoaded", page })
        position = page.position
        fresh = true
        reread = false
        // A request made while the page was in flight is answered by it.
        rereadRequested = false
      }

      const ending = await connect(position, fresh, (id) => (position = id))
      if (signal.aborted) return
      fresh = false
      if (rereadRequested) {
        reread = true
        send({ type: "streamClosed" })
        continue
      }
      if (ending.type === "fatal")
        return send({ type: "connectionFailed", error: ending.error })

      empty = ending.heard ? 0 : empty + 1
      if (empty >= MAX_EMPTY_CONNECTIONS) {
        return send({
          type: "connectionFailed",
          error:
            ending.type === "drop"
              ? ending.error
              : new Error("The stream kept resetting."),
        })
      }
      send({ type: "streamClosed" })
      if (ending.type === "reset") reread = true
      // A drop always backs off. A reset is answered at once, unless it
      // follows another reset with nothing received in between.
      const repeatedReset =
        ending.type === "reset" && !ending.heard && previous === "reset"
      previous = ending.type
      if (ending.type === "drop" || repeatedReset)
        await wait(backoff(empty + 1))
      if (rereadRequested) reread = true
    }
  }

  /** The first page, retried like a connection. Undefined once stopped or failed. */
  async function firstPage(): Promise<Page | undefined> {
    for (let failures = 1; ; failures += 1) {
      try {
        const { clientOptions, pageSize } = settings()
        return await readPage(clientOptions, threadId, {
          limit: pageSize,
          signal,
        })
      } catch (cause) {
        if (signal.aborted) return
        const error = toError(cause)
        if (isFinal(error.status) || failures >= MAX_EMPTY_CONNECTIONS) {
          send({ type: "connectionFailed", error })
          return
        }
        await wait(backoff(failures))
      }
    }
  }

  async function connect(
    position: string,
    fresh: boolean,
    advance: (id: string) => void
  ): Promise<Ending> {
    const closed = new AbortController()
    wake = closed
    const connection = AbortSignal.any([signal, closed.signal])
    // Text lengths held per message block, to check deltas against. The
    // server sends every in-progress item before its deltas on each
    // connection, so this connection's events are enough.
    const lengths = new Map<string, number[]>()
    let heard = false
    let reader: ReadableStreamDefaultReader<StreamPart> | undefined
    try {
      const response = await openStream(settings().clientOptions, threadId, {
        position,
        lastEventId: fresh ? undefined : position,
        signal: connection,
      })
      if (!response.ok || !response.body) {
        const error = await httpError(response)
        if (response.status === 422) return { type: "reset", heard }
        if (isFinal(response.status)) return { type: "fatal", error }
        return { type: "drop", heard, error }
      }
      send({ type: "streamOpened" })
      reader = response.body
        .pipeThrough(BytesLineDecoder())
        .pipeThrough(
          // Heartbeats are SSE comments, which the decoder drops: note them here.
          new TransformStream<Uint8Array, Uint8Array>({
            transform(line, controller) {
              if (line[0] === COLON) heard = true
              controller.enqueue(line)
            },
          })
        )
        .pipeThrough(SSEDecoder(position))
        .getReader()
      for (;;) {
        const { done, value: part } = await reader.read()
        if (done) {
          return {
            type: "drop",
            heard,
            error: new Error("The stream closed without a reset."),
          }
        }
        emit(part)
        if (part.event === "reset") return { type: "reset", heard }
        heard = true
        if (!apply(part, lengths)) return { type: "reset", heard }
        // The decoder carries the last id forward, so this moves only on
        // events that bring a new one.
        if (part.id) advance(part.id)
      }
    } catch (error) {
      return { type: "drop", heard, error: toError(error) }
    } finally {
      // Close the request if the stream is still open.
      closed.abort()
      void reader?.cancel().catch(() => {})
    }
  }

  /** Apply one event. False when a delta doesn't fit the text held. */
  function apply(part: StreamPart, lengths: Map<string, number[]>) {
    switch (part.event) {
      case "turn": {
        const { turn } = part.data as StreamEvents["turn"]
        send({ type: "turnReceived", turn })
        return true
      }
      case "item": {
        const { turn_id, item } = part.data as StreamEvents["item"]
        if (item.type === "message" && item.id !== null) {
          lengths.set(
            item.id,
            item.content.map((block) =>
              "text" in block ? block.text.length : 0
            )
          )
        }
        send({ type: "itemReceived", turnId: turn_id, item })
        return true
      }
      case "delta": {
        const delta = part.data as StreamEvents["delta"]
        if (!fits(delta, lengths)) return false
        send({ type: "deltaReceived", delta })
        return true
      }
      // Custom events change no state; `emit` passed them on.
      default:
        return true
    }
  }

  /** Pass an event the types know to `onEvent`, as it arrives. */
  function emit(part: StreamPart) {
    if (signal.aborted || !Object.hasOwn(TRANSCRIPT_EVENTS, part.event)) return
    try {
      onEvent({ event: part.event, data: part.data } as TranscriptEvent)
    } catch (error) {
      // The app's bug, not the connection's: report it and carry on.
      reportError(error)
    }
  }

  /** Wait, unless stopped or asked to reread. */
  function wait(ms: number) {
    const woken = new AbortController()
    wake = woken
    const interrupt = AbortSignal.any([signal, woken.signal])
    return new Promise<void>((resolve) => {
      const timer = setTimeout(done, ms)
      interrupt.addEventListener("abort", done, { once: true })
      function done() {
        clearTimeout(timer)
        interrupt.removeEventListener("abort", done)
        resolve()
      }
    })
  }

  void run()
  return {
    signal,
    reread() {
      rereadRequested = true
      wake.abort()
    },
    stop() {
      stopped.abort()
    },
  }
}

const COLON = ":".charCodeAt(0)

/**
 * The events `onEvent` gets: every one the types know, which the type checks.
 * Others are skipped until the types know them, so a handler's `switch` on
 * `event` narrows `data`.
 */
const TRANSCRIPT_EVENTS: Record<TranscriptEvent["event"], true> = {
  turn: true,
  item: true,
  delta: true,
  custom: true,
  reset: true,
}

/**
 * Whether a text or reasoning delta continues text this connection holds, and
 * if so, note the new length. Args deltas are never applied, so always fit.
 */
function fits(delta: Delta, lengths: Map<string, number[]>) {
  if (delta.part === "args") return true
  const blocks = lengths.get(delta.item_id)
  if (!blocks || delta.index > blocks.length) return false
  if (delta.offset > (blocks[delta.index] ?? 0)) return false
  blocks[delta.index] = delta.offset + delta.text.length
  return true
}

/** 4xx errors other than timeouts and rate limits won't change on a retry. */
function isFinal(status: number | undefined) {
  return (
    status !== undefined &&
    status >= 400 &&
    status < 500 &&
    status !== 408 &&
    status !== 429
  )
}

/** `min(1000 · 2^(n−1), 5000) ms` plus up to 1 s of jitter, as in `useStream` 2.0. */
function backoff(attempt: number) {
  return Math.min(1000 * 2 ** (attempt - 1), 5000) + Math.random() * 1000
}
