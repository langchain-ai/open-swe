export type DesktopCommandId =
  | "new-thread"
  | "show-command-palette"
  | "open-settings"
  | "show-keyboard-shortcuts"
  | "toggle-sidebar"
  | "rename-thread"

/** A native menu the shell puts dashboard commands in; `app` is the macOS app menu, File elsewhere. */
export type DesktopMenu =
  | "app"
  | "file"
  | "edit"
  | "view"
  | "go"
  | "thread"
  | "pull-request"
  | "help"

export interface DesktopMenuCommand {
  id: string
  label: string
  group: string
  menu: DesktopMenu
  /** Registered as the item's native accelerator when it has a modifier. */
  shortcut?: string
}

export interface DesktopShortcutSettings {
  bindings: Record<string, string>
  native: Array<{ id: string; label: string; shortcuts: Array<string> }>
}

export type DesktopUpdateState = {
  status: "idle" | "downloading" | "ready" | "installing"
  version?: string
}

export type LocalAccessMode = "ask" | "auto" | "full"

export type LocalAccessModeState = {
  enabled: boolean
  mode: LocalAccessMode
}

declare global {
  const __OPEN_SWE_BUNDLE_COMMIT__: string | null
  const __OPEN_SWE_BUNDLE_BUILT_AT__: string

  interface Window {
    /** This bundle's own build identity, stamped by vite.config.ts at build time. */
    __OPEN_SWE_BUNDLE__?: { commit: string | null; built_at: string }
    /** The Navigation API: Chromium, and so the desktop app, has it; TypeScript's DOM types don't yet. */
    navigation?: Pick<
      EventTarget,
      "addEventListener" | "removeEventListener"
    > & {
      readonly canGoBack: boolean
      readonly canGoForward: boolean
    }
    openSweDesktop?: {
      isDesktop: true
      writeClipboard: (value: string) => Promise<void>
      copyPageLink: () => Promise<void>
      /** Missing before desktop builds that open app pages in the system browser. */
      openInBrowser?: (path: string) => Promise<void>
      getDesktopTabsPreference?: () => Promise<boolean>
      setDesktopTabsPreference?: (enabled: boolean) => Promise<void>
      openThreadTab?: (href: string) => Promise<void>
      openThreadWindow?: (href: string) => Promise<void>
      focusExistingThread?: (href: string) => Promise<boolean>
      onThreadFocus?: (callback: (href: string) => void) => () => void
      onShowParentThread?: (callback: (pathname: string) => void) => () => void
      onCommand: (callback: (commandId: DesktopCommandId) => void) => () => void
      /**
       * Missing before desktop builds that list the dashboard's commands in their
       * menus; resolves to the ids whose shortcut the menu registered.
       */
      setMenuCommands?: (
        commands: ReadonlyArray<DesktopMenuCommand>
      ) => Promise<Array<string>>
      /** `viaShortcut` is true when the item's accelerator, not a click, chose it. */
      onMenuCommand?: (
        callback: (commandId: string, viaShortcut: boolean) => void
      ) => () => void
      getKeyboardShortcuts?: () => Promise<DesktopShortcutSettings>
      setKeyboardShortcut?: (
        id: string,
        shortcut: string | null
      ) => Promise<
        | { ok: true; bindings: Record<string, string> }
        | { ok: false; error: string }
      >
      onKeyboardShortcutsChanged?: (
        callback: (bindings: Record<string, string>) => void
      ) => () => void
      setKeyboardShortcutCapture?: (capturing: boolean) => Promise<void>
      getVersion: () => Promise<string>
      getUpdateState: () => Promise<DesktopUpdateState>
      installUpdate: () => Promise<boolean>
      onUpdateState: (
        callback: (state: DesktopUpdateState) => void
      ) => () => void
      openExternal: (url: string) => Promise<boolean>
      connectService: (
        provider: "slack" | "github",
        options?: { recoveryToken: string }
      ) => Promise<boolean | { recoveryToken: string; error?: string }>
      cancelConnectService?: (provider: "slack" | "github") => Promise<void>
      /**
       * Serve this app's approved local actions; resolves to the bridge id a run
       * names as `local_access_bridge_id`.
       */
      ensureLocalAccessBridge?: () => Promise<string>
      /** How this desktop app approves local actions on this device. */
      getLocalAccessMode?: () => Promise<LocalAccessMode | LocalAccessModeState>
      /** Legacy desktop builds only; unlocks the old local-access-modes flag before changing mode. */
      setLocalAccessModesEnabled?: (enabled: boolean) => Promise<boolean>
      setLocalAccessMode?: (mode: LocalAccessMode) => Promise<LocalAccessMode>
      onLocalAccessModeChanged?: (
        callback: (state: LocalAccessMode | LocalAccessModeState) => void
      ) => () => void
      /** Whether `~/.claude` and `~/.codex` exist on this machine; nothing in them is read. */
      detectAgentSetups?: () => Promise<{ claude: boolean; codex: boolean }>
      /** Folders (`~/…` under home) this thread may act in without asking, and until when (ms, or null until revoked). */
      localAccessGrants?: (
        threadId: string
      ) => Promise<Array<{ folder: string; until: number | null }>>
      revokeLocalAccessGrants?: (threadId: string) => Promise<void>
      onLocalAccessGrantsChanged?: (callback: () => void) => () => void
      /** The thread's local actions waiting on the person's OK. */
      localAccessRequests?: (threadId: string) => Promise<
        Array<{
          id: string
          kind: "read" | "write" | "import" | "export" | "list" | "execute"
          concern: string | null
          createdAt: number
          /** Whether the desktop's approval panel has it on screen now. */
          shown?: boolean
        }>
      >
      pendingLocalAccessThreads?: () => Promise<string[]>
      setLocalAccessThread?: (
        threadId: string,
        bounds: { x: number; y: number; width: number; height: number } | null
      ) => Promise<boolean>
      /** Opens the desktop's own approval panel on a request; only it can decide. */
      reviewLocalAccessRequest?: (id: string) => Promise<boolean | void>
      onLocalAccessRequestsChanged?: (callback: () => void) => () => void
      setAppearance: (
        appearance: "light" | "dark" | "system"
      ) => Promise<boolean>
    }
  }
}

export {}
