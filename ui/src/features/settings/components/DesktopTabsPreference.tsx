import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { Switch } from "@langchain/macaw-components/Switch"

import { SettingsRow } from "@/components/AppShell"
import { useIsHydrated } from "@/lib/hydration"

export function DesktopTabsPreference() {
  const hydrated = useIsHydrated()
  const desktop = hydrated ? window.openSweDesktop : undefined
  if (!desktop?.getDesktopTabsPreference || !desktop.setDesktopTabsPreference)
    return null

  return (
    <DesktopTabsRow
      read={desktop.getDesktopTabsPreference}
      write={desktop.setDesktopTabsPreference}
    />
  )
}

function DesktopTabsRow({
  read,
  write,
}: {
  read: () => Promise<boolean>
  write: (enabled: boolean) => Promise<void>
}) {
  const queryClient = useQueryClient()
  const queryKey = ["desktop-tabs-preference"]
  const preference = useQuery({
    queryKey,
    queryFn: read,
    refetchOnWindowFocus: "always",
    meta: { errorTitle: "Couldn't load the desktop tabs preference" },
  })
  const save = useMutation({
    mutationFn: write,
    meta: { errorTitle: "Couldn't save the desktop tabs preference" },
    onSuccess: (_, enabled) => queryClient.setQueryData(queryKey, enabled),
  })

  return (
    <SettingsRow
      label="Desktop tabs"
      htmlFor="desktop-tabs"
      description="Open threads in tabs on this device. Changes take effect after you quit and reopen Robin."
      control={
        <Switch
          id="desktop-tabs"
          aria-label="Desktop tabs"
          checked={(save.isPending ? save.variables : preference.data) ?? false}
          disabled={!preference.isSuccess || save.isPending}
          onChange={(enabled) => save.mutate(enabled)}
        />
      }
    />
  )
}
