import type { RoutedModel } from "@/features/agents/lib/stream/connection"

/**
 * The agent's root `custom` stream events the thread view shows. Neither is
 * stored, so neither comes back after a reload.
 *
 * - `conversation_offloading`: `/offload` summarising the conversation, which
 *   reports `started`, then `completed`, `skipped` or `failed`.
 * - `model_routed`: the model Auto picked for the run.
 */
export type AgentCustomEvent =
  | { type: "conversation_offloading"; started: boolean }
  | { type: "model_routed"; routed: RoutedModel }

/** The event a `custom` payload holds, or `null` for any other. */
export function readAgentCustomEvent(
  payload: unknown
): AgentCustomEvent | null {
  if (typeof payload !== "object" || payload === null) return null
  const event = payload as Record<string, unknown>
  if (event.type === "conversation_offloading")
    return { type: event.type, started: event.status === "started" }
  if (event.type === "model_routed")
    return {
      type: event.type,
      routed: {
        route: typeof event.route === "string" ? event.route : undefined,
        modelId: typeof event.model_id === "string" ? event.model_id : null,
      },
    }
  return null
}
