/** @vitest-environment jsdom */

import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react"
import { TooltipProvider } from "@langchain/macaw-components/Tooltip"
import { afterEach, expect, it, vi } from "vitest"

import { Markdown } from "./Markdown"

vi.mock("@/features/agents/components/PullRequestPreview", () => ({
  PreviewablePullRequestLink: (props: React.ComponentProps<"a">) => (
    <a {...props} />
  ),
  PreviewablePullRequestCard: ({ fallback }: { fallback: React.ReactNode }) =>
    fallback,
}))

const attachment =
  "https://github.com/user-attachments/assets/a1e89096-2c71-48cb-b93e-7559b9667c64"

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

it("expands a table without removing its inline copy and returns focus on Escape", async () => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      disconnect() {}
    }
  )
  render(
    <Markdown
      content={
        "| Finding | Evidence |\n| --- | --- |\n| Queue | Worker saturation |"
      }
    />,
    {
      wrapper: TooltipProvider,
    }
  )

  const trigger = screen.getByRole("button", { name: "Expand table" })
  trigger.focus()
  fireEvent.click(trigger)
  const dialog = screen.getByRole("dialog", { name: "Table" })
  expect(
    within(dialog).getByRole("cell", { name: "Worker saturation" })
  ).not.toBeNull()
  expect(screen.getAllByRole("table", { hidden: true })).toHaveLength(2)

  fireEvent.keyDown(dialog, { key: "Escape" })
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
  expect(screen.getAllByRole("table")).toHaveLength(1)
  expect(document.activeElement).toBe(trigger)
})

it("shows a standalone GitHub attachment's link until it loads as a video", () => {
  render(
    <Markdown
      content={attachment}
      transformMediaUrl={(src) => `/proxy?url=${encodeURIComponent(src)}`}
    />
  )

  const video = screen.getByLabelText("GitHub attachment video")
  // A private repo's upload only plays through the authenticated proxy.
  expect(video.getAttribute("src")).toBe(
    `/proxy?url=${encodeURIComponent(attachment)}`
  )
  expect(video.hidden).toBe(true)
  expect(
    screen.getByRole("link", { name: attachment }).getAttribute("href")
  ).toBe(attachment)

  fireEvent.loadedMetadata(video)
  expect(video.hidden).toBe(false)
  expect(video.hasAttribute("controls")).toBe(true)
  expect(screen.queryByRole("link", { name: attachment })).toBeNull()
})

it("keeps a standalone GitHub attachment as a link when it isn't a playable video", () => {
  render(<Markdown content={attachment} />)

  fireEvent.error(screen.getByLabelText("GitHub attachment video"))
  expect(screen.queryByLabelText("GitHub attachment video")).toBeNull()
  expect(
    screen.getByRole("link", { name: attachment }).getAttribute("href")
  ).toBe(attachment)
})

it("embeds a GitHub attachment that fills a body cell, but not a header cell, as GitHub does", () => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      disconnect() {}
    }
  )
  render(
    <Markdown
      content={`| ${attachment} |\n| --- |\n| ${attachment} |\n| See ${attachment} |`}
    />,
    { wrapper: TooltipProvider }
  )

  const video = screen.getByLabelText("GitHub attachment video")
  expect(screen.getByRole("columnheader", { name: attachment })).not.toBeNull()
  expect(screen.getByRole("cell", { name: `See ${attachment}` })).not.toBeNull()

  const pause = vi
    .spyOn(HTMLMediaElement.prototype, "pause")
    .mockImplementation(() => {})
  fireEvent.click(screen.getByRole("button", { name: "Expand table" }))
  // The dialog shows its own copy of the table, so the inline video stops.
  expect(pause.mock.contexts).toContain(video)
  pause.mockRestore()
})

it.each([
  `[Download recording](${attachment})`,
  `See ${attachment} for details.`,
  "https://example.com/user-attachments/assets/a1e89096-2c71-48cb-b93e-7559b9667c64",
  `\`${attachment}\``,
])(
  "keeps non-standalone attachments, other hosts, and code unchanged: %s",
  (content) => {
    render(<Markdown content={content} />)
    expect(screen.queryByLabelText("GitHub attachment video")).toBeNull()
  }
)

it("renders single newlines as line breaks only when asked, as GitHub does", () => {
  const content = "Related: #1\nFixes #2\n\n```\na\nb\n```"
  const { container } = render(<Markdown content={content} />, {
    wrapper: TooltipProvider,
  })
  expect(container.querySelectorAll("p br")).toHaveLength(0)

  cleanup()
  const { container: broken } = render(<Markdown content={content} breaks />, {
    wrapper: TooltipProvider,
  })
  const paragraph = broken.querySelector("p")
  expect(paragraph?.querySelectorAll("br")).toHaveLength(1)
  expect(broken.querySelector("pre br")).toBeNull()
})
