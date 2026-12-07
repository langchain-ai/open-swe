import { useQuery } from "@tanstack/react-query"
import { Card } from "@langchain/macaw-components/Card"
import { CopyButton } from "@langchain/macaw-components/CopyButton"
import { Button } from "@langchain/macaw-components/Button"
import { ArrowClockwiseIcon } from "@phosphor-icons/react/dist/ssr/ArrowClockwise"
import { ProgressBar } from "@langchain/macaw-components/ProgressBar"
import { Skeleton } from "@/components/Skeleton"
import { Text } from "@langchain/macaw-components/Text"

import type { GatewaySpendLimit } from "@/lib/api"

import {
  capName,
  gatewaySpendQueryOptions,
  spendLabels,
  windowLabel,
} from "@/lib/gatewaySpend"

const resetTime = new Intl.DateTimeFormat(undefined, {
  month: "short",
  day: "numeric",
  hour: "numeric",
  minute: "2-digit",
  timeZoneName: "short",
})

export function GatewaySpend({ userId }: { userId: string }) {
  const spend = useQuery(gatewaySpendQueryOptions(userId))
  const data = spend.data
  const policyIds =
    data?.status === "ready"
      ? [...new Set(data.limits.map((limit) => limit.policy_id))]
      : []

  return (
    <Card className="my-space-5 flex flex-col gap-space-4">
      <div className="flex items-center justify-between gap-space-3">
        <Text variant="h3">Spend limits</Text>
        <div className="flex items-center gap-space-2">
          {policyIds.length > 0 && (
            <CopyButton
              copy={policyIds.join("\n")}
              copyText={
                policyIds.length === 1 ? "Copy policy ID" : "Copy policy IDs"
              }
            />
          )}
          <Button
            variant="outlined"
            size="sm"
            color="secondary"
            leftDecorator={ArrowClockwiseIcon}
            disabled={spend.isFetching}
            loading={spend.isFetching}
            onClick={() => void spend.refetch()}
          >
            Refresh
          </Button>
        </div>
      </div>
      <Text variant="sm" color="secondary">
        Your limits on model usage across LangSmith, not just Robin. Workspace
        and organization limits may also apply.
      </Text>
      {spend.isPending ? (
        <Skeleton aria-label="Loading spend limits" className="h-16 w-full" />
      ) : spend.isError || data?.status === "unavailable" ? (
        <Text role="status">Spend limits are unavailable. Try refreshing.</Text>
      ) : data?.status === "sign_in_required" ? (
        <Text role="status">
          Sign in to Robin with LangSmith again to see your spend limits.
        </Text>
      ) : data?.status === "forbidden" ? (
        <Text role="status">
          Your LangSmith account cannot read spend limits, or they are not
          enabled for your organization.
        </Text>
      ) : data?.limits.length === 0 ? (
        <Text>
          You have no personal spend limits. This does not mean your model usage
          is unlimited.
        </Text>
      ) : (
        <BudgetGroups limits={data?.limits ?? []} />
      )}
    </Card>
  )
}

/**
 * Robin's budget, then everything else, once the gateway bills Robin's Auto
 * calls to it; one plain list while the person has no Robin budget.
 */
function BudgetGroups({ limits }: { limits: Array<GatewaySpendLimit> }) {
  const robin = limits.filter((limit) => limit.budget === "robin")
  const personal = limits.filter((limit) => limit.budget !== "robin")
  if (robin.length === 0) return <LimitGrid limits={personal} />
  return (
    <div className="flex flex-col gap-space-5">
      <section className="flex flex-col gap-space-3">
        <div>
          <Text variant="h4">Robin</Text>
          <Text variant="sm" color="secondary">
            Robin threads on Auto or Auto Fast.
          </Text>
        </div>
        <LimitGrid limits={robin} />
      </section>
      <section className="flex flex-col gap-space-3">
        <div>
          <Text variant="h4">Everything else</Text>
          <Text variant="sm" color="secondary">
            Other LangSmith usage, including Robin threads where you picked the
            model.
          </Text>
        </div>
        {personal.length === 0 ? (
          <Text variant="sm">
            You have no personal spend limits. This does not mean this usage is
            unlimited.
          </Text>
        ) : (
          <LimitGrid limits={personal} />
        )}
      </section>
    </div>
  )
}

function LimitGrid({ limits }: { limits: Array<GatewaySpendLimit> }) {
  return (
    <div className="grid gap-space-5 sm:grid-cols-2">
      {limits.map((limit) => (
        <LimitMeter
          key={`${limit.policy_id}:${limit.window}:${limit.providers.join(",")}`}
          limit={limit}
        />
      ))}
    </div>
  )
}

function LimitMeter({ limit }: { limit: GatewaySpendLimit }) {
  const cap = Number(limit.limit_usd)
  const used = limit.spend_usd === null ? null : Number(limit.spend_usd)
  const reached = used !== null && used >= cap
  const labels = spendLabels(used ?? 0, cap)
  const name = capName(limit)
  const title = name ?? windowLabel(limit)
  const details = [
    name ? limit.window : null,
    limit.providers.length > 0 ? `${limit.providers.join(", ")} (BYOK)` : null,
  ]
    .filter(Boolean)
    .join(" · ")
  return (
    <div className="flex flex-col gap-space-2">
      <div className="flex flex-wrap items-baseline justify-between gap-space-2">
        <Text variant="sm" weight="medium">
          {title}
          {details && (
            <span className="ml-space-2 font-normal text-secondary">
              {details}
            </span>
          )}
        </Text>
        <Text variant="sm" className="tabular-nums">
          {used === null ? (
            <span className="text-secondary">Spend unavailable</span>
          ) : (
            <span className="font-medium">{labels.used}</span>
          )}
          <span className="text-secondary">
            {" of "}
            {labels.cap}
          </span>
        </Text>
      </div>
      {used !== null && (
        <ProgressBar
          aria-label={`${title} spend`}
          value={cap === 0 ? 100 : Math.min(100, (used / cap) * 100)}
          color={reached ? "error" : "brand"}
          size="sm"
        />
      )}
      <div className="flex flex-wrap items-baseline justify-between gap-space-2">
        {reached ? (
          <Text variant="sm" color="error">
            Limit reached
          </Text>
        ) : used !== null && cap > 0 ? (
          <Text variant="sm" color="secondary">
            {Math.floor((used / cap) * 100)}% used
          </Text>
        ) : null}
        {limit.resets_at && (
          <Text variant="sm" color="secondary" className="ml-auto">
            Resets{" "}
            <time dateTime={limit.resets_at}>
              {resetTime.format(new Date(limit.resets_at))}
            </time>
          </Text>
        )}
      </div>
    </div>
  )
}
