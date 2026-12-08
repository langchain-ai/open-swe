import { useContext, useState } from "react"
import { ThreadPaneContext } from "@/features/agents/lib/threadPane"
import { Badge } from "@langchain/macaw-components/Badge"
import { ChatState } from "@langchain/macaw-components/ChatState"
import { useMessages, useToolCalls } from "@langchain/react"
import type { SubagentDiscoverySnapshot } from "@langchain/react"

import { LoadError, useLoadTimedOut } from "@/components/LoadError"
import { ConversationLoading } from "@/features/agents/components/ConversationLoading"
import {
  ThreadFolderIcon,
  ThreadTrail,
  useThreadLineage,
} from "@/features/agents/components/ThreadTrail"
import { useSidebarCollapsed } from "@/components/sidebar-layout"
import { Messages } from "@/features/agents/components/messages"
import type { MessagesProps } from "@/features/agents/components/messages"
import {
  asString,
  SUBAGENT_STATUS,
} from "@/features/agents/components/subagents/SubagentCard"
import { MessageClock } from "@/features/agents/lib/messageTimestamps"
import type { AgentStream } from "@/features/agents/lib/stream/connection"
import { streamMessagesToUi } from "@/features/agents/lib/streamMessagesToUi"
import { useThreadSource } from "@/features/agents/lib/threadSource/ThreadSourceProvider"
import type {
  AcpToolStatus,
  AgentThread,
  ToolExecutionChunk,
} from "@/features/agents/lib/types"
import { cn } from "@/lib/utils"

/**
 * A subagent viewed as a thread of its own: the task it was given, then
 * everything it said and did under its namespace in the parent thread.
 * Subagents cannot be replied to (they run to completion on their own and
 * report back to the parent), so there is no composer.
 */
export function SubagentThreadView({
  thread,
  subagentId,
}: {
  thread: AgentThread
  subagentId: string
}) {
  const source = useThreadSource()
  const isDesktop =
    typeof window !== "undefined" && Boolean(window.openSweDesktop)
  const sidebarCollapsed = useSidebarCollapsed()
  const inPane = Boolean(useContext(ThreadPaneContext))
  // The stream finds only the root conversation's `task` calls, which start
  // every subagent the sidebar lists. `useTranscript` has no subagent views yet.
  const task =
    source.kind === "stream"
      ? source.messages
          .flatMap((message) => message.chunks)
          .find(
            (chunk): chunk is ToolExecutionChunk =>
              chunk.kind === "tool-execution" &&
              chunk.toolKind === "task" &&
              chunk.toolCallId === subagentId
          )
      : undefined
  const description = asString(task?.input?.description)

  const title = description.split("\n", 1)[0]?.trim() || "Subagent"
  const subagentType = asString(task?.input?.subagent_type)
  const isRunning = task?.status === "in_progress"
  // The thread that started the subagent ends the trail, after its own lineage.
  const lineage = useThreadLineage(thread)
  const ancestors = [...lineage.ancestors, { state: "ready", thread } as const]

  let body: React.ReactNode
  if (source.isHydrating) {
    body = <ConversationLoading label="Loading subagent" />
  } else if (!task && source.messages.length === 0 && source.error != null) {
    // `error` also holds a failed run's, so only a thread with no messages
    // failed to load.
    body = (
      <LoadError
        title="Unable to load subagent"
        context={`Thread: ${thread.id}`}
        error={source.error}
      />
    )
  } else if (!task) {
    body = (
      <LoadError
        title="Subagent not found"
        context={`Thread: ${thread.id}`}
        error={
          source.kind === "stream"
            ? "This thread started no subagent with that id."
            : "Subagents can only be opened under the useStream thread source."
        }
      />
    )
  } else {
    const view = {
      threadId: thread.id,
      scrollKey: `${thread.id}:${subagentId}`,
      isStreaming: isRunning,
      contentWidthClass: "max-w-3xl",
      footer: !isRunning && (
        <p className="px-space-1 pt-space-2 pb-space-6 text-center text-xs text-tertiary">
          Subagents cannot be replied to. Follow up in the parent thread.
        </p>
      ),
    }
    body = source.kind === "stream" && (
      <StreamSubagentMessages
        stream={source.stream}
        toolCallId={subagentId}
        status={task.status}
        {...view}
      />
    )
  }

  return (
    <div className="flex min-w-0 flex-1 flex-col">
      <header
        data-desktop-drag-region={inPane ? undefined : ""}
        className="relative z-pane-header h-11 shrink-0 border-b border-subtle bg-surface-level-1/80 after:pointer-events-none after:absolute after:inset-x-0 after:top-full after:h-4 after:bg-linear-to-b after:from-surface-level-1/60 after:to-transparent"
      >
        <div
          className={cn(
            "@container flex h-full w-full items-center gap-space-1 px-space-4",
            sidebarCollapsed && !inPane && (isDesktop ? "pl-48" : "pl-space-8")
          )}
        >
          {lineage.folder && <ThreadFolderIcon {...lineage.folder} />}
          <div className="flex min-w-0 flex-col items-start text-sm font-medium @xl:flex-row @xl:items-center">
            <ThreadTrail folder={lineage.folder} ancestors={ancestors} />
            <div className="flex max-w-full min-w-0 items-center gap-space-2 px-space-2 text-primary">
              <span className="min-w-0 truncate" title={description || title}>
                {title}
              </span>
              {subagentType && (
                <Badge color="secondary" size="xs" className="shrink-0">
                  {subagentType}
                </Badge>
              )}
              {task && (
                <ChatState
                  announce={false}
                  key={task.toolCallId}
                  variant="simple"
                  status={SUBAGENT_STATUS[task.status].state}
                  label={`Subagent ${SUBAGENT_STATUS[task.status].verb}`}
                  showElapsed={false}
                />
              )}
            </div>
          </div>
        </div>
      </header>
      <div className="relative flex min-h-0 flex-1 flex-col overflow-hidden">
        {body}
      </div>
    </div>
  )
}

const SNAPSHOT_STATUS: Record<
  AcpToolStatus,
  SubagentDiscoverySnapshot["status"]
> = {
  pending: "running",
  in_progress: "running",
  completed: "complete",
  error: "error",
  stopped: "incomplete",
}

/**
 * A subagent's messages and tool calls, read through the SDK stream while this
 * is mounted: its saved state, and its events while it runs.
 */
function StreamSubagentMessages({
  stream,
  toolCallId,
  status,
  ...view
}: Omit<MessagesProps, "messages"> & {
  threadId: string
  stream: AgentStream
  toolCallId: string
  status: AcpToolStatus
}) {
  // The SDK's record of the subagent carries the namespace it streams under.
  // Without one, as for an earlier run's subagent on a page that joined a live
  // run as it opened, a target with the call id has the SDK look the namespace
  // up: in the `task` result, else in the thread's history.
  const target: Pick<SubagentDiscoverySnapshot, "id" | "namespace" | "status"> =
    stream.subagents.get(toolCallId) ?? {
      id: toolCallId,
      namespace: [`tools:${toolCallId}`],
      status: SNAPSHOT_STATUS[status],
    }
  const messages = useMessages(stream, target)
  const toolCalls = useToolCalls(stream, target)
  const [clock] = useState(() => new MessageClock())
  const running = target.status === "running"
  // A subagent starts from its task prompt, so an empty list is one not read yet.
  const timedOut = useLoadTimedOut(messages.length === 0)

  if (timedOut)
    return (
      <LoadError
        title="Subagent unavailable"
        context={`Thread: ${view.threadId}`}
        error="This subagent's messages could not be read."
      />
    )
  if (messages.length === 0)
    return <ConversationLoading label="Loading subagent" />
  return (
    <Messages
      messages={streamMessagesToUi(
        messages,
        toolCalls,
        clock.reading(running),
        view.threadId
      )}
      {...view}
    />
  )
}
