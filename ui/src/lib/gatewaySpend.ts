import { queryOptions } from "@tanstack/react-query"

import { api, type GatewaySpendLimit } from "@/lib/api"
import { invalidationTopic } from "@/lib/invalidations/topics"

const currency = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
})

const dollars = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
  maximumFractionDigits: 0,
})

/** Spend and cap labels: whole dollars for whole-dollar caps, cents otherwise. */
export function spendLabels(used: number, cap: number) {
  const whole = Number.isInteger(cap) && cap > 0
  return {
    used: whole
      ? dollars.format(used >= cap ? used : Math.floor(used))
      : currency.format(used),
    cap: whole ? dollars.format(cap) : currency.format(cap),
  }
}

/**
 * A person's gateway spend caps. Ready data refreshes on focus and when a run
 * billed to the person ends; any other status stays until a manual refresh,
 * since each fetch makes an authorized LangSmith call.
 */
export const gatewaySpendQueryOptions = (userId: string) =>
  queryOptions({
    queryKey: ["gatewaySpend", userId],
    queryFn: api.gatewaySpend,
    staleTime: (query) =>
      query.state.data?.status === "ready" ? 60_000 : Infinity,
    refetchOnWindowFocus: true,
    retry: false,
    meta: {
      invalidatedBy: (data: unknown) =>
        (data as { status?: string } | undefined)?.status === "ready"
          ? [invalidationTopic("gateway-spend", userId)]
          : [],
    },
  })

/**
 * A person's daily Robin spend over the last 30 days. The backend keeps it for
 * five minutes, so refetching sooner returns the same days.
 */
export const gatewaySpendHistoryQueryOptions = (userId: string) =>
  queryOptions({
    queryKey: ["gatewaySpendHistory", userId],
    queryFn: api.gatewaySpendHistory,
    staleTime: (query) =>
      query.state.data?.status === "ready" ? 300_000 : Infinity,
    retry: false,
  })

const GENERATED_NAME =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

/** A cap's own name, or null when the gateway named it with a bare id. */
export function capName(limit: GatewaySpendLimit) {
  const name = limit.name.trim()
  return name && name !== limit.policy_id && !GENERATED_NAME.test(name)
    ? name
    : null
}

/** "Monthly limit" for a cap window. */
export function windowLabel(limit: GatewaySpendLimit) {
  return `${limit.window.charAt(0).toUpperCase()}${limit.window.slice(1)} limit`
}

/** The cap window with the highest share used, which stops work first. */
export function tightestLimit(limits: Array<GatewaySpendLimit>) {
  return limits
    .flatMap((limit) => {
      if (limit.spend_usd === null) return []
      const used = Number(limit.spend_usd)
      const cap = Number(limit.limit_usd)
      if (!Number.isFinite(used) || !Number.isFinite(cap)) return []
      return [{ limit, used, cap, share: cap === 0 ? Infinity : used / cap }]
    })
    .reduce<{
      limit: GatewaySpendLimit
      used: number
      cap: number
      share: number
    } | null>(
      (best, next) => (best && best.share >= next.share ? best : next),
      null
    )
}
