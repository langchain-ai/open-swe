/** @vitest-environment jsdom */

import { useState } from "react"
import { TooltipProvider } from "@langchain/macaw-components/Tooltip"
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"

import { AutomationsList, type AutomationsFilter } from "./AutomationsList"

const viewer = vi.hoisted(() => ({ user_id: "me", is_admin: true }))

vi.mock("@tanstack/react-router", () => ({
  Link: ({
    to,
    params = {},
    ...props
  }: React.ComponentProps<"a"> & {
    to: string
    params?: Record<string, string>
  }) => (
    <a
      {...props}
      href={to.replace(/\$(\w+)/g, (segment, key) => params[key] ?? segment)}
    />
  ),
  useNavigate: () => vi.fn(),
}))
vi.mock("@/lib/session", () => ({
  useSession: () => ({ data: viewer }),
}))
vi.mock("@/lib/optimistic", () => ({ usePendingVariables: () => [] }))
vi.mock("@/features/agents/lib/queries", () => ({
  agentMutationKeys: { updateSchedule: ["update"] },
  useAgentSchedules: () => ({
    data: [
      {
        id: "mine",
        name: "My automation",
        ownerId: "me",
        createdBy: "alice",
        enabled: true,
        lastThreadId: "latest-thread",
        triggers: [],
      },
      {
        id: "theirs",
        name: "Their automation",
        ownerId: "them",
        createdBy: "bob",
        enabled: false,
        lastError: "Run failed",
        triggers: [],
      },
      {
        id: "system",
        name: "System automation",
        ownerId: "me",
        system: true,
        enabled: true,
        triggers: [],
      },
    ],
    isLoading: false,
  }),
  useTriggerAgentSchedule: () => ({}),
  useUpdateAgentSchedule: () => ({}),
}))
vi.mock("./AutomationRuns", () => ({ AutomationRuns: () => null }))
vi.mock("./AutomationTemplates", () => ({ AutomationTemplates: () => null }))

afterEach(() => {
  cleanup()
  viewer.is_admin = true
})

function TestAutomations({
  initialFilter = "mine",
  initialOwner,
}: {
  initialFilter?: AutomationsFilter
  initialOwner?: string
}) {
  const [filter, setFilter] = useState(initialFilter)
  const [owner, setOwner] = useState(initialOwner)
  return (
    <AutomationsList
      tab="automations"
      onTabChange={vi.fn()}
      chosenFilter={filter}
      onFilterChange={(nextFilter) => {
        setFilter(nextFilter)
        setOwner(undefined)
      }}
      ownerId={owner}
      onOwnerChange={setOwner}
    />
  )
}

describe("AutomationsList", () => {
  it("shows the right automations in each admin view", () => {
    render(<TestAutomations />, {
      wrapper: TooltipProvider,
    })
    const panel = screen.getByRole("tabpanel")
    expect(
      screen
        .getByRole("tab", { name: "Automations", selected: true })
        .getAttribute("aria-controls")
    ).toBe(panel.id)
    expect(within(panel).getByText("My automation")).toBeTruthy()
    expect(screen.queryByText("Their automation")).toBeNull()
    expect(screen.queryByText("System automation")).toBeNull()

    fireEvent.click(screen.getByRole("button", { name: "System" }))
    expect(screen.queryByText("My automation")).toBeNull()
    expect(screen.getByText("System automation")).toBeTruthy()

    fireEvent.click(screen.getByRole("button", { name: "All" }))
    expect(screen.getByText("My automation")).toBeTruthy()
    expect(screen.getByText("Their automation")).toBeTruthy()
    expect(screen.getByText("System automation")).toBeTruthy()

    fireEvent.click(screen.getByRole("combobox", { name: "Filter by user" }))
    fireEvent.click(screen.getByRole("option", { name: "bob" }))
    expect(screen.queryByText("My automation")).toBeNull()
    expect(screen.getByText("Their automation")).toBeTruthy()
    expect(screen.queryByText("System automation")).toBeNull()

    fireEvent.click(screen.getByRole("combobox", { name: "Filter by user" }))
    fireEvent.click(screen.getByRole("option", { name: "All users" }))
    expect(screen.getAllByRole("listitem")).toHaveLength(3)

    fireEvent.click(screen.getByRole("button", { name: "Mine" }))
    expect(
      screen.queryByRole("combobox", { name: "Filter by user" })
    ).toBeNull()
    expect(screen.getByText("My automation")).toBeTruthy()
  })

  it("shows a recoverable empty state for a user without automations", () => {
    render(<TestAutomations initialFilter="all" initialOwner="removed" />, {
      wrapper: TooltipProvider,
    })
    expect(screen.getByText("No automations for this user")).toBeTruthy()
  })

  it("keeps member views scoped to their own automations", async () => {
    viewer.is_admin = false
    render(<TestAutomations initialFilter="all" initialOwner="them" />, {
      wrapper: TooltipProvider,
    })
    expect(screen.getByText("My automation")).toBeTruthy()
    expect(screen.queryByText("Their automation")).toBeNull()
    expect(screen.queryByText("System automation")).toBeNull()
    expect(
      screen.queryByRole("combobox", { name: "Filter by user" })
    ).toBeNull()

    const row = within(screen.getByRole("listitem"))
    expect(row.getByRole("button", { name: "Run now" }).textContent).toBe(
      "Run now"
    )
    expect(screen.queryByRole("menuitem", { name: "Pause" })).toBeNull()

    fireEvent.keyDown(row.getByRole("button", { name: /more actions/i }), {
      key: "ArrowDown",
    })
    expect(await screen.findByRole("menuitem", { name: "Pause" })).toBeTruthy()
    const latestRun = screen.getByRole("menuitem", { name: "Open latest run" })
    expect(latestRun).toBeInstanceOf(HTMLAnchorElement)
    expect(latestRun.getAttribute("href")).toBe("/agents/latest-thread")
  })
})
