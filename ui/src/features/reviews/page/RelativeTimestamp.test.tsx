/** @vitest-environment jsdom */

import { act, cleanup, render, screen } from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"

import { RelativeTimestamp } from "./RelativeTimestamp"

afterEach(() => {
  cleanup()
  vi.useRealTimers()
})

it("updates as time passes, retains the full timestamp, and cleans up on replacement and unmount", () => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date("2026-10-20T12:03:00Z"))
  const value = "2026-10-20T12:00:00Z"
  const { rerender, unmount } = render(<RelativeTimestamp value={value} />)
  const time = screen.getByText("3 minutes ago")
  const title = time.title
  expect(title).toBe(
    new Date(value).toLocaleString(undefined, {
      dateStyle: "full",
      timeStyle: "long",
    })
  )
  expect(time.getAttribute("datetime")).toBe(value)

  act(() => vi.advanceTimersByTime(60_000))
  expect(screen.getByText("4 minutes ago").title).toBe(title)

  rerender(<RelativeTimestamp value="2026-10-20T12:03:50Z" />)
  expect(screen.getByText("a few seconds ago")).toBeTruthy()
  expect(vi.getTimerCount()).toBe(1)

  rerender(<RelativeTimestamp value="2026-10-19T11:04:01Z" />)
  expect(screen.getByText("1 day ago")).toBeTruthy()

  unmount()
  expect(vi.getTimerCount()).toBe(0)
})

it("reads a few seconds ago for its first minute and wakes only when that label turns", () => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date("2026-10-20T12:00:27Z"))
  render(<RelativeTimestamp value="2026-10-20T12:00:00Z" />)
  expect(screen.getByText("a few seconds ago")).toBeTruthy()

  act(() => vi.advanceTimersToNextTimer())
  expect(new Date(Date.now()).toISOString()).toBe("2026-10-20T12:01:00.000Z")
  expect(screen.getByText("1 minute ago")).toBeTruthy()

  act(() => vi.advanceTimersToNextTimer())
  expect(new Date(Date.now()).toISOString()).toBe("2026-10-20T12:01:30.001Z")
  expect(screen.getByText("2 minutes ago")).toBeTruthy()
})

it("turns hour labels at their rounding mark, not an hour after mounting", () => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date("2026-10-20T13:29:00Z"))
  render(<RelativeTimestamp value="2026-10-20T12:00:00Z" />)
  expect(screen.getByText("1 hour ago")).toBeTruthy()

  act(() => vi.advanceTimersToNextTimer())
  expect(new Date(Date.now()).toISOString()).toBe("2026-10-20T13:30:00.001Z")
  expect(screen.getByText("2 hours ago")).toBeTruthy()
})
