// @vitest-environment jsdom
import { TooltipProvider } from "@langchain/macaw-components/Tooltip"
import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { afterEach, expect, it } from "vitest"

import {
  LEGACY_USE_STREAM_STORAGE_KEY,
  THREAD_SOURCE_STORAGE_KEY,
} from "@/lib/threadSourcePreference"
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

it("shows Robin transcript to someone who had the SDK useStream switch off", () => {
  window.localStorage.setItem(LEGACY_USE_STREAM_STORAGE_KEY, "false")
  expect(threadSource().textContent).toContain("Robin transcript")
})

it.each([
  ["useTranscript (experimental)", "use_transcript"],
  ["useStream (default)", "stream"],
  ["Robin transcript", "transcript"],
])(
  "stores %s under the new key and leaves the old one alone",
  async (label, kind) => {
    window.localStorage.setItem(LEGACY_USE_STREAM_STORAGE_KEY, "false")
    const select = threadSource()

    fireEvent.click(select)
    const option = await screen.findByRole("option", { name: label })
    fireEvent.pointerDown(option)
    fireEvent.click(option)

    expect(window.localStorage.getItem(THREAD_SOURCE_STORAGE_KEY)).toBe(kind)
    expect(window.localStorage.getItem(LEGACY_USE_STREAM_STORAGE_KEY)).toBe(
      "false"
    )
    expect(select.textContent).toContain(label)
  }
)
