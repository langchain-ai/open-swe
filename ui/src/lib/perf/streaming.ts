/**
 * The `agent_run` span: one run as the browser experiences it.
 *
 *   submit ─▶ accepted ─▶ first_event ─▶ generation_start ─▶ first_text ─▶ end
 *
 * `generation_start` is the first assistant message the model opens, so it is
 * the time until the run visibly produces something — thinking or a tool call
 * included. `first_text` is the later time to the first streamed assistant
 * text, the counterpart of the backend's `open_swe_dashboard_thread_ttft`
 * histogram; a run whose opening move is a tool call reaches it only after that
 * round trip, so the two are far apart and only `generation_start` answers "has
 * the agent started". A run joined mid-stream may have missed the message and
 * then carries no `generation_start`.
 *
 * The span also counts stream events and text chunks, samples the lag between an
 * event's timestamp and its handling, and, in development builds, accumulates
 * React commit time for the transcript while the run streams.
 *
 * The stream pool keeps background runs alive, so request and transcript
 * timings are matched to a tracker by thread id and never charged to a
 * neighbour. The id stays internal; it is not part of the exported span.
 */

import { subscribeRequestTimings } from "./fetchTiming"
import { startSpan } from "./trace"
import type { PerfAttributes, PerfThreadSource, SpanHandle } from "./trace"

export type RunEndReason = "success" | "error" | "interrupt" | "stopped"

/**
 * What a send knows about the transcript turn it will time; see `submitted`.
 * Only a source whose stream carries every run on the thread passes one.
 */
export interface RunSubmission {
  /** The message sent, which the server keeps as its turn's input. */
  messageId: string | null
  /** The turns the thread held at send, none of which a message-less run starts. */
  knownTurnIds: ReadonlyArray<string>
}

/**
 * An event of one transcript turn, as the source reads it. `generation`: the
 * model's output (an assistant message, a tool call or a delta); `text`: a
 * streamed text delta, or assistant text that arrived whole in its message,
 * which still marks `first_text` but isn't a delta.
 */
export interface TurnEvent {
  turnId: string
  /** The turn's status as far as the source knows; `finished` covers every end. */
  turnStatus?: "queued" | "running" | "finished"
  /** The human messages the event records, by id. */
  humanMessageIds?: ReadonlyArray<string>
  generation?: boolean
  text?: "delta" | "message"
}

interface RunState {
  span: SpanHandle
  submission: RunSubmission | null
  /** The transcript turn this span times, once an event names it. */
  turnId: string | null
  events: number
  textDeltas: number
  resets: number
  lagSum: number
  lagMax: number
  lagSamples: number
  builds: number
  buildMs: number
  commits: number
  commitMs: number
  commitMaxMs: number
}

const openRuns = new Set<RunTracker>()

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null
}

/** An assistant message chunk, as the server streams it or the SDK names it. */
const AI_MESSAGE_TYPES = new Set<unknown>(["ai", "AIMessageChunk"])

/** Whether a message chunk's content carries any text. */
function hasText(content: unknown): boolean {
  if (typeof content === "string") return content.length > 0
  return (
    Array.isArray(content) &&
    content.some(
      (block) =>
        isRecord(block) &&
        block["type"] === "text" &&
        typeof block["text"] === "string" &&
        block["text"].length > 0
    )
  )
}

function openRunsFor(threadId: string): Array<RunTracker> {
  const key = threadId.toLowerCase()
  return [...openRuns].filter((run) => run.threadId === key)
}

subscribeRequestTimings((timing) => {
  for (const run of openRunsFor(timing.threadId)) {
    if (timing.kind === "command") {
      run.state?.span.set({ command_ttfb_ms: Math.round(timing.ttfbMs) })
    }
  }
})

export class RunTracker {
  state: RunState | null = null
  threadId: string | null
  private readonly threadSource: PerfThreadSource

  constructor(options: {
    /** `null` until a lazily created thread has an id; see `bindThread`. */
    threadId: string | null
    /** The backend whose runs this tracker times, sent as `thread_source`. */
    threadSource: PerfThreadSource
  }) {
    this.threadId = options.threadId?.toLowerCase() ?? null
    this.threadSource = options.threadSource
  }

  private begin(
    extra: PerfAttributes,
    submission: RunSubmission | null = null
  ): void {
    if (this.state && !this.state.span.ended) {
      this.state.span.abandon("superseded")
    }
    this.state = {
      span: startSpan("agent_run", {
        ...extra,
        thread_source: this.threadSource,
      }),
      submission,
      turnId: null,
      events: 0,
      textDeltas: 0,
      resets: 0,
      lagSum: 0,
      lagMax: 0,
      lagSamples: 0,
      builds: 0,
      buildMs: 0,
      commits: 0,
      commitMs: 0,
      commitMaxMs: 0,
    }
    openRuns.add(this)
  }

  bindThread(threadId: string | null): void {
    this.threadId = threadId?.toLowerCase() ?? null
  }

  /**
   * The user pressed send on this stream. With a `submission`, the span times
   * the turn that holds the message sent, or for a message-less run (`/offload`)
   * the first turn with no inputs that the thread didn't hold at send; other
   * turns' events
   * leave it alone.
   */
  submitted(submission: RunSubmission | null = null): string | null {
    this.begin({ joined: false }, submission)
    return this.state?.span.id ?? null
  }

  /**
   * The server refused the send: no run will follow, so nothing is sent. With
   * the id `submitted` returned, a later send's span is left alone.
   */
  rejected(sendId?: string | null): void {
    if (!this.holds(sendId)) return
    this.state?.span.abandon("rejected")
    openRuns.delete(this)
    this.state = null
  }

  /** The server accepted the run; with a send's id, only that send's. */
  created(sendId?: string | null): void {
    if (this.holds(sendId)) this.state?.span.mark("accepted")
  }

  /** Whether the open span is the send `sendId` names, or any open span without one. */
  private holds(sendId: string | null | undefined): boolean {
    const span = this.state?.span
    if (!span || span.ended) return false
    return sendId == null || span.id === sendId
  }

  /** An event of the `lifecycle` or `messages` channel, as `useChannelEffect` gives it. */
  event(event: unknown): void {
    if (!isRecord(event) || !isRecord(event["params"])) return
    const params = event["params"]
    const method = event["method"]

    // A run this client did not submit (queued message, another tab, Slack)
    // shows first as its output: no event says a run started.
    if (method === "messages" && (!this.state || this.state.span.ended)) {
      this.begin({ joined: true })
      this.state?.span.mark("accepted")
    }

    const state = this.state
    if (!state || state.span.ended) return

    state.events += 1
    state.span.mark("first_event")

    const timestamp = params["timestamp"]
    if (typeof timestamp === "number" && Number.isFinite(timestamp)) {
      const lag = Date.now() - timestamp
      state.lagSum += lag
      state.lagMax = Math.max(state.lagMax, lag)
      state.lagSamples += 1
    }

    if (method !== "messages") return
    const [message] = Array.isArray(params["data"]) ? params["data"] : []
    if (!isRecord(message) || !AI_MESSAGE_TYPES.has(message["type"])) return
    state.span.mark("generation_start")
    if (!hasText(message["content"])) return
    state.textDeltas += 1
    state.span.mark("first_text")
  }

  /** An event of a transcript turn reached the browser. */
  turnEvent(event: TurnEvent): void {
    // A run this client didn't send opens at its first output, as `event` does;
    // a finished turn's output, as a reconnect replays it, opens nothing.
    if (
      event.generation &&
      event.turnStatus !== "finished" &&
      (!this.state || this.state.span.ended)
    ) {
      this.begin({ joined: true })
      this.state?.span.mark("accepted")
      if (this.state) this.state.turnId = event.turnId
    }
    const state = this.state
    if (!state || state.span.ended) return
    if (state.turnId === null && claims(state.submission, event))
      state.turnId = event.turnId
    if (event.turnId !== state.turnId) return
    // The wait stays in the span; the tag lets a query leave such runs out.
    if (event.turnStatus === "queued") state.span.set({ queued: true })
    state.events += 1
    state.span.mark("first_event")
    if (event.generation) state.span.mark("generation_start")
    if (event.text === "delta") state.textDeltas += 1
    if (event.text) state.span.mark("first_text")
  }

  /** The stream couldn't continue, and the source rereads the thread. */
  reset(): void {
    if (this.state && !this.state.span.ended) this.state.resets += 1
  }

  /**
   * A turn the source holds, as a reread shows it with no event: a send still
   * looking for its turn may find it here. Nothing is counted.
   */
  turnHeld(turn: TurnEvent): void {
    const state = this.state
    if (state && !state.span.ended && state.turnId === null)
      if (claims(state.submission, turn)) state.turnId = turn.turnId
  }

  /** A transcript turn finished; ends the span if it times that turn. */
  turnEnded(turnId: string, reason: RunEndReason): void {
    if (this.state?.turnId === turnId) this.completed(reason)
  }

  transcriptBuilt(durationMs: number): void {
    const state = this.state
    if (!state || state.span.ended) return
    state.builds += 1
    state.buildMs += durationMs
  }

  transcriptCommitted(durationMs: number): void {
    const state = this.state
    if (!state || state.span.ended) return
    state.commits += 1
    state.commitMs += durationMs
    state.commitMaxMs = Math.max(state.commitMaxMs, durationMs)
  }

  /** The run's streaming phase ended. */
  completed(reason: RunEndReason): void {
    const state = this.state
    if (!state || state.span.ended) return
    const attributes: PerfAttributes = {
      reason,
      events: state.events,
      text_deltas: state.textDeltas,
      resets: state.resets,
      builds: state.builds,
      build_ms: Math.round(state.buildMs),
    }
    if (state.lagSamples > 0) {
      attributes["lag_avg_ms"] = Math.round(state.lagSum / state.lagSamples)
      attributes["lag_max_ms"] = Math.round(state.lagMax)
    }
    if (state.commits > 0) {
      attributes["commits"] = state.commits
      attributes["commit_ms"] = Math.round(state.commitMs)
      attributes["commit_max_ms"] = Math.round(state.commitMaxMs)
    }
    state.span.end(attributes)
    openRuns.delete(this)
    this.state = null
  }

  dispose(): void {
    if (this.state && !this.state.span.ended) {
      this.state.span.abandon("unmounted")
    }
    openRuns.delete(this)
    this.state = null
  }
}

function claims(submission: RunSubmission | null, event: TurnEvent): boolean {
  if (!submission) return false
  if (submission.messageId !== null)
    return event.humanMessageIds?.includes(submission.messageId) ?? false
  // A turn's record, whose inputs are empty: one that holds anyone's message
  // was started by that message, not by this send.
  return (
    event.humanMessageIds !== undefined &&
    event.humanMessageIds.length === 0 &&
    !submission.knownTurnIds.includes(event.turnId)
  )
}

/** Transcript work for a thread while its run streams. */
export function runTranscriptBuilt(threadId: string, durationMs: number): void {
  for (const run of openRunsFor(threadId)) run.transcriptBuilt(durationMs)
}

/** React `Profiler` commit durations; only fires in development builds. */
export function runTranscriptCommitted(
  threadId: string,
  durationMs: number
): void {
  for (const run of openRunsFor(threadId)) run.transcriptCommitted(durationMs)
}
