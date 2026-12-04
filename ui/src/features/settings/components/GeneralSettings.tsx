import {
  useMutation,
  useMutationState,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query"
import { useNavigate } from "@tanstack/react-router"
import { useState } from "react"
import { Button } from "@langchain/macaw-components/Button"
import { Select } from "@langchain/macaw-components/Select"
import { Switch } from "@langchain/macaw-components/Switch"

import type { Theme } from "@/lib/theme"
import { SettingsRow, SettingsSection } from "@/components/AppShell"
import { ThreadTitleSettings } from "./ThreadTitleSettings"
import { useProfileSettings } from "./ProfileSwitchRow"
import { useDesktopShortcutOverride } from "@/lib/desktopShortcuts"
import { useShortcutLabel } from "@/lib/hotkeys"
import {
  notificationsEnabled,
  notificationsSupported,
  requestNotificationPermission,
  setNotificationsPref,
} from "@/lib/notifications"
import { agentsApi } from "@/features/agents/lib/api"
import { api } from "@/lib/api"
import type {
  FollowUpBehavior,
  ProgressUpdates,
  ThreadVisibility,
  UserPreferences,
} from "@/lib/api"
import { hasLinkedGitHub } from "@/lib/linkedGitHub"
import { sessionQueryOptions, useSession } from "@/lib/session"
import { useTheme } from "@/lib/theme"
import { ConfirmDialog } from "@/components/ConfirmDialog"

const THEMES: Array<{ value: Theme; label: string }> = [
  { value: "system", label: "System" },
  { value: "light", label: "Light" },
  { value: "dark", label: "Dark" },
]

const VISIBILITIES: Array<{ value: ThreadVisibility; label: string }> = [
  { value: "private", label: "Private · only me" },
  { value: "public", label: "Shared" },
]

const FOLLOW_UP_BEHAVIORS: Array<{ value: FollowUpBehavior; label: string }> = [
  { value: "queue", label: "Queue" },
  { value: "steer", label: "Steer" },
]

const PROGRESS_UPDATES: Array<{ value: ProgressUpdates; label: string }> = [
  { value: "quiet", label: "Quiet" },
  { value: "balanced", label: "Balanced" },
  { value: "detailed", label: "Detailed" },
]

const PREFERENCES_KEY = ["myPreferences"]
const SAVE_PREFERENCES_KEY = ["saveMyPreferences"]

export function GeneralSettings() {
  const { theme, setTheme } = useTheme()
  const profileSettings = useProfileSettings()
  const alternateSendOverride = useDesktopShortcutOverride(
    "composer-alternate-send"
  )
  const alternateSendLabel = useShortcutLabel(
    alternateSendOverride ?? "mod+enter"
  ).replace("Enter", "↵")
  const qc = useQueryClient()
  const pendingPreferences = useMutationState({
    filters: {
      mutationKey: SAVE_PREFERENCES_KEY,
      exact: true,
      status: "pending",
    },
    select: (m) => m.state.variables as Partial<UserPreferences>,
  })
  const preferences = useQuery({
    queryKey: PREFERENCES_KEY,
    queryFn: api.getMyPreferences,
    select: (saved) =>
      pendingPreferences.reduce<UserPreferences>(
        (merged, patch) => ({ ...merged, ...patch }),
        saved
      ),
  })
  const savePreferences = useMutation({
    mutationKey: SAVE_PREFERENCES_KEY,
    scope: { id: SAVE_PREFERENCES_KEY.join(":") },
    meta: { errorTitle: "Couldn't save preferences" },
    mutationFn: (patch: Partial<UserPreferences>) => {
      const saved = qc.getQueryData<UserPreferences>(PREFERENCES_KEY)
      if (!saved) throw new Error("Preferences are not loaded.")
      return api.saveMyPreferences({ ...saved, ...patch })
    },
    onMutate: () => qc.cancelQueries({ queryKey: PREFERENCES_KEY }),
    onSuccess: (data) => {
      qc.setQueryData(PREFERENCES_KEY, data)
      void qc.invalidateQueries({ queryKey: sessionQueryOptions.queryKey })
    },
    onSettled: () =>
      qc.isMutating({ mutationKey: SAVE_PREFERENCES_KEY }) > 1
        ? undefined
        : qc.invalidateQueries({ queryKey: PREFERENCES_KEY }),
  })
  const [confirmingArchive, setConfirmingArchive] = useState(false)
  const archiveThreads = useMutation({
    meta: { errorTitle: "Couldn't archive threads" },
    mutationFn: agentsApi.resolveAllThreads,
    onSuccess: () => qc.invalidateQueries({ queryKey: ["agent-threads"] }),
    onSettled: () => setConfirmingArchive(false),
  })
  const session = useSession()
  // The import reads this machine through the desktop's local access and
  // uploads sessions as the person's GitHub login.
  const canImportSetup =
    typeof window !== "undefined" &&
    !!window.openSweDesktop?.ensureLocalAccessBridge &&
    !!session.data &&
    hasLinkedGitHub(session.data)
  const supported = notificationsSupported()
  const [enabled, setEnabled] = useState(() => notificationsEnabled())
  const [denied, setDenied] = useState(
    () => supported && Notification.permission === "denied"
  )

  const toggleNotifications = async (checked: boolean) => {
    if (!checked) {
      setNotificationsPref(false)
      setEnabled(false)
      return
    }
    const permission = await requestNotificationPermission()
    if (permission === "granted") {
      setNotificationsPref(true)
      setEnabled(true)
    } else if (permission === "denied") {
      setDenied(true)
    }
  }

  return (
    <>
      <SettingsSection title="Appearance">
        <SettingsRow
          label="Theme"
          description="Color theme for the dashboard on this device."
          control={
            <Select
              aria-label="Theme"
              options={THEMES}
              value={theme}
              onChange={(v) => v && setTheme(v)}
              triggerClassName="w-40"
            />
          }
        />
      </SettingsSection>

      <SettingsSection
        title="Threads"
        description="Defaults for new threads and how you interact with running ones."
      >
        <SettingsRow
          label="Default visibility"
          description="Private threads can use your personal connections and only you can prompt them. Shared threads are open to everyone with access to this Robin instance. Visibility can't change later."
          control={
            <Select
              aria-label="Default visibility"
              options={VISIBILITIES}
              value={preferences.data?.default_visibility ?? "private"}
              onChange={(v) =>
                v && savePreferences.mutate({ default_visibility: v })
              }
              disabled={preferences.isLoading}
              triggerClassName="w-40"
            />
          }
        />
        <SettingsRow
          label="Follow-up behavior"
          description={`Queue follow-ups until the run ends, or steer the current run with them. ${alternateSendOverride ? alternateSendLabel : "⌘↵"} does the opposite for one message.`}
          control={
            <Select
              aria-label="Follow-up behavior"
              options={FOLLOW_UP_BEHAVIORS}
              value={preferences.data?.follow_up_behavior ?? "steer"}
              onChange={(v) =>
                v && savePreferences.mutate({ follow_up_behavior: v })
              }
              disabled={preferences.isLoading}
              triggerClassName="w-40"
            />
          }
        />
        <SettingsRow
          label="Progress updates"
          description="How much Robin writes while it works. Quiet says what it's starting, then answers. Balanced adds a line at each finding or change of plan. Detailed narrates every step."
          control={
            <Select
              aria-label="Progress updates"
              options={PROGRESS_UPDATES}
              value={profileSettings.profile?.progress_updates ?? "quiet"}
              onChange={(v) =>
                v &&
                profileSettings.saveAgentPreferences({ progress_updates: v })
              }
              disabled={!profileSettings.ready}
              triggerClassName="w-40"
            />
          }
        />
        <SettingsRow
          label="Show changes when a run finishes"
          description="Open the Changes panel when a run that edited files finishes."
          control={
            <Switch
              aria-label="Show changes when a run finishes"
              checked={preferences.data?.auto_show_changes ?? true}
              onChange={(v) => savePreferences.mutate({ auto_show_changes: v })}
              disabled={preferences.isLoading}
            />
          }
        />
      </SettingsSection>

      <ThreadTitleSettings />

      <SettingsSection title="Notifications">
        <SettingsRow
          label="Desktop notifications"
          description={
            !supported
              ? "Your browser doesn't support desktop notifications."
              : denied
                ? "Permission was denied. Re-enable it in your browser's site settings."
                : "Notify me when an agent run finishes or someone mentions me. Mentions I miss here arrive as a Slack DM."
          }
          control={
            <Switch
              aria-label="Desktop notifications"
              checked={enabled}
              onChange={(v) => void toggleNotifications(v)}
              disabled={!supported || denied}
            />
          }
        />
      </SettingsSection>

      <SettingsSection title="Data">
        {canImportSetup && <ImportSetupRow />}
        <SettingsRow
          label="Archive all threads"
          description={
            archiveThreads.isSuccess
              ? `${archiveThreads.data.resolved} threads archived.`
              : "Resolve every thread you've participated in. They stay available in the resolved view."
          }
          control={
            <Button
              size="xs"
              color="secondary"
              variant="outlined"
              disabled={archiveThreads.isPending}
              onClick={() => setConfirmingArchive(true)}
            >
              {archiveThreads.isPending ? "Archiving…" : "Archive all"}
            </Button>
          }
        />
      </SettingsSection>
      <ConfirmDialog
        open={confirmingArchive}
        onOpenChange={setConfirmingArchive}
        title="Archive all your threads?"
        description="They will remain available in the resolved view."
        confirmLabel="Archive all"
        pendingLabel="Archiving…"
        pending={archiveThreads.isPending}
        onConfirm={() => archiveThreads.mutate()}
      />
    </>
  )
}

function ImportSetupRow() {
  const navigate = useNavigate()
  return (
    <SettingsRow
      label="Import from Claude Code or Codex"
      description="Bring over your sessions, skills, instructions and MCP servers from this computer."
      control={
        <Button
          size="xs"
          color="secondary"
          variant="outlined"
          onClick={() =>
            void navigate({ to: "/agents", search: { importSetup: true } })
          }
        >
          Import
        </Button>
      }
    />
  )
}
