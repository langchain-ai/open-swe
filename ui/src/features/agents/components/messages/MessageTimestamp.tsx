import { Tooltip } from "@langchain/macaw-components/Tooltip"

import { formatCost } from "@/features/agents/lib/contextUsage"
import type { Cost } from "@/features/agents/lib/contextUsage"
import { useRelativeTime } from "@/lib/useRelativeTime"
import { cn } from "@/lib/utils"

type MessageTimestampProps = {
  timestamp: string
  startedAt?: string
  /** Cost of the runs that produced this turn, shown after the time. */
  cost?: Cost
  align?: "left" | "right"
  className?: string
}

const absoluteFormatter = new Intl.DateTimeFormat(undefined, {
  dateStyle: "medium",
  timeStyle: "short",
})

function parseTimestamp(value?: string | null): Date | null {
  if (!value) return null
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? null : date
}

export function MessageTimestamp({
  timestamp,
  startedAt,
  cost,
  align = "left",
  className,
}: MessageTimestampProps) {
  const date = parseTimestamp(timestamp)
  const label = useRelativeTime(date?.getTime() ?? null)
  if (!date || !label) return null

  const updated = absoluteFormatter.format(date)
  const startDate = parseTimestamp(startedAt)
  const started = startDate && absoluteFormatter.format(startDate)
  const title =
    started && started !== updated
      ? `Started ${started} · Last updated ${updated}`
      : updated

  return (
    <div
      className={cn(
        "flex",
        align === "right" ? "justify-end" : "justify-start",
        className
      )}
    >
      <Tooltip title={title}>
        <span
          tabIndex={0}
          data-find-ignore
          className="cursor-default rounded-xs text-xxs leading-4 text-tertiary tabular-nums select-none focus-visible:ring-2 focus-visible:ring-focus focus-visible:outline-none"
        >
          <time dateTime={date.toISOString()}>{label}</time>
          <span className="sr-only">, {title}</span>
          {cost && ` · ${formatCost(cost)}`}
        </span>
      </Tooltip>
    </div>
  )
}
