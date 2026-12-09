/** @vitest-environment jsdom */

import { TooltipProvider } from "@langchain/macaw-components/Tooltip"
import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router"
import { afterEach, expect, it, vi } from "vitest"

import { cloudSidebarThread } from "@/features/agents/lib/sidebarThreads"
import { SidebarRowHoverProvider } from "./SidebarRowHoverCard"
import { SidebarThreadSelection } from "./SidebarThreadSelection"
import { SidebarThreadRow } from "./SidebarThreadRow"

const thread = cloudSidebarThread({
  id: "thread-id",
  title: "Example thread",
  repo: "example-repo",
  repoFullName: "",
  branch: "",
  model: "",
  status: "idle",
  viewed: true,
  createdAt: 0,
  updatedAt: 0,
  messages: [],
})

function renderThreadRow() {
  vi.stubGlobal("scrollTo", vi.fn())
  const onNavigate = vi.fn()
  const client = new QueryClient()
  const router = createRouter({
    history: createMemoryHistory({ initialEntries: ["/"] }),
    routeTree: createRootRoute({
      component: () => (
        <SidebarRowHoverProvider>
          <SidebarThreadSelection newThreadControl={<span>New thread</span>}>
            <SidebarThreadRow
              item={thread}
              isActive={false}
              pinned={false}
              archived={false}
              onNavigate={onNavigate}
              onTogglePin={() => {}}
              onToggleArchived={() => {}}
            />
          </SidebarThreadSelection>
        </SidebarRowHoverProvider>
      ),
    }),
  })
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <RouterProvider router={router} />
      </TooltipProvider>
    </QueryClientProvider>
  )
  return onNavigate
}

it("dismisses a thread preview when the context menu opens", async () => {
  renderThreadRow()
  const link = await screen.findByRole("link", { name: thread.title })
  Object.defineProperty(screen.getByText(thread.title), "scrollWidth", {
    value: 300,
  })
  fireEvent.pointerOver(link, { pointerType: "mouse" })
  expect(await screen.findByText("example-repo")).toBeTruthy()

  fireEvent.contextMenu(link, { button: 2 })

  expect(await screen.findByRole("menuitem", { name: "Rename" })).toBeTruthy()
  expect(screen.queryByText("example-repo")).toBeNull()
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

it.each([
  {
    desktop: true,
    metaKey: true,
    ctrlKey: false,
    shiftKey: false,
    selects: false,
  },
  {
    desktop: true,
    metaKey: false,
    ctrlKey: true,
    shiftKey: false,
    selects: false,
  },
  {
    desktop: true,
    metaKey: false,
    ctrlKey: false,
    shiftKey: true,
    selects: true,
  },
  {
    desktop: true,
    metaKey: true,
    ctrlKey: false,
    shiftKey: true,
    selects: true,
  },
  {
    desktop: false,
    metaKey: true,
    ctrlKey: false,
    shiftKey: false,
    selects: true,
  },
  {
    desktop: false,
    metaKey: false,
    ctrlKey: true,
    shiftKey: false,
    selects: true,
  },
])(
  "desktop=$desktop meta=$metaKey ctrl=$ctrlKey shift=$shiftKey selects=$selects",
  async ({ desktop, selects, ...modifiers }) => {
    if (desktop) vi.stubGlobal("openSweDesktop", { isDesktop: true })
    const onNavigate = renderThreadRow()
    const link = await screen.findByRole("link", { name: thread.title })
    expect(fireEvent.click(link, modifiers)).toBe(!selects)
    expect(onNavigate).not.toHaveBeenCalled()
    expect(screen.queryByRole("status")?.textContent ?? null).toBe(
      selects ? "1 selected" : null
    )
  }
)
