import type {
  Message,
  LocalRepo,
  QueuedThreadMessage,
} from "@/features/agents/lib/types"
import type { PassageReply } from "@/features/agents/utils/passageReply"
import type { Cost } from "@/features/agents/lib/contextUsage"

export interface ApprovalCallbacks {
  onApprove?: (approvalRequestId: string) => void
  onReject?: (approvalRequestId: string) => void
  onAutoApprove?: (approvalRequestId: string) => void
  /** Reveal a path in the side panel's diff view. */
  onOpenFile?: (filePath: string) => void
}

export interface LoadEarlier {
  loading: boolean
  onLoadEarlier: () => void
  /** Shows every earlier turn at once, so find and a remembered position reach them. Only when they're already loaded. */
  onLoadAll?: () => void
}

export type MessagesScrollControl = {
  scrollToBottom: () => void
  /** Hold a message the user is sending at the top while the reply fills in. */
  pinMessage: (messageId: string) => void
}

export interface MessagesProps extends ApprovalCallbacks {
  messages: Array<Message>
  /** The whole thread when `messages` holds only its newest turns, for what must see every turn: review drafts and approval cards. */
  transcript?: Array<Message>
  /** Cloud threads only; enables the git-sourced changed-files card per turn. */
  threadId?: string
  /** Identity for remembering the scroll position across navigation. */
  scrollKey?: string
  showPlanArtifact?: boolean
  onOpenArtifact?: () => void
  /** Each run's cost, by invocation id, shown beside its turn's timestamp. */
  runCosts?: Record<string, Cost>
  emptyState?: React.ReactNode
  footer?: React.ReactNode
  pollWorkflowApprovalsWhileActive?: boolean
  queuedMessages?: Array<QueuedThreadMessage>
  /** Drop a queued message and hand it back to the composer. */
  onRemoveQueuedMessage?: (id: string) => void
  /** Take a queued message out of the queue and steer the live run with it. */
  onSteerQueuedMessage?: (id: string) => void
  /** The queued message ⌘↵ in an empty composer steers, whose tooltip shows the shortcut. */
  steerShortcutQueuedId?: string
  /** Offers Reply on selected transcript text, attaching the reply to the next message. */
  onReply?: (reply: PassageReply) => void
  isStreaming: boolean
  /** Live run signal from `useStream().isLoading` — drives Streamdown token animation. */
  streamIsLoading?: boolean
  /** When set, drives the thinking spinner (stream + pending). Falls back to streamIsLoading/isStreaming. */
  isThinking?: boolean
  isWaitingForDelegatedWork?: boolean
  /** Takes the activity line's place while no run is live, such as background work the thread waits on. */
  idleActivity?: React.ReactNode
  settingUpSandbox?: boolean
  isOffloading?: boolean
  /** Takes over the activity line while the event stream is reconnecting. */
  reconnectLabel?: string | null
  localRepo?: LocalRepo | null
  contentWidthClass?: string
  /** Horizontal padding on centered content (scroll track stays edge-to-edge). */
  contentPaddingClass?: string
  /** Extra scroll padding so content can scroll under a bottom overlay (e.g. floating prompt). */
  bottomInset?: number
  /** When "external", parent renders the scroll button (e.g. above a floating prompt). */
  scrollButtonSlot?: "internal" | "external"
  /** Set when turns older than the loaded window remain on the server. */
  loadEarlier?: LoadEarlier | null
  onShowScrollToBottomChange?: (show: boolean) => void
  scrollControlRef?: React.MutableRefObject<MessagesScrollControl | null>
}
