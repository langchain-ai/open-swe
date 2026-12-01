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
    recordRequestTiming({
      kind: "stream_events",
      threadId: THREAD_A,
      status: 200,
      ttfbMs: 120,
      serverTiming: [],
    })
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
      "stream_open",
      "first_event",
      "generation_start",
      "first_text",
    ])
    expect(span?.attributes).toMatchObject({
      joined: false,
      thread_source: "stream",
      command_ttfb_ms: 88,
      stream_ttfb_ms: 120,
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
    recordRequestTiming({
      kind: "stream_events",
      threadId: THREAD_B,
      status: 200,
      ttfbMs: 70,
      serverTiming: [],
    })
    runTranscriptBuilt(THREAD_B, 5)
    runTranscriptCommitted(THREAD_B, 8)
    runA.completed("success")
    runB.completed("success")

    const [spanA, spanB] = getPerfSpans()
    expect(spanA?.attributes).not.toHaveProperty("command_ttfb_ms")
    expect(spanA?.steps.map((step) => step.name)).toEqual([])
    expect(spanA?.attributes).toMatchObject({ builds: 0, build_ms: 0 })
    expect(spanA?.attributes).not.toHaveProperty("commits")
    expect(spanB?.attributes).toMatchObject({
      command_ttfb_ms: 50,
      stream_ttfb_ms: 70,
      builds: 1,
      build_ms: 5,
      commits: 1,
    })
  })
})
