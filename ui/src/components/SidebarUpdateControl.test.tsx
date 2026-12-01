/** @vitest-environment jsdom */

import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router"
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"

import type { DesktopUpdateState } from "@/desktop"
import { SidebarUpdateControl } from "./SidebarUpdateControl"

afterEach(() => {
  cleanup()
  delete window.__OPEN_SWE_BUNDLE__
  vi.unstubAllGlobals()
})

async function renderControl(nativeState: DesktopUpdateState | null) {
  if (nativeState)
    vi.stubGlobal("openSweDesktop", {
      getUpdateState: async () => nativeState,
      onUpdateState: () => () => {},
      installUpdate: vi.fn(async () => false),
    })
  const client = new QueryClient()
  const router = createRouter({
    history: createMemoryHistory(),
    routeTree: createRootRoute({ component: SidebarUpdateControl }),
  })
  await router.load()
  render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>
  )
  return client
}

it.each(["web", "desktop"])(
  "waits for the %s bundle to publish independently of the backend and clears on convergence",
  async (surface) => {
    window.__OPEN_SWE_BUNDLE__ = { commit: "old", built_at: "2026-09-01" }
    let published = "old"
    const fetchBuild = vi.fn(async () => Response.json({ commit: published }))
    vi.stubGlobal("fetch", fetchBuild)
    const session = (commit: string | null) => ({
      login: "alice",
      build_info: {
        backend: { commit },
        dashboard: { commit: "old", served: true },
      },
    })
    const client = await renderControl(
      surface === "desktop" ? { status: "idle" } : null
    )
    client.setQueryData(["session"], session(null))
    await waitFor(() => expect(fetchBuild).toHaveBeenCalledOnce())
    client.setQueryData(["session"], session("new"))
    await client.refetchQueries({ queryKey: ["dashboard-build"] })
    expect(screen.queryByRole("button")).toBeNull()
    published = "new"
    await client.refetchQueries({ queryKey: ["dashboard-build"] })
    await screen.findByRole("button", { name: "Reload to update" })
    window.__OPEN_SWE_BUNDLE__.commit = "new"
    client.setQueryData(["session"], session("old"))
    await waitFor(() => expect(screen.queryByRole("button")).toBeNull())
    client.clear()
  }
)

it("prefers a ready desktop update, which also loads the new UI, and recovers a failed install", async () => {
  window.__OPEN_SWE_BUNDLE__ = { commit: "old", built_at: "2026-09-01" }
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json({ commit: "new" }))
  )
  const client = await renderControl({ status: "ready", version: "1.2.3" })
  client.setQueryData(["session"], { login: "alice" })
  fireEvent.click(
    await screen.findByRole("button", { name: "Restart to update" })
  )
  await waitFor(() =>
    expect(window.openSweDesktop?.installUpdate).toHaveBeenCalledOnce()
  )
  await screen.findByRole("button", { name: "Restart to update" })
  expect(screen.queryByRole("button", { name: "Reload to update" })).toBeNull()
  client.clear()
})
