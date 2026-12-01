// @vitest-environment jsdom
import { cleanup, render, screen, act } from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"
import { useState } from "react"

import {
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
vi.mock("./useRuntimeTranscriptSource", () => ({
  useRuntimeTranscriptSource: () => ({ kind: "use_transcript" }),
}))

function Conversation() {
  return <div>{useThreadSource().kind}</div>
}

function mountedSource(): string {
  render(
    <ThreadSourceProvider threadId="thread">
      <Conversation />
    </ThreadSourceProvider>
  )
  const kind = screen.getByText(/^(stream|use_transcript)$/).textContent!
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

it.each<{ stored: Record<string, string>; mounted: string }>([
  { stored: {}, mounted: "stream" },
  { stored: { [THREAD_SOURCE_STORAGE_KEY]: "stream" }, mounted: "stream" },
  {
    stored: { [THREAD_SOURCE_STORAGE_KEY]: "use_transcript" },
    mounted: "use_transcript",
  },
  // The retired Robin transcript, and any other unknown value, open on useStream.
  { stored: { [THREAD_SOURCE_STORAGE_KEY]: "transcript" }, mounted: "stream" },
  {
    stored: { [THREAD_SOURCE_STORAGE_KEY]: "runtime_transcript" },
    mounted: "stream",
  },
])("with $stored stored, mounts $mounted", ({ stored, mounted }) => {
  for (const [key, value] of Object.entries(stored))
    window.localStorage.setItem(key, value)

  expect(mountedSource()).toBe(mounted)
  expect(window.localStorage.getItem(THREAD_SOURCE_STORAGE_KEY)).toBe(
    THREAD_SOURCE_STORAGE_KEY in stored ? mounted : null
  )
})

it("switches between sources and back without changing its UI", () => {
  render(
    <ThreadSourceProvider threadId="thread">
      <Conversation />
    </ThreadSourceProvider>
  )
  expect(screen.getByText("stream")).toBeTruthy()
  act(() => setThreadSourcePreference("use_transcript"))
  expect(screen.getByText("use_transcript")).toBeTruthy()
  act(() => setThreadSourcePreference("stream"))
  expect(screen.getByText("stream")).toBeTruthy()
})

it("follows a change made in another tab", () => {
  render(
    <ThreadSourceProvider threadId="thread">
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
