/** @vitest-environment jsdom */

import { createElement, type ReactNode } from "react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { cleanup, renderHook, waitFor } from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"

import { dashboardApiUrl } from "@/lib/dashboard-fetch"
import { DELIVERY_STATUS, type Message } from "@/features/agents/lib/types"
import { INPUT_STATUS } from "@/features/agents/lib/runtimeTranscript/useTranscript"
import {
  ensureThreadLoad,
  resetThreadLoadTracking,
  threadTranscriptPainted,
} from "@/lib/perf/threadLoad"
import { clearPerfSpans, getPerfSpans } from "@/lib/perf/trace"
import { useRuntimeTranscriptSource } from "./useRuntimeTranscriptSource"

const THREAD_ID = "0a0a1da6-3079-464a-a711-b6854644f93c"
const ME = "01a0d7f1-a51a-7322-9449-dbc1f8d1d90a"

/** A sender's `<input-message>`, as Robin wraps what a person sends. */
function envelope(
  sender: string,
  text: string,
  status: string = INPUT_STATUS.delivered
) {
  return {
    type: "message",
    role: "user",
    status,
    content: [
      {
        type: "text",
        text: `<input-message sender="${sender}" surface="web" kind="human">\n${text}\n</input-message>`,
      },
    ],
  }
}

function assistant(id: string, text: string) {
  return {
    type: "message",
    id,
    role: "assistant",
    status: "completed",
    content: [{ type: "text", text }],
    name: "open-swe",
    end_reason: "other",
  }
}

/*
 * A thread on Robin's local MDA (langgraph-api 0.20.0rc1), as
 * `/threads/{id}/transcript?limit=20&format=items` answered it: a run that
 * calls a tool, then a follow-up queued while it ran. The dynamic context is
 * cut short.
 */
const FIRST_RUN = "01a218da-2a15-7ae2-9cf1-aec56d67cf8b"
const FOLLOW_UP_RUN = "01a218da-5c79-77c0-a830-d056ec457081"

const firstInput = {
  id: "f0e657ae-eccd-41e4-adfc-7068823726a6",
  ...envelope(
    `user:${ME}`,
    "run sleep 20 &amp;&amp; echo hi in your sandbox, then reply with the output"
  ),
}
const personContext = {
  type: "message",
  id: "c46563a6-7dd1-4c65-9bbe-f944ae5473e1",
  role: "user",
  status: "completed",
  content: [
    {
      type: "text",
      text: `<dynamic-context kind="person" id="user:${ME}">\ndisplay_name: Richard Scarrott\ngithub_login: richardscarrott\n</dynamic-context>`,
    },
  ],
}
const intro = assistant(
  "resp_0c6f2b791dc1b189016b086901fd4c87d18bd37112c9abf832",
  "I’ll run the command in the sandbox and return its output.\n"
)
const execute = {
  type: "tool_call",
  id: "call_e77c2b01f54c45f1951d79495809451e",
  name: "execute",
  args: { command: "sleep 20 && echo hi", timeout: 30 },
  status: "completed",
  output: [
    { type: "text", text: "hi\n\n[Command succeeded with exit code 0]" },
  ],
}
const reply = assistant(
  "resp_0c6f2b791dc1b189016b086919f04087d18fc2daecef6746f8",
  "```text\nhi\n```"
)

/** Once both runs have finished. Newest turn first, as the page sends them. */
const settledPage = {
  next_cursor: null,
  position: "p1_settled",
  turns: [
    {
      id: FOLLOW_UP_RUN,
      status: "completed",
      run_ids: [FOLLOW_UP_RUN],
      inputs: [
        {
          id: "5700d34f-3693-4afc-8500-1e3ef241150c",
          ...envelope(`user:${ME}`, "then say QUEUED"),
        },
      ],
      items: [
        assistant(
          "resp_0c6f2b791dc1b189016b08691c38c087d183e7f4acd312fe8a",
          "QUEUED"
        ),
      ],
    },
    {
      id: FIRST_RUN,
      status: "completed",
      run_ids: [FIRST_RUN],
      inputs: [firstInput],
      items: [personContext, intro, execute, reply],
    },
  ],
}

/** A follow-up queued behind the running turn, which has no items yet. */
function queuedTurn(id: string, sender: string, text: string) {
  return {
    id,
    status: "queued",
    run_ids: [id],
    inputs: [
      { id: `${id}:input`, ...envelope(sender, text, INPUT_STATUS.queued) },
    ],
    items: [],
  }
}

/**
 * The same thread while its first run was calling the tool, with the follow-up
 * queued behind it. Two more follow-ups are added: one a teammate queued, and
 * one sent under the viewer's GitHub login rather than their Robin id.
 */
const runningPage = {
  next_cursor: null,
  position: "p1_running",
  turns: [
    queuedTurn(
      "01a218db-0000-7000-8000-00000000beef",
      "user:01a0d7f1-0000-7000-8000-00000000beef",
      "a teammate's follow-up"
    ),
    queuedTurn(
      "01a218db-0000-7000-8000-000000000a11",
      "github:RichardScarrott",
      "sent from GitHub"
    ),
    queuedTurn(FOLLOW_UP_RUN, `user:${ME}`, "then say QUEUED"),
    {
      id: FIRST_RUN,
      status: "running",
      run_ids: [FIRST_RUN],
      inputs: [firstInput],
      items: [
        personContext,
        intro,
        { ...execute, status: "running", output: null },
      ],
    },
  ],
}

const PNG = { type: "image", base64: "iVBORw0KGgo=", mime_type: "image/png" }
const PDF = {
  type: "file",
  base64: "JVBERi0=",
  mime_type: "application/pdf",
  filename: "spec.pdf",
}
/** An image whose bytes MDA moved into the thread's sandbox, as the transcript shows it. */
const DIGEST = "a".repeat(64)
const OFFLOADED = {
  type: "image",
  mime_type: "image/png",
  extras: { deepagents_blob: DIGEST },
}

/**
 * The thread's `transcript` stream: each connection first gets `events`, then
 * whatever a test `send`s to the latest connection.
 */
function transcriptStream(
  events: ReadonlyArray<{ event: string; data: object }> = []
) {
  const encoder = new TextEncoder()
  let controller!: ReadableStreamDefaultController<Uint8Array>
  return {
    response: () =>
      new Response(
        new ReadableStream<Uint8Array>({
          start(c) {
            controller = c
            events.forEach(({ event, data }, index) =>
              c.enqueue(
                encoder.encode(
                  `id: e${index}\nevent: ${event}\ndata: ${JSON.stringify(data)}\n\n`
                )
              )
            )
          },
        }),
        { headers: { "content-type": "text/event-stream" } }
      ),
    send(event: string, data: object) {
      controller.enqueue(
        encoder.encode(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`)
      )
    },
  }
}

/**
 * Answers the runtime's transcript page and `run.start`, and holds its stream
 * open (on `stream`, when given); anything else, an unrewritten
 * `/threads/{id}/transcript` included, is a 404.
 */
function stubRuntime(
  page: object | null | (() => object),
  stream?: ReturnType<typeof transcriptStream>
) {
  const runtime = vi.fn((input: RequestInfo | URL, _init?: RequestInit) => {
    const url = new URL(
      input instanceof Request ? input.url : String(input),
      window.location.origin
    )
    if (url.pathname.endsWith(`/threads/${THREAD_ID}/stream`))
      return stream
        ? Promise.resolve(stream.response())
        : new Promise<Response>(() => {})
    if (url.pathname.endsWith(`/threads/${THREAD_ID}/commands`))
      return Promise.resolve(
        new Response(
          JSON.stringify({ type: "success", id: 1, result: { run_id: "r" } }),
          { headers: { "content-type": "application/json" } }
        )
      )
    if (
      page !== null &&
      url.pathname.endsWith(`/threads/${THREAD_ID}/runtime/transcript`)
    )
      return Promise.resolve(
        new Response(
          JSON.stringify(typeof page === "function" ? page() : page),
          {
            headers: { "content-type": "application/json" },
          }
        )
      )
    return Promise.resolve(new Response("Not found", { status: 404 }))
  })
  vi.stubGlobal("fetch", runtime)
  return runtime
}

function mount() {
  const queryClient = new QueryClient()
  queryClient.setQueryData(["session"], {
    login: "richardscarrott",
    github_login: "richardscarrott",
    user_id: ME,
  })
  return renderHook(
    ({ threadId }: { threadId: string }) =>
      useRuntimeTranscriptSource(threadId),
    {
      initialProps: { threadId: THREAD_ID },
      wrapper: ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children),
    }
  )
}

/** A row as a reader sees it: who wrote it, and its text and tool cards in order. */
function read(message: Message) {
  return {
    author: message.author,
    parts: message.chunks.map((chunk) =>
      chunk.kind === "text"
        ? chunk.text.trim()
        : chunk.kind === "tool-execution"
          ? `tool ${chunk.toolName}`
          : chunk.kind
    ),
  }
}

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  resetThreadLoadTracking()
  clearPerfSpans()
})

it("shows a thread's runtime transcript as the conversation, oldest first", async () => {
  stubRuntime(settledPage)

  const { result } = mount()
  await waitFor(() => expect(result.current.isHydrating).toBe(false))

  expect(result.current.error).toBeUndefined()
  expect(result.current.messages.map(read)).toEqual([
    {
      author: "user",
      parts: [
        "run sleep 20 && echo hi in your sandbox, then reply with the output",
      ],
    },
    {
      author: "agent",
      parts: [
        "I’ll run the command in the sandbox and return its output.",
        "tool execute",
        "```text\nhi\n```",
      ],
    },
    { author: "user", parts: ["then say QUEUED"] },
    { author: "agent", parts: ["QUEUED"] },
  ])
  await expect(result.current.hydration).resolves.toBeUndefined()
})

it("lists the follow-ups queued behind a running turn, and gives only the viewer's own their login", async () => {
  stubRuntime(runningPage)

  const { result } = mount()
  await waitFor(() => expect(result.current.isHydrating).toBe(false))

  expect(result.current.isRunning).toBe(true)
  expect(result.current.messages.map(read)).toEqual([
    {
      author: "user",
      parts: [
        "run sleep 20 && echo hi in your sandbox, then reply with the output",
      ],
    },
    {
      author: "agent",
      parts: [
        "I’ll run the command in the sandbox and return its output.",
        "tool execute",
      ],
    },
  ])
  expect(
    result.current.queued.map((entry) => ({
      runId: entry.runId,
      text: read(entry.message).parts.join(""),
      senderLogin: entry.senderLogin,
    }))
  ).toEqual([
    {
      runId: FOLLOW_UP_RUN,
      text: "then say QUEUED",
      senderLogin: "richardscarrott",
    },
    {
      runId: "01a218db-0000-7000-8000-000000000a11",
      text: "sent from GitHub",
      senderLogin: "richardscarrott",
    },
    {
      runId: "01a218db-0000-7000-8000-00000000beef",
      text: "a teammate's follow-up",
      senderLogin: null,
    },
  ])
})

it("times the thread's first read and the rows built from it on its load span", async () => {
  stubRuntime(settledPage)
  ensureThreadLoad(THREAD_ID)

  const { result } = mount()
  await waitFor(() => expect(result.current.isHydrating).toBe(false))
  threadTranscriptPainted(THREAD_ID, {
    messages: result.current.messages.length,
    chunks: 0,
    hasOlder: false,
    threadSource: "use_transcript",
    fromSource: true,
    hydration: result.current.hydration,
  })
  await result.current.hydration

  const load = getPerfSpans().find((span) => span.name === "thread_load")
  expect(load).toMatchObject({
    status: "ended",
    attributes: {
      thread_source: "use_transcript",
      state_status: 200,
      state_ttfb_ms: expect.any(Number),
      build_ms: expect.any(Number),
      // The rows came from the read, not a cache.
      thread_cache_hit: false,
    },
  })
})

it("shows how its run ended on a follow-up the agent never read", async () => {
  const FAILED_RUN = "01a218db-0000-7000-8000-0000000fa11d"
  stubRuntime({
    ...settledPage,
    turns: [
      {
        id: FAILED_RUN,
        status: "error",
        run_ids: [FAILED_RUN],
        inputs: [
          {
            id: `${FAILED_RUN}:input`,
            ...envelope(
              `user:${ME}`,
              "then say FAILED",
              INPUT_STATUS.undelivered
            ),
          },
        ],
        items: [],
      },
      {
        id: FOLLOW_UP_RUN,
        status: "cancelled",
        run_ids: [FOLLOW_UP_RUN],
        inputs: [
          {
            id: "5700d34f-3693-4afc-8500-1e3ef241150c",
            ...envelope(
              `user:${ME}`,
              "then say QUEUED",
              INPUT_STATUS.undelivered
            ),
          },
        ],
        items: [],
      },
      settledPage.turns[1],
    ],
  })

  const { result } = mount()
  await waitFor(() => expect(result.current.isHydrating).toBe(false))

  expect(
    result.current.messages.map((message) => ({
      ...read(message),
      deliveryStatus: message.deliveryStatus,
      deliveryTurnId: message.deliveryTurnId,
    }))
  ).toEqual([
    {
      author: "user",
      parts: [
        "run sleep 20 && echo hi in your sandbox, then reply with the output",
      ],
      deliveryStatus: undefined,
      deliveryTurnId: undefined,
    },
    {
      author: "agent",
      parts: [
        "I’ll run the command in the sandbox and return its output.",
        "tool execute",
        "```text\nhi\n```",
      ],
      deliveryStatus: undefined,
      deliveryTurnId: undefined,
    },
    {
      author: "user",
      parts: ["then say QUEUED"],
      deliveryStatus: DELIVERY_STATUS.cancelled,
      deliveryTurnId: undefined,
    },
    {
      author: "user",
      parts: ["then say FAILED"],
      deliveryStatus: DELIVERY_STATUS.failed,
      deliveryTurnId: FAILED_RUN,
    },
  ])
  expect(result.current.queued).toEqual([])
})

it("queues by turn status on a runtime that sends no input status", async () => {
  stubRuntime({
    ...runningPage,
    turns: runningPage.turns.map((turn) => ({
      ...turn,
      inputs: turn.inputs.map((input) => ({ ...input, status: "completed" })),
    })),
  })

  const { result } = mount()
  await waitFor(() => expect(result.current.isHydrating).toBe(false))

  expect(result.current.messages.map(read)).toEqual([
    {
      author: "user",
      parts: [
        "run sleep 20 && echo hi in your sandbox, then reply with the output",
      ],
    },
    {
      author: "agent",
      parts: [
        "I’ll run the command in the sandbox and return its output.",
        "tool execute",
      ],
    },
  ])
  expect(
    result.current.queued.map((entry) => read(entry.message).parts.join(""))
  ).toEqual(["then say QUEUED", "sent from GitHub", "a teammate's follow-up"])
})

it("keeps a turn in the conversation, not the queue, while its answer to an interrupt waits to run", async () => {
  stubRuntime({
    ...settledPage,
    turns: [
      {
        id: FIRST_RUN,
        status: "queued",
        run_ids: [FIRST_RUN, "01a218db-0000-7000-8000-0000000a5e3e"],
        inputs: [firstInput],
        items: [
          intro,
          { ...execute, status: "awaiting_approval", output: null },
        ],
      },
    ],
  })

  const { result } = mount()
  await waitFor(() => expect(result.current.isHydrating).toBe(false))

  expect(result.current.messages.map(read)).toEqual([
    {
      author: "user",
      parts: [
        "run sleep 20 && echo hi in your sandbox, then reply with the output",
      ],
    },
    {
      author: "agent",
      parts: [
        "I’ll run the command in the sandbox and return its output.",
        "tool execute",
      ],
    },
  ])
  expect(result.current.queued).toEqual([])
})

it("fails the load, rather than waiting, when the runtime doesn't have the thread", async () => {
  stubRuntime(null)

  const { result } = mount()
  await waitFor(() => expect(result.current.isHydrating).toBe(false))

  expect(result.current.error).toMatchObject({ status: 404 })
  expect(result.current.messages).toEqual([])
  await expect(result.current.hydration).rejects.toMatchObject({ status: 404 })
})

it("times a sent message's run, from send to its turn's end, as an agent_run span", async () => {
  const stream = transcriptStream()
  stubRuntime(settledPage, stream)
  const { result } = mount()
  await waitFor(() => expect(result.current.isHydrating).toBe(false))

  const SENT = "8e1c7c55-0d0e-4d4e-9a39-6f1b3e0c2a11"
  const RUN = "01a218dc-0000-7000-8000-0000000000aa"
  const turn = (status: string) => ({
    turn: {
      id: RUN,
      status,
      run_ids: [RUN],
      inputs: [{ id: SENT, ...envelope(`user:${ME}`, "say hi") }],
    },
  })
  const message = (status: string, text: string) => ({
    turn_id: RUN,
    item: { ...assistant("msg-hi", text), status },
  })
  await result.current.startRun({
    message: { id: SENT, text: "say hi" },
    configurable: {},
  })
  stream.send("turn", turn("running"))
  stream.send("item", message("in_progress", ""))
  stream.send("delta", {
    turn_id: RUN,
    item_id: "msg-hi",
    part: "text",
    index: 0,
    offset: 0,
    text: "Hi",
  })
  stream.send("delta", {
    turn_id: RUN,
    item_id: "msg-hi",
    part: "text",
    index: 0,
    offset: 2,
    text: " there",
  })
  stream.send("item", message("completed", "Hi there"))
  stream.send("turn", turn("completed"))

  await waitFor(() =>
    expect(
      getPerfSpans().find((span) => span.name === "agent_run")?.status
    ).toBe("ended")
  )
  const run = getPerfSpans().find((span) => span.name === "agent_run")
  expect(run?.steps.map((step) => step.name)).toEqual([
    "accepted",
    "first_event",
    "generation_start",
    "first_text",
  ])
  expect(run?.attributes).toMatchObject({
    joined: false,
    thread_source: "use_transcript",
    command_ttfb_ms: expect.any(Number),
    reason: "success",
    events: 6,
    text_deltas: 2,
    resets: 0,
  })
})

it("ends a run's span when the run ends during a reset, as the reread shows it", async () => {
  const stream = transcriptStream()
  const SENT = "2b6f0a8e-6c55-4a43-b4a8-0d7f8f6a9c01"
  const RUN = "01a218dc-0000-7000-8000-0000000000bb"
  const sentTurn = (status: string) => ({
    id: RUN,
    status,
    run_ids: [RUN],
    inputs: [{ id: SENT, ...envelope(`user:${ME}`, "say hi") }],
  })
  let page: object = settledPage
  stubRuntime(() => page, stream)
  const { result } = mount()
  await waitFor(() => expect(result.current.isHydrating).toBe(false))

  await result.current.startRun({
    message: { id: SENT, text: "say hi" },
    configurable: {},
  })
  stream.send("turn", { turn: sentTurn("running") })
  await waitFor(() => expect(result.current.isRunning).toBe(true))
  // The run ends while the stream can't follow it: only the reread says so.
  page = {
    ...settledPage,
    position: "p2",
    turns: [
      { ...sentTurn("completed"), items: [assistant("msg-hi", "Hi")] },
      ...settledPage.turns,
    ],
  }
  stream.send("reset", { reason: "backlog" })

  await waitFor(() =>
    expect(
      getPerfSpans().find((span) => span.name === "agent_run")?.status
    ).toBe("ended")
  )
  expect(
    getPerfSpans().find((span) => span.name === "agent_run")?.attributes
  ).toMatchObject({ joined: false, reason: "success", resets: 1 })
})

/** A run's turn on the stream, as `/offload` or a sent message starts one. */
function streamedTurn(id: string, status: string) {
  return {
    turn: {
      id,
      status,
      run_ids: [id],
      inputs: [{ id: `${id}:input`, ...envelope(`user:${ME}`, "/offload") }],
    },
  }
}

it("shows /offload as offloading from its start until it says it ended", async () => {
  const stream = transcriptStream()
  stubRuntime(settledPage, stream)
  const { result } = mount()
  await waitFor(() => expect(result.current.isHydrating).toBe(false))
  const RUN = "01a218dc-0000-7000-8000-0000000000cc"
  const offload = (status: string) => ({
    turn_id: RUN,
    data: { type: "conversation_offloading", status, trigger: "manual" },
  })

  stream.send("turn", streamedTurn(RUN, "running"))
  await waitFor(() => expect(result.current.isRunning).toBe(true))
  expect(result.current.isOffloading).toBe(false)

  stream.send("custom", offload("started"))
  await waitFor(() => expect(result.current.isOffloading).toBe(true))

  stream.send("custom", offload("completed"))
  await waitFor(() => expect(result.current.isOffloading).toBe(false))
  expect(result.current.isRunning).toBe(true)
})

it("stops showing an offload when its run is stopped, and doesn't bring it back on the next run", async () => {
  const stream = transcriptStream()
  stubRuntime(settledPage, stream)
  const { result } = mount()
  await waitFor(() => expect(result.current.isHydrating).toBe(false))
  const OFFLOAD = "01a218dc-0000-7000-8000-0000000000dd"
  const NEXT = "01a218dc-0000-7000-8000-0000000000de"

  stream.send("turn", streamedTurn(OFFLOAD, "running"))
  stream.send("custom", {
    turn_id: OFFLOAD,
    data: { type: "conversation_offloading", status: "started" },
  })
  await waitFor(() => expect(result.current.isOffloading).toBe(true))

  // Stopping the run cancels the offload before it can say it ended.
  stream.send("turn", streamedTurn(OFFLOAD, "cancelled"))
  await waitFor(() => expect(result.current.isRunning).toBe(false))
  expect(result.current.isOffloading).toBe(false)

  stream.send("turn", streamedTurn(NEXT, "running"))
  await waitFor(() => expect(result.current.isRunning).toBe(true))
  expect(result.current.isOffloading).toBe(false)
})

it("names the model Auto routed to, for this thread only", async () => {
  const stream = transcriptStream()
  stubRuntime(settledPage, stream)
  const { result, rerender } = mount()
  await waitFor(() => expect(result.current.isHydrating).toBe(false))
  expect(result.current.routed).toBeNull()
  const RUN = "01a218dc-0000-7000-8000-0000000000ee"

  stream.send("turn", streamedTurn(RUN, "running"))
  stream.send("custom", { turn_id: RUN, data: { type: "something_else" } })
  stream.send("custom", {
    turn_id: RUN,
    data: { type: "model_routed", route: "fast", model_id: "claude-haiku" },
  })
  await waitFor(() =>
    expect(result.current.routed).toEqual({
      route: "fast",
      modelId: "claude-haiku",
    })
  )

  rerender({ threadId: "6b0e3a54-8f1e-4c1a-9d1e-2f0c5a7b9e10" })
  expect(result.current.routed).toBeNull()
})

it("shows an input's attachments, and keeps a queued follow-up's for the composer", async () => {
  const withImage = (input: { content: Array<object> }) => ({
    ...input,
    content: [...input.content, PNG, PDF, OFFLOADED],
  })
  // The viewer's follow-up and the running turn, without the other two.
  stubRuntime({
    ...runningPage,
    turns: runningPage.turns
      .slice(2)
      .map((turn) => ({ ...turn, inputs: turn.inputs.map(withImage) })),
  })

  const { result } = mount()
  await waitFor(() => expect(result.current.isHydrating).toBe(false))

  expect(result.current.messages.map(read)[0]).toEqual({
    author: "user",
    parts: [
      "image",
      "image",
      "image",
      "run sleep 20 && echo hi in your sandbox, then reply with the output",
    ],
  })
  expect(
    result.current.queued.map((entry) =>
      entry.message.chunks.filter((chunk) => chunk.kind === "image")
    )
  ).toEqual([
    [
      { kind: "image", base64: PNG.base64, mimeType: PNG.mime_type },
      {
        kind: "image",
        base64: PDF.base64,
        mimeType: PDF.mime_type,
        fileName: PDF.filename,
      },
      {
        kind: "image",
        url: dashboardApiUrl(`/threads/${THREAD_ID}/blobs/${DIGEST}`),
        credentials: "session",
        mimeType: OFFLOADED.mime_type,
      },
    ],
  ])
})

it("gives the viewer their own image-only follow-up", async () => {
  const [, , queued, running] = runningPage.turns
  const imageOnly = {
    ...queued!,
    inputs: queued!.inputs.map((input) => {
      const { content } = envelope(`user:${ME}`, "", INPUT_STATUS.queued)
      return { ...input, content: [PNG, ...content] }
    }),
  }
  stubRuntime({ ...runningPage, turns: [imageOnly, running!] })

  const { result } = mount()
  await waitFor(() => expect(result.current.isHydrating).toBe(false))

  expect(
    result.current.queued.map((entry) => ({
      parts: read(entry.message).parts,
      senderLogin: entry.senderLogin,
    }))
  ).toEqual([{ parts: ["image"], senderLogin: "richardscarrott" }])
})

it("shows an image a streamed message brings", async () => {
  stubRuntime(
    runningPage,
    transcriptStream([
      {
        event: "item",
        data: {
          turn_id: FIRST_RUN,
          item: {
            type: "message",
            id: "steer-1",
            role: "user",
            status: "completed",
            content: [{ type: "text", text: "like this" }, PNG],
          },
        },
      },
    ])
  )

  const { result } = mount()

  await waitFor(() =>
    expect(result.current.messages.map(read).at(-1)).toEqual({
      author: "user",
      parts: ["image", "like this"],
    })
  )
})
