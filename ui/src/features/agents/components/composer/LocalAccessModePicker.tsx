import { useEffect, useId } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { Button } from "@langchain/macaw-components/Button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuTrigger,
} from "@langchain/macaw-components/DropdownMenu"
import type { IconComponent } from "@langchain/macaw-components/Icon"
import { HandPalmIcon } from "@phosphor-icons/react/dist/ssr/HandPalm"
import { ShieldCheckIcon } from "@phosphor-icons/react/dist/ssr/ShieldCheck"
import { ShieldWarningIcon } from "@phosphor-icons/react/dist/ssr/ShieldWarning"

import type { LocalAccessMode, LocalAccessModeState } from "@/desktop"
import { MenuCheckItem } from "@/features/agents/components/MenuCheckItem"
import { useIsHydrated } from "@/lib/hydration"
import { cn } from "@/lib/utils"

const MODE_QUERY_KEY = ["local-access-mode"] as const
const DEFAULT_STATE: LocalAccessModeState = { enabled: false, mode: "ask" }
const MODE_RANK: Record<LocalAccessMode, number> = {
  ask: 0,
  auto: 1,
  full: 2,
}
const ORDER: ReadonlyArray<LocalAccessMode> = ["ask", "auto", "full"]

const OPTIONS: Record<
  LocalAccessMode,
  { label: string; description: string; Icon: IconComponent }
> = {
  ask: {
    label: "Ask for approval",
    description:
      "Ask before reading, editing, or running commands on your computer",
    Icon: HandPalmIcon,
  },
  auto: {
    label: "Approve for me",
    description:
      "Auto-approve routine writes and commands; reads and flagged actions still ask",
    Icon: ShieldCheckIcon,
  },
  full: {
    label: "Full access",
    description: "Unrestricted access to files and commands on your computer",
    Icon: ShieldWarningIcon,
  },
}

/** Reads and updates Robin Desktop's local-action approval mode and feature flag on this device. */
export function useLocalAccessMode() {
  const hydrated = useIsHydrated()
  const desktop = hydrated ? window.openSweDesktop : undefined
  const read = desktop?.getLocalAccessMode
  const writeMode = desktop?.setLocalAccessMode
  const writeEnabled = desktop?.setLocalAccessModesEnabled
  const subscribe = desktop?.onLocalAccessModeChanged
  const supported = Boolean(read && writeMode && writeEnabled)
  const queryClient = useQueryClient()

  const query = useQuery({
    queryKey: MODE_QUERY_KEY,
    queryFn: () => read?.() ?? Promise.resolve(DEFAULT_STATE),
    enabled: supported,
    refetchOnWindowFocus: "always",
    meta: { errorTitle: "Couldn't load local access mode" },
  })

  useEffect(
    () =>
      subscribe?.((next) => {
        queryClient.setQueryData<LocalAccessModeState>(MODE_QUERY_KEY, next)
      }),
    [queryClient, subscribe]
  )

  const select = useMutation({
    mutationFn: (next: LocalAccessMode) =>
      writeMode?.(next) ?? Promise.resolve<LocalAccessMode>("ask"),
    meta: { errorTitle: "Couldn't change local access mode" },
    onMutate: (next) => {
      const previous =
        queryClient.getQueryData<LocalAccessModeState>(MODE_QUERY_KEY) ??
        DEFAULT_STATE
      // Widening requires a native confirmation the user can cancel; only apply narrowing optimistically.
      if (MODE_RANK[next] < MODE_RANK[previous.mode]) {
        queryClient.setQueryData<LocalAccessModeState>(MODE_QUERY_KEY, {
          ...previous,
          mode: next,
        })
      }
      return { previous }
    },
    onSuccess: (confirmed) => {
      queryClient.setQueryData<LocalAccessModeState>(
        MODE_QUERY_KEY,
        (current) => ({
          enabled: current?.enabled ?? false,
          mode: confirmed,
        })
      )
    },
    onError: (_error, _next, context) => {
      if (context?.previous) {
        queryClient.setQueryData<LocalAccessModeState>(
          MODE_QUERY_KEY,
          context.previous
        )
      }
    },
  })

  const toggleEnabled = useMutation({
    mutationFn: (enabled: boolean) =>
      writeEnabled?.(enabled) ?? Promise.resolve(false),
    meta: { errorTitle: "Couldn't save local access approval modes setting" },
    onMutate: (enabled) => {
      const previous =
        queryClient.getQueryData<LocalAccessModeState>(MODE_QUERY_KEY) ??
        DEFAULT_STATE
      queryClient.setQueryData<LocalAccessModeState>(MODE_QUERY_KEY, {
        enabled,
        mode: enabled ? previous.mode : "ask",
      })
      return { previous }
    },
    onSuccess: (enabled) => {
      queryClient.setQueryData<LocalAccessModeState>(
        MODE_QUERY_KEY,
        (current) => ({
          enabled,
          mode: enabled ? (current?.mode ?? "ask") : "ask",
        })
      )
    },
    onError: (_error, _enabled, context) => {
      if (context?.previous) {
        queryClient.setQueryData<LocalAccessModeState>(
          MODE_QUERY_KEY,
          context.previous
        )
      }
    },
  })

  const state = query.data ?? DEFAULT_STATE

  return {
    supported,
    enabled: state.enabled,
    mode: state.enabled ? state.mode : ("ask" as LocalAccessMode),
    isLoaded: query.isSuccess,
    isPending: select.isPending,
    isTogglePending: toggleEnabled.isPending,
    setMode: (next: LocalAccessMode) => select.mutate(next),
    setEnabled: (enabled: boolean) => toggleEnabled.mutate(enabled),
  }
}

/** Desktop-only composer control for switching how local actions are approved. */
export function LocalAccessModePicker({
  disabled = false,
}: {
  disabled?: boolean
}) {
  const { supported, enabled, mode, isLoaded, isPending, setMode } =
    useLocalAccessMode()
  const descriptionId = useId()

  if (!supported || !enabled) return null

  const active = OPTIONS[mode]
  const isFull = mode === "full"

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          type="button"
          size="sm"
          variant="plain"
          color="secondary"
          disabled={disabled || !isLoaded || isPending}
          aria-label={`Local access mode: ${active.label}`}
          leftDecorator={active.Icon}
          className={cn(
            "shrink-0 rounded-full",
            isFull
              ? "bg-warning text-warning-primary hover:bg-warning/80 data-[state=open]:bg-warning"
              : "text-secondary data-[state=open]:bg-elevated-hover/80 dark:data-[state=open]:bg-elevated-hover/40"
          )}
        >
          {active.label}
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent
        align="start"
        side="top"
        className="w-80 max-w-[calc(100vw-2rem)] p-space-2"
      >
        <DropdownMenuLabel className="px-1.5 pt-0.5 pb-space-2 text-xs font-medium text-tertiary">
          How should local actions be approved?
        </DropdownMenuLabel>
        {ORDER.map((option) => {
          const { label, description, Icon } = OPTIONS[option]
          const warning = option === "full"
          return (
            <MenuCheckItem
              key={option}
              type="radio"
              indicator="end"
              checked={option === mode}
              aria-describedby={`${descriptionId}-${option}`}
              className={cn(
                "items-start gap-space-2 px-1.5 py-space-1",
                warning && "text-warning-primary"
              )}
              onSelect={() => {
                if (option !== mode) setMode(option)
              }}
            >
              <Icon
                size={16}
                weight="regular"
                className={cn(
                  "mt-0.5 shrink-0",
                  warning ? "text-icon-warning" : "text-icon-secondary"
                )}
              />
              <span className="flex min-w-0 flex-col">
                <span
                  className={cn(
                    "text-xs font-medium",
                    warning ? "text-warning-primary" : "text-primary"
                  )}
                >
                  {label}
                </span>
                <span
                  id={`${descriptionId}-${option}`}
                  aria-hidden="true"
                  className={cn(
                    "text-xs",
                    warning ? "text-warning-secondary" : "text-tertiary"
                  )}
                >
                  {description}
                </span>
              </span>
            </MenuCheckItem>
          )
        })}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
