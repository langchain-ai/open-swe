import { useEffect, useState } from "react"
import { useQuery } from "@tanstack/react-query"
import { Button } from "@langchain/macaw-components/Button"
import { IconButton } from "@langchain/macaw-components/IconButton"
import { SpinnerIcon } from "@langchain/macaw-components/Spinner"
import { ArrowClockwiseIcon } from "@phosphor-icons/react/dist/ssr/ArrowClockwise"
import { DownloadSimpleIcon } from "@phosphor-icons/react/dist/ssr/DownloadSimple"

import type { DesktopUpdateState } from "@/desktop"
import { useIsHydrated } from "@/lib/hydration"
import { useSession } from "@/lib/session"

/**
 * Restarting into a downloaded desktop update also loads the newest UI, so it wins over a plain reload.
 * `compact` shows only the icon, for crowded headers.
 */
export function SidebarUpdateControl({
  compact = false,
}: {
  compact?: boolean
}) {
  const hydrated = useIsHydrated()
  const { data: user } = useSession()
  const running = hydrated ? window.__OPEN_SWE_BUNDLE__?.commit : null
  const desktop = hydrated ? window.openSweDesktop : undefined
  const { data: deployed } = useQuery({
    queryKey: ["dashboard-build"],
    queryFn: async ({ signal }) => {
      const response = await fetch(
        `${import.meta.env.BASE_URL}open-swe-build-info.json`,
        { cache: "no-store", signal }
      )
      if (!response.ok) throw new Error("Dashboard build info unavailable")
      const info: unknown = await response.json()
      return typeof info === "object" &&
        info !== null &&
        "commit" in info &&
        typeof info.commit === "string"
        ? info.commit
        : null
    },
    enabled: !!running && !!user,
    refetchInterval: 60_000,
    staleTime: 60_000,
    retry: false,
  })
  const [updateState, setUpdateState] = useState<DesktopUpdateState>({
    status: "idle",
  })
  useEffect(() => {
    if (!desktop) return
    void desktop.getUpdateState().then(setUpdateState)
    return desktop.onUpdateState(setUpdateState)
  }, [desktop])

  const installing = updateState.status === "installing"
  if (updateState.status === "ready" || installing) {
    const install = async () => {
      if (!desktop) return
      const readyState = updateState
      setUpdateState({ ...readyState, status: "installing" })
      if (await desktop.installUpdate().catch(() => false)) return
      setUpdateState((current) =>
        current.status === "installing" ? readyState : current
      )
    }
    const label = installing ? "Installing…" : "Restart to update"
    const icon = installing ? SpinnerIcon : DownloadSimpleIcon
    return compact ? (
      <IconButton
        icon={icon}
        label={label}
        color="primary"
        size="md"
        disabled={installing}
        onClick={() => void install()}
        className="shrink-0 rounded-full"
      />
    ) : (
      <Button
        color="primary"
        size="md"
        disabled={installing}
        onClick={() => void install()}
        leftDecorator={icon}
        className="shrink-0 rounded-full"
      >
        {label}
      </Button>
    )
  }
  if (!running || !deployed || running === deployed) return null
  return compact ? (
    <IconButton
      icon={ArrowClockwiseIcon}
      label="Reload to update"
      color="secondary"
      variant="outlined"
      size="md"
      onClick={() => window.location.reload()}
      className="shrink-0 rounded-full"
    />
  ) : (
    <Button
      color="secondary"
      variant="outlined"
      size="md"
      onClick={() => window.location.reload()}
      leftDecorator={ArrowClockwiseIcon}
      className="shrink-0 rounded-full"
    >
      Reload to update
    </Button>
  )
}
