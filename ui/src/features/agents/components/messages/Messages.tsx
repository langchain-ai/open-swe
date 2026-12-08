import { ChatMessage } from "@langchain/macaw-components/ChatMessage"
import { Button } from "@langchain/macaw-components/Button"
import {
  ArrowUpIcon,
  CaretDownIcon,
  XIcon,
} from "@langchain/macaw-components/icons"
import { Kbd } from "@langchain/macaw-components/Kbd"
import {
  memo,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react"
import { ConversationFind } from "./ConversationFind"
import { ReviewChatActions } from "@/features/reviews/components/ReviewChatActions"
import { ClockIcon } from "@phosphor-icons/react/dist/ssr/Clock"
import { IconButton } from "@langchain/macaw-components/IconButton"
import { TooltipProvider } from "@langchain/macaw-components/Tooltip"

import { SkillPromptText } from "../SkillBadge"
import { AgentTurn } from "./timeline/AgentTurn"
import { TurnFoldRow } from "./timeline/foldRows"
import { groupQuietRuns } from "./quietRuns"
import type { QuietStretch } from "./quietRuns"
import { LiveActivity } from "./timeline/workEntry"
import { usePacedActivityLabel } from "./timeline/LiveActivityStatus"
import { ThinkingSpinner } from "./ThinkingSpinner"
import { SentReply, UserMessage } from "./UserMessage"
import { EmbeddedThreadContext } from "@/features/agents/lib/embeddedThread"
import { ReplyOptionContext } from "@/features/agents/components/chat/ReplyCard"
import type { Message } from "@/features/agents/lib/types"
import { useTranscriptScroll } from "./useTranscriptScroll"
import { turnCosts } from "@/features/agents/lib/contextUsage"
import type { MessagesProps } from "./types"
import { cn, formatElapsed } from "@/lib/utils"
import { useCommandShortcutLabel } from "@/lib/desktopShortcuts"
import { SelectionReply } from "@/features/agents/components/SelectionReply"
import { InlinePlanArtifact } from "@/features/agents/components/InlinePlanArtifact"
import { WorkflowApprovalCard } from "@/features/agents/components/WorkflowApprovalCard"
import { useLiveMarkdownMessageId } from "@/features/agents/lib/provider/useLiveMarkdownMessageId"
import { BackgroundEvent } from "@/features/agents/lib/backgroundEvent"
import { WorkEntryRow } from "./timeline/WorkEntryRow"

/** System senders whose message is the prompt that started the thread: an automation, the API bot or a workflow. */
const PROMPT_SENDER_PREFIXES = [
  "system:schedule:",
  "system:bot/",
  "system:api_key/",
  "system:github_actions/",
]

function QueuedMessages({
  queuedMessages,
  onRemove,
  onSteer,
  steerShortcutId,
}: {
  queuedMessages: NonNullable<MessagesProps["queuedMessages"]>
  onRemove?: (id: string) => void
  onSteer?: (id: string) => void
  steerShortcutId?: string
}) {
  const steerShortcut = useCommandShortcutLabel(
    "composer-alternate-send",
    "mod+enter"
  ).replace("Enter", "↵")
  if (queuedMessages.length === 0) return null

  return (
    <div className="mb-space-3 space-y-space-2" data-testid="queued-messages">
      {queuedMessages.map((message, index) => {
        const imageCount = message.images?.length ?? 0
        const statusLabel = message.waitsForAgent
          ? "Held for the agent. It reads this before its next step, and it starts no run of its own."
          : index === 0
            ? "Sends when the run ends."
            : "Waits for the message ahead of it."
        const status = message.waitsForAgent
          ? "Waiting for the agent"
          : "Queued"
        const own = message.mine !== false && !message.waitsForAgent
        const removable = onRemove && own
        const steerable = onSteer && own
        return (
          <ChatMessage
            key={message.id}
            message={{
              id: message.id,
              role: "user",
              status: "queued",
              content: [],
            }}
            contentClassName="rounded-xl border border-dashed border-default bg-surface-level-2 px-space-3 py-space-2 text-sm"
            isLatest
            data-testid="queued-message"
            data-queued-pending={message.pending ? "true" : "false"}
            data-waits-for-agent={message.waitsForAgent ? "true" : undefined}
          >
            {message.replies?.map((reply, replyIndex) => (
              <SentReply key={replyIndex} reply={reply} />
            ))}
            {message.content && (
              <div className="[overflow-wrap:anywhere] whitespace-pre-wrap">
                <SkillPromptText text={message.content} />
              </div>
            )}
            {imageCount > 0 && (
              <div className="mt-space-1 text-xs text-secondary">
                {imageCount} image{imageCount === 1 ? "" : "s"} attached
              </div>
            )}
            <div className="mt-space-2 flex items-center gap-space-3 text-xs text-secondary">
              <span
                className="inline-flex h-6 items-center gap-space-1"
                title={statusLabel}
                aria-label={`${status}. ${statusLabel}`}
              >
                <ClockIcon size={14} weight="regular" aria-hidden />
                {status}
                <span className="ml-space-1 size-1.5 animate-status-pulse rounded-full bg-current" />
              </span>
              {message.sender && <span>from {message.sender}</span>}
              {(removable || steerable) && (
                <div className="ml-auto flex items-center gap-0.5">
                  {steerable && (
                    <IconButton
                      icon={ArrowUpIcon}
                      label="Steer now"
                      tooltipProps={
                        message.id === steerShortcutId
                          ? {
                              title: (
                                <span className="inline-flex items-center gap-space-1">
                                  Steer now <Kbd>{steerShortcut}</Kbd>
                                </span>
                              ),
                            }
                          : undefined
                      }
                      size="sm"
                      color="secondary"
                      variant="plain"
                      className="disabled:bg-transparent"
                      onPointerDown={(event) => event.preventDefault()}
                      onClick={() => onSteer(message.id)}
                      disabled={message.pending}
                      loading={message.steering}
                      data-testid="queued-message-steer"
                    />
                  )}
                  {removable && (
                    <IconButton
                      icon={XIcon}
                      label="Cancel and return to the composer"
                      size="sm"
                      color="secondary"
                      variant="plain"
                      className="disabled:bg-transparent"
                      onPointerDown={(event) => event.preventDefault()}
                      onClick={() => onRemove(message.id)}
                      disabled={message.pending || message.steering}
                      data-testid="queued-message-cancel"
                    />
                  )}
                </div>
              )}
            </div>
          </ChatMessage>
        )
      })}
    </div>
  )
}

function quietStretchLabel(stretch: QuietStretch): string {
  const parts = [`${stretch.runCount} runs without a reply`]
  if (stretch.durationMs !== null && stretch.durationMs >= 1000)
    parts.push(formatElapsed(stretch.durationMs))
  if (stretch.actionCount > 0)
    parts.push(
      `${stretch.actionCount} action${stretch.actionCount === 1 ? "" : "s"}`
    )
  return parts.join(" · ")
}

function quietStretchTriggers(stretch: QuietStretch): string | undefined {
  if (stretch.triggers.length === 0) return undefined
  return `woken by ${stretch.triggers
    .map(([name, count]) => (count > 1 ? `${name} ×${count}` : name))
    .join(", ")}`
}

export const Messages = memo(function MessagesComponent({
  messages,
  transcript = messages,
  threadId,
  scrollKey,
  showPlanArtifact = false,
  onOpenArtifact,
  runCosts,
  emptyState,
  footer,
  pollWorkflowApprovalsWhileActive = false,
  queuedMessages = [],
  onRemoveQueuedMessage,
  onSteerQueuedMessage,
  steerShortcutQueuedId,
  onReply,
  isStreaming,
  streamIsLoading,
  isThinking,
  isWaitingForDelegatedWork = false,
  idleActivity,
  settingUpSandbox,
  isOffloading = false,
  reconnectLabel = null,
  localRepo,
  contentWidthClass = "max-w-[42rem]",
  contentPaddingClass = "px-space-5",
  bottomInset = 0,
  loadEarlier = null,
  scrollButtonSlot = "internal",
  onShowScrollToBottomChange,
  scrollControlRef,
  onApprove,
  onReject,
  onAutoApprove,
  onOpenFile,
}: MessagesProps) {
  const embedded = useContext(EmbeddedThreadContext)
  const sendReply = useContext(ReplyOptionContext)
  const {
    scrollRef,
    contentRef,
    reserveRef,
    showScrollToBottom,
    scrollToBottom,
    pinMessage,
    capturePrependAnchor,
  } = useTranscriptScroll({ scrollKey, messages, isStreaming, loadEarlier })

  const transcriptRef = useRef<HTMLDivElement>(null)
  const loadAll = loadEarlier?.onLoadAll
  const visibleMessages = useMemo(
    () => messages.filter((message) => !message.hidden),
    [messages]
  )
  const visibleTranscript = useMemo(
    () => transcript.filter((message) => !message.hidden),
    [transcript]
  )
  const renderableMessageIds = new Set(
    visibleMessages
      .filter(
        (message) =>
          message.structuredSenderKind !== "system" ||
          message.taskEvent ||
          BackgroundEvent.fromMessage(message) ||
          message.structuredSenderId === "system:sandbox-handoff" ||
          PROMPT_SENDER_PREFIXES.some((prefix) =>
            message.structuredSenderId?.startsWith(prefix)
          )
      )
      .map((message) => message.id)
  )
  const costsByTurn = useMemo(
    () => turnCosts(visibleMessages, runCosts),
    [visibleMessages, runCosts]
  )
  const liveMarkdownMessageId = useLiveMarkdownMessageId(
    visibleMessages,
    streamIsLoading,
    isStreaming
  )

  useEffect(() => {
    if (!scrollControlRef) return
    scrollControlRef.current = { scrollToBottom, pinMessage }
    return () => {
      scrollControlRef.current = null
    }
  }, [pinMessage, scrollToBottom, scrollControlRef])

  useEffect(() => {
    onShowScrollToBottomChange?.(showScrollToBottom)
  }, [onShowScrollToBottomChange, showScrollToBottom])

  const repoPath = localRepo?.path
  const transcriptEntries = useMemo(
    () =>
      groupQuietRuns(
        visibleMessages,
        isStreaming ? visibleMessages.at(-1)?.id : undefined
      ),
    [visibleMessages, isStreaming]
  )
  const [expandedStretches, setExpandedStretches] = useState<
    Record<string, boolean>
  >({})
  const toggleStretch = useCallback((key: string) => {
    setExpandedStretches((prev) => ({ ...prev, [key]: !(prev[key] ?? false) }))
  }, [])

  const lastAgentIndex = visibleMessages.findLastIndex(
    (message) => message.author === "agent"
  )
  const lastMessage = visibleMessages.at(-1)
  const rawActivity = reconnectLabel
    ? LiveActivity.status(reconnectLabel, true)
    : isOffloading
      ? LiveActivity.status("Offloading conversation...", true)
      : isWaitingForDelegatedWork
        ? LiveActivity.status("Waiting for delegated work…", true)
        : settingUpSandbox
          ? LiveActivity.status("Agent is setting up the environment…", true)
          : isStreaming && lastMessage?.author === "agent"
            ? LiveActivity.fromChunks(lastMessage.chunks, repoPath)
            : LiveActivity.status("Thinking…")
  const workingSince =
    lastMessage?.author === "user" &&
    (lastMessage.optimistic || !lastMessage.timestampIsFallback)
      ? Date.parse(lastMessage.timestamp)
      : undefined

  const activityActive =
    !!reconnectLabel ||
    isOffloading ||
    isWaitingForDelegatedWork ||
    (!!(isThinking || streamIsLoading || isStreaming) &&
      !(
        isStreaming &&
        lastAgentIndex >= 0 &&
        lastAgentIndex === visibleMessages.length - 1
      ))
  const activityLabel = usePacedActivityLabel(
    rawActivity.label,
    rawActivity.urgent,
    Boolean(isStreaming || activityActive)
  )

  const renderMessage = (message: Message, index: number) => {
    if (!renderableMessageIds.has(message.id)) return null
    const isLastMessage = index === visibleMessages.length - 1
    const messageIsStreaming = isStreaming && isLastMessage
    const messageIsMarkdownLive = message.id === liveMarkdownMessageId
    const event = BackgroundEvent.fromMessage(message)
    if (event) {
      return (
        <div
          key={message.id}
          className="my-space-2"
          data-message-id={message.id}
        >
          <WorkEntryRow
            entry={{
              icon: event.failed ? "circle-alert" : "zap",
              heading: event.heading,
              preview: null,
              status: "unknown",
              expandedText: event.detail ?? null,
              loadExpandedText: null,
            }}
            timestamp={
              message.timestampIsFallback ? undefined : message.timestamp
            }
          />
        </div>
      )
    }

    if (
      message.author === "user" ||
      message.structuredSenderKind === "system"
    ) {
      return (
        <UserMessage key={message.id} message={message} threadId={threadId} />
      )
    }

    return (
      <AgentTurn
        key={message.id}
        threadId={threadId}
        message={message}
        isStreaming={messageIsStreaming && !isOffloading}
        isMarkdownLive={messageIsMarkdownLive}
        repoPath={repoPath}
        activityLabel={messageIsStreaming ? activityLabel : undefined}
        cost={costsByTurn.get(message.id)}
        onReply={isLastMessage && !messageIsStreaming ? sendReply : undefined}
        onApprove={onApprove}
        onReject={onReject}
        onAutoApprove={onAutoApprove}
        onOpenFile={onOpenFile}
      />
    )
  }

  return (
    <TooltipProvider>
      <div className="relative min-h-0 min-w-0 flex-1">
        <ConversationFind
          key={scrollKey ?? threadId}
          root={transcriptRef}
          hasEarlier={Boolean(loadEarlier)}
          onOpen={
            loadAll
              ? () => {
                  capturePrependAnchor()
                  loadAll()
                }
              : undefined
          }
        />
        <div
          data-transcript-scroll
          ref={scrollRef}
          // Gutter on both edges: the centered column keeps its position when the
          // scrollbar appears, so it stays aligned with the composer below it.
          className={cn(
            "h-full min-h-0 min-w-0 [scrollbar-gutter:stable_both-edges] overflow-x-hidden overflow-y-auto py-space-5 text-sm leading-[1.6] antialiased",
            embedded?.transcriptScrollClassName
          )}
        >
          <div
            ref={contentRef}
            className={`w-full ${contentWidthClass} mx-auto min-w-0 ${contentPaddingClass}`}
            style={bottomInset > 0 ? { paddingBottom: bottomInset } : undefined}
          >
            {loadEarlier && (
              <Button
                color="secondary"
                variant="plain"
                size="sm"
                aria-label={
                  loadEarlier.loading
                    ? "Loading earlier turns…"
                    : "Load earlier turns"
                }
                type="button"
                disabled={loadEarlier.loading}
                onClick={() => {
                  capturePrependAnchor()
                  loadEarlier.onLoadEarlier()
                }}
                className="mb-space-3 w-full py-space-1 text-center text-secondary hover:text-primary focus-visible:ring-2 focus-visible:ring-focus focus-visible:outline-none disabled:cursor-default"
              >
                {loadEarlier.loading
                  ? "Loading earlier turns…"
                  : "Load earlier turns"}
              </Button>
            )}
            {!isStreaming && renderableMessageIds.size === 0 && emptyState}
            <div ref={transcriptRef}>
              {transcriptEntries.map((entry) => {
                if (entry.type === "message")
                  return renderMessage(entry.message, entry.index)
                const { stretch } = entry
                const expanded = expandedStretches[stretch.key] ?? false
                return (
                  <div
                    key={stretch.key}
                    className="my-space-2"
                    data-testid="quiet-stretch"
                  >
                    {/* Saved reading positions anchor on message ids. */}
                    {!expanded &&
                      stretch.messages.map((message) => (
                        <span
                          key={message.id}
                          aria-hidden
                          className="block h-0"
                          data-message-id={message.id}
                        />
                      ))}
                    <TurnFoldRow
                      label={quietStretchLabel(stretch)}
                      detail={quietStretchTriggers(stretch)}
                      active={false}
                      expanded={expanded}
                      onToggle={() => toggleStretch(stretch.key)}
                    />
                    {expanded &&
                      stretch.messages.map((message) =>
                        renderMessage(message, -1)
                      )}
                  </div>
                )
              })}
            </div>
            <ReviewChatActions messages={visibleTranscript} />
            {threadId && showPlanArtifact && (
              <InlinePlanArtifact threadId={threadId} onOpen={onOpenArtifact} />
            )}
            {threadId && (
              <WorkflowApprovalCard
                threadId={threadId}
                pollWhileActive={pollWorkflowApprovalsWhileActive}
                latestUserMessageAt={
                  visibleTranscript.findLast(
                    (message) =>
                      message.author === "user" &&
                      message.structuredSenderKind !== "system" &&
                      !message.timestampIsFallback
                  )?.timestamp
                }
              />
            )}
            {/* Above the queue: the live run's activity, then what waits for it. */}
            <ThinkingSpinner
              isActive={activityActive}
              label={activityLabel}
              since={workingSince}
            />
            {!(
              activityActive ||
              isThinking ||
              streamIsLoading ||
              isStreaming
            ) && idleActivity}
            <QueuedMessages
              queuedMessages={queuedMessages}
              onRemove={onRemoveQueuedMessage}
              onSteer={onSteerQueuedMessage}
              steerShortcutId={steerShortcutQueuedId}
            />
            {footer}
          </div>
          <div ref={reserveRef} aria-hidden />
        </div>

        {onReply && (
          <SelectionReply containerRef={scrollRef} onReply={onReply} />
        )}

        {scrollButtonSlot === "internal" && showScrollToBottom && (
          <IconButton
            icon={CaretDownIcon}
            label="Scroll to bottom"
            size="md"
            round
            color="secondary"
            variant="outlined"
            onClick={scrollToBottom}
            className="absolute left-1/2 z-floating-bar -translate-x-1/2 shadow-md"
            style={{ bottom: bottomInset > 0 ? bottomInset + 8 : 16 }}
          />
        )}
      </div>
    </TooltipProvider>
  )
})
