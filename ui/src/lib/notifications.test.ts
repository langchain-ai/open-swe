/** @vitest-environment jsdom */

import { renderHook } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import type { AgentThread } from "@/features/agents/lib/types"
import {
  RunCompletions,
  useRunCompletionNotifier,
} from "@/features/agents/lib/useRunCompletionNotifier"
import {
  NOTIFICATIONS_PREF_KEY,
  showRunNotification,
} from "@/lib/notifications"

class FakeNotification {
  static permission: NotificationPermission = "granted"
  static instances: Array<FakeNotification> = []

  onclick: (() => void) | null = null
  close = vi.fn()

  constructor(
    readonly title: string,
    readonly options?: NotificationOptions
  ) {
    FakeNotification.instances.push(this)
  }
}

const thread: AgentThread = {
  id: "thread-123",
  title: "Fix notifications",
  repo: "open-swe",
  repoFullName: "langchain-ai/open-swe",
  branch: "main",
  model: "test-model",
  status: "finished",
  viewed: false,
  createdAt: 1,
  updatedAt: 2,
  messages: [],
}

beforeEach(() => {
  vi.stubGlobal("Notification", FakeNotification)
  vi.stubGlobal("localStorage", {
    getItem: vi.fn((key: string) =>
      key === NOTIFICATIONS_PREF_KEY ? "true" : null
    ),
  })
})

afterEach(() => {
  FakeNotification.instances = []
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe("showRunNotification", () => {
  it("opens the completed thread when the notification is clicked", () => {
    const focus = vi.spyOn(window, "focus").mockImplementation(() => {})
    const openThread = vi.fn()

    showRunNotification(thread, openThread)

    expect(FakeNotification.instances).toHaveLength(1)
    const notification = FakeNotification.instances[0]
    if (!notification) throw new Error("Notification was not created")
    notification.onclick?.()

    expect(focus).toHaveBeenCalledOnce()
    expect(openThread).toHaveBeenCalledOnce()
    expect(openThread).toHaveBeenCalledWith("thread-123")
    expect(notification.close).toHaveBeenCalledOnce()
  })
})

describe("useRunCompletionNotifier", () => {
  it.each(["finished", "error", "interrupted"] as const)(
    "keeps Slack threads quiet on %s while dashboard threads still notify",
    (status) => {
      const slack: AgentThread = {
        ...thread,
        id: "slack-thread",
        source: "slack",
        status: "running",
      }
      const dashboard: AgentThread = {
        ...thread,
        source: "dashboard",
        status: "running",
      }
      const openThread = vi.fn()
      const completions = new RunCompletions()
      const { rerender } = renderHook(
        (threads: Array<AgentThread>) =>
          useRunCompletionNotifier(completions, threads, undefined, openThread),
        { initialProps: [slack, dashboard] }
      )

      rerender([
        { ...slack, status },
        { ...dashboard, status },
      ])

      expect(FakeNotification.instances).toHaveLength(1)
      expect(FakeNotification.instances[0]?.options?.tag).toBe(
        `run-${dashboard.id}`
      )
    }
  )

  it("notifies for the open thread while another app has focus", () => {
    vi.spyOn(document, "hasFocus").mockReturnValue(false)
    const running: AgentThread = { ...thread, status: "running" }
    const completions = new RunCompletions()
    const { rerender } = renderHook(
      (threads: Array<AgentThread>) =>
        useRunCompletionNotifier(completions, threads, thread.id, vi.fn()),
      { initialProps: [running] }
    )

    rerender([{ ...running, status: "finished" }])

    expect(FakeNotification.instances).toHaveLength(1)
  })

  it("notifies for the coordinator but keeps independently listed workers quiet", () => {
    const coordinator: AgentThread = {
      ...thread,
      status: "running",
      taskMembership: { role: "coordinator", taskId: "task-123" },
    }
    const worker: AgentThread = {
      ...thread,
      id: "worker-123",
      status: "running",
      taskMembership: {
        role: "worker",
        taskId: "task-123",
        coordinatorThreadId: coordinator.id,
      },
    }
    const openThread = vi.fn()
    const completions = new RunCompletions()
    const { rerender } = renderHook(
      (threads: Array<AgentThread>) =>
        useRunCompletionNotifier(completions, threads, undefined, openThread),
      { initialProps: [coordinator, worker] }
    )

    rerender([
      { ...coordinator, status: "finished" },
      { ...worker, status: "finished" },
    ])

    expect(FakeNotification.instances).toHaveLength(1)
    expect(FakeNotification.instances[0]?.options?.tag).toBe(
      `run-${coordinator.id}`
    )
  })

  it("announces each run seen running once, whatever stale copies the lists read back", () => {
    const completions = new RunCompletions()
    const openThread = vi.fn()
    const sidebar = renderHook(
      (threads: Array<AgentThread>) =>
        useRunCompletionNotifier(completions, threads, undefined, openThread),
      { initialProps: [{ ...thread, latestRunId: "run-1" }] }
    )
    const folder = renderHook(
      (threads: Array<AgentThread>) =>
        useRunCompletionNotifier(completions, threads, undefined, openThread),
      { initialProps: [{ ...thread, latestRunId: "run-1" }] }
    )
    const read = (
      list: typeof sidebar,
      status: AgentThread["status"],
      latestRunId: string,
      updatedAt = 3
    ) => list.rerender([{ ...thread, status, latestRunId, updatedAt }])

    read(sidebar, "running", "run-1")
    read(sidebar, "finished", "run-1", 4)
    read(sidebar, "running", "run-1")
    read(sidebar, "error", "run-1")
    expect(FakeNotification.instances).toHaveLength(0)

    read(sidebar, "running", "run-2", 4)
    read(folder, "finished", "run-1", 4)
    read(sidebar, "finished", "run-2", 4)
    read(folder, "finished", "run-2", 4)
    expect(FakeNotification.instances).toHaveLength(1)

    read(sidebar, "finished", "run-3", 4)
    expect(FakeNotification.instances).toHaveLength(1)

    read(folder, "running", "run-4", 5)
    read(sidebar, "finished", "run-4", 5)
    expect(FakeNotification.instances).toHaveLength(2)
  })

  it("credits each list's alert to the run that list saw running", () => {
    const completions = new RunCompletions()
    const openThread = vi.fn()
    const mount = () =>
      renderHook(
        (threads: Array<AgentThread>) =>
          useRunCompletionNotifier(completions, threads, undefined, openThread),
        { initialProps: [] as Array<AgentThread> }
      )
    const pinned = mount()
    const folder = mount()
    const alerts = () => FakeNotification.instances.length
    const read = (
      list: typeof pinned,
      status: AgentThread["status"],
      latestRunId: string
    ) => list.rerender([{ ...thread, status, latestRunId }])

    read(pinned, "finished", "run-2")
    read(pinned, "running", "run-2")
    read(folder, "finished", "run-1")
    expect(alerts()).toBe(0)
    read(pinned, "finished", "run-3")
    expect(alerts()).toBe(1)

    read(pinned, "running", "run-3")
    read(pinned, "running", "run-4")
    read(folder, "finished", "run-0")
    expect(alerts()).toBe(1)
    read(folder, "finished", "run-4")
    read(pinned, "finished", "run-4")
    expect(alerts()).toBe(2)

    read(pinned, "running", "run-4")
    read(pinned, "error", "run-4")
    read(pinned, "finished", "run-5")
    expect(alerts()).toBe(2)

    read(pinned, "running", "run-5")
    read(pinned, "running", "run-6")
    read(pinned, "finished", "run-5")
    expect(alerts()).toBe(2)
    read(pinned, "finished", "run-6")
    expect(alerts()).toBe(3)
  })

  it.each([
    ["the list that saw it running", true],
    ["another list", false],
  ])("announces a follow-up once when %s reads its end first", (_, first) => {
    const completions = new RunCompletions()
    const openThread = vi.fn()
    const mount = () =>
      renderHook(
        (threads: Array<AgentThread>) =>
          useRunCompletionNotifier(completions, threads, undefined, openThread),
        { initialProps: [] as Array<AgentThread> }
      )
    const pinned = mount()
    const folder = mount()
    const read = (
      list: typeof pinned,
      status: AgentThread["status"],
      latestRunId: string
    ) => list.rerender([{ ...thread, status, latestRunId }])

    read(pinned, "finished", "run-1")
    read(folder, "finished", "run-1")
    read(pinned, "running", "run-1")
    const [a, b] = first ? [pinned, folder] : [folder, pinned]
    read(a, "finished", "run-2")
    expect(FakeNotification.instances).toHaveLength(first ? 1 : 0)
    read(pinned, "running", "run-1")
    read(b, "finished", "run-2")
    expect(FakeNotification.instances).toHaveLength(1)
  })
})
