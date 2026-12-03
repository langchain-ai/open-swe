import { useSyncExternalStore } from "react"

import type { DesktopShortcutSettings } from "@/desktop"
import { DesktopShortcutKey, useShortcutLabel } from "@/lib/hotkeys"

export const DESKTOP_SHORTCUT_GROUPS = {
  General: {
    "new-thread": ["New Thread", "mod+n", "mod+shift+o"],
    "search-commands": ["Search Commands and Threads", "mod+k"],
    "open-settings": ["Open Settings", "mod+,"],
    "show-keyboard-shortcuts": ["Show Keyboard Shortcuts", "mod+/", "?"],
    "toggle-theme": ["Toggle Color Theme"],
  },
  Navigation: {
    "history-back": ["Go Back", "mod+["],
    "history-forward": ["Go Forward", "mod+]"],
    "previous-thread": ["Previous Thread", "mod+alt+arrowup"],
    "next-thread": ["Next Thread", "mod+alt+arrowdown"],
    "open-threads": ["Open Threads"],
    "open-skills": ["Open Skills"],
    "open-automations": ["Open Automations"],
    "open-reviews": ["Open Reviews"],
    "connections-search": ["Search Integrations", "mod+f"],
  },
  Workspace: {
    "toggle-sidebar": ["Toggle Sidebar", "mod+b"],
    "toggle-work-panel": ["Toggle Work Panel", "mod+alt+b"],
    "toggle-changes": ["Toggle Changes", "mod+d"],
    "toggle-terminal": ["Toggle Terminal", "mod+j", "ctrl+`"],
    "panel-open-files": ["Open Files from the Work Panel", "f"],
    "panel-open-browser": ["Open Browser from the Work Panel", "b"],
    "panel-open-app": ["Open App from the Work Panel", "a"],
  },
  Thread: {
    "copy-thread-reference": ["Copy Thread ID or PR Link", "mod+shift+c"],
    "pin-thread": ["Pin or Unpin Thread", "mod+shift+p"],
    "archive-thread": ["Archive or Unarchive Thread", "mod+shift+s"],
    "conversation-find": ["Find in Conversation", "mod+f"],
  },
  Composer: {
    "composer-send": ["Send Message", "enter"],
    "composer-new-line": ["Insert New Line", "shift+enter"],
    "composer-alternate-send": [
      "Switch Follow-up Behavior for One Message",
      "mod+enter",
    ],
    "composer-stop-run": ["Stop Active Run", "escape"],
    "composer-previous-prompt": ["Recall Previous Message", "arrowup"],
    "composer-next-prompt": ["Recall Next Message", "arrowdown"],
    "open-model-picker": ["Choose Model", "mod+shift+m"],
  },
  "Pull Request": {
    "review-next-file": ["Next File", "j"],
    "review-previous-file": ["Previous File", "k"],
    "review-next-note": ["Next Finding or Open Conversation", "n"],
    "review-previous-note": ["Previous Finding or Open Conversation", "p"],
    "review-toggle-viewed": ["Mark File Viewed and Go to the Next", "v"],
    "review-collapse-file": ["Collapse or Expand File", "x"],
    "review-wrap": ["Wrap Long Lines", "w"],
    "review-focus-chat": ["Focus Chat", "mod+;"],
    "review-submit": ["Review Changes", "shift+r"],
    "review-toggle-navigator": ["Show or Hide File List", "f"],
    "review-diff-style": ["Switch Between Unified and Split Diffs", "shift+d"],
    "review-find": ["Find in Files and Changes", "mod+f"],
    "review-find-next": ["Next Find Match", "mod+g"],
    "review-find-previous": ["Previous Find Match", "mod+shift+g"],
    "review-top": ["Go to Top of Diff", "g"],
    "review-ask-selection": ["Ask Robin About Selected Code", "a"],
    "review-ask-lines": ["Ask Robin from a Diff Comment", "mod+enter"],
    "review-add-line-comment": [
      "Add Review Comment from a Diff Comment",
      "mod+shift+enter",
    ],
    "submit-comment": ["Submit Comment, Reply, or Review Form", "mod+enter"],
  },
} satisfies Record<string, Record<string, [string, ...string[]]>>

export interface ShortcutEntry {
  id: string
  label: string
  shortcuts: ReadonlyArray<string>
}

const COMPOSER_INPUT_SHORTCUTS = new Set([
  "composer-send",
  "composer-new-line",
  "composer-alternate-send",
])

const COMMENT_INPUT_SHORTCUTS = new Set([
  "review-ask-lines",
  "review-add-line-comment",
  "submit-comment",
])

export const LOCAL_FORM_SHORTCUTS = new Set([
  ...COMPOSER_INPUT_SHORTCUTS,
  ...COMMENT_INPUT_SHORTCUTS,
  "composer-stop-run",
  "composer-previous-prompt",
  "composer-next-prompt",
  "review-find",
  "review-find-next",
  "review-find-previous",
  "conversation-find",
  "connections-search",
])

const SETTINGS_FIND = "connections-search"
const OTHER_FIND = new Set([
  "conversation-find",
  "review-find",
  "review-find-next",
  "review-find-previous",
])

const RESERVED_EDIT_SHORTCUTS: ShortcutEntry = {
  id: "system",
  label: "standard editing or window controls",
  shortcuts: [
    "mod+z",
    "mod+shift+z",
    "mod+x",
    "mod+c",
    "mod+v",
    "mod+a",
    "mod+h",
    "mod+alt+h",
    "mod+m",
    "mod+alt+m",
  ],
}

export class DesktopShortcutCatalog {
  static sections(settings: DesktopShortcutSettings) {
    const groups: Array<[string, ReadonlyArray<ShortcutEntry>]> = []
    for (const [group, commands] of Object.entries(DESKTOP_SHORTCUT_GROUPS)) {
      groups.push([
        group,
        Object.entries(commands).map(([id, [label, ...shortcuts]]) => ({
          id,
          label,
          shortcuts,
        })),
      ])
    }
    if (settings.native.length) groups.push(["Desktop", settings.native])
    return groups
  }

  static effective(entry: ShortcutEntry, settings: DesktopShortcutSettings) {
    const custom = settings.bindings[entry.id]
    return custom ? [custom] : entry.shortcuts
  }

  static conflict(
    entry: ShortcutEntry,
    value: string | null,
    settings: DesktopShortcutSettings
  ) {
    const candidates = value ? [value] : entry.shortcuts
    return [
      RESERVED_EDIT_SHORTCUTS,
      ...this.sections(settings).flatMap(([, entries]) => entries),
    ].find(
      (other) =>
        other.id !== entry.id &&
        !(
          COMPOSER_INPUT_SHORTCUTS.has(entry.id) &&
          COMMENT_INPUT_SHORTCUTS.has(other.id)
        ) &&
        !(
          COMMENT_INPUT_SHORTCUTS.has(entry.id) &&
          COMPOSER_INPUT_SHORTCUTS.has(other.id)
        ) &&
        !(entry.id === SETTINGS_FIND && OTHER_FIND.has(other.id)) &&
        !(other.id === SETTINGS_FIND && OTHER_FIND.has(entry.id)) &&
        candidates.some((shortcut) => {
          const key = DesktopShortcutKey.id(shortcut)
          if (
            !this.effective(other, settings).some(
              (binding) => DesktopShortcutKey.id(binding) === key
            )
          )
            return false
          return value !== null || Boolean(settings.bindings[other.id])
        })
    )
  }
}

type Snapshot =
  | { status: "unavailable" | "loading" | "error" }
  | { status: "ready"; settings: DesktopShortcutSettings }

const UNAVAILABLE: Snapshot = { status: "unavailable" }

class DesktopShortcutStore {
  private snapshot: Snapshot = UNAVAILABLE
  private listeners = new Set<() => void>()
  private disconnect: (() => void) | undefined
  private generation = 0
  private version = 0

  getSnapshot = () => this.snapshot
  getServerSnapshot = () => UNAVAILABLE

  subscribe = (listener: () => void) => {
    this.listeners.add(listener)
    if (this.listeners.size === 1) this.connect()
    return () => {
      this.listeners.delete(listener)
      if (this.listeners.size > 0) return
      this.disconnect?.()
      this.disconnect = undefined
      this.snapshot = UNAVAILABLE
      this.generation++
    }
  }

  private update(snapshot: Snapshot) {
    this.snapshot = snapshot
    for (const listener of this.listeners) listener()
  }

  private accept(bindings: Record<string, string>) {
    this.version++
    if (this.snapshot.status === "ready") {
      this.update({
        status: "ready",
        settings: { ...this.snapshot.settings, bindings },
      })
    }
  }

  private connect() {
    const bridge = window.openSweDesktop
    if (!bridge?.getKeyboardShortcuts || !bridge.setKeyboardShortcut) return
    const generation = ++this.generation
    let latest: Record<string, string> | undefined
    this.update({ status: "loading" })
    this.disconnect = bridge.onKeyboardShortcutsChanged?.((bindings) => {
      if (this.generation !== generation) return
      latest = bindings
      this.accept(bindings)
    })
    void bridge.getKeyboardShortcuts().then(
      (settings) => {
        if (this.generation !== generation) return
        this.update({
          status: "ready",
          settings: { ...settings, bindings: latest ?? settings.bindings },
        })
      },
      () => {
        if (this.generation === generation) this.update({ status: "error" })
      }
    )
  }

  reload() {
    this.disconnect?.()
    this.connect()
  }

  async save(id: string, shortcut: string | null) {
    const set = window.openSweDesktop?.setKeyboardShortcut
    if (!set) throw new Error("Keyboard shortcut settings are unavailable.")
    const generation = this.generation
    const started = this.version
    const result = await set(id, shortcut)
    if (!result.ok) throw new Error(result.error)
    if (started === this.version && generation === this.generation)
      this.accept(result.bindings)
  }
}

export const desktopShortcuts = new DesktopShortcutStore()

export function useDesktopShortcuts() {
  return useSyncExternalStore(
    desktopShortcuts.subscribe,
    desktopShortcuts.getSnapshot,
    desktopShortcuts.getServerSnapshot
  )
}

export function useDesktopShortcutOverride(id: string) {
  const snapshot = useDesktopShortcuts()
  return snapshot.status === "ready"
    ? snapshot.settings.bindings[id]
    : undefined
}

export function useCommandShortcutLabel(id: string, fallback: string) {
  const custom = useDesktopShortcutOverride(id)
  return useShortcutLabel(custom ?? fallback)
}

export function useDesktopShortcutMatcher(id: string) {
  const custom = useDesktopShortcutOverride(id)
  return {
    custom,
    matches(event: KeyboardEvent, fallback: boolean) {
      return custom ? DesktopShortcutKey.matches(event, custom) : fallback
    },
  }
}
