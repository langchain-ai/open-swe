/**
 * Macaw's token-aware merge: stock tailwind-merge treats `text-secondary` and
 * `text-xs` as the same group and drops one.
 */
export { cn } from "@langchain/macaw-components/utils/cn"

/**
 * For Macaw `Link`s inside metadata text (authors, timestamps, GitHub links):
 * Link sets its own type size and colors its inner span as a link; these take
 * the surrounding size and color instead, so the anchor's own `text-*` classes show.
 */
export const INHERITED_LINK =
  "text-[length:inherit] leading-[inherit] tracking-[inherit] [&>span]:text-inherit [&>span]:hover:text-inherit"

/**
 * Format an elapsed duration in milliseconds as a compact string (e.g. "5s", "3m 20s").
 */
export function formatElapsed(ms: number): string {
  const secs = Math.max(1, Math.ceil(ms / 1000))
  if (secs < 60) return `${secs}s`
  if (secs < 3600) return `${Math.floor(secs / 60)}m ${secs % 60}s`
  return `${Math.floor(secs / 3600)}h ${Math.floor((secs % 3600) / 60)}m ${secs % 60}s`
}

/** Durations are rounded, so calendar words like "yesterday" could name the wrong day. */
const rtf = new Intl.RelativeTimeFormat("en", { numeric: "always" })

const MINUTE = 60_000
const HOUR = 60 * MINUTE
const DAY = 24 * HOUR
const WEEK = 7 * DAY
const MONTH = 30 * DAY
const YEARS = { unit: "year", ms: 365 * DAY, until: Infinity } as const
const RELATIVE_UNITS = [
  { unit: "minute", ms: MINUTE, until: HOUR },
  { unit: "hour", ms: HOUR, until: DAY },
  { unit: "day", ms: DAY, until: WEEK },
  { unit: "week", ms: WEEK, until: MONTH },
  { unit: "month", ms: MONTH, until: YEARS.ms },
  YEARS,
] as const

function relativeUnit(absMs: number) {
  return RELATIVE_UNITS.find(({ until }) => absMs < until) ?? YEARS
}

/**
 * Format a timestamp as a relative time string.
 * @param ts - The timestamp to format.
 * @returns The relative time string.
 *
 * @example
 * formatRelativeTime(Date.now() - 30 * 1000) // "a few seconds ago"
 * formatRelativeTime(Date.now() - 60 * 1000) // "1 minute ago"
 * formatRelativeTime(Date.now() - 60 * 60 * 1000) // "1 hour ago"
 * formatRelativeTime(Date.now() - 24 * 60 * 60 * 1000) // "1 day ago"
 * formatRelativeTime(Date.now() - 7 * 24 * 60 * 60 * 1000) // "1 week ago"
 */
export function formatRelativeTime(ts: number): string {
  const diffMs = ts - Date.now() // negative for past
  const absMs = Math.abs(diffMs)

  if (absMs < MINUTE)
    return diffMs > 0 ? "in a few seconds" : "a few seconds ago"
  const { unit, ms } = relativeUnit(absMs)
  return rtf.format(Math.round(diffMs / ms), unit)
}

/** The first moment after `now` at which `formatRelativeTime(ts)` reads differently. */
export function relativeTimeChangesAt(ts: number, now: number): number {
  const diffMs = ts - now
  const absMs = Math.abs(diffMs)

  if (absMs < MINUTE) return diffMs > 0 ? ts : ts + MINUTE
  const { ms, until } = relativeUnit(absMs)
  const count = Math.abs(Math.round(diffMs / ms))
  // Math.round takes exact halves up, so a count changes 1ms past its half mark in either direction.
  return diffMs > 0
    ? ts - Math.max((count - 0.5) * ms, ms) + 1
    : ts + Math.min((count + 0.5) * ms + 1, until)
}
