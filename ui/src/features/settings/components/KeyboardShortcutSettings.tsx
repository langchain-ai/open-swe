import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type KeyboardEvent,
} from "react"
import { Button } from "@langchain/macaw-components/Button"
import { Card } from "@langchain/macaw-components/Card"
import { Kbd } from "@langchain/macaw-components/Kbd"
import { Spinner } from "@langchain/macaw-components/Spinner"
import { Text } from "@langchain/macaw-components/Text"
import { toast } from "sonner"

import { useIsHydrated } from "@/lib/hydration"
import type { DesktopShortcutSettings } from "@/desktop"
import {
  desktopShortcuts,
  DesktopShortcutCatalog,
  LOCAL_FORM_SHORTCUTS,
  useDesktopShortcuts,
  type ShortcutEntry,
} from "@/lib/desktopShortcuts"
import {
  DesktopShortcutKey,
  formatShortcut,
  isTypingSafeShortcut,
  shortcutPlatform,
} from "@/lib/hotkeys"

export function KeyboardShortcutSettings() {
  const snapshot = useDesktopShortcuts()
  const hydrated = useIsHydrated()
  if (hydrated && snapshot.status === "unavailable") {
    return (
      <Text as="p" variant="sm" color="secondary">
        Open this page in the latest version of Robin Desktop to change
        shortcuts.
      </Text>
    )
  }

  return (
    <Card className="divide-y divide-default overflow-hidden p-0">
      {snapshot.status === "ready" ? (
        <ShortcutEditor settings={snapshot.settings} />
      ) : snapshot.status === "error" ? (
        <div className="flex flex-wrap items-center justify-between gap-space-2 p-space-4">
          <Text as="p" variant="sm" role="alert">
            Could not load keyboard shortcuts.
          </Text>
          <Button
            size="sm"
            color="secondary"
            variant="outlined"
            onClick={() => desktopShortcuts.reload()}
          >
            Retry
          </Button>
        </div>
      ) : (
        <div
          className="flex items-center gap-space-2 p-space-4 text-sm text-secondary"
          role="status"
        >
          <Spinner size="xs" /> Loading keyboard shortcuts…
        </div>
      )}
    </Card>
  )
}

function ShortcutEditor({ settings }: { settings: DesktopShortcutSettings }) {
  const platform = shortcutPlatform()
  const [recording, setRecording] = useState<string | null>(null)
  const [saving, setSaving] = useState<string | null>(null)
  const [error, setError] = useState<{ id: string; message: string } | null>(
    null
  )
  const captureVersion = useRef(0)
  const capture = useRef<string | null>(null)
  const captureReady = useRef(false)

  const cancelCapture = useCallback((unmounting = false) => {
    if (!capture.current) return
    captureVersion.current++
    capture.current = null
    captureReady.current = false
    void window.openSweDesktop
      ?.setKeyboardShortcutCapture?.(false)
      .catch(() => undefined)
    if (!unmounting) {
      setRecording(null)
      setError(null)
    }
  }, [])

  useEffect(() => {
    const cancel = () => cancelCapture()
    window.addEventListener("robin:desktop-tab-deactivated", cancel)
    window.addEventListener("blur", cancel)
    return () => {
      window.removeEventListener("robin:desktop-tab-deactivated", cancel)
      window.removeEventListener("blur", cancel)
      cancelCapture(true)
    }
  }, [cancelCapture])

  useEffect(() => {
    if (recording === null) return
    const timeout = window.setTimeout(cancelCapture, 55_000)
    return () => window.clearTimeout(timeout)
  }, [cancelCapture, recording])

  const startCapture = async (id: string) => {
    const version = ++captureVersion.current
    captureReady.current = false
    capture.current = id
    setRecording(id)
    try {
      await window.openSweDesktop?.setKeyboardShortcutCapture?.(true)
      if (version === captureVersion.current) captureReady.current = true
    } catch (reason) {
      if (version !== captureVersion.current) return
      cancelCapture()
      toast.error("Could not record a shortcut", {
        description: reason instanceof Error ? reason.message : undefined,
      })
    }
  }

  const save = async (entry: ShortcutEntry, shortcut: string | null) => {
    const conflict = DesktopShortcutCatalog.conflict(entry, shortcut, settings)
    if (conflict) {
      setError({
        id: entry.id,
        message: `That shortcut is used by ${conflict.label}.`,
      })
      return
    }
    cancelCapture()
    setSaving(entry.id)
    setError(null)
    try {
      await desktopShortcuts.save(entry.id, shortcut)
    } catch (reason) {
      const message =
        reason instanceof Error
          ? reason.message
          : "Could not save keyboard shortcuts."
      setError({ id: entry.id, message })
      toast.error(message)
    }
    setSaving(null)
  }

  const recordKey = (
    event: KeyboardEvent<HTMLButtonElement>,
    entry: ShortcutEntry
  ) => {
    if (capture.current !== entry.id) return
    if (
      event.key === "Tab" &&
      !event.metaKey &&
      !event.ctrlKey &&
      !event.altKey
    )
      return
    event.preventDefault()
    event.stopPropagation()
    if (DesktopShortcutKey.isBareEscape(event.nativeEvent)) {
      cancelCapture()
      setError(null)
      return
    }
    if (
      DesktopShortcutKey.isModifier(event.key) ||
      event.repeat ||
      event.nativeEvent.isComposing
    )
      return
    const shortcut = DesktopShortcutKey.capture(event.nativeEvent)
    const native = entry.id.startsWith("native:")
    if (!captureReady.current) return
    if (!shortcut || (native && shortcut.endsWith("?"))) {
      setError({ id: entry.id, message: "Choose a different key combination." })
      return
    }
    if (
      entry.shortcuts.some(
        (binding) =>
          DesktopShortcutKey.id(binding) === DesktopShortcutKey.id(shortcut)
      )
    ) {
      if (settings.bindings[entry.id]) void save(entry, null)
      else {
        cancelCapture()
        setError(null)
      }
      return
    }
    if (DesktopShortcutKey.isStandardEditing(shortcut)) {
      setError({
        id: entry.id,
        message: "That key combination is reserved for standard text editing.",
      })
      return
    }
    if (DesktopShortcutKey.isBrowserReserved(shortcut)) {
      setError({
        id: entry.id,
        message:
          "That key combination is reserved for browser or system controls.",
      })
      return
    }
    if (
      !DesktopShortcutKey.isFunctionKey(shortcut) &&
      !isTypingSafeShortcut(shortcut) &&
      (native ||
        LOCAL_FORM_SHORTCUTS.has(entry.id) ||
        /(?:^|\+)(?:enter|space|tab|arrow(?:up|down|left|right)|delete|backspace)$/.test(
          shortcut
        ))
    ) {
      setError({
        id: entry.id,
        message:
          platform === "mac"
            ? "Use a function key or a shortcut with Command, Control, or Option."
            : "Use a function key or a shortcut with Ctrl or Alt.",
      })
      return
    }
    void save(entry, shortcut)
  }

  return DesktopShortcutCatalog.sections(settings).map(([group, commands]) => (
    <div className="px-space-4 py-space-3" key={group}>
      <Text as="h3" variant="sm" weight="semibold" className="mb-space-1">
        {group}
      </Text>
      <ul>
        {commands.map((entry) => {
          const isRecording = recording === entry.id
          const isSaving = saving === entry.id
          const isCustom = Boolean(settings.bindings[entry.id])
          const conflict = error?.id === entry.id ? error.message : null
          const shortcuts = DesktopShortcutCatalog.effective(entry, settings)
          return (
            <li key={entry.id} className="flex flex-col gap-space-1 py-space-1">
              <div className="flex flex-wrap items-center justify-between gap-x-space-4 gap-y-space-1">
                <Text as="span" variant="sm">
                  {entry.label}
                </Text>
                <div className="flex flex-wrap items-center gap-space-2">
                  <span
                    className="flex flex-wrap items-center gap-space-1"
                    id={`shortcut-value-${entry.id}`}
                  >
                    {shortcuts.map((shortcut) => (
                      <Kbd key={shortcut}>
                        {formatShortcut(shortcut, platform)}
                      </Kbd>
                    ))}
                    {shortcuts.length === 0 && (
                      <Text as="span" variant="xs" color="tertiary">
                        Not assigned
                      </Text>
                    )}
                  </span>
                  <Button
                    type="button"
                    size="sm"
                    color="secondary"
                    variant="outlined"
                    id={`shortcut-change-${entry.id}`}
                    aria-disabled={saving !== null || undefined}
                    loading={isSaving}
                    aria-label={
                      isRecording
                        ? `Press shortcut for ${entry.label}`
                        : `Change shortcut for ${entry.label}`
                    }
                    aria-describedby={`shortcut-value-${entry.id}${conflict ? ` shortcut-error-${entry.id}` : ""}`}
                    data-hotkeys={isRecording ? "ignore" : undefined}
                    onClick={(event) => {
                      if (saving !== null) return
                      event.currentTarget.focus()
                      setError(null)
                      if (isRecording) cancelCapture()
                      else void startCapture(entry.id)
                    }}
                    onBlur={() => {
                      if (capture.current === entry.id) {
                        cancelCapture()
                        setError(null)
                      }
                    }}
                    onKeyDown={(event) => recordKey(event, entry)}
                  >
                    {isRecording ? "Press shortcut…" : "Change"}
                  </Button>
                  {isCustom && (
                    <Button
                      type="button"
                      size="sm"
                      color="secondary"
                      variant="plain"
                      aria-disabled={saving !== null || undefined}
                      aria-label={`Reset shortcut for ${entry.label}`}
                      onClick={() => {
                        if (saving !== null) return
                        document
                          .getElementById(`shortcut-change-${entry.id}`)
                          ?.focus()
                        void save(entry, null)
                      }}
                    >
                      Reset
                    </Button>
                  )}
                </div>
              </div>
              {isRecording && (
                <Text as="p" variant="xs" color="secondary" role="status">
                  Press the keys together, or press Esc to cancel.
                </Text>
              )}
              {conflict && (
                <p
                  id={`shortcut-error-${entry.id}`}
                  className="text-xs text-error-secondary"
                  role="alert"
                >
                  {conflict}
                </p>
              )}
            </li>
          )
        })}
      </ul>
    </div>
  ))
}
