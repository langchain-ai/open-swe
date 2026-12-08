/** @vitest-environment jsdom */

import { AIMessage, HumanMessage, ToolMessage } from "@langchain/core/messages"
import type { BaseMessage } from "@langchain/core/messages"
import { act, cleanup, renderHook } from "@testing-library/react"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import { AgentsApiError } from "@/features/agents/lib/api"
import type { AgentStream } from "@/features/agents/lib/stream/connection"
import type { RunAcceptance } from "@/features/agents/lib/stream/runAcceptance"
import { startRun as postRunStart } from "@/features/agents/lib/runs/api"
import { useAgentStreamSource } from "./useAgentStreamSource"

const accepted = vi.fn<() => Promise<RunAcceptance>>()
const stream = {
  messages: [] as Array<BaseMessage>,
  toolCalls: [],
  isLoading: false,
  isThreadLoading: false,
  submit: vi.fn<AgentStream["submit"]>(),
}

const queue = {
  entries: [] as Array<{
    id: string
    runId?: string
    createdAt: Date
    values?: unknown
  }>,
  cancel: vi.fn<(id: string) => Promise<boolean>>(),
}
const listRuns =
  vi.fn<
    (
      threadId: string,
      options: { status?: string }
    ) => Promise<Array<{ run_id: string }>>
  >()

vi.mock("@/features/agents/lib/stream/useAgentThreadStream", () => ({
  useAgentThreadStream: () => ({
    stream,
    client: { runs: { list: listRuns } },
    connection: { status: "connected" },
    trackRunAcceptance: () => accepted,
  }),
}))
vi.mock("@langchain/react", () => ({
  useSubmissionQueue: () => queue,
}))
vi.mock("./useCancelRun", () => ({ useCancelRun: () => vi.fn() }))
const session = { data: { login: "alice", user_id: "u-alice" } }
vi.mock("@/lib/session", () => ({ useSession: () => session }))
vi.mock("@/features/agents/lib/runs/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/features/agents/lib/runs/api")>()),
  startRun: vi.fn(),
}))

beforeEach(() => {
  accepted.mockReset()
  stream.submit.mockReset()
  stream.messages = []
  stream.isLoading = false
  queue.entries = []
  queue.cancel.mockReset()
  listRuns.mockReset()
  vi.mocked(postRunStart).mockReset()
})
afterEach(cleanup)

it("drops after a stop only the queued runs the server no longer holds", async () => {
  queue.entries = ["mine", "theirs", "report"].map((id) => ({
    id,
    runId: id,
    createdAt: new Date(2_000),
  }))
  listRuns.mockImplementation(async (_, { status }) =>
    status === "pending" ? [{ run_id: "theirs" }] : []
  )
  const { result } = renderHook(() => useAgentStreamSource("thread-1"))

  await result.current.settleQueue()

  expect(queue.cancel.mock.calls).toEqual([["mine"], ["report"]])
})

it("forgets only the withdrawn entry, even beside one still waiting for its run", async () => {
  queue.entries = [
    { id: "steered", runId: "run-1", createdAt: new Date(2_000) },
    { id: "sending", createdAt: new Date(3_000) },
  ]
  queue.cancel.mockRejectedValue(new Error("run not found"))
  const { result } = renderHook(() => useAgentStreamSource("thread-1"))

  await result.current.forgetQueued("steered")

  expect(queue.cancel.mock.calls).toEqual([["steered"]])
  expect(listRuns).not.toHaveBeenCalled()
})

it("drops only the viewer's own queued runs after a stop when the runs can't be listed", async () => {
  const message = (id: string, sender?: string) => ({
    id,
    runId: id,
    createdAt: new Date(2_000),
    values: {
      messages: [
        {
          id: `${id}-message`,
          content: "Check the tests",
          ...(sender
            ? { additional_kwargs: { open_swe_provenance: { sender } } }
            : {}),
        },
      ],
    },
  })
  queue.entries = [message("mine"), message("theirs", "user:u-bob")]
  listRuns.mockRejectedValue(new Error("offline"))
  const { result } = renderHook(() => useAgentStreamSource("thread-1"))

  await result.current.settleQueue()

  expect(queue.cancel.mock.calls).toEqual([["mine"]])
})

it("shows a follow-up the live run took in the conversation only, not also as queued", () => {
  const queued = (id: string) => ({
    id,
    runId: id,
    createdAt: new Date(2_000),
    values: { messages: [{ id: `${id}-message`, content: "Also X" }] },
  })
  queue.entries = [queued("taken"), queued("waiting")]
  stream.messages = [
    new HumanMessage({ id: "ask", content: "Fix it" }),
    new HumanMessage({ id: "taken-message", content: "Also X" }),
  ]
  const { result } = renderHook(() => useAgentStreamSource("thread-1"))

  expect(result.current.queued.map((turn) => turn.turnId)).toEqual(["waiting"])
  expect(
    result.current.messages.filter((message) => message.id === "taken-message")
  ).toHaveLength(1)
})

const error = new Error("Run failed")
const refusal = new AgentsApiError(410, "This thread is read-only.")

it.each<[string, RunAcceptance, PromiseSettledResult<void>]>([
  ["rejected", { accepted: false }, { status: "rejected", reason: error }],
  ["accepted", { accepted: true }, { status: "fulfilled", value: undefined }],
  [
    "refused",
    { accepted: false, refusal },
    { status: "rejected", reason: refusal },
  ],
])(
  "settles a failed submission by whether run creation was %s",
  async (_, acceptance, settled) => {
    let respond!: (value: RunAcceptance) => void
    accepted.mockReturnValueOnce(
      new Promise<RunAcceptance>((resolve) => {
        respond = resolve
      })
    )
    stream.submit.mockImplementation(async (_impl, options) => {
      options?.onError?.(error)
    })
    const { result } = renderHook(() => useAgentStreamSource("thread-1"))
    const submission = result.current.startRun({
      message: { id: "message-1", text: "Continue" },
      configurable: {},
    })
    respond(acceptance)
    expect(await Promise.allSettled([submission])).toEqual([settled])
  }
)

it("steers a plain send made during a run through /commands", async () => {
  stream.isLoading = true
  const onAccepted = vi.fn()
  const { result } = renderHook(() => useAgentStreamSource("thread-1"))

  await result.current.startRun({
    message: { id: "message-1", text: "Use the other branch" },
    configurable: { agent_effort: "high" },
    onAccepted,
  })

  expect(vi.mocked(postRunStart).mock.calls).toEqual([
    [
      "thread-1",
      expect.objectContaining({
        method: "run.start",
        params: expect.objectContaining({
          input: {
            messages: [
              expect.objectContaining({
                id: "message-1",
                content: [{ type: "text", text: "Use the other branch" }],
              }),
            ],
          },
          config: {
            configurable: { agent_effort: "high", thread_id: "thread-1" },
          },
        }),
      }),
    ],
  ])
  expect(stream.submit).not.toHaveBeenCalled()
  expect(onAccepted).toHaveBeenCalledOnce()
})

it.each([
  { running: false, enqueue: false, strategy: undefined },
  { running: true, enqueue: true, strategy: "enqueue" },
])(
  "sends through useStream with strategy $strategy when a run going is $running and enqueue is $enqueue",
  async ({ running, enqueue, strategy }) => {
    stream.isLoading = running
    accepted.mockResolvedValue({ accepted: true })
    const { result } = renderHook(() => useAgentStreamSource("thread-1"))

    await result.current.startRun({
      message: { id: "message-1", text: "Use the other branch" },
      configurable: {},
      enqueue,
    })

    expect(postRunStart).not.toHaveBeenCalled()
    expect(stream.submit).toHaveBeenCalledOnce()
    expect(stream.submit.mock.calls[0]?.[1]?.multitaskStrategy).toBe(strategy)
  }
)

const turns = (count: number, thread = "a") =>
  Array.from({ length: count }, (_, turn) => [
    new HumanMessage({ id: `${thread}-ask-${turn}`, content: `Ask ${turn}` }),
    new AIMessage({
      id: `${thread}-answer-${turn}`,
      content: `Answer ${turn}`,
    }),
  ]).flat()

function renderWindow() {
  const hook = renderHook(() => useAgentStreamSource("thread-1"))
  const shown = () => {
    const source = hook.result.current
    const rows = source.messages.slice(source.shownFrom)
    return [rows[0]?.id, rows.at(-1)?.id, source.hasOlder]
  }
  return { ...hook, shown }
}

it("shows the newest 12 turns, grows as turns arrive, and reveals 40 older at a time", () => {
  stream.messages = turns(90)
  const { result, rerender, shown } = renderWindow()
  expect(shown()).toEqual(["a-ask-78", "a-answer-89", true])

  stream.messages = turns(91)
  rerender()
  expect(shown()).toEqual(["a-ask-78", "a-answer-90", true])

  act(() => result.current.loadOlder())
  expect(shown()).toEqual(["a-ask-38", "a-answer-90", true])
  act(() => result.current.loadOlder())
  expect(shown()).toEqual(["a-ask-0", "a-answer-90", false])
})

it("leaves threads of 12 turns or fewer without an older page", () => {
  stream.messages = turns(12)
  const { shown } = renderWindow()
  expect(shown()).toEqual(["a-ask-0", "a-answer-11", false])
})

const quietTurns = (count: number, thread = "q") =>
  Array.from({ length: count }, (_, turn) => [
    new HumanMessage({
      id: `${thread}-wake-${turn}`,
      content:
        '<input-message sender="system:monitor" kind="system">Check CI</input-message>',
    }),
    new AIMessage({
      id: `${thread}-check-${turn}`,
      content: "",
      tool_calls: [{ id: `${thread}-call-${turn}`, name: "execute", args: {} }],
    }),
    new ToolMessage({
      tool_call_id: `${thread}-call-${turn}`,
      content: "pending",
    }),
  ]).flat()

it("counts a stretch of a monitor's quiet runs as one row, so it never fills the window", () => {
  stream.messages = [...turns(20), ...quietTurns(30)]
  const { result, shown } = renderWindow()
  expect(shown()).toEqual(["a-ask-9", "q-check-29", true])

  act(() => result.current.loadOlder())
  expect(shown()).toEqual(["a-ask-0", "q-check-29", false])
})

it("counts a quiet run between replies as a row of its own", () => {
  stream.messages = Array.from({ length: 12 }, (_, turn) => [
    ...turns(1, `t${turn}`),
    ...quietTurns(1, `q${turn}`),
  ]).flat()
  const { shown } = renderWindow()
  expect(shown()).toEqual(["t6-ask-0", "q11-check-0", true])
})

it("shows every turn at once when asked, as find does", () => {
  stream.messages = turns(90)
  const { result, shown } = renderWindow()
  act(() => result.current.loadAllOlder?.())
  expect(shown()).toEqual(["a-ask-0", "a-answer-89", false])
})

it("reuses finalized earlier turns by reference while streaming tail tokens and resets on thread switch", () => {
  const initial = turns(30)
  stream.messages = initial
  const { result, rerender } = renderHook(
    ({ id }: { id: string }) => useAgentStreamSource(id),
    { initialProps: { id: "thread-1" } }
  )
  const firstMessages = result.current.messages
  expect(firstMessages).toHaveLength(60)

  stream.messages = [
    ...initial.slice(0, -1),
    new AIMessage({ id: "a-answer-29", content: "Answer 29 streamed" }),
  ]
  rerender({ id: "thread-1" })
  const streamedMessages = result.current.messages
  expect(streamedMessages).toHaveLength(60)
  for (let i = 0; i < 59; i++) {
    expect(streamedMessages[i]).toBe(firstMessages[i])
  }
  expect(streamedMessages[59]?.chunks).toEqual([
    expect.objectContaining({ kind: "text", text: "Answer 29 streamed" }),
  ])

  stream.messages = turns(2, "b")
  rerender({ id: "thread-2" })
  expect(result.current.messages.map((message) => message.id)).toEqual([
    "b-ask-0",
    "b-answer-0",
    "b-ask-1",
    "b-answer-1",
  ])
})
