import { useCallback, useEffect, useMemo, useState } from "react"
import { AIMessage, HumanMessage, ToolMessage } from "@langchain/core/messages"
import type { BaseMessage } from "@langchain/core/messages"
import type { ClientConfig } from "@langchain/langgraph-sdk"

import { readAgentCustomEvent } from "@/features/agents/lib/agentCustomEvents"
import { agentsLangGraphApiUrl } from "@/features/agents/lib/api"
import { messageArrivalTimestamp } from "@/features/agents/lib/messageTimestamps"
import {
  isViewerSender,
  type QueueViewer,
} from "@/features/agents/lib/queuedMessages"
import {
  INPUT_STATUS,
  TURN_STATUS,
  useTranscript,
} from "@/features/agents/lib/runtimeTranscript/useTranscript"
import type {
  InputItem,
  Item,
  MessageItem,
  ContentBlock,
  FileBlock,
  ImageBlock,
  TextBlock,
  ToolCallItem,
  TranscriptEvent,
  Turn,
  TurnStatus,
} from "@/features/agents/lib/runtimeTranscript/useTranscript"
import type { RoutedModel } from "@/features/agents/lib/stream/connection"
import { streamMessagesToUi } from "@/features/agents/lib/streamMessagesToUi"
import type { QueuedTurn } from "@/features/agents/lib/queuedMessages"
import { DELIVERY_STATUS, type Message } from "@/features/agents/lib/types"
import {
  runStartCommand,
  startRun as postRunStart,
} from "@/features/agents/lib/runs/api"
import { absoluteApiUrl, dashboardFetch } from "@/lib/langgraph-client"
import {
  RunTracker,
  runTranscriptBuilt,
  type RunEndReason,
  type TurnEvent,
} from "@/lib/perf/streaming"
import { threadTranscriptBuilt } from "@/lib/perf/threadLoad"
import { perfNow } from "@/lib/perf/trace"
import { useSession } from "@/lib/session"
import { useCancelRun } from "./useCancelRun"
import type { RuntimeTranscriptThreadSource, ThreadRunInput } from "./types"

/** The Agent Server's Transcript API on the thread's runtime, through `useTranscript`. */
export function useRuntimeTranscriptSource(
  threadId: string
): RuntimeTranscriptThreadSource {
  // Only `apiUrl` is part of the hook's identity; the rest is read per request.
  const clientOptions: ClientConfig = {
    apiUrl: absoluteApiUrl(agentsLangGraphApiUrl),
    apiKey: null,
    callerOptions: { fetch: runtimeFetch },
  }
  // One per thread, like `hydration` below.
  const [runs, setRuns] = useState(() => new RunTiming(threadId))
  if (runs.threadId !== threadId) setRuns(new RunTiming(threadId))
  useEffect(() => () => runs.dispose(), [runs])
  // The agent's `custom` events aren't in `/transcript`, so a reload starts
  // without them, as `useStream` does.
  /** The turn that started `/offload`. Turn ids are unique, so another thread's never matches. */
  const [offloadingTurnId, setOffloadingTurnId] = useState<string | null>(null)
  /** Kept with its thread, so another thread's is ignored. */
  const [routing, setRouting] = useState<{
    threadId: string
    routed: RoutedModel | null
  }>({ threadId, routed: null })
  const transcript = useTranscript({
    threadId,
    clientOptions,
    onEvent: (event) => {
      runs.event(event)
      if (event.event !== "custom") return
      const agentEvent = readAgentCustomEvent(event.data.data)
      if (agentEvent?.type === "conversation_offloading")
        setOffloadingTurnId(agentEvent.started ? event.data.turn_id : null)
      if (agentEvent?.type === "model_routed")
        setRouting({ threadId, routed: agentEvent.routed })
    },
  })
  const stop = useCancelRun(threadId)
  const viewer = useSession().data ?? undefined

  // One per thread: a new thread gets a fresh promise before it renders.
  const [hydration, setHydration] = useState(() => hydrationOf(threadId))
  if (hydration.threadId !== threadId) setHydration(hydrationOf(threadId))
  useEffect(() => {
    if (transcript.status === "live" || transcript.status === "reconnecting")
      hydration.resolve()
    else if (transcript.status === "error") hydration.reject(transcript.error)
  }, [hydration, transcript.status, transcript.error])

  const startRun = useCallback(
    async ({ message, configurable, enqueue, onAccepted }: ThreadRunInput) => {
      const sendId = runs.sent(message?.id ?? null)
      try {
        await postRunStart(
          threadId,
          runStartCommand({ threadId, message, configurable, enqueue })
        )
      } catch (error) {
        runs.rejected(sendId)
        throw error
      }
      runs.accepted(sendId)
      onAccepted?.()
    },
    [runs, threadId]
  )

  const { turns } = transcript
  useEffect(() => runs.turnsChanged(turns), [runs, turns])
  const messages = useMemo(() => {
    const started = perfNow()
    const built = toMessages(turns, threadId)
    const elapsed = perfNow() - started
    threadTranscriptBuilt(threadId, elapsed)
    runTranscriptBuilt(threadId, elapsed)
    return built
  }, [threadId, turns])
  const queued = useMemo(
    () => toQueued(turns, viewer, threadId),
    [turns, viewer, threadId]
  )
  // A stopped run sends no end event, so the offload also ends with its turn.
  const isOffloading = turns.some(
    (turn) =>
      turn.id === offloadingTurnId && turn.status === TURN_STATUS.running
  )
  const routed = routing.threadId === threadId ? routing.routed : null

  return {
    kind: "use_transcript",
    threadId,
    messages,
    shownFrom: 0,
    queued,
    isRunning: turns.some((turn) => turn.status === TURN_STATUS.running),
    isHydrating: transcript.status === "loading",
    hydration: hydration.promise,
    error: transcript.error,
    isOffloading,
    routed,
    connection:
      transcript.status === "reconnecting"
        ? // The hook doesn't say when it retries, so no countdown.
          { status: "reconnecting", attempt: 0, retryAt: 0 }
        : { status: "live" },
    contextUsage: null,
    startRun,
    stop,
    hasOlder: transcript.previousPage !== null,
    isLoadingOlder: transcript.previousPage?.isLoading ?? false,
    loadOlder: () => void transcript.previousPage?.load(),
  }
}

/**
 * `useTranscript` reads `/threads/{id}/transcript`, but the dashboard serves the
 * runtime's at `/threads/{id}/runtime/transcript`.
 * The stream needs no rewrite: `/threads/{id}/stream` already reaches the runtime.
 */
const runtimeFetch: typeof fetch = (input, init) => {
  const url =
    typeof input === "string"
      ? input
      : input instanceof URL
        ? input.href
        : input.url
  return dashboardFetch(
    url.replace(
      /(\/threads\/[^/?#]+)\/transcript(?=[?#]|$)/,
      "$1/runtime/transcript"
    ),
    init
  )
}

const END_REASONS: Partial<Record<TurnStatus, RunEndReason>> = {
  [TURN_STATUS.completed]: "success",
  [TURN_STATUS.error]: "error",
  [TURN_STATUS.paused]: "interrupt",
  [TURN_STATUS.cancelled]: "stopped",
}

function turnStatusOf(status: TurnStatus): TurnEvent["turnStatus"] {
  return status === TURN_STATUS.queued || status === TURN_STATUS.running
    ? status
    : "finished"
}

/** A turn's record as the run tracker reads it. */
function turnRecord(turn: Omit<Turn, "items">): TurnEvent {
  return {
    turnId: turn.id,
    turnStatus: turnStatusOf(turn.status),
    humanMessageIds: turn.inputs.flatMap((input) =>
      input.id ? [input.id] : []
    ),
  }
}

/**
 * The thread's `agent_run` spans, from its transcript stream. The stream holds
 * every run on the thread, so a send's span times the turn holding the message
 * it sent (`RunTracker.submitted`). A turn's end is read from `turns`, which a
 * reread updates without any `turn` event, and a send can find its turn there
 * too. `resets` counts the server's resets only: the hook rereads on its own
 * after a 422 or a delta that doesn't fit, and tells no one.
 */
class RunTiming {
  private readonly tracker: RunTracker
  /** The latest status of each turn, by id: from its events, then from `turns`. */
  private statuses = new Map<string, TurnStatus>()
  /**
   * How much text each message block and tool call's args held, by turn, so
   * the text a reconnect sends again isn't counted twice. A turn's entry goes
   * once it finishes.
   */
  private readonly held = new Map<string, Map<string, number>>()

  constructor(readonly threadId: string) {
    this.tracker = new RunTracker({ threadId, threadSource: "use_transcript" })
  }

  /** Returns the send's id, which `accepted` and `rejected` take. */
  sent(messageId: string | null): string | null {
    return this.tracker.submitted({
      messageId,
      knownTurnIds: [...this.statuses.keys()],
    })
  }

  accepted(sendId: string | null): void {
    this.tracker.created(sendId)
  }

  rejected(sendId: string | null): void {
    this.tracker.rejected(sendId)
  }

  event(event: TranscriptEvent): void {
    switch (event.event) {
      case "reset":
        return this.tracker.reset()
      case "turn": {
        const { turn } = event.data
        // Events after this one in the same burst arrive before `turns` has it.
        this.statuses.set(turn.id, turn.status)
        return this.tracker.turnEvent(turnRecord(turn))
      }
      case "item": {
        const { turn_id: turnId, item } = event.data
        const turnStatus = this.turnStatus(turnId)
        if (item.type === "message" && item.role === "user")
          return this.tracker.turnEvent({
            turnId,
            turnStatus,
            humanMessageIds: item.id ? [item.id] : [],
          })
        const fromModel = item.type === "message" && item.role === "assistant"
        if (fromModel && item.id)
          item.content.forEach((block, index) => {
            // Only text streams as deltas; a preview holds less than was
            // streamed, so it marks nothing.
            if (
              (block.type === "text" || block.type === "reasoning") &&
              !block.truncated
            )
              this.hold(
                turnId,
                `${block.type}:${item.id}:${index}`,
                block.text.length
              )
          })
        return this.tracker.turnEvent({
          turnId,
          turnStatus,
          generation: fromModel || item.type === "tool_call",
          text: fromModel && text(item.content) ? "message" : undefined,
        })
      }
      case "delta": {
        const delta = event.data
        const key = `${delta.part}:${delta.item_id}:${delta.index}`
        if (!this.hold(delta.turn_id, key, delta.offset + delta.text.length))
          return
        return this.tracker.turnEvent({
          turnId: delta.turn_id,
          turnStatus: this.turnStatus(delta.turn_id),
          generation: true,
          text: delta.part === "text" ? "delta" : undefined,
        })
      }
    }
  }

  /** `turns` changed: an event applied, or a reread that sent no events. */
  turnsChanged(turns: ReadonlyArray<Turn>): void {
    this.statuses = new Map(turns.map((turn) => [turn.id, turn.status]))
    for (const turn of turns) {
      this.tracker.turnHeld(turnRecord(turn))
      const reason = END_REASONS[turn.status]
      if (!reason) continue
      this.tracker.turnEnded(turn.id, reason)
      this.held.delete(turn.id)
    }
  }

  dispose(): void {
    this.tracker.dispose()
  }

  /** Raise `key`'s mark in `turnId` to `end`; false when it was already there. */
  private hold(turnId: string, key: string, end: number): boolean {
    let marks = this.held.get(turnId)
    if (!marks) this.held.set(turnId, (marks = new Map()))
    if (end <= (marks.get(key) ?? 0)) return false
    marks.set(key, end)
    return true
  }

  private turnStatus(turnId: string): TurnEvent["turnStatus"] {
    const status = this.statuses.get(turnId)
    return status ? turnStatusOf(status) : undefined
  }
}

/** A thread's first load as a promise, which `ThreadSource.hydration` asks for. */
function hydrationOf(threadId: string) {
  let resolve!: () => void
  let reject!: (error: unknown) => void
  const promise = new Promise<void>((res, rej) => {
    resolve = res
    reject = rej
  })
  // Readers await it; an unread rejection is not an error.
  promise.catch(() => {})
  return { threadId, promise, resolve, reject }
}

/*
 * The runtime's transcript (`useTranscript`'s turns) as the rows the message
 * renderers understand.
 *
 * Each item goes back to the LangChain message it was stored as, and
 * `streamMessagesToUi` does the rest, exactly as it does for `useStream`:
 * unwrapping `<input-message>` envelopes, dropping `<dynamic-context>` entities
 * and silent senders, tool cards, and merging an agent's output into one row
 * until the next human message.
 */

function text(blocks: ReadonlyArray<ContentBlock> | null): string {
  return (blocks ?? [])
    .flatMap((block) => (block.type === "text" ? [block.text] : []))
    .join("")
}

/** The text, then the attachments, which `streamMessagesToUi` shows as image and file chunks. */
function withAttachments(blocks: ReadonlyArray<ContentBlock> | null) {
  const attachments = (blocks ?? []).filter(
    (block): block is ImageBlock | FileBlock =>
      block.type === "image" || block.type === "file"
  )
  if (!attachments.length) return text(blocks)
  return [
    { type: "text" as const, text: text(blocks) },
    ...attachments.map((block) => ({ ...block })),
  ]
}

function human(item: MessageItem | InputItem, id: string): HumanMessage {
  return new HumanMessage({ id, content: withAttachments(item.content) })
}

function assistant(item: MessageItem, id: string): AIMessage {
  return new AIMessage({
    id,
    content: item.content
      .filter((block): block is TextBlock => "text" in block)
      .map((block) =>
        block.type === "reasoning"
          ? { type: "reasoning", reasoning: block.text }
          : { type: "text", text: block.text }
      ),
  })
}

/** A tool call as the AI message that made it, then its result once it has one. */
function toolCall(item: ToolCallItem, id: string): Array<BaseMessage> {
  const args =
    item.args && typeof item.args === "object" && !Array.isArray(item.args)
      ? (item.args as Record<string, unknown>)
      : {}
  const call = new AIMessage({
    id: `${id}:call`,
    content: "",
    tool_calls: [{ id, name: item.name ?? "tool", args, type: "tool_call" }],
  })
  const settled = item.status === "completed" || item.status === "error"
  if (!settled) return [call]
  return [
    call,
    new ToolMessage({
      id: `${id}:result`,
      tool_call_id: id,
      content: withAttachments(item.output),
      status: item.status === "error" ? "error" : "success",
    }),
  ]
}

function itemMessages(item: Item, fallbackId: string): Array<BaseMessage> {
  const id = item.id ?? fallbackId
  if (item.type === "tool_call") return toolCall(item, id)
  if (item.type !== "message") return []
  if (item.role === "user") return [human(item, id)]
  if (item.role === "assistant") return [assistant(item, id)]
  return []
}

/** Per turn, so a turn that didn't change isn't rebuilt. */
const converted = new WeakMap<Turn, Array<BaseMessage>>()

function turnMessages(turn: Turn): Array<BaseMessage> {
  const cached = converted.get(turn)
  if (cached) return cached
  const messages = [
    ...turn.inputs.map((input, index) =>
      human(input, input.id ?? `${turn.id}:input:${index}`)
    ),
    ...turn.items.flatMap((item, index) =>
      itemMessages(item, `${turn.id}:item:${index}`)
    ),
  ]
  converted.set(turn, messages)
  return messages
}

const INPUT_STATUSES: ReadonlySet<string> = new Set(Object.values(INPUT_STATUS))

/**
 * Whether a turn's inputs wait for their run. A queued interrupt answer leaves
 * its turn `queued` with its inputs delivered. Runtimes before input status
 * (langgraph-api 0.20) send `completed`, so their turns fall back to the
 * turn's status.
 */
function waitsInQueue(turn: Turn): boolean {
  return turn.inputs.some((input) => INPUT_STATUSES.has(input.status))
    ? turn.inputs.some((input) => input.status === INPUT_STATUS.queued)
    : turn.status === TURN_STATUS.queued
}

/** Every turn but those whose inputs wait in the queue. */
function toMessages(
  turns: ReadonlyArray<Turn>,
  threadId: string
): Array<Message> {
  const sent = turns.filter((turn) => !waitsInQueue(turn))
  const delivery = new Map(
    sent.flatMap((turn) => {
      const status =
        turn.status === TURN_STATUS.error
          ? { deliveryStatus: DELIVERY_STATUS.failed, deliveryTurnId: turn.id }
          : { deliveryStatus: DELIVERY_STATUS.cancelled }
      return turn.inputs.flatMap((input, index) =>
        input.status === INPUT_STATUS.undelivered
          ? [[turnMessages(turn)[index]?.id, status] as const]
          : []
      )
    })
  )
  return streamMessagesToUi(
    sent.flatMap(turnMessages),
    [],
    messageArrivalTimestamp,
    threadId
  ).map((message) => {
    const status = delivery.get(message.id)
    return status ? { ...message, ...status } : message
  })
}

/**
 * Turns whose inputs wait for their run as the queue's rows, oldest first.
 *
 * The transcript has every queued turn on the thread, teammates' too, so a row
 * is the viewer's only when its envelope names them as its sender. Only those
 * get a `senderLogin`: Stop and withdraw act on the viewer's own, as the
 * server does (`queued_by`).
 */
function toQueued(
  turns: ReadonlyArray<Turn>,
  viewer: QueueViewer | undefined,
  threadId: string
): Array<QueuedTurn> {
  return turns.flatMap((turn): Array<QueuedTurn> => {
    if (!waitsInQueue(turn)) return []
    const message = streamMessagesToUi(
      turnMessages(turn),
      [],
      messageArrivalTimestamp,
      threadId
    ).find((row) => row.author === "user")
    if (!message) return []
    const requestedAt = messageArrivalTimestamp(turn.id)
    return [
      {
        turnId: turn.id,
        runId: turn.run_ids.at(-1) ?? null,
        message,
        senderLogin:
          message.structuredSenderId !== undefined &&
          isViewerSender(message.structuredSenderId, viewer)
            ? (viewer?.login ?? null)
            : null,
        requestedAt,
      },
    ]
  })
}
