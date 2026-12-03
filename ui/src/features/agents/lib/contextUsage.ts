import { AIMessage } from "@langchain/core/messages"
import type { BaseMessage } from "@langchain/core/messages"
import type { Message } from "@/features/agents/lib/types"
import type { ModelOption } from "@/lib/api"

interface UsageMetadata {
  input_tokens?: unknown
  output_tokens?: unknown
  total_tokens?: unknown
  model?: unknown
}

/** Context size and model of the newest AI message, for the composer's meter. */
export interface ContextUsage {
  tokens: number
  model: string | null
}

export function resolveContextModel(
  models: ReadonlyArray<Pick<ModelOption, "id" | "label" | "context_window">>,
  ...candidates: Array<string | null | undefined>
) {
  for (const id of candidates) {
    if (!id) continue
    const match =
      models.find((model) => model.id === id) ??
      models.find((model) => model.id.slice(model.id.indexOf(":") + 1) === id)
    if (match) return match
  }
  return undefined
}

function tokenValue(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) && value > 0
    ? value
    : 0
}

export function contextUsageFromUsageMetadata(
  usage: unknown,
  model?: unknown
): ContextUsage | null {
  if (!usage || typeof usage !== "object") return null
  const metadata = usage as UsageMetadata
  const input = tokenValue(metadata.input_tokens)
  const output = tokenValue(metadata.output_tokens)
  const tokens =
    input || output ? input + output : tokenValue(metadata.total_tokens)
  if (!tokens) return null
  const name = model ?? metadata.model
  return { tokens, model: typeof name === "string" && name ? name : null }
}

/**
 * Usage of the newest AI message that reported any. A message still streaming
 * has none yet, so the meter keeps the last known size instead of blanking.
 */
export function latestContextUsage(
  messages: ReadonlyArray<BaseMessage>
): ContextUsage | null {
  for (let index = messages.length - 1; index >= 0; index--) {
    const message = messages[index]
    if (!AIMessage.isInstance(message)) continue
    const usage = contextUsageFromUsageMetadata(
      (message as unknown as { usage_metadata?: unknown }).usage_metadata,
      message.response_metadata?.model_name
    )
    if (usage) return usage
  }
  return null
}

/** A cost in USD, `estimated` while a run in it is not priced by LangSmith yet. */
export interface Cost {
  usd: number
  estimated: boolean
}

export function formatCost({ usd, estimated }: Cost): string {
  const amount = usd > 0 && usd < 0.01 ? "<$0.01" : `$${usd.toFixed(2)}`
  return estimated ? `~${amount}` : amount
}

/** Each run's cost: LangSmith's once it has priced the run, else the estimate. */
export function runCosts(
  priced: Readonly<Record<string, number>> = {},
  estimated: Readonly<Record<string, number>> = {}
): Record<string, Cost> {
  const costs: Record<string, Cost> = {}
  for (const [id, usd] of Object.entries(estimated))
    costs[id] = { usd, estimated: true }
  for (const [id, usd] of Object.entries(priced))
    costs[id] = { usd, estimated: false }
  return costs
}

function addCost(total: Cost | undefined, cost: Cost): Cost {
  return total
    ? {
        usd: total.usd + cost.usd,
        estimated: total.estimated || cost.estimated,
      }
    : cost
}

/** The thread's cost, or null before any of its runs has one. */
export function totalCost(costs: Readonly<Record<string, Cost>>): Cost | null {
  return (
    Object.values(costs).reduce<Cost | undefined>(addCost, undefined) ?? null
  )
}

/** Each run's cost, attributed to the last turn it ran in and summed per turn. */
export function turnCosts(
  messages: ReadonlyArray<Message>,
  costs: Readonly<Record<string, Cost>> = {}
): Map<string, Cost> {
  const lastTurn = new Map<string, string>()
  for (const message of messages)
    for (const id of message.invocationIds ?? []) lastTurn.set(id, message.id)
  const byTurn = new Map<string, Cost>()
  for (const [id, turnId] of lastTurn) {
    const cost = costs[id]
    if (cost !== undefined)
      byTurn.set(turnId, addCost(byTurn.get(turnId), cost))
  }
  return byTurn
}
