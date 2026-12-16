import { isObject, stringAt } from "./models"

/** One of a person's gateway spend caps (`/analytics/gateway-spend`). */
export interface SpendLimit {
  name: string
  /** `hourly`, `daily`, `weekly`, `monthly`… */
  window: string
  used: number
  cap: number
  resetsAt?: Date
}

/** The cap that stops work first, with its labels, as the dashboard's sidebar meter shows it. */
export interface SpendMeter {
  limit: SpendLimit
  usedLabel: string
  capLabel: string
  /** 0 to 1. */
  share: number
  reached: boolean
  resetLabel?: string
}

const SHORT_WINDOWS = new Set(["hourly", "daily"])
const cents = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
})
const dollars = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
  maximumFractionDigits: 0,
})
const resetDate = new Intl.DateTimeFormat(undefined, {
  month: "short",
  day: "numeric",
})
const resetTime = new Intl.DateTimeFormat(undefined, {
  hour: "numeric",
  minute: "2-digit",
})

/**
 * The caps in a gateway-spend answer. Empty unless it is `ready`: the other
 * statuses (signed out of LangSmith, forbidden, unavailable) show no meter.
 */
export function decodeSpendLimits(value: unknown): SpendLimit[] {
  if (!isObject(value) || value.status !== "ready") return []
  const limits = Array.isArray(value.limits) ? value.limits : []
  return limits.flatMap((limit): SpendLimit[] => {
    const used = Number(stringAt(limit, "spend_usd"))
    const cap = Number(stringAt(limit, "limit_usd"))
    if (!Number.isFinite(used) || !Number.isFinite(cap)) return []
    const resets = stringAt(limit, "resets_at")
    return [
      {
        name: stringAt(limit, "name") ?? "",
        window: stringAt(limit, "window") ?? "",
        used,
        cap,
        resetsAt: resets ? new Date(resets) : undefined,
      },
    ]
  })
}

/** The dashboard's `tightestLimit` and `spendLabels`: the cap with the highest share used. */
export function spendMeter(limits: SpendLimit[]): SpendMeter | null {
  const share = (limit: SpendLimit) =>
    limit.cap === 0 ? Infinity : limit.used / limit.cap
  const limit = limits.reduce<SpendLimit | null>(
    (best, next) => (best && share(best) >= share(next) ? best : next),
    null
  )
  if (!limit) return null
  const reached = limit.used >= limit.cap
  // Whole dollars for whole-dollar caps, cents otherwise.
  const whole = Number.isInteger(limit.cap) && limit.cap > 0
  return {
    limit,
    usedLabel: whole
      ? dollars.format(reached ? limit.used : Math.floor(limit.used))
      : cents.format(limit.used),
    capLabel: whole ? dollars.format(limit.cap) : cents.format(limit.cap),
    share: Math.min(1, share(limit)),
    reached,
    resetLabel: limit.resetsAt
      ? (SHORT_WINDOWS.has(limit.window) ? resetTime : resetDate).format(
          limit.resetsAt
        )
      : undefined,
  }
}
