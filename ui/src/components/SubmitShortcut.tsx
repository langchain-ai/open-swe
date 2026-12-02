import { Kbd } from "@langchain/macaw-components/Kbd"

import {
  useDesktopShortcutMatcher,
  useCommandShortcutLabel,
} from "@/lib/desktopShortcuts"
import { DesktopShortcutKey } from "@/lib/hotkeys"

/** ⌘↵ on a Mac, Ctrl ↵ elsewhere. */
export function useSubmitShortcutLabel() {
  return useCommandShortcutLabel("submit-comment", "mod+enter").replace(
    "Enter",
    "↵"
  )
}

export function useSubmitShortcut() {
  const shortcut = useDesktopShortcutMatcher("submit-comment")
  return {
    aria: shortcut.custom
      ? DesktopShortcutKey.ariaLabel(shortcut.custom)
      : "Meta+Enter Control+Enter",
    matches(event: KeyboardEvent) {
      return shortcut.matches(
        event,
        (event.metaKey || event.ctrlKey) && event.key === "Enter"
      )
    },
  }
}

export function SubmitShortcut() {
  const shortcut = useSubmitShortcutLabel()
  return (
    <Kbd variant="inherit" aria-hidden="true" className="opacity-80">
      {shortcut}
    </Kbd>
  )
}
