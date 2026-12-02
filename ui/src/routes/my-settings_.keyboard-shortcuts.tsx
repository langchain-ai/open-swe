import { createFileRoute } from "@tanstack/react-router"

import { SettingsPage } from "@/components/AppShell"
import { KeyboardShortcutSettings } from "@/features/settings/components/KeyboardShortcutSettings"
import { pageTitle } from "@/lib/pageTitle"

export const Route = createFileRoute("/my-settings_/keyboard-shortcuts")({
  component: () => (
    <SettingsPage
      title="Keyboard Shortcuts"
      description="A custom shortcut replaces all defaults for that command and stays on this device. System shortcuts, standard editing keys, and keys inside the terminal are unchanged."
    >
      <KeyboardShortcutSettings />
    </SettingsPage>
  ),
  head: () => ({ meta: [{ title: pageTitle("Keyboard Shortcuts") }] }),
})
