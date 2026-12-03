// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { TooltipProvider } from "@langchain/macaw-components/Tooltip"
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"

import { api, type UserPreferences } from "@/lib/api"
import { GeneralSettings } from "./GeneralSettings"
import { KeyboardShortcutSettings } from "./KeyboardShortcutSettings"

vi.mock("@/lib/theme", () => ({
  useTheme: () => ({ theme: "system", setTheme: vi.fn() }),
}))

async function whenEnabled(button: HTMLElement) {
  await waitFor(() => expect(button.getAttribute("aria-disabled")).toBeNull())
  return button
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

it("saves follow-up behavior without changing other preferences", async () => {
  let stored: UserPreferences = {
    default_visibility: "private",
    follow_up_behavior: "queue",
    auto_show_changes: true,
  }
  vi.spyOn(api, "getMyPreferences").mockImplementation(async () => stored)
  const save = vi
    .spyOn(api, "saveMyPreferences")
    .mockImplementation(async (value) => {
      stored = value
      return value
    })
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  render(
    <QueryClientProvider client={client}>
      <GeneralSettings />
    </QueryClientProvider>,
    { wrapper: TooltipProvider }
  )
  const followUp = screen.getByRole("combobox", { name: "Follow-up behavior" })
  await waitFor(() => expect(followUp.hasAttribute("disabled")).toBe(false))
  expect(save).not.toHaveBeenCalled()
  fireEvent.click(followUp)
  const steer = await screen.findByRole("option", { name: "Steer" })
  fireEvent.pointerDown(steer)
  fireEvent.click(steer)
  await waitFor(() =>
    expect(save.mock.lastCall?.[0]).toEqual({
      default_visibility: "private",
      follow_up_behavior: "steer",
      auto_show_changes: true,
    })
  )
})

it.each([
  {
    platform: "MacIntel",
    modifiers: { metaKey: true },
    defaultShortcut: "⌘⇧O",
  },
  {
    platform: "Win32",
    modifiers: { ctrlKey: true },
    defaultShortcut: "Ctrl Shift O",
  },
])(
  "shows $platform shortcuts, replaces aliases, and restores defaults",
  async ({ platform, modifiers, defaultShortcut }) => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue(platform)
    let bindings: Record<string, string> = {}
    const setKeyboardShortcut = vi.fn(
      async (id: string, shortcut: string | null) => {
        bindings = shortcut ? { [id]: shortcut } : {}
        return { ok: true, bindings }
      }
    )
    vi.stubGlobal("openSweDesktop", {
      getKeyboardShortcuts: async () => ({ bindings, native: [] }),
      setKeyboardShortcut,
      setKeyboardShortcutCapture: async () => undefined,
    })
    render(<KeyboardShortcutSettings />, { wrapper: TooltipProvider })
    const change = await screen.findByRole("button", {
      name: "Change shortcut for New Thread",
    })
    expect(change.parentElement?.textContent).toContain(defaultShortcut)
    await act(async () => {
      fireEvent.click(change)
    })
    const recorder = screen.getByRole("button", {
      name: "Press shortcut for New Thread",
    })
    fireEvent.keyDown(recorder, { key: "k", ...modifiers })
    expect(screen.getByRole("alert").textContent).toContain(
      "Search Commands and Threads"
    )
    expect(setKeyboardShortcut).not.toHaveBeenCalled()
    fireEvent.keyDown(recorder, { key: "F4" })
    const reset = await screen.findByRole("button", {
      name: "Reset shortcut for New Thread",
    })
    expect(change.parentElement?.textContent).toContain("F4")
    expect(change.parentElement?.textContent).not.toContain(defaultShortcut)
    expect(setKeyboardShortcut).toHaveBeenLastCalledWith("new-thread", "f4")
    fireEvent.click(await whenEnabled(reset))
    await waitFor(() =>
      expect(
        screen.queryByRole("button", { name: "Reset shortcut for New Thread" })
      ).toBeNull()
    )
    expect(change.parentElement?.textContent).toContain(defaultShortcut)
  }
)

it("reuses shortcuts across separate inputs without taking over text editing", async () => {
  const bindings: Record<string, string> = {}
  const setKeyboardShortcut = vi.fn(async (id: string, shortcut: string) => {
    bindings[id] = shortcut
    return { ok: true, bindings: { ...bindings } }
  })
  vi.stubGlobal("openSweDesktop", {
    getKeyboardShortcuts: async () => ({ bindings, native: [] }),
    setKeyboardShortcut,
    setKeyboardShortcutCapture: async () => undefined,
  })
  render(<KeyboardShortcutSettings />, { wrapper: TooltipProvider })
  for (const [label, keys, error] of [
    ["Next Find Match", { key: "e" }, "Use a function key"],
    [
      "Submit Comment, Reply, or Review Form",
      { key: "Backspace", altKey: true },
      "standard text editing",
    ],
    [
      "Switch Follow-up Behavior for One Message",
      { key: "Enter", ctrlKey: true, shiftKey: true },
      null,
    ],
    ["Send Message", { key: "Enter", ctrlKey: true }, null],
  ] as const) {
    const change = await whenEnabled(
      await screen.findByRole("button", {
        name: `Change shortcut for ${label}`,
      })
    )
    await act(async () => {
      fireEvent.click(change)
    })
    const recorder = screen.getByRole("button", {
      name: `Press shortcut for ${label}`,
    })
    fireEvent.keyDown(recorder, keys)
    expect(screen.queryByRole("alert")?.textContent ?? "").toContain(
      error ?? ""
    )
    if (error) fireEvent.keyDown(recorder, { key: "Escape" })
  }
  expect(setKeyboardShortcut.mock.calls).toEqual([
    ["composer-alternate-send", "mod+shift+enter"],
    ["composer-send", "mod+enter"],
  ])
})

it("cancels shortcut recording when the desktop window loses focus", async () => {
  const capture = vi.fn(async (_recording: boolean) => undefined)
  vi.stubGlobal("openSweDesktop", {
    getKeyboardShortcuts: async () => ({ bindings: {}, native: [] }),
    setKeyboardShortcut: vi.fn(),
    setKeyboardShortcutCapture: capture,
  })
  render(<KeyboardShortcutSettings />, { wrapper: TooltipProvider })
  fireEvent.click(
    await screen.findByRole("button", {
      name: "Change shortcut for New Thread",
    })
  )
  expect(screen.getByRole("status").textContent).toContain(
    "press Esc to cancel"
  )
  fireEvent.blur(window)
  expect(screen.queryByRole("status")).toBeNull()
  expect(capture.mock.calls).toEqual([[true], [false]])
})
