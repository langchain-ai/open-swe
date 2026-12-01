// @vitest-environment jsdom
import { TooltipProvider } from "@langchain/macaw-components/Tooltip"
import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { afterEach, expect, it } from "vitest"

import { THREAD_SOURCE_STORAGE_KEY } from "@/lib/threadSourcePreference"
import { ThreadSourcePreference } from "./ThreadSourcePreference"

afterEach(() => {
  cleanup()
  window.localStorage.clear()
})

function threadSource() {
  render(<ThreadSourcePreference />, { wrapper: TooltipProvider })
  return screen.getByRole("combobox", { name: "Thread source" })
}

it("shows useStream when nothing is stored", () => {
  expect(threadSource().textContent).toContain("useStream (default)")
})

it("shows useStream to someone who had Robin transcript selected", () => {
  window.localStorage.setItem(THREAD_SOURCE_STORAGE_KEY, "transcript")
  expect(threadSource().textContent).toContain("useStream (default)")
  expect(window.localStorage.getItem(THREAD_SOURCE_STORAGE_KEY)).toBe("stream")
})

it.each([
  ["useTranscript (experimental)", "use_transcript", "stream"],
  ["useStream (default)", "stream", "use_transcript"],
])("stores %s", async (label, kind, previous) => {
  window.localStorage.setItem(THREAD_SOURCE_STORAGE_KEY, previous)
  const select = threadSource()

  fireEvent.click(select)
  const option = await screen.findByRole("option", { name: label })
  fireEvent.pointerDown(option)
  fireEvent.click(option)

  expect(window.localStorage.getItem(THREAD_SOURCE_STORAGE_KEY)).toBe(kind)
  expect(select.textContent).toContain(label)
})
