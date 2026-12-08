import type { ReactNode } from "react"
import { cn } from "@/lib/utils"

export function AgentComposerDock({
  children,
  scrollable = false,
}: {
  children: ReactNode
  scrollable?: boolean
}) {
  return (
    <div
      className={cn(
        "flex shrink-0 flex-col px-space-4",
        scrollable ? "pb-space-4" : "max-h-full pb-safe-4"
      )}
      style={{ viewTransitionName: "agent-composer" }}
    >
      <div className="mx-auto flex min-h-0 w-full max-w-3xl min-w-0 flex-col">
        {children}
      </div>
    </div>
  )
}
