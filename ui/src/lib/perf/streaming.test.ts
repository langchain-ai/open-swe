import { afterEach, describe, expect, it, vi } from "vitest"

import { recordRequestTiming } from "./fetchTiming"
import {
  RunTracker,
  runTranscriptBuilt,
  runTranscriptCommitted,
} from "./streaming"
import { clearPerfSpans, getPerfSpans } from "./trace"

function lifecycle(event: string, timestamp: number) {
  return {
    method: "lifecycle",
    params: { namespace: [], timestamp, data: { event } },
  }
}

/** A message chunk as `@langchain/react` 2.0's `messages` channel gives it. */
function chunk(
  type: string,
  content: string | Array<Record<string, unknown>>,
  timestamp: number
) {
  return {
    method: "messages",
    params: {
      namespace: [],
      timestamp,
      data: [{ type, id: "msg-1", content }, { langgraph_node: "model" }],
    },
  }
}

const THREAD_A = "0d5a5a4e-1b2c-4d3e-8f90-123456789abc"
const THREAD_B = "1e6b6b5f-2c3d-4e4f-9a01-23456789abcd"

afterEach(() => {
  clearPerfSpans()
  vi.restoreAllMocks()
})

describe("agent run span", () => {
  it("tracks a submitted run from send to completion", () => {
    vi.spyOn(Date, "now").mockReturnValue(10_000)
    const tracker = new RunTracker({
      threadId: THREAD_A,
      threadSource: "stream",
    })

    tracker.submitted()
    recordRequestTiming({
      kind: "command",
      threadId: THREAD_A,
      status: 200,
      ttfbMs: 88,
      serverTiming: [],
    })
    tracker.created()
    tracker.event(chunk("AIMessageChunk", "", 9_900))
    tracker.event(chunk("AIMessageChunk", "Hello", 9_950))
    tracker.event(
      chunk("AIMessageChunk", [{ type: "text", text: " world" }], 10_000)
    )
    tracker.event(lifecycle("completed", 10_000))
    runTranscriptBuilt(THREAD_A, 2.5)
    runTranscriptCommitted(THREAD_A, 4)
    runTranscriptCommitted(THREAD_A, 9)
    tracker.completed("success")

    const [span] = getPerfSpans()
    expect(span?.status).toBe("ended")
    expect(span?.steps.map((step) => step.name)).toEqual([
      "accepted",
      "first_event",
      "generation_start",
      "first_text",
    ])
    expect(span?.attributes).toMatchObject({
      joined: false,
      thread_source: "stream",
      command_ttfb_ms: 88,
      reason: "success",
      events: 4,
      text_deltas: 2,
      builds: 1,
      build_ms: 3,
      lag_avg_ms: 38,
      lag_max_ms: 100,
      commits: 2,
      commit_ms: 13,
      commit_max_ms: 9,
    })
  })

  it("marks generation_start for a run that never streams assistant text", () => {
    vi.spyOn(Date, "now").mockReturnValue(10_000)
    const tracker = new RunTracker({
      threadId: THREAD_A,
      threadSource: "stream",
    })

    tracker.submitted()
    tracker.created()
    tracker.event(chunk("ai", [{ type: "tool_call_chunk", name: "ls" }], 9_950))
    tracker.completed("success")

    const [span] = getPerfSpans()
    expect(span?.steps.map((step) => step.name)).toEqual([
      "accepted",
      "first_event",
      "generation_start",
    ])
    expect(span?.attributes).toMatchObject({ text_deltas: 0 })
  })

  it("ignores a non-assistant message for generation_start", () => {
    vi.spyOn(Date, "now").mockReturnValue(10_000)
    const tracker = new RunTracker({
      threadId: THREAD_A,
      threadSource: "stream",
    })

    tracker.submitted()
    tracker.event(chunk("tool", "3 files", 9_950))
    tracker.completed("success")

    const [span] = getPerfSpans()
    expect(span?.steps.map((step) => step.name)).toEqual(["first_event"])
  })

  it("opens a joined span when a run this client did not submit streams", () => {
    const tracker = new RunTracker({
      threadId: THREAD_A,
      threadSource: "stream",
    })

    // A run that ended before this page watched it opens nothing.
    tracker.event(lifecycle("completed", Date.now()))
    tracker.event(chunk("ai", "Hi", Date.now()))
    tracker.completed("interrupt")

    const [span] = getPerfSpans()
    expect(getPerfSpans()).toHaveLength(1)
    expect(span?.attributes).toMatchObject({
      joined: true,
      thread_source: "stream",
      reason: "interrupt",
    })
    expect(span?.steps.map((step) => step.name)).toEqual([
      "accepted",
      "first_event",
      "generation_start",
      "first_text",
    ])
  })

  it("keeps request and transcript timings on the stream that owns the thread", () => {
    const runA = new RunTracker({
      threadId: THREAD_A,
      threadSource: "stream",
    })
    const runB = new RunTracker({ threadId: null, threadSource: "stream" })
    runA.submitted()
    runB.bindThread(THREAD_B.toUpperCase())
    runB.submitted()

    recordRequestTiming({
      kind: "command",
      threadId: THREAD_B,
      status: 200,
      ttfbMs: 50,
      serverTiming: [],
    })
    runTranscriptBuilt(THREAD_B, 5)
    runTranscriptCommitted(THREAD_B, 8)
    runA.completed("success")
    runB.completed("success")

    const [spanA, spanB] = getPerfSpans()
    expect(spanA?.attributes).not.toHaveProperty("command_ttfb_ms")
    expect(spanA?.attributes).toMatchObject({ builds: 0, build_ms: 0 })
    expect(spanA?.attributes).not.toHaveProperty("commits")
    expect(spanB?.attributes).toMatchObject({
      command_ttfb_ms: 50,
      builds: 1,
      build_ms: 5,
      commits: 1,
    })
  })
})

describe("agent run span on a transcript", () => {
  function tracker() {
    return new RunTracker({
      threadId: THREAD_A,
      threadSource: "use_transcript",
    })
  }

  it("times only the turn that holds the message it sent", () => {
    const run = tracker()
    run.submitted({ messageId: "msg-c", knownTurnIds: ["turn-a"] })
    run.created()

    // The running turn, and a teammate's turn queued behind it, aren't this send's.
    run.turnEvent({
      turnId: "turn-a",
      turnStatus: "running",
      generation: true,
      text: "delta",
    })
    run.turnEvent({
      turnId: "turn-b",
      turnStatus: "queued",
      humanMessageIds: ["msg-b"],
    })
    run.turnEnded("turn-a", "success")
    run.turnEvent({
      turnId: "turn-c",
      turnStatus: "running",
      humanMessageIds: ["msg-c"],
    })
    run.turnEvent({ turnId: "turn-c", turnStatus: "running", generation: true })
    run.turnEvent({
      turnId: "turn-c",
      turnStatus: "running",
      generation: true,
      text: "delta",
    })
    run.turnEvent({
      turnId: "turn-c",
      turnStatus: "running",
      generation: true,
      text: "delta",
    })
    run.turnEnded("turn-c", "success")

    const [span] = getPerfSpans()
    expect(span?.status).toBe("ended")
    expect(span?.steps.map((step) => step.name)).toEqual([
      "accepted",
      "first_event",
      "generation_start",
      "first_text",
    ])
    expect(span?.attributes).toMatchObject({
      joined: false,
      thread_source: "use_transcript",
      reason: "success",
      events: 4,
      text_deltas: 2,
      resets: 0,
    })
    expect(span?.attributes).not.toHaveProperty("queued")
  })

  it("tags a send that waited in the queue, and times it through the wait", () => {
    const run = tracker()
    run.submitted({ messageId: "msg-b", knownTurnIds: ["turn-a"] })
    run.created()

    run.turnEvent({
      turnId: "turn-b",
      turnStatus: "queued",
      humanMessageIds: ["msg-b"],
    })
    run.turnEnded("turn-a", "success")
    run.turnEvent({
      turnId: "turn-b",
      turnStatus: "running",
      humanMessageIds: ["msg-b"],
    })
    run.turnEvent({
      turnId: "turn-b",
      turnStatus: "running",
      generation: true,
      text: "message",
    })
    run.turnEnded("turn-b", "success")

    const [span] = getPerfSpans()
    expect(span?.status).toBe("ended")
    expect(span?.attributes).toMatchObject({ queued: true, text_deltas: 0 })
    expect(span?.steps.map((step) => step.name)).toEqual([
      "accepted",
      "first_event",
      "generation_start",
      "first_text",
    ])
  })

  it("opens a joined span at the first output of a turn this client didn't send", () => {
    const run = tracker()

    // A reconnect replays a finished turn's output, and its start says nothing yet.
    run.turnEvent({
      turnId: "turn-a",
      turnStatus: "finished",
      generation: true,
      text: "message",
    })
    run.turnEvent({
      turnId: "turn-b",
      turnStatus: "running",
      humanMessageIds: ["msg-b"],
    })
    run.turnEvent({
      turnId: "turn-b",
      turnStatus: "running",
      generation: true,
      text: "delta",
    })
    run.turnEvent({ turnId: "turn-c", turnStatus: "running", generation: true })
    run.turnEnded("turn-c", "success")
    run.turnEnded("turn-b", "interrupt")

    expect(getPerfSpans()).toHaveLength(1)
    const [span] = getPerfSpans()
    expect(span?.attributes).toMatchObject({
      joined: true,
      thread_source: "use_transcript",
      reason: "interrupt",
      events: 1,
      text_deltas: 1,
    })
    expect(span?.steps.map((step) => step.name)).toEqual([
      "accepted",
      "first_event",
      "generation_start",
      "first_text",
    ])
  })

  it("counts the stream's resets while its run is open", () => {
    const run = tracker()
    run.reset()
    run.submitted({ messageId: "msg-a", knownTurnIds: [] })
    run.reset()
    run.turnEvent({
      turnId: "turn-a",
      turnStatus: "running",
      humanMessageIds: ["msg-a"],
    })
    run.reset()
    run.turnEnded("turn-a", "stopped")

    const [span] = getPerfSpans()
    expect(span?.attributes).toMatchObject({ reason: "stopped", resets: 2 })
  })

  it("times the first new turn with no inputs for a run that sends no message", () => {
    const run = tracker()
    run.submitted({ messageId: null, knownTurnIds: ["turn-a", "turn-b"] })

    // A reconnect resends the turns the thread already held.
    run.turnEvent({
      turnId: "turn-a",
      turnStatus: "running",
      humanMessageIds: [],
    })
    run.turnEvent({
      turnId: "turn-b",
      turnStatus: "queued",
      humanMessageIds: [],
    })
    run.turnEvent({
      turnId: "turn-c",
      turnStatus: "running",
      humanMessageIds: [],
    })
    run.turnEnded("turn-a", "success")
    run.turnEnded("turn-c", "error")

    const [span] = getPerfSpans()
    expect(span?.attributes).toMatchObject({
      joined: false,
      reason: "error",
      events: 1,
    })
  })

  it("drops a send the server rejected, so the next run still gets a span", () => {
    const run = tracker()
    run.submitted({ messageId: "msg-a", knownTurnIds: [] })
    run.rejected()
    run.turnEvent({ turnId: "turn-b", turnStatus: "running", generation: true })
    run.turnEnded("turn-b", "success")

    expect(
      getPerfSpans().map((span) => [span.status, span.attributes["joined"]])
    ).toEqual([
      ["abandoned", false],
      ["ended", true],
    ])
  })

  it("leaves a later send's span alone when an earlier send is accepted or rejected", () => {
    const run = tracker()
    const first = run.submitted({ messageId: "msg-a", knownTurnIds: [] })
    const second = run.submitted({ messageId: "msg-b", knownTurnIds: [] })
    run.created(first)
    run.rejected(first)
    run.created(second)
    run.turnEvent({
      turnId: "turn-b",
      turnStatus: "running",
      humanMessageIds: ["msg-b"],
    })
    run.turnEnded("turn-b", "success")

    const spans = getPerfSpans()
    expect(spans.map((span) => span.status)).toEqual(["abandoned", "ended"])
    expect(spans[1]?.steps.map((step) => step.name)).toEqual([
      "accepted",
      "first_event",
    ])
  })

  it("claims its turn from the turns held, when a reread shows it before any event", () => {
    const run = tracker()
    run.submitted({ messageId: "msg-a", knownTurnIds: [] })
    run.turnHeld({
      turnId: "turn-a",
      turnStatus: "finished",
      humanMessageIds: ["msg-a"],
    })
    run.turnEnded("turn-a", "success")

    const [span] = getPerfSpans()
    expect(span?.status).toBe("ended")
    expect(span?.attributes).toMatchObject({ reason: "success", events: 0 })
  })

  it("never takes a turn that holds someone's message for a run that sends none", () => {
    const run = tracker()
    run.submitted({ messageId: null, knownTurnIds: [] })
    run.turnEvent({
      turnId: "turn-slack",
      turnStatus: "running",
      humanMessageIds: ["msg-s"],
    })
    run.turnEvent({
      turnId: "turn-slack",
      turnStatus: "running",
      generation: true,
    })
    run.turnEvent({
      turnId: "turn-offload",
      turnStatus: "running",
      humanMessageIds: [],
    })
    run.turnEnded("turn-slack", "success")
    run.turnEnded("turn-offload", "success")

    const [span] = getPerfSpans()
    expect(span?.attributes).toMatchObject({ joined: false, events: 1 })
  })
})
