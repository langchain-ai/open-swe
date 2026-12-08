/** @vitest-environment jsdom */

import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, expect, it, vi } from "vitest"

import { LocalAccessRequests } from "./LocalAccessRequests"
import { ThreadPaneContext } from "@/features/agents/lib/threadPane"

vi.mock("@tanstack/react-router", () => ({ useNavigate: () => vi.fn() }))

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

it("keeps native approval with the focused thread and requires a fresh Review click after expansion", async () => {
  vi.stubGlobal("innerWidth", 1200)
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      disconnect() {}
    }
  )
  const setThread = vi.fn().mockResolvedValue(true)
  const review = vi.fn().mockResolvedValueOnce(false).mockResolvedValue(true)
  vi.stubGlobal("openSweDesktop", {
    setLocalAccessThread: setThread,
    reviewLocalAccessRequest: review,
    localAccessRequests: async (threadId: string) => [
      { id: `${threadId}-request`, kind: "read", concern: null },
    ],
  })
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
    function (this: HTMLElement) {
      return DOMRect.fromRect({
        width: Number(this.dataset.width),
        height: 640,
      })
    }
  )
  const client = new QueryClient()
  const expandSecond = vi.fn()
  const expandFirst = vi.fn()
  const layout = (expanded: boolean, composerWriting = false) => (
    <QueryClientProvider client={client}>
      <ThreadPaneContext.Provider
        value={{ focused: !expanded, split: true, onExpand: expandFirst }}
      >
        <section aria-label="First thread" data-chat-drop-zone data-width={520}>
          <LocalAccessRequests threadId="first" composerWriting={false} />
        </section>
      </ThreadPaneContext.Provider>
      <ThreadPaneContext.Provider
        value={{ focused: expanded, split: !expanded, onExpand: expandSecond }}
      >
        <section
          aria-label="Second thread"
          data-chat-drop-zone
          data-width={expanded ? 920 : 360}
        >
          <LocalAccessRequests
            threadId="second"
            composerWriting={composerWriting}
          />
        </section>
      </ThreadPaneContext.Provider>
    </QueryClientProvider>
  )
  const view = render(layout(false))
  const second = within(screen.getByRole("region", { name: "Second thread" }))
  fireEvent.click(
    await second.findByRole("button", { name: "Open thread to review" })
  )
  expect(expandSecond).toHaveBeenCalledOnce()
  expect(review).not.toHaveBeenCalled()
  expect(setThread).not.toHaveBeenCalledWith("second", expect.anything())
  expect(setThread).toHaveBeenLastCalledWith(
    "first",
    expect.objectContaining({ width: 520 })
  )

  const first = within(screen.getByRole("region", { name: "First thread" }))
  fireEvent.click(await first.findByRole("button", { name: "Review" }))
  await waitFor(() => expect(review).toHaveBeenCalledTimes(1))
  expect(expandFirst).not.toHaveBeenCalled()
  expect(review).toHaveBeenCalledExactlyOnceWith("first-request")
  review.mockClear()

  view.rerender(layout(true, true))
  expect(setThread).toHaveBeenCalledWith("first", null)
  expect(setThread).toHaveBeenLastCalledWith("second", null)
  expect(review).not.toHaveBeenCalled()

  view.rerender(layout(true))
  expect(setThread).toHaveBeenLastCalledWith(
    "second",
    expect.objectContaining({ width: 920 })
  )
  expect(review).not.toHaveBeenCalled()
  fireEvent.click(second.getByRole("button", { name: "Review" }))
  await waitFor(() =>
    expect(review).toHaveBeenCalledExactlyOnceWith("second-request")
  )
})
