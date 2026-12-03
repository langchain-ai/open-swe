import { ChatContextWindowPopover } from "@langchain/macaw-components/ChatContextWindowPopover"
import { Text } from "@langchain/macaw-components/Text"

import { formatCost } from "@/features/agents/lib/contextUsage"
import type { Cost } from "@/features/agents/lib/contextUsage"

export interface ContextWindowMeterProps {
  usedTokens?: number | null
  contextWindow?: number | null
  model?: string | null
  cost?: Cost | null
}

export function ContextWindowMeter({
  usedTokens,
  contextWindow,
  model,
  cost,
}: ContextWindowMeterProps) {
  if (usedTokens == null) return null

  return (
    <ChatContextWindowPopover
      tokensUsed={usedTokens}
      contextWindow={contextWindow}
      model={model ?? undefined}
      warningThreshold={0.9}
      className="context-window-meter"
      footer={
        cost ? (
          <div className="flex items-baseline justify-between gap-space-4">
            <Text variant="xs" color="secondary">
              {cost.estimated ? "Thread cost so far" : "Thread cost"}
            </Text>
            <Text variant="xs" className="tabular-nums">
              {formatCost(cost)}
            </Text>
          </div>
        ) : null
      }
    />
  )
}
