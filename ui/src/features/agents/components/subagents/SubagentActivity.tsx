import {
  ChatState,
  type ChatStateStatus,
} from "@langchain/macaw-components/ChatState"
import { useToolCalls, type ToolCallStatus } from "@langchain/react"

import { humanizeToolName } from "@/features/agents/lib/toolNames"
import { useThreadSource } from "@/features/agents/lib/threadSource/ThreadSourceProvider"
import type { AgentStream } from "@/features/agents/lib/stream/connection"

const ACTIVITY_STATUS: Record<
  ToolCallStatus,
  { state: ChatStateStatus; label: string }
> = {
  running: { state: "streaming", label: "running" },
  finished: { state: "completed", label: "completed" },
  error: { state: "failed", label: "failed" },
  incomplete: { state: "canceled", label: "stopped" },
}

/**
 * Live status for a single subagent: its current activity plus a running step
 * count. The namespace comes from the parent `task` chunk, so this shows
 * exactly the subagent that card represents.
 *
 * Hotfix: rather than listing every nested tool call (which balloons the card),
 * this shows a single line. A richer activity UI will replace this later.
 */
export function SubagentActivity({ namespace }: { namespace: Array<string> }) {
  const source = useThreadSource()
  // TODO: The runtime's transcript has no subagent namespaces yet.
  if (source.kind !== "stream") return null
  return <StreamActivity stream={source.stream} namespace={namespace} />
}

/**
 * Mounting opens a ref-counted subscription scoped to `namespace` on the SDK's
 * `tools` projection; unmounting closes it.
 */
function StreamActivity({
  stream,
  namespace,
}: {
  stream: AgentStream
  namespace: Array<string>
}) {
  const toolCalls = useToolCalls(stream, { namespace })
  const current = toolCalls[toolCalls.length - 1]
  if (!current) return null
  return (
    <ActivityLine
      name={current.name}
      status={current.status}
      steps={toolCalls.length}
    />
  )
}

function ActivityLine({
  name,
  status,
  steps,
}: {
  name: string
  status: ToolCallStatus
  steps: number
}) {
  const { state, label } = ACTIVITY_STATUS[status]
  return (
    <div className="mt-space-1 flex min-w-0 items-center gap-space-2 border-t border-default pt-space-1">
      <ChatState
        announce={false}
        status={state}
        label={`${humanizeToolName(name)} · ${label}`}
        className="min-w-0"
      />
      <span className="ml-auto shrink-0 text-xxs text-tertiary tabular-nums">
        {steps} {steps === 1 ? "step" : "steps"}
      </span>
    </div>
  )
}
