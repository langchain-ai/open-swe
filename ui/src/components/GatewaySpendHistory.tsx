import { useState } from "react"
import { useQuery } from "@tanstack/react-query"
import {
  BarChart,
  type BarChartInteractionDatum,
} from "@langchain/macaw-components/BarChart"
import { ChartCard } from "@langchain/macaw-components/ChartCard"
import {
  ChartTooltip,
  ChartTooltipBody,
  ChartTooltipHeader,
  ChartTooltipRow,
} from "@langchain/macaw-components/ChartTooltip"
import { Text } from "@langchain/macaw-components/Text"

import type { GatewaySpendDay } from "@/lib/api"
import { gatewaySpendHistoryQueryOptions } from "@/lib/gatewaySpend"

const AUTO_COLOR = "var(--chart-categorical-fill-1)"
const OTHER_COLOR = "var(--chart-categorical-fill-2)"

const usd = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
})
const axisUsd = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
  notation: "compact",
})
// Days are UTC buckets; label them in UTC so a day never shifts by one.
const dayLabel = new Intl.DateTimeFormat(undefined, {
  month: "short",
  day: "numeric",
  timeZone: "UTC",
})

/** "Dec 6" for a UTC day; anything else, which the chart also formats, as is. */
function label(day: string) {
  const date = new Date(`${day}T00:00:00Z`)
  return Number.isNaN(date.getTime()) ? day : dayLabel.format(date)
}

/** A person's daily Robin spend, split the way Robin's budget counts it. */
export function GatewaySpendHistory({ userId }: { userId: string }) {
  const history = useQuery(gatewaySpendHistoryQueryOptions(userId))
  const data = history.data
  return (
    <ChartCard
      className="my-space-5"
      variant="full-width"
      title="Robin spend, last 30 days"
      description="Daily cost of your Robin threads as the model gateway priced them, in UTC days."
      state={
        history.isPending
          ? "loading"
          : history.isError || data?.status === "unavailable"
            ? "error"
            : "ready"
      }
      skeletonVariant="bar"
    >
      {data?.status === "sign_in_required" ? (
        <Text role="status">
          Sign in to Robin with LangSmith again to see your spend.
        </Text>
      ) : data?.status === "forbidden" ? (
        <Text role="status">
          Your LangSmith account cannot read the model gateway's usage in this
          workspace.
        </Text>
      ) : data?.status === "ready" ? (
        <SpendChart days={data.days} />
      ) : (
        <Text role="status">Spend history is unavailable. Try refreshing.</Text>
      )}
    </ChartCard>
  )
}

function SpendChart({ days }: { days: Array<GatewaySpendDay> }) {
  const [hovered, setHovered] = useState<BarChartInteractionDatum | null>(null)
  const auto = days.reduce((sum, day) => sum + Number(day.auto_usd), 0)
  const other = days.reduce((sum, day) => sum + Number(day.other_usd), 0)
  const byDay = new Map(days.map((day) => [day.day, day]))
  const point = hovered ? byDay.get(String(hovered.category)) : undefined

  return (
    <div className="flex flex-col gap-space-3">
      <Text variant="sm" className="tabular-nums">
        <span className="font-medium">{usd.format(auto + other)}</span>
        <span className="text-secondary">
          {" in total · "}
          {usd.format(auto)} on Auto · {usd.format(other)} everything else
        </span>
      </Text>
      <div className="relative h-56">
        <BarChart
          aria-label="Daily Robin spend"
          mode="stacked"
          minimumBarSize={0}
          series={[
            {
              id: "auto",
              label: "Auto",
              color: AUTO_COLOR,
              data: days.map((day) => ({
                category: day.day,
                value: Number(day.auto_usd),
              })),
            },
            {
              id: "other",
              label: "Everything else",
              color: OTHER_COLOR,
              data: days.map((day) => ({
                category: day.day,
                value: Number(day.other_usd),
              })),
            },
          ]}
          categoryAxis={{
            formatValue: (day) => label(String(day)),
            tickCount: 6,
          }}
          valueAxes={[
            { id: "usd", formatValue: (value) => axisUsd.format(value) },
          ]}
          getCategoryAriaLabel={(day) => {
            const spend = byDay.get(String(day))
            return spend
              ? `${label(spend.day)}: ${usd.format(Number(spend.auto_usd))} on Auto, ${usd.format(Number(spend.other_usd))} everything else`
              : label(String(day))
          }}
          onDatumPointerMove={(datum) => setHovered(datum)}
          onDatumPointerOut={() => setHovered(null)}
        />
        {hovered && point && (
          <ChartTooltip
            className="pointer-events-none absolute top-0"
            style={{
              left: hovered.xPosition,
              transform: "translateX(-50%)",
            }}
          >
            <ChartTooltipHeader
              title={label(point.day)}
              value={usd.format(
                Number(point.auto_usd) + Number(point.other_usd)
              )}
            />
            <ChartTooltipBody>
              <ChartTooltipRow
                label="Auto"
                markerColor={AUTO_COLOR}
                value={usd.format(Number(point.auto_usd))}
              />
              <ChartTooltipRow
                label="Everything else"
                markerColor={OTHER_COLOR}
                value={usd.format(Number(point.other_usd))}
              />
            </ChartTooltipBody>
          </ChartTooltip>
        )}
      </div>
    </div>
  )
}
