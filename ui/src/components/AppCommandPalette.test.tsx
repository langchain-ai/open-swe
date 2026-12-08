/** @vitest-environment jsdom */

import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"

import { AppCommandPalette, buildPaletteResults } from "./AppCommandPalette"
import type { AgentThread } from "@/features/agents/lib/types"
import type { AppCommand } from "@/lib/appCommands"

const mocks = vi.hoisted(() => ({
  navigate: vi.fn(),
  fetchNextPage: vi.fn(),
  cloudThread: {
    id: "cloud-1",
    title: "Cloud result",
    updatedAt: Date.now(),
  } as AgentThread,
}))

vi.mock("@/lib/session", () => ({
  useSession: () => ({ data: { login: "alice" } }),
}))

vi.mock("@tanstack/react-router", () => ({
  useNavigate: () => mocks.navigate,
  useRouterState: () => ({
    home: "/agents",
    thread: "/agents/$threadId",
  }),
}))
vi.mock("@/features/agents/lib/queries", () => ({
  useInfiniteThreadsPages: () => ({
    data: { pages: [{ items: [mocks.cloudThread] }] },
    isFetching: false,
    isError: false,
    hasNextPage: true,
    isFetchingNextPage: false,
    fetchNextPage: mocks.fetchNextPage,
  }),
}))
vi.mock("@/features/reviews/lib/usePullRequestSearch", () => ({
  usePullRequestSearch: () => ({ data: undefined }),
}))

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  localStorage.clear()
})

const commands: Array<AppCommand> = [
  {
    id: "settings",
    label: "Open settings",
    shortcuts: ["mod+,"],
    group: "Navigation",
    run: vi.fn(),
  },
]

describe("AppCommandPalette", () => {
  it("moves through results with the keyboard and opens a cloud thread", async () => {
    render(
      <AppCommandPalette commands={commands} open onOpenChange={vi.fn()} />
    )

    const input = screen.getByRole("combobox")
    fireEvent.keyDown(input, { key: "ArrowDown" })
    fireEvent.keyDown(input, { key: "Enter" })

    await waitFor(() =>
      expect(mocks.navigate).toHaveBeenCalledWith({
        to: "/agents/$threadId",
        params: { threadId: "cloud-1" },
      })
    )
  })

  it("narrows results to the selected tab", () => {
    render(
      <AppCommandPalette commands={commands} open onOpenChange={vi.fn()} />
    )

    fireEvent.click(screen.getByRole("button", { name: "Threads" }))
    expect(screen.queryByRole("option", { name: /Open settings/ })).toBeNull()
    expect(screen.getByRole("option", { name: /Cloud result/ })).toBeTruthy()

    fireEvent.click(screen.getByRole("button", { name: "Commands" }))
    expect(screen.queryByRole("option", { name: /Cloud result/ })).toBeNull()
    expect(screen.getByRole("option", { name: /Open settings/ })).toBeTruthy()

    fireEvent.click(screen.getByRole("button", { name: "Threads" }))
    fireEvent.change(screen.getByRole("combobox"), {
      target: { value: "> settings" },
    })
    expect(screen.getByRole("option", { name: /Open settings/ })).toBeTruthy()
  })

  it("loads additional cloud thread pages", () => {
    render(
      <AppCommandPalette commands={commands} open onOpenChange={vi.fn()} />
    )

    fireEvent.click(screen.getByRole("button", { name: "Load more threads" }))

    expect(mocks.fetchNextPage).toHaveBeenCalledOnce()
  })

  it("keeps server-resolved Slack threads and opens a PR review from a link", async () => {
    render(
      <AppCommandPalette commands={commands} open onOpenChange={vi.fn()} />
    )
    const input = screen.getByRole("combobox")
    fireEvent.change(input, {
      target: {
        value: "https://example.slack.com/archives/C123/p1788431248678809",
      },
    })
    expect(
      await screen.findByRole("option", { name: /Cloud result/ })
    ).toBeTruthy()

    fireEvent.change(input, {
      target: {
        value:
          "https://github.com/langchain-ai/open-swe/pull/42/files#diff-123",
      },
    })
    fireEvent.click(
      await screen.findByRole("option", { name: /Open Review Page/ })
    )
    expect(mocks.navigate).toHaveBeenCalledWith({
      to: "/agents/reviews/$owner/$repo/$number",
      params: { owner: "langchain-ai", repo: "open-swe", number: "42" },
    })
  })

  it("closes on Escape", () => {
    const onOpenChange = vi.fn()
    render(
      <AppCommandPalette commands={commands} open onOpenChange={onOpenChange} />
    )

    fireEvent.keyDown(screen.getByRole("combobox"), { key: "Escape" })
    expect(onOpenChange).toHaveBeenCalledWith(false)
  })
})

it("finds typoed app commands", () => {
  expect(
    buildPaletteResults(commands, [], "> settngs").map((result) => result.id)
  ).toContain("command:settings")
})
