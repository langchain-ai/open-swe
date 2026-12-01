/** @vitest-environment jsdom */

import { TooltipProvider } from "@langchain/macaw-components/Tooltip"
import { cleanup, fireEvent, render, screen } from "@testing-library/react"
import { renderToStaticMarkup } from "react-dom/server"
import { afterEach, describe, expect, it, vi } from "vitest"

import { AutomationEditor } from "./AutomationEditor"
import type { ModelSelection } from "@/features/agents/lib/provider/useModelOptions"
import type { ModelOption } from "@/lib/api"
import { localTimeZone } from "@/features/automations/lib/cron"
import { useSession } from "@/lib/session"

const mocks = vi.hoisted(() => ({
  createMutate: vi.fn(),
  updateMutate: vi.fn(),
  triggerMutate: vi.fn(),
  navigate: vi.fn(),
  triggerPending: false,
  models: [] as ModelOption[],
  defaultSelection: null as ModelSelection | null,
  repositories: [] as Array<{
    full_name: string
    private: boolean
    archived: boolean
  }>,
}))

vi.mock("@tanstack/react-router", () => ({
  Link: ({
    children,
    to,
    params,
    ...props
  }: {
    children?: React.ReactNode
    to: string
    params?: { threadId: string }
  }) => (
    <a {...props} href={to.replace("$threadId", params?.threadId ?? "")}>
      {children}
    </a>
  ),
  useNavigate: () => mocks.navigate,
}))
vi.mock("@/features/agents/lib/queries", () => ({
  useCreateAgentSchedule: () => ({
    error: null,
    isPending: false,
    mutate: mocks.createMutate,
  }),
  useDeleteAgentSchedule: () => ({
    error: null,
    isPending: false,
    mutate: vi.fn(),
  }),
  useUpdateAgentSchedule: () => ({
    error: null,
    isPending: false,
    mutate: mocks.updateMutate,
  }),
  useTriggerAgentSchedule: () => ({
    isPending: mocks.triggerPending,
    mutate: mocks.triggerMutate,
  }),
}))
vi.mock("@/features/agents/lib/provider/useModelOptions", () => ({
  useModelOptions: () => ({
    models: mocks.models,
    defaultSelection: mocks.defaultSelection,
  }),
}))
vi.mock("@/features/automations/lib/useUnsavedChangesWarning", () => ({
  useUnsavedChangesWarning: () => vi.fn(),
}))
vi.mock("@/lib/profile", () => ({
  useRepos: () => ({ data: { repositories: mocks.repositories } }),
}))
vi.mock("@/lib/session", () => ({
  useSession: vi.fn(),
}))
vi.mock("@/lib/slack-channels", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/slack-channels")>()),
  useSlackChannelDirectory: () => ({
    data: undefined,
    isLoading: false,
    isError: false,
  }),
}))
vi.mock("@/features/settings/components/RepoSelector", () => ({
  RepoSelector: ({
    onRepoChange,
    placeholder,
  }: {
    onRepoChange: (repo: string | null) => void
    placeholder: string
  }) => <button onClick={() => onRepoChange("acme/oss")}>{placeholder}</button>,
}))
vi.mock("@/features/automations/components/AutomationRuns", () => ({
  AutomationRuns: () => <div />,
}))
vi.mock(
  "@/features/automations/components/TriggerFields",
  async (importOriginal) => ({
    ...(await importOriginal<
      typeof import("@/features/automations/components/TriggerFields")
    >()),
    TriggerKindMenu: ({
      onChange,
    }: {
      onChange: (kind: "github" | "linear") => void
    }) => (
      <>
        <button onClick={() => onChange("github")}>Use GitHub event</button>
        <button onClick={() => onChange("linear")}>Use Linear issue</button>
      </>
    ),
  })
)

/** Adds a trigger with the + button and switches it to `kind` in its type menu. */
function addTrigger(kind: "GitHub event" | "Linear issue") {
  fireEvent.click(screen.getByRole("button", { name: "Add trigger" }))
  fireEvent.click(
    screen.getAllByRole("button", { name: `Use ${kind}` }).at(-1)!
  )
}
vi.mock("@/features/agents/components/ModelPicker", () => ({
  ModelPicker: () => <div />,
}))
const ORIGINAL_TZ = process.env.TZ

/** Runs the test as a viewer whose browser is in `timezone`. */
function viewInTimeZone(timezone: string) {
  process.env.TZ = timezone
}

afterEach(() => {
  if (ORIGINAL_TZ === undefined) delete process.env.TZ
  else process.env.TZ = ORIGINAL_TZ
  cleanup()
  vi.restoreAllMocks()
  vi.clearAllMocks()
  mocks.triggerPending = false
  mocks.repositories = []
  mocks.models = []
  mocks.defaultSelection = null
})

const TEMPLATE = {
  id: "nightly",
  name: "Nightly",
  description: "",
  prompt: "Check dependencies",
  schedule: "0 9 * * *",
  icon: (() => null) as never,
}

function signInAsAdmin() {
  vi.mocked(useSession).mockReturnValue({
    data: { is_admin: true },
  } as unknown as ReturnType<typeof useSession>)
}

const SCHEDULE = {
  id: "sched_1",
  name: "Nightly",
  prompt: "Check dependencies",
  schedule: "0 9 * * *",
  triggers: [{ id: "trigger_1", kind: "schedule" as const, cron: "0 9 * * *" }],
  scope: "system" as const,
  adminThread: false,
  model: "Default",
  enabled: false,
}

describe("AutomationEditor", () => {
  it("keeps legacy schedules in UTC and their hidden model when another field is edited", () => {
    viewInTimeZone("Europe/London")
    signInAsAdmin()
    mocks.models = [
      {
        id: "google_genai:gemini-4-neon",
        label: "Gemini 4 Neon",
        efforts: ["high"],
        default_effort: "high",
        supports_images: true,
        hidden: true,
      },
    ]
    mocks.defaultSelection = { modelId: "openai:gpt-6.1-sol", effort: "low" }
    render(
      <AutomationEditor
        mode="edit"
        schedule={{
          ...SCHEDULE,
          model: "google_genai:gemini-4-neon",
          effort: "high",
          system: true,
        }}
      />,
      {
        wrapper: TooltipProvider,
      }
    )

    expect(
      screen.getByRole("combobox", { name: "Time zone" }).textContent
    ).toContain("UTC")
    fireEvent.change(screen.getByLabelText("Automation name"), {
      target: { value: "Renamed" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }))

    expect(mocks.updateMutate.mock.calls[0]?.[0].body).toMatchObject({
      triggers: [{ kind: "schedule", cron: "0 9 * * *", timezone: "UTC" }],
      model_id: "google_genai:gemini-4-neon",
      effort: "high",
    })
  })

  it("edits one schedule's time zone without changing another trigger's zone or cron", () => {
    viewInTimeZone("Europe/London")
    signInAsAdmin()
    render(
      <AutomationEditor
        mode="edit"
        schedule={{
          ...SCHEDULE,
          triggers: [
            {
              id: "morning",
              kind: "schedule",
              cron: "0 9 * * *",
              timezone: "America/New_York",
            },
            {
              id: "monthly",
              kind: "schedule",
              cron: "30 2 1 * *",
              timezone: "Asia/Kolkata",
            },
          ],
        }}
      />,
      { wrapper: TooltipProvider }
    )

    // A zone saved elsewhere stays selected, and offered, until the viewer picks another.
    const [morning] = screen.getAllByRole("combobox", { name: "Time zone" })
    expect(morning!.textContent).toMatch(/E[SD]T/)
    fireEvent.click(morning!)
    fireEvent.click(
      screen.getByRole("option", { name: /Your time zone \(Europe\/London\)/ })
    )
    // Picking their own zone leaves the picker in place, so it can be changed back.
    expect(morning!.textContent).toMatch(/GMT|BST/)
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }))

    expect(mocks.updateMutate.mock.calls[0]?.[0].body.triggers).toEqual([
      { kind: "schedule", cron: "0 9 * * *", timezone: "Europe/London" },
      { kind: "schedule", cron: "30 2 1 * *", timezone: "Asia/Kolkata" },
    ])
  })

  it("keeps a schedule's time when its frequency changes and back", () => {
    signInAsAdmin()
    render(
      <AutomationEditor
        mode="edit"
        schedule={{
          ...SCHEDULE,
          triggers: [
            {
              id: "afternoon",
              kind: "schedule",
              cron: "30 14 * * *",
              timezone: "UTC",
            },
          ],
        }}
      />,
      { wrapper: TooltipProvider }
    )

    const repeats = screen.getByRole("combobox", { name: "Repeats" })
    fireEvent.click(repeats)
    fireEvent.click(screen.getByRole("option", { name: "Hourly" }))
    fireEvent.click(repeats)
    fireEvent.click(screen.getByRole("option", { name: "Custom (cron)" }))
    fireEvent.click(repeats)
    fireEvent.click(screen.getByRole("option", { name: "Daily" }))
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }))

    expect(mocks.updateMutate.mock.calls[0]?.[0].body.triggers).toEqual([
      { kind: "schedule", cron: "30 14 * * *", timezone: "UTC" },
    ])
  })

  it("runs a saved automation, including a paused one, and opens its thread", () => {
    signInAsAdmin()
    mocks.triggerMutate.mockImplementationOnce(
      (
        _id: string,
        options: { onSuccess: (result: { thread_id: string }) => void }
      ) => options.onSuccess({ thread_id: "run_1" })
    )
    render(<AutomationEditor mode="edit" schedule={SCHEDULE} />, {
      wrapper: TooltipProvider,
    })

    fireEvent.click(screen.getByRole("button", { name: "Run now" }))

    expect(mocks.triggerMutate.mock.calls[0]?.[0]).toBe("sched_1")
    expect(mocks.navigate).toHaveBeenCalledWith({
      to: "/agents/$threadId",
      params: { threadId: "run_1" },
    })
  })

  it("requires saving edits before running and prevents duplicate runs", () => {
    signInAsAdmin()
    const { rerender } = render(
      <AutomationEditor mode="edit" schedule={SCHEDULE} />,
      { wrapper: TooltipProvider }
    )
    fireEvent.change(screen.getByLabelText("Automation name"), {
      target: { value: "Changed" },
    })
    const run = screen.getByRole("button", {
      name: "Run now",
    }) as HTMLButtonElement
    expect(run.disabled).toBe(true)
    fireEvent.click(run)
    expect(mocks.triggerMutate).not.toHaveBeenCalled()

    fireEvent.change(screen.getByLabelText("Automation name"), {
      target: { value: SCHEDULE.name },
    })
    expect(run.disabled).toBe(false)
    mocks.triggerPending = true
    rerender(<AutomationEditor mode="edit" schedule={SCHEDULE} />)
    expect(
      (screen.getByRole("button", { name: "Starting…" }) as HTMLButtonElement)
        .disabled
    ).toBe(true)
  })

  it("offers system automations and admin threads only to admins", () => {
    vi.mocked(useSession).mockReturnValue({
      data: { is_admin: true },
    } as unknown as ReturnType<typeof useSession>)

    const adminMarkup = renderToStaticMarkup(
      <TooltipProvider>
        <AutomationEditor mode="create" />
      </TooltipProvider>
    )

    // An admin's own automation may be an admin thread too, not only a system one.
    expect(adminMarkup).toContain("System automation")
    expect(adminMarkup).toContain("Run as admin thread")

    vi.mocked(useSession).mockReturnValue({
      data: { is_admin: false },
    } as unknown as ReturnType<typeof useSession>)

    const memberMarkup = renderToStaticMarkup(
      <TooltipProvider>
        <AutomationEditor mode="create" />
      </TooltipProvider>
    )

    expect(memberMarkup).not.toContain("System automation")
    expect(memberMarkup).not.toContain("Run as admin thread")
    expect(memberMarkup).toContain("Auto")
    expect(memberMarkup).not.toContain("tokens")
    expect(memberMarkup).not.toContain("Save changes")
  })

  it("explains Slack history access when choosing the automation owner", () => {
    signInAsAdmin()
    render(<AutomationEditor mode="create" template={TEMPLATE} />, {
      wrapper: TooltipProvider,
    })

    expect(screen.getByText(/Personal runs are private/)).toBeTruthy()
    fireEvent.click(screen.getByRole("checkbox", { name: "System automation" }))
    expect(screen.getByText(/Scheduled and test runs of system/)).toBeTruthy()
    expect(screen.getByText(/workspace bot must have access/)).toBeTruthy()
    fireEvent.click(screen.getByRole("checkbox", { name: "System automation" }))
    fireEvent.click(screen.getByRole("button", { name: "Create" }))
    expect(mocks.createMutate.mock.calls[0]?.[0].system).toBe(false)
  })

  it("shows a saved automation error and its latest run separately", () => {
    signInAsAdmin()
    render(
      <AutomationEditor
        mode="edit"
        schedule={{
          ...SCHEDULE,
          lastError: "Permission denied",
          lastThreadId: "previous-run",
        }}
      />,
      { wrapper: TooltipProvider }
    )

    expect(screen.getByText("Latest automation error")).toBeTruthy()
    expect(screen.getByText("Permission denied")).toBeTruthy()
    expect(
      screen.getByRole("link", { name: "Open latest run" }).getAttribute("href")
    ).toBe("/agents/previous-run")
  })

  it("saves a GitHub trigger with its own repository and branch filters beside the schedule", () => {
    signInAsAdmin()
    render(
      <AutomationEditor
        mode="edit"
        schedule={{
          id: "sched_1",
          name: "Nightly",
          prompt: "Check dependencies",
          schedule: "0 9 * * *",
          triggers: [{ id: "trigger_1", kind: "schedule", cron: "0 9 * * *" }],
          scope: "system",
          adminThread: false,
          model: "Default",
          enabled: true,
        }}
      />,
      { wrapper: TooltipProvider }
    )

    addTrigger("GitHub event")
    fireEvent.click(screen.getByRole("button", { name: "Choose repository" }))
    // Branch filters are for pull requests, so they show once a PR event is picked.
    expect(screen.queryByLabelText("Base branches")).toBeNull()
    fireEvent.click(screen.getByRole("button", { name: "PR merged" }))
    fireEvent.click(screen.getByRole("button", { name: "PR closed" }))
    fireEvent.change(screen.getByLabelText("Skip head branches"), {
      target: { value: "actions/*\n bot/backend-*-bump-* \n\n" },
    })
    fireEvent.change(screen.getByLabelText("Base branches"), {
      target: { value: "main" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }))

    expect(mocks.updateMutate.mock.calls[0]?.[0].body.triggers).toEqual([
      { kind: "schedule", cron: "0 9 * * *", timezone: "UTC" },
      {
        kind: "github",
        repo: "acme/oss",
        events: ["pull_request.closed", "pull_request.merged"],
        head_branches_exclude: ["actions/*", "bot/backend-*-bump-*"],
        base_branches: ["main"],
      },
    ])
  })

  it("asks to confirm a GitHub trigger on a public repository before saving it", () => {
    mocks.repositories = [
      { full_name: "acme/oss", private: false, archived: false },
    ]
    signInAsAdmin()
    render(<AutomationEditor mode="edit" schedule={SCHEDULE} />, {
      wrapper: TooltipProvider,
    })

    addTrigger("GitHub event")
    fireEvent.click(screen.getByRole("button", { name: "Choose repository" }))
    fireEvent.click(screen.getByRole("button", { name: "Issue opened" }))
    // Anyone can write a public repository's issues, so it can't be saved unconfirmed.
    expect(
      screen.getByText("Confirm this trigger may run on a public repository.")
    ).toBeTruthy()
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }))
    expect(mocks.updateMutate).not.toHaveBeenCalled()

    fireEvent.click(
      screen.getByRole("checkbox", { name: "Allow on this public repository" })
    )
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }))
    expect(mocks.updateMutate.mock.calls[0]?.[0].body.triggers[1]).toEqual({
      kind: "github",
      repo: "acme/oss",
      events: ["issues.opened"],
      head_branches_exclude: [],
      base_branches: [],
      allow_public_repo: true,
    })
  })

  it("keeps a saved GitHub trigger's branch filters when its events change", () => {
    signInAsAdmin()
    render(
      <AutomationEditor
        mode="edit"
        schedule={{
          id: "sched_1",
          name: "Docs",
          prompt: "Update the docs",
          schedule: null,
          triggers: [
            {
              id: "trigger_1",
              kind: "github",
              repo: "acme/oss",
              events: ["pull_request.merged"],
              head_branches_exclude: ["actions/*", "release-[1,2]"],
              base_branches: ["main"],
            },
          ],
          scope: "system",
          adminThread: false,
          model: "Default",
          enabled: true,
        }}
      />,
      { wrapper: TooltipProvider }
    )

    expect(
      (screen.getByLabelText("Skip head branches") as HTMLTextAreaElement).value
    ).toBe("actions/*\nrelease-[1,2]")
    fireEvent.click(screen.getByRole("button", { name: "PR opened" }))
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }))

    expect(mocks.updateMutate.mock.calls[0]?.[0].body.triggers).toEqual([
      {
        kind: "github",
        repo: "acme/oss",
        events: ["pull_request.opened", "pull_request.merged"],
        head_branches_exclude: ["actions/*", "release-[1,2]"],
        base_branches: ["main"],
      },
    ])
  })

  it("refuses to save more branch patterns than the server takes", () => {
    signInAsAdmin()
    render(
      <AutomationEditor
        mode="edit"
        schedule={{
          id: "sched_1",
          name: "Docs",
          prompt: "Update the docs",
          schedule: null,
          triggers: [
            {
              id: "trigger_1",
              kind: "github",
              repo: "acme/oss",
              events: ["pull_request.merged"],
            },
          ],
          scope: "system",
          adminThread: false,
          model: "Default",
          enabled: true,
        }}
      />,
      { wrapper: TooltipProvider }
    )

    fireEvent.change(screen.getByLabelText("Base branches"), {
      target: {
        value: Array.from({ length: 21 }, (_, i) => `release-${i}`).join("\n"),
      },
    })

    expect(
      screen.getByText("Base branches takes at most 20 patterns.")
    ).toBeTruthy()
    expect(
      (
        screen.getByRole("button", {
          name: "Save changes",
        }) as HTMLButtonElement
      ).disabled
    ).toBe(true)
  })

  it("saves a Linear trigger with its team and filters", () => {
    signInAsAdmin()
    render(<AutomationEditor mode="create" template={TEMPLATE} />, {
      wrapper: TooltipProvider,
    })

    addTrigger("Linear issue")
    fireEvent.change(screen.getByLabelText("Team key"), {
      target: { value: "eng" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Label added" }))
    fireEvent.change(screen.getByLabelText("Labels"), {
      target: { value: "agent-fix, p1" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Create" }))

    // A new automation's schedule runs in its creator's own time zone.
    expect(mocks.createMutate.mock.calls[0]?.[0].triggers).toEqual([
      { kind: "schedule", cron: "0 9 * * *", timezone: localTimeZone() },
      {
        kind: "linear",
        team: "ENG",
        events: ["issue.labeled"],
        labels: ["agent-fix", "p1"],
        project: null,
        max_runs_per_hour: null,
      },
    ])
  })
})
