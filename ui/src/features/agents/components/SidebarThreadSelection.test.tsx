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
import { SidebarThreadSelection } from "./SidebarThreadSelection"
import { SidebarThreadRow } from "./SidebarThreadRow"

const thread = cloudSidebarThread({
  id: "thread-id",
  title: "Example thread",
  repo: "",
  repoFullName: "",
  branch: "",
  model: "",
  status: "idle",
  viewed: true,
  createdAt: 0,
  updatedAt: 0,
  messages: [],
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
    vi.stubGlobal("scrollTo", vi.fn())
    if (desktop) vi.stubGlobal("openSweDesktop", { isDesktop: true })
    const onNavigate = vi.fn()
    const client = new QueryClient()
    const router = createRouter({
      history: createMemoryHistory({ initialEntries: ["/"] }),
      routeTree: createRootRoute({
        component: () => (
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
    const link = await screen.findByRole("link", { name: thread.title })
    expect(fireEvent.click(link, modifiers)).toBe(!selects)
    expect(onNavigate).not.toHaveBeenCalled()
    expect(screen.queryByRole("status")?.textContent ?? null).toBe(
      selects ? "1 selected" : null
    )
  }
)
