import { Switch } from "@langchain/macaw-components/Switch"

import { SettingsRow } from "@/components/AppShell"
import { useLocalAccessMode } from "@/features/agents/components/composer/LocalAccessModePicker"

export function LocalAccessModesPreference() {
  const { supported, enabled, isLoaded, isTogglePending, setEnabled } =
    useLocalAccessMode()

  if (!supported) return null

  return (
    <SettingsRow
      label="Local access approval modes"
      htmlFor="local-access-approval-modes"
      description="Choose between Ask for approval, Approve for me, and Full access from the composer on this device."
      control={
        <Switch
          id="local-access-approval-modes"
          aria-label="Local access approval modes"
          checked={enabled}
          disabled={!isLoaded || isTogglePending}
          onChange={(next) => setEnabled(next)}
        />
      }
    />
  )
}
