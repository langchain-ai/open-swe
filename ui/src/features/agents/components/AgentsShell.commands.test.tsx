/** @vitest-environment jsdom */

import { TooltipProvider } from "@langchain/macaw-components/Tooltip"
import {
  act,
  cleanup,
  render,
  screen,
  fireEvent,
  waitFor,
} from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, beforeEach, expect, it, vi } from "vitest"

import { PendingSidebarThreadRow, SidebarThreadRow } from "./SidebarThreadRow"
import { pendingThreadStarts } from "../lib/pendingThreadStarts"
import { LocalAccessRequests } from "./LocalAccessRequests"
import { EmbeddedThreadContext } from "../lib/embeddedThread"
import { SidebarLayoutProvider } from "@/components/sidebar-layout"
import { cloudSidebarThread } from "../lib/sidebarThreads"
import { agentThreadKeys } from "../lib/queries"
import { projectKeys } from "@/features/projects/lib/projects"
import type { AgentThread } from "../lib/types"

import { AgentsShell } from "./AgentsSidebar"
import { AppCommandProvider, useAppCommand } from "@/lib/appCommands"
import type { SessionUser } from "@/lib/api"

// Every mocked hook must return a stable reference, the way the real hooks do.
// A factory that rebuilds its result each render reintroduces the very churn
// this test exists to catch.
const stub = vi.hoisted(() => {
  const fn = () => vi.fn()
  const mutation = () => ({ mutate: fn(), isPending: false })
  return {
    activeThread: {
      id: "thread-1",
      title: "Thread",
      ownerId: "019abf10-0000-7000-8000-000000000001",
      status: "idle",
      resolved: false,
      repoFullName: "langchain-ai/open-swe",
      repo: "open-swe",
      projectId: null as string | null,
      taskWorkers: [] as Array<AgentThread>,
      updatedAt: "2026-09-10T00:00:00Z",
    },
    pinned: { data: [] },
    emptyList: {
      data: undefined,
      isPending: false,
      isError: false,
      items: [] as Array<AgentThread>,
    },
    pages: {
      data: undefined,
      hasNextPage: false,
      isFetchingNextPage: false,
      isPending: false,
      isError: false,
      error: null,
      refetch: fn(),
      fetchNextPage: fn(),
    },
    pin: mutation(),
    resolve: mutation(),
    remove: mutation(),
    rename: mutation(),
    noop: fn(),
    threadRoute: fn(),
    pullRequestFor: () => undefined,
    session: { data: { login: "octocat" } },
    theme: { toggleTheme: fn() },
  }
})

vi.mock("@tanstack/react-router", () => ({
  Link: ({
    children,
    to,
    params,
    search,
    ...props
  }: {
    children?: React.ReactNode
    to?: string
    params?: { threadId?: string }
    search?: { subagent?: string }
  }) => (
    <a
      {...props}
      href={`${to?.replace("$threadId", params?.threadId ?? "")}${search?.subagent ? `?subagent=${search.subagent}` : ""}`}
    >
      {children}
    </a>
  ),
  useNavigate: () => stub.noop,
  useRouterState: ({
    select,
  }: {
    select: (state: {
      location: { pathname: string; search: Record<string, unknown> }
      matches: { staticData: { historyControls?: boolean } }[]
    }) => unknown
  }) =>
    select({
      location: { pathname: "/agents/thread-1", search: {} },
      matches: [{ staticData: { historyControls: true } }],
    }),
  useSearch: () => undefined,
  useMatch: () => stub.threadRoute(),
  useRouter: () => ({ options: { parseSearch: () => ({}) } }),
}))

vi.mock("@/lib/session", () => ({ useSession: () => stub.session }))
vi.mock("@/lib/theme", () => ({ useTheme: () => stub.theme }))

vi.mock("@/features/agents/lib/queries", async (actual) => ({
  ...((await actual()) as object),
  useSidebarActiveThread: ({ activeThreadId }: { activeThreadId?: string }) =>
    activeThreadId ? stub.activeThread : undefined,
  useSidebarPinnedThreads: () => stub.pinned,
  useSidebarRecents: () => stub.emptyList,
  useSidebarRepos: () => stub.emptyList,
  useInfiniteThreadsPages: () => stub.pages,
  useSeedAgentThreadDetails: () => stub.noop,
  // Faithful to TanStack Query: a fresh wrapper object every render, with a
  // stable `mutate` inside it.
  usePinAgentThread: () => ({ ...stub.pin }),
  useResolveAgentThread: () => ({ ...stub.resolve }),
  useDeleteAgentThread: () => stub.remove,
  useRenameAgentThread: () => stub.rename,
}))

vi.mock("@/features/agents/lib/prChecks", () => ({
  useSidebarPullRequests: () => stub.pullRequestFor,
}))

vi.mock("@/features/agents/lib/useRunCompletionNotifier", () => ({
  RunCompletions: class {},
  useRunCompletionNotifier: () => {},
}))

window.matchMedia = ((query: string) => ({
  matches: false,
  media: query,
  addEventListener: vi.fn(),
  removeEventListener: vi.fn(),
})) as unknown as typeof window.matchMedia

beforeEach(() => {
  vi.stubGlobal(
    "IntersectionObserver",
    class {
      observe() {}
      disconnect() {}
    }
  )
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  localStorage.clear()
  stub.emptyList.items = []
  stub.activeThread.projectId = null
  stub.activeThread.taskWorkers = []
  vi.clearAllMocks()
})

// A registration loop never reaches quiescence, so waiting it out would hang
// the run rather than fail it. The probe re-renders on every change to the
// command list, so it aborts the loop itself once the count is clearly wrong.
const RENDER_BUDGET = 25
const USER: SessionUser = {
  login: "alice",
  user_id: "019abf10-0000-7000-8000-000000000001",
  email: null,
  avatar_url: null,
  is_admin: false,
}
let probeRenders = 0
function Probe() {
  useAppCommand("archive-thread")
  probeRenders += 1
  if (probeRenders > RENDER_BUDGET) {
    throw new Error(`sidebar commands re-registered ${probeRenders} times`)
  }
  return null
}

it("registers the active thread's commands once and then stops", async () => {
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false }, queries: { retry: false } },
  })
  render(
    <QueryClientProvider client={client}>
      <AppCommandProvider>
        <AgentsShell user={USER} activeThreadId="thread-1">
          <Probe />
        </AgentsShell>
      </AppCommandProvider>
    </QueryClientProvider>
  )

  expect(probeRenders).toBeLessThanOrEqual(RENDER_BUDGET)
})

it("closes an open search or shortcut dialog when its shortcut is pressed again", async () => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AppCommandProvider>
        <div />
      </AppCommandProvider>
    </QueryClientProvider>
  )
  for (const [key, name] of [
    ["k", "Search commands, threads, and pull requests"],
    ["/", "Keyboard shortcuts"],
  ]) {
    fireEvent.keyDown(document.body, { key, ctrlKey: true })
    const dialog = await screen.findByRole("dialog", { name })
    fireEvent.keyDown(dialog, { key, ctrlKey: true })
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
  }
})

it("reveals a project worker without duplicating its coordinator in Recents", () => {
  localStorage.setItem(
    "open-swe.agents.sidebar-prefs",
    JSON.stringify({
      organize: "repo",
      collapsedSectionKeys: ["repos"],
      collapsedRepoKeys: ["project:project-1"],
    })
  )
  const client = new QueryClient({
    defaultOptions: { queries: { enabled: false, retry: false } },
  })
  const thread: AgentThread = {
    ...stub.activeThread,
    status: "idle",
    projectId: "project-1",
    branch: "main",
    model: "gpt-5",
    viewed: true,
    createdAt: 1,
    updatedAt: 2,
    messages: [],
  }
  const worker: AgentThread = {
    ...thread,
    id: "project-worker",
    title: "Project worker",
    taskMembership: {
      role: "worker",
      taskId: "task-1",
      coordinatorThreadId: thread.id,
    },
  }
  stub.activeThread.projectId = thread.projectId ?? null
  stub.activeThread.taskWorkers = [worker]
  stub.emptyList.items = [
    {
      ...thread,
      id: "unfiled",
      title: "Unfiled chat",
      projectId: null,
      repo: "",
      repoFullName: "",
    },
  ]
  client.setQueryData(projectKeys.all, [
    {
      id: "project-1",
      name: "Example project",
      repo_full_name: null,
      role: "owner",
      members: [],
      created_at: "2026-09-10T00:00:00Z",
      updated_at: "2026-09-10T00:00:00Z",
    },
  ])
  client.setQueryData(
    agentThreadKeys.infinitePages({
      limit: 25,
      hierarchy: true,
      resolved: false,
      scope: "interactive",
      owned: true,
      sortBy: "updated_at",
    }),
    {
      pages: [{ items: [thread], hasMore: false, limit: 25, offset: 0 }],
      pageParams: [0],
    }
  )
  render(
    <QueryClientProvider client={client}>
      <AppCommandProvider>
        <AgentsShell user={USER} activeThreadId={worker.id}>
          <div />
        </AgentsShell>
      </AppCommandProvider>
    </QueryClientProvider>
  )

  fireEvent.click(screen.getByRole("button", { name: "Expand sidebar" }))
  expect(screen.getByRole("button", { name: "Example project" })).toBeTruthy()
  expect(screen.getByRole("button", { name: "Recents" })).toBeTruthy()
  expect(screen.getByRole("link", { name: /Unfiled chat/ })).toBeTruthy()
  expect(
    screen
      .getByRole("link", { name: /^Project worker/ })
      .getAttribute("aria-current")
  ).toBe("page")
  expect(
    screen
      .getByRole("button", { name: "Projects" })
      .getAttribute("aria-expanded")
  ).toBe("true")
  expect(
    screen
      .getByRole("button", { name: "Example project" })
      .getAttribute("aria-expanded")
  ).toBe("true")
  expect(screen.getAllByRole("link", { name: "Thread" })).toHaveLength(1)
  fireEvent.click(screen.getByRole("button", { name: "Example project" }))
  expect(screen.queryByRole("link", { name: /^Project worker/ })).toBeNull()
})

it("renames an unopened thread from its context menu and discards cancelled drafts", async () => {
  const thread = {
    ...stub.activeThread,
    viewed: true,
  } as unknown as AgentThread
  const client = new QueryClient()
  const Row = ({ title }: { title: string }) => (
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <SidebarThreadRow
          item={cloudSidebarThread({ ...thread, title })}
          isActive={false}
          pinned={false}
          archived={false}
          onTogglePin={stub.noop}
          onToggleArchived={stub.noop}
        />
      </TooltipProvider>
    </QueryClientProvider>
  )
  const { rerender } = render(<Row title={thread.title} />)
  const row = screen.getByRole("link", { name: /Thread/ })
  expect(screen.queryByRole("button", { name: "Pin thread" })).toBeNull()
  expect(screen.queryByRole("button", { name: "Archive thread" })).toBeNull()
  fireEvent.contextMenu(row)
  fireEvent.click(await screen.findByRole("menuitem", { name: "Pin" }))
  expect(stub.noop).toHaveBeenCalledOnce()
  fireEvent.contextMenu(row)
  fireEvent.click(await screen.findByRole("menuitem", { name: "Archive" }))
  expect(stub.noop).toHaveBeenCalledTimes(2)
  fireEvent.contextMenu(row)
  fireEvent.click(await screen.findByRole("menuitem", { name: "Rename" }))
  let input = (await screen.findByRole("textbox", {
    name: "Thread title",
  })) as HTMLInputElement
  expect(document.activeElement).toBe(input)
  expect(input.value).toBe(thread.title)
  expect(input.selectionEnd).toBe(thread.title.length)
  fireEvent.change(input, { target: { value: "Discard this" } })
  fireEvent.keyDown(input, { key: "Escape" })
  expect(stub.rename.mutate).not.toHaveBeenCalled()
  fireEvent.contextMenu(screen.getByRole("link", { name: /Thread/ }))
  fireEvent.click(await screen.findByRole("menuitem", { name: "Rename" }))
  input = (await screen.findByRole("textbox", {
    name: "Thread title",
  })) as HTMLInputElement
  expect(input.value).toBe(thread.title)
  fireEvent.change(input, { target: { value: "  New title  " } })
  fireEvent.keyDown(input, { key: "Enter" })
  expect(stub.rename.mutate).toHaveBeenCalledOnce()
  expect(stub.rename.mutate.mock.lastCall?.[0]).toEqual({
    threadId: thread.id,
    title: "New title",
  })
  expect(screen.queryByRole("dialog")).toBeNull()
  expect(screen.getByRole("textbox", { name: "Thread title" })).toBe(input)
  rerender(<Row title="New title" />)
  expect(screen.queryByRole("textbox", { name: "Thread title" })).toBeNull()
  expect(screen.getByText("New title")).toBeTruthy()

  stub.rename.mutate.mockClear()
  const startInlineRename = () => {
    fireEvent.doubleClick(screen.getByRole("link"))
    return screen.getByRole("textbox", {
      name: "Thread title",
    }) as HTMLInputElement
  }
  input = startInlineRename()
  expect(document.activeElement).toBe(input)
  expect(input.selectionStart).toBe(0)
  expect(input.selectionEnd).toBe("New title".length)
  fireEvent.change(input, { target: { value: "  Inline title  " } })
  fireEvent.keyDown(input, { key: "Enter" })
  fireEvent.blur(input)
  expect(stub.rename.mutate).toHaveBeenCalledOnce()
  expect(stub.rename.mutate.mock.lastCall?.[0]).toEqual({
    threadId: thread.id,
    title: "Inline title",
  })
  rerender(<Row title="Inline title" />)

  stub.rename.mutate.mockClear()
  fireEvent.blur(startInlineRename())
  input = startInlineRename()
  fireEvent.change(input, { target: { value: "   " } })
  fireEvent.blur(input)
  expect(stub.rename.mutate).not.toHaveBeenCalled()

  input = startInlineRename()
  fireEvent.change(input, { target: { value: "Discard via X" } })
  expect(screen.queryByRole("button", { name: "Thread actions" })).toBeNull()
  expect(
    fireEvent.pointerDown(screen.getByRole("button", { name: "Cancel rename" }))
  ).toBe(false)
  fireEvent.click(screen.getByRole("button", { name: "Cancel rename" }))
  fireEvent.blur(input)
  expect(screen.queryByRole("textbox", { name: "Thread title" })).toBeNull()

  input = startInlineRename()
  fireEvent.change(input, {
    target: { value: "Discard after tabbing past Cancel" },
  })
  const cancel = screen.getByRole("button", { name: "Cancel rename" })
  fireEvent.blur(input, { relatedTarget: cancel })
  expect(screen.getByRole("textbox", { name: "Thread title" })).toBe(input)
  fireEvent.focus(cancel)
  fireEvent.blur(cancel)
  expect(screen.queryByRole("textbox", { name: "Thread title" })).toBeNull()
  expect(stub.rename.mutate).not.toHaveBeenCalled()

  input = startInlineRename()
  fireEvent.change(input, { target: { value: "Discard via Escape" } })
  fireEvent.keyDown(input, { key: "Escape" })
  fireEvent.blur(input)
  expect(screen.queryByRole("textbox", { name: "Thread title" })).toBeNull()
  expect(stub.rename.mutate).not.toHaveBeenCalled()

  input = startInlineRename()
  fireEvent.change(input, { target: { value: "Saved on blur" } })
  fireEvent.blur(input)
  expect(stub.rename.mutate).toHaveBeenCalledOnce()
  expect(stub.rename.mutate.mock.lastCall?.[0]).toEqual({
    threadId: thread.id,
    title: "Saved on blur",
  })
})

it("opens asynchronous workers as real conversations and expands the selected worker separately from synchronous subagents", async () => {
  const worker = {
    id: "worker",
    title: "Implement change",
    subagents: [
      {
        toolCallId: "worker-sync",
        title: "Worker inspection",
        status: "in_progress",
        subagentType: "general-purpose",
        startedAt: 0,
        endedAt: null,
      },
    ],
    status: "finished",
    viewed: true,
  } as AgentThread
  const parent = {
    id: "parent",
    title: "Coordinate change",
    status: "idle",
    viewed: true,
    repo: "",
    repoFullName: "",
    taskWorkers: [worker],
    subagents: [
      {
        toolCallId: "sync-tool",
        title: "Inspect code",
        status: "in_progress",
        subagentType: "general-purpose",
        startedAt: 0,
        endedAt: null,
      },
    ],
  } as AgentThread
  const client = new QueryClient()
  const row = (activeThreadId: string) => (
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <SidebarThreadRow
          item={cloudSidebarThread(parent)}
          isActive={activeThreadId === "parent"}
          activeThreadId={activeThreadId}
          pinned={false}
          archived={false}
          onTogglePin={stub.noop}
          onToggleArchived={stub.noop}
        />
      </TooltipProvider>
    </QueryClientProvider>
  )
  const { rerender } = render(row("other"))
  expect(screen.queryByRole("link", { name: /Inspect code/ })).toBeNull()
  expect(screen.queryByRole("link", { name: /Implement change/ })).toBeNull()
  expect(
    screen.queryByRole("button", { name: "Show child threads" })
  ).toBeNull()
  rerender(row("parent"))
  expect(screen.getByRole("link", { name: /Inspect code/ })).toBeTruthy()
  expect(screen.getByRole("link", { name: /Implement change/ })).toBeTruthy()
  expect(
    screen.getByRole("button", { name: "Hide child threads" })
  ).toBeTruthy()
  fireEvent.click(screen.getByRole("button", { name: "Hide child threads" }))
  expect(screen.queryByRole("link", { name: /Inspect code/ })).toBeNull()
  rerender(row("other"))
  expect(screen.queryByRole("link", { name: /Implement change/ })).toBeNull()
  rerender(row("parent"))
  expect(screen.getByRole("link", { name: /Inspect code/ })).toBeTruthy()
  expect(
    screen.getAllByRole("button", { name: "Hide child threads" })
  ).toHaveLength(1)
  expect(screen.getByRole("link", { name: /Implement change/ })).toBeTruthy()
  rerender(row("worker"))
  expect(screen.getByRole("link", { name: /Inspect code/ })).toBeTruthy()
  const workerLink = screen.getByRole("link", { name: /Implement change/ })
  expect(screen.getByRole("link", { name: /Worker inspection/ })).toBeTruthy()
  expect(workerLink.getAttribute("href")).toBe("/agents/worker")
  expect(workerLink.getAttribute("aria-current")).toBe("page")
  expect(
    screen.getByRole("button", { name: "Hide child threads" })
  ).toBeTruthy()
  const workerSyncToggle = screen.queryByRole("button", {
    name: "Show worker subagents",
  })
  if (workerSyncToggle) fireEvent.click(workerSyncToggle)
  expect(
    screen.getByRole("link", { name: /Worker inspection/ }).getAttribute("href")
  ).toBe("/agents/worker?subagent=worker-sync")
  expect(
    screen.queryByRole("button", { name: "Show child threads" })
  ).toBeNull()
  rerender(row("parent"))
  expect(
    screen.queryByRole("button", { name: "Show worker subagents" })
  ).toBeNull()
  fireEvent.click(screen.getByRole("button", { name: "Hide child threads" }))
  expect(screen.queryByRole("link", { name: /Implement change/ })).toBeNull()
  expect(screen.queryByRole("link", { name: /Inspect code/ })).toBeNull()
  fireEvent.click(screen.getByRole("button", { name: "Show child threads" }))
  expect(screen.getByRole("link", { name: /Implement change/ })).toBeTruthy()
  expect(
    screen.getByRole("link", { name: /Inspect code/ }).getAttribute("href")
  ).toBe("/agents/parent?subagent=sync-tool")

  const openThreadTab = vi.fn().mockResolvedValue(undefined)
  const focusExistingThread = vi.fn().mockResolvedValue(false)
  vi.stubGlobal("openSweDesktop", {
    openThreadTab,
    focusExistingThread,
    onThreadFocus: vi.fn(),
  })
  try {
    stub.threadRoute.mockReturnValue({
      params: { threadId: "other" },
      search: {},
    })
    rerender(row("other"))
    const parentLink = screen.getByRole<HTMLAnchorElement>("link", {
      name: "Coordinate change",
    })
    fireEvent.click(parentLink)
    await waitFor(() =>
      expect(openThreadTab).toHaveBeenCalledWith(parentLink.href)
    )
  } finally {
    stub.threadRoute.mockReset()
    vi.unstubAllGlobals()
  }
})

it("focuses a starting draft without replacing either live split pane", () => {
  const originalUrl = window.location.href
  const draft: AgentThread = {
    ...stub.activeThread,
    id: "starting",
    title: "Starting draft",
    status: "running",
    branch: "",
    model: "",
    viewed: true,
    createdAt: 0,
    updatedAt: 0,
    messages: [],
  }
  window.history.replaceState(
    null,
    "",
    "/agents/thread-1?panes=thread-1,thread-2&widths=2,3,4&draft=true"
  )
  vi.stubGlobal("openSweDesktop", { onThreadFocus: vi.fn() })
  pendingThreadStarts.add(draft, stub.activeThread.ownerId)
  try {
    render(
      <TooltipProvider>
        <PendingSidebarThreadRow
          item={cloudSidebarThread(draft)}
          isActive={false}
          stopRequested={false}
          onNavigate={() => {}}
        />
      </TooltipProvider>
    )
    fireEvent.click(screen.getByRole("link", { name: /Starting draft/ }))
    expect(stub.noop).toHaveBeenCalledWith(
      expect.objectContaining({
        params: { threadId: "thread-1" },
        search: expect.objectContaining({
          panes: "thread-1,thread-2",
          widths: "2,3,4",
          draft: true,
          draftFocused: true,
        }),
      })
    )
  } finally {
    pendingThreadStarts.remove(draft.id)
    window.history.replaceState(null, "", originalUrl)
    vi.unstubAllGlobals()
  }
})

it("always shows the Recents organize and new thread controls", async () => {
  const client = new QueryClient({
    defaultOptions: { queries: { enabled: false, retry: false } },
  })
  client.setQueryData(projectKeys.all, [])
  render(
    <QueryClientProvider client={client}>
      <AppCommandProvider>
        <AgentsShell user={USER}>
          <div />
        </AgentsShell>
      </AppCommandProvider>
    </QueryClientProvider>
  )
  fireEvent.click(screen.getByRole("button", { name: "Expand sidebar" }))
  expect(screen.queryByRole("button", { name: "Organize" })).toBeNull()
  const organize = await screen.findByRole("button", {
    name: "Recent options",
  })
  const newThread = screen.getByRole("button", { name: "New thread" })
  for (const control of [organize, newThread])
    expect(control.className).not.toMatch(/\bopacity-0\b/)
})

it("suspends approvals behind mobile navigation and composer writing, and opens embedded requests in their thread", async () => {
  vi.stubGlobal("innerWidth", 700)
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      disconnect() {}
    }
  )
  const setThread = vi.fn().mockResolvedValue(true)
  const review = vi.fn()
  vi.stubGlobal("openSweDesktop", {
    setLocalAccessThread: setThread,
    reviewLocalAccessRequest: review,
    localAccessRequests: async () => [
      { id: "request", kind: "read", concern: null },
    ],
  })
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  const content = (collapsed: boolean, embedded: boolean, writing = false) => (
    <QueryClientProvider client={client}>
      <SidebarLayoutProvider
        value={{
          width: 260,
          collapsed,
          setWidth: stub.noop,
          setCollapsed: stub.noop,
          setCollapsedForPage: stub.noop,
          toggle: stub.noop,
          peeking: false,
          setPeeking: stub.noop,
          closeOnMobile: stub.noop,
        }}
      >
        <EmbeddedThreadContext.Provider value={embedded ? {} : null}>
          <div data-chat-drop-zone>
            <LocalAccessRequests
              threadId="thread-1"
              composerWriting={writing}
            />
          </div>
        </EmbeddedThreadContext.Provider>
      </SidebarLayoutProvider>
    </QueryClientProvider>
  )
  const { rerender } = render(content(true, false))
  fireEvent.click(await screen.findByRole("button", { name: "Review" }))
  expect(review).toHaveBeenCalledWith("request")
  expect(setThread.mock.lastCall?.[1]).not.toBeNull()
  rerender(content(false, false))
  expect(setThread).toHaveBeenLastCalledWith("thread-1", null)
  rerender(content(true, false))
  expect(setThread.mock.lastCall?.[1]).not.toBeNull()
  rerender(content(true, false, true))
  expect(setThread).toHaveBeenLastCalledWith("thread-1", null)
  rerender(content(true, false))
  expect(setThread.mock.lastCall?.[1]).not.toBeNull()
  rerender(content(true, true))
  expect(setThread).toHaveBeenLastCalledWith("thread-1", null)
  review.mockClear()
  fireEvent.click(screen.getByRole("button", { name: "Open thread to review" }))
  expect(stub.noop).toHaveBeenCalledWith({
    to: "/agents/$threadId",
    params: { threadId: "thread-1" },
  })
  expect(review).not.toHaveBeenCalled()
})

it("keeps approval badges on the requesting thread until its queue clears", async () => {
  vi.stubGlobal("innerWidth", 1440)
  let pending = ["another-thread"]
  const events = new EventTarget()
  vi.stubGlobal("openSweDesktop", {
    getUpdateState: async () => ({ status: "idle" }),
    onUpdateState: () => () => {},
    onCommand: () => () => {},
    pendingLocalAccessThreads: async () => pending,
    onLocalAccessRequestsChanged: (callback: () => void) => {
      events.addEventListener("change", callback)
      return () => events.removeEventListener("change", callback)
    },
  })
  const client = new QueryClient({
    defaultOptions: { queries: { enabled: false, retry: false } },
  })
  client.setQueryData(projectKeys.all, [])
  render(
    <QueryClientProvider client={client}>
      <AppCommandProvider>
        <AgentsShell user={USER} activeThreadId="thread-1">
          <div />
        </AgentsShell>
      </AppCommandProvider>
    </QueryClientProvider>
  )
  await screen.findByRole("link", { name: "Thread" })
  expect(screen.queryByText("Needs approval")).toBeNull()
  pending = ["thread-1"]
  await act(() => events.dispatchEvent(new Event("change")))
  expect(
    screen
      .getByRole("link", { name: "Thread" })
      .contains(await screen.findByText("Needs approval"))
  ).toBe(true)
  fireEvent.click(screen.getByRole("link", { name: "Thread" }))
  expect(screen.getByText("Needs approval")).toBeTruthy()
  pending = []
  await act(() => events.dispatchEvent(new Event("change")))
  await waitFor(() => expect(screen.queryByText("Needs approval")).toBeNull())
})
