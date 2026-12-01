/**
 * Starting runs on a thread. A run starts with a `/commands` `run.start`, which
 * the server enriches (ownership, model, thread creation) as it does every run
 * it starts.
 */

import { AgentsApiError } from "@/features/agents/lib/api"
import { promptMessage } from "@/features/agents/lib/stream/promptMessage"
import { inSendOrder } from "@/features/agents/lib/runStartOrder"
import {
  REQUEST_ID_HEADER,
  SUBMITTED_AT_HEADER,
  dashboardApiUrl,
  networkError,
  newRequestId,
} from "@/lib/dashboard-fetch"
import { withRequestTiming } from "@/lib/perf/fetchTiming"
import type { ImageChunk } from "@/features/agents/lib/types"
import type { PassageReply } from "@/features/agents/utils/passageReply"

const timedFetch = withRequestTiming((input, init) => fetch(input, init))

export interface RunStartMessage {
  /** Client-minted id, shared with the graph's HumanMessage. */
  id: string
  text: string
  images?: ReadonlyArray<ImageChunk>
  replies?: ReadonlyArray<PassageReply>
}

export interface RunStartCommand {
  id: number
  method: "run.start"
  params: {
    multitask_strategy?: "enqueue"
    input: { messages: Array<Record<string, unknown>> } | null
    config: { configurable: Record<string, unknown> }
    assistant_id: string
  }
}

const AGENT_ASSISTANT_ID = "agent"

/**
 * One `run.start` carrying the new human message plus the run `configurable`
 * (with `thread_id` bound, the way the SDK binds it).
 */
export function runStartCommand({
  threadId,
  message,
  configurable = {},
  enqueue = false,
}: {
  threadId: string
  /** Omitted for a message-less run such as `/offload`. */
  message?: RunStartMessage
  configurable?: Record<string, unknown>
  /** Queue behind the live run instead of steering it. */
  enqueue?: boolean
}): RunStartCommand {
  return {
    id: 1,
    method: "run.start",
    params: {
      ...(enqueue ? { multitask_strategy: "enqueue" as const } : {}),
      input: message
        ? {
            messages: [
              {
                ...promptMessage(message.text, message.images, message.replies),
                id: message.id,
              },
            ],
          }
        : null,
      config: { configurable: { ...configurable, thread_id: threadId } },
      assistant_id: AGENT_ASSISTANT_ID,
    },
  }
}

interface ProtocolFailure {
  type: "error"
  error?: string
  message?: string
}

function isProtocolFailure(value: unknown): value is ProtocolFailure {
  return (
    value !== null &&
    typeof value === "object" &&
    (value as { type?: unknown }).type === "error"
  )
}

/**
 * Post a thread command. The first `run.start` on a client-minted thread id is
 * what creates the thread, so this doubles as the creation call. It takes no
 * abort signal on purpose: aborting the request would not stop the handler
 * from creating the thread and dispatching the run, so a caller that wants to
 * stop has to wait for this and then cancel the run.
 */
export async function startRun(
  threadId: string,
  command: RunStartCommand
): Promise<void> {
  const requestId = newRequestId()
  // Taken before waiting behind earlier sends, which the person waits through too.
  const submittedAt = Date.now()
  const response = await inSendOrder(threadId, () =>
    timedFetch(
      dashboardApiUrl(`/threads/${encodeURIComponent(threadId)}/commands`),
      {
        method: "POST",
        credentials: "include",
        headers: {
          "Content-Type": "application/json",
          [REQUEST_ID_HEADER]: requestId,
          [SUBMITTED_AT_HEADER]: String(submittedAt),
        },
        body: JSON.stringify(command),
      }
    )
  ).catch((cause: unknown) => {
    throw networkError(cause, requestId)
  })
  if (!response.ok) throw await AgentsApiError.fromResponse(response, requestId)
  const payload: unknown = await response.json().catch(() => null)
  if (isProtocolFailure(payload)) {
    throw new AgentsApiError(
      response.status,
      payload.message ?? payload.error ?? "run.start failed",
      requestId
    )
  }
}
