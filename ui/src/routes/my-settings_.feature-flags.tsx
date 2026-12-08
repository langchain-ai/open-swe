import { useMutation } from "@tanstack/react-query"
import { createFileRoute } from "@tanstack/react-router"
import { toast } from "sonner"
import { Button } from "@langchain/macaw-components/Button"

import {
  SettingsPage,
  SettingsRow,
  SettingsSection,
} from "@/components/AppShell"
import { DesktopTabsPreference } from "@/features/settings/components/DesktopTabsPreference"
import { LocalAccessModesPreference } from "@/features/settings/components/LocalAccessModesPreference"
import { ThreadSourcePreference } from "@/features/settings/components/ThreadSourcePreference"
import { ProfileSwitchRow } from "@/features/settings/components/ProfileSwitchRow"
import { api } from "@/lib/api"
import { pageTitle } from "@/lib/pageTitle"
import { useProfile } from "@/lib/profile"

export const Route = createFileRoute("/my-settings_/feature-flags")({
  component: FeatureFlagsPage,
  head: () => ({ meta: [{ title: pageTitle("Feature flags") }] }),
})

function FeatureFlagsPage() {
  return (
    <SettingsPage
      title="Feature flags"
      description="Features under test. They may change or go away."
    >
      <SettingsSection title="Interface">
        <ThreadSourcePreference />
        <DesktopTabsPreference />
        <LocalAccessModesPreference />
      </SettingsSection>
      <SettingsSection title="Slack">
        <ProfileSwitchRow
          field="concierge_mode"
          label="Concierge mode"
          description="Your whole DM with Robin becomes one private thread it always answers in, instead of a new thread per message."
        />
      </SettingsSection>
      <SettingsSection title="Agent">
        <ProfileSwitchRow
          field="experimental_background_callbacks"
          label="Background command callbacks"
          description="Background commands you start report completion from the sandbox instead of being polled every minute."
        />
        <ProfileSwitchRow
          field="experimental_proactivity"
          label="Proactive Robin"
          description="Once an hour from 5am to midnight on weekdays, Robin checks what changed in your pull requests, reviews, Slack mentions and threads, and suggests what it could do, in a private “Robin check-ins” thread."
        />
        <RunProactivityRow />
      </SettingsSection>
    </SettingsPage>
  )
}

function RunProactivityRow() {
  const profile = useProfile()
  const run = useMutation({
    meta: { errorTitle: "Couldn't run Proactive Robin" },
    mutationFn: api.triggerProactivity,
    onSuccess: () =>
      toast.success("Robin is checking in", {
        description: "It reports in your “Robin check-ins” thread.",
      }),
  })
  if (!profile.data?.experimental_proactivity) return null
  return (
    <SettingsRow
      label="Run Proactive Robin now"
      description="Check in once now, without waiting for the next scheduled run."
      control={
        <Button
          size="xs"
          color="secondary"
          variant="outlined"
          disabled={run.isPending}
          onClick={() => run.mutate()}
        >
          {run.isPending ? "Starting…" : "Run now"}
        </Button>
      }
    />
  )
}
