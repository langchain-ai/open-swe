import { useState } from "react"
import {
  BarChart,
  type BarChartInteractionDatum,
} from "@langchain/macaw-components/BarChart"
import {
  ChartTooltip,
  ChartTooltipBody,
  ChartTooltipHeader,
  ChartTooltipRow,
} from "@langchain/macaw-components/ChartTooltip"
import { Text } from "@langchain/macaw-components/Text"

import type { UsageActivity as Activity } from "@/lib/api"

const COST_COLOR = "var(--chart-categorical-fill-1)"

const usd = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
})
const wholeUsd = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
  maximumFractionDigits: 0,
})
const axisUsd = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
  notation: "compact",
})
const people = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 })
// An average over quiet days can sit below one person; keep a decimal so it never reads 0.
const averagePeople = new Intl.NumberFormat("en-US", {
  minimumFractionDigits: 1,
  maximumFractionDigits: 1,
})
// Each bar is a 24-hour window ending now, a day ago, and so on; label it by its end.
const dayLabel = new Intl.DateTimeFormat(undefined, {
  month: "short",
  day: "numeric",
})
const windowLabel = new Intl.DateTimeFormat(undefined, {
  month: "short",
  day: "numeric",
  hour: "numeric",
  minute: "2-digit",
})

function label(endsAt: string, format = dayLabel) {
  const date = new Date(endsAt)
  return Number.isNaN(date.getTime()) ? endsAt : format.format(date)
}

function windowTitle(endsAt: string) {
  return `24h to ${label(endsAt, windowLabel)}`
}

// At most this many date labels fit under the chart.
const MAX_LABELS = 7

/** Evenly spaced labels counted back from the latest window, which is always labelled. */
export function labelledWindows(days: Activity["days"]) {
  const step = Math.ceil(days.length / MAX_LABELS)
  return days
    .filter((_, index) => (days.length - 1 - index) % step === 0)
    .map((day) => day.ends_at)
}

/**
 * Which way a bar's tooltip opens: toward the chart's middle, so one near either edge
 * stays inside the card instead of being clipped by it.
 */
export function tooltipShift(index: number, count: number) {
  if (count < 3 || index < 0) return "translateX(-50%)"
  const position = index / (count - 1)
  if (position < 1 / 3) return "translateX(0)"
  if (position > 2 / 3) return "translateX(-100%)"
  return "translateX(-50%)"
}

function perPerson(cost: number, active: number) {
  return active > 0 ? cost / active : null
}

/** Daily active people and what Robin cost per person who used it. */
export function UsageActivity({ activity }: { activity: Activity }) {
  const [hovered, setHovered] = useState<BarChartInteractionDatum | null>(null)
  const byDay = new Map(activity.days.map((day) => [day.ends_at, day]))
  const point = hovered ? byDay.get(String(hovered.category)) : undefined
  const pointCost = point
    ? perPerson(point.cost_usd, point.active_people)
    : null
  const stats = [
    {
      label: "Daily Active People",
      value:
        activity.avg_daily_active_people === null
          ? "No data"
          : activity.avg_daily_active_people > 0 &&
              activity.avg_daily_active_people < 0.1
            ? "<0.1"
            : averagePeople.format(activity.avg_daily_active_people),
      note: `${people.format(activity.active_people)} people in this range`,
    },
    {
      label: "Cost per Active Person per Day",
      value:
        activity.cost_per_active_person_day === null
          ? "No data"
          : usd.format(activity.cost_per_active_person_day),
      note: `${wholeUsd.format(activity.cost_usd)} in total`,
    },
  ]

  return (
    <div className="flex flex-col gap-space-4 p-space-4">
      <div className="grid gap-space-4 sm:grid-cols-2">
        {stats.map((stat) => (
          <div
            key={stat.label}
            className="flex min-w-0 flex-col gap-space-2"
            aria-label={stat.label}
          >
            <Text as="h3" variant="sm" weight="medium">
              {stat.label}
            </Text>
            <Text variant="h3" className="tabular-nums">
              {stat.value}
            </Text>
            <Text variant="xs" color="secondary" className="tabular-nums">
              {stat.note}
            </Text>
          </div>
        ))}
      </div>
      {activity.days.length > 0 && (
        <div className="relative h-56">
          <BarChart
            aria-label="Daily cost per active person"
            minimumBarSize={0}
            series={[
              {
                id: "per_person",
                label: "Cost per active person",
                color: COST_COLOR,
                data: activity.days.map((day) => ({
                  category: day.ends_at,
                  value: perPerson(day.cost_usd, day.active_people) ?? 0,
                })),
              },
            ]}
            categoryAxis={{
              formatValue: (day) => label(String(day)),
              tickValues: labelledWindows(activity.days),
            }}
            valueAxes={[
              { id: "usd", formatValue: (value) => axisUsd.format(value) },
            ]}
            getCategoryAriaLabel={(day) => {
              const row = byDay.get(String(day))
              if (!row) return windowTitle(String(day))
              const cost = perPerson(row.cost_usd, row.active_people)
              return `${windowTitle(row.ends_at)}: ${people.format(row.active_people)} active, ${cost === null ? "no active people" : `${usd.format(cost)} per person`}`
            }}
            onDatumPointerMove={(datum) => setHovered(datum)}
            onDatumPointerOut={() => setHovered(null)}
          />
          {hovered && point && (
            <ChartTooltip
              className="pointer-events-none absolute top-0"
              style={{
                left: hovered.xPosition,
                transform: tooltipShift(
                  activity.days.indexOf(point),
                  activity.days.length
                ),
              }}
            >
              <ChartTooltipHeader
                title={windowTitle(point.ends_at)}
                value={
                  pointCost === null ? "—" : `${usd.format(pointCost)} / person`
                }
              />
              <ChartTooltipBody>
                <ChartTooltipRow
                  label="Active people"
                  value={people.format(point.active_people)}
                />
                <ChartTooltipRow
                  label="Cost"
                  markerColor={COST_COLOR}
                  value={usd.format(point.cost_usd)}
                />
              </ChartTooltipBody>
            </ChartTooltip>
          )}
        </div>
      )}
      <Text variant="xs" color="secondary">
        {activity.definition}
        {activity.runs_without_cost > 0 &&
          ` ${people.format(activity.runs_without_cost)} runs have no recorded cost yet.`}
      </Text>
    </div>
  )
}
