// @vitest-environment jsdom
import { cleanup, render, screen, act } from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"
import { useState } from "react"

import {
  LEGACY_USE_STREAM_STORAGE_KEY,
  THREAD_SOURCE_STORAGE_KEY,
  setThreadSourcePreference,
} from "@/lib/threadSourcePreference"
import {
  ThreadSourceProvider,
  useThreadSource,
  useRefreshThreadSource,
} from "./ThreadSourceProvider"

const hydrate = vi.hoisted(() => vi.fn(() => Promise.resolve()))

vi.mock("./useAgentStreamSource", () => ({
  useAgentStreamSource: () => ({ kind: "stream", stream: { hydrate } }),
}))
vi.mock("./useTranscriptSource", () => ({
  useTranscriptSource: () => ({ kind: "transcript" }),
}))
vi.mock("./useRuntimeTranscriptSource", () => ({
  useRuntimeTranscriptSource: () => ({ kind: "use_transcript" }),
}))

function Conversation() {
  return <div>{useThreadSource().kind}</div>
}

function mountedSource(transcript: "v2" | undefined): string {
  render(
    <ThreadSourceProvider threadId="thread" transcript={transcript}>
      <Conversation />
    </ThreadSourceProvider>
  )
  const kind = screen.getByText(
    /^(transcript|stream|use_transcript)$/
  ).textContent!
  cleanup()
  return kind
}

afterEach(() => {
  cleanup()
  window.localStorage.clear()
  hydrate.mockClear()
})

it("reads a stream source's thread again in place when refreshed", () => {
  function Review() {
    const [submitted, setSubmitted] = useState(false)
    const refresh = useRefreshThreadSource()
    return (
      <button
        disabled={submitted}
        onClick={() => {
          setSubmitted(true)
          refresh?.()
        }}
      >
        {submitted ? "Submitted" : "Submit to Robin"}
      </button>
    )
  }
  render(
    <ThreadSourceProvider threadId="thread">
      <Review />
    </ThreadSourceProvider>
  )
  act(() => screen.getByRole("button", { name: "Submit to Robin" }).click())
  expect(
    (screen.getByRole("button", { name: "Submitted" }) as HTMLButtonElement)
      .disabled
  ).toBe(true)
  expect(hydrate).toHaveBeenCalledOnce()
})

it.each<{
  stored: Record<string, string>
  recorded: string
  unrecorded: string
}>([
  { stored: {}, recorded: "stream", unrecorded: "stream" },
  {
    stored: { [THREAD_SOURCE_STORAGE_KEY]: "transcript" },
    recorded: "transcript",
    unrecorded: "stream",
  },
  {
    stored: { [THREAD_SOURCE_STORAGE_KEY]: "stream" },
    recorded: "stream",
    unrecorded: "stream",
  },
  {
    stored: { [THREAD_SOURCE_STORAGE_KEY]: "use_transcript" },
    recorded: "use_transcript",
    unrecorded: "use_transcript",
  },
  {
    stored: { [THREAD_SOURCE_STORAGE_KEY]: "runtime_transcript" },
    recorded: "stream",
    unrecorded: "stream",
  },
  {
    stored: { [LEGACY_USE_STREAM_STORAGE_KEY]: "true" },
    recorded: "stream",
    unrecorded: "stream",
  },
  {
    stored: { [LEGACY_USE_STREAM_STORAGE_KEY]: "false" },
    recorded: "transcript",
    unrecorded: "stream",
  },
  {
    stored: {
      [THREAD_SOURCE_STORAGE_KEY]: "transcript",
      [LEGACY_USE_STREAM_STORAGE_KEY]: "true",
    },
    recorded: "transcript",
    unrecorded: "stream",
  },
])(
  "with $stored stored, mounts $recorded for a recorded thread and $unrecorded for an older one",
  ({ stored, recorded, unrecorded }) => {
    for (const [key, value] of Object.entries(stored))
      window.localStorage.setItem(key, value)

    expect(mountedSource("v2")).toBe(recorded)
    expect(mountedSource(undefined)).toBe(unrecorded)
  }
)

it("switches a recorded thread between every source and back without changing its UI", () => {
  const view = (transcript: "v2" | undefined) => (
    <ThreadSourceProvider threadId="thread" transcript={transcript}>
      <Conversation />
    </ThreadSourceProvider>
  )
  const rendered = render(view("v2"))
  expect(screen.getByText("stream")).toBeTruthy()
  act(() => setThreadSourcePreference("transcript"))
  expect(screen.getByText("transcript")).toBeTruthy()
  act(() => setThreadSourcePreference("stream"))
  expect(screen.getByText("stream")).toBeTruthy()
  act(() => setThreadSourcePreference("use_transcript"))
  expect(screen.getByText("use_transcript")).toBeTruthy()
  act(() => setThreadSourcePreference("transcript"))
  expect(screen.getByText("transcript")).toBeTruthy()
  rendered.rerender(view(undefined))
  expect(screen.getByText("stream")).toBeTruthy()
})

it("follows a change made in another tab", () => {
  render(
    <ThreadSourceProvider threadId="thread" transcript="v2">
      <Conversation />
    </ThreadSourceProvider>
  )
  act(() => {
    window.localStorage.setItem(THREAD_SOURCE_STORAGE_KEY, "use_transcript")
    window.dispatchEvent(
      new StorageEvent("storage", { key: THREAD_SOURCE_STORAGE_KEY })
    )
  })
  expect(screen.getByText("use_transcript")).toBeTruthy()
})
