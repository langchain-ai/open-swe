import { Select } from "@langchain/macaw-components/Select"

import { SettingsRow } from "@/components/AppShell"

import {
  setThreadSourcePreference,
  useThreadSourcePreference,
  type ThreadSourceKind,
} from "@/lib/threadSourcePreference"

const THREAD_SOURCES: Array<{ value: ThreadSourceKind; label: string }> = [
  { value: "stream", label: "useStream (default)" },
  { value: "transcript", label: "Robin transcript" },
  { value: "use_transcript", label: "useTranscript (experimental)" },
]

export function ThreadSourcePreference() {
  return (
    <SettingsRow
      label="Thread source"
      description="How this browser loads threads."
      control={
        <Select
          aria-label="Thread source"
          options={THREAD_SOURCES}
          value={useThreadSourcePreference()}
          onChange={(kind) => kind && setThreadSourcePreference(kind)}
          triggerClassName="w-56"
        />
      }
    />
  )
}
