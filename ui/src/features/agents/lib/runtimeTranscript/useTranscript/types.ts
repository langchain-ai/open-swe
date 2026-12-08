/**
 * What `/transcript` and the `transcript` stream send.
 *
 * The records are copied from langchainplus `claude/transcript-api-m0-stream`
 * at 0d78124, `langgraph-api/api/langgraph_api/transcript/records.py`. The
 * page and the stream events come from `builder.py`, `reader.py` and
 * `projection.py` at the same commit. Check them against those files for drift;
 * README.md's Sources lists the rechecks since.
 *
 * A thread's conversation is a list of turns, and each turn a list of items:
 * messages, tool calls and interrupts. Both endpoints build the same ids, so a
 * client replaces what it has by id: a turn's id is the run that started it, a
 * message item keeps its message id, a tool call its tool-call id and an
 * interrupt its interrupt id. The messages a thread held before its first run
 * (a state update's, or ones its first run resent) are the oldest turn, with the
 * thread's id and no runs.
 *
 * Servers may add fields. The hook passes records through as they come, so
 * new fields reach the app untouched.
 */

export type Role = "user" | "assistant" | "tool" | "system"

/**
 * A message being streamed is in progress until its stored message completes
 * it; one a retried model call replaced is discarded. One a failed or cancelled
 * run cut off is incomplete until the run's end, then discarded unless the
 * run's stored turn has it.
 */
export type MessageStatus =
  | "in_progress"
  | "completed"
  | "incomplete"
  | "discarded"

/**
 * A tool call is in progress while its arguments stream, then running until its
 * result arrives. A human-in-the-loop interrupt holds it at awaiting_approval.
 * One its turn ended without a result, such as a running call a cancel cut off
 * or one a new message left unapproved, is incomplete, on the page too. One cut
 * off while its arguments streamed is incomplete until the run's end, then
 * discarded, as a message is.
 */
export type ToolCallStatus =
  | "in_progress"
  | "running"
  | "awaiting_approval"
  | "completed"
  | "error"
  | "incomplete"
  | "discarded"

/**
 * A pending interrupt a new turn left unanswered is discarded. Only the stream
 * sends that, as the page leaves the interrupt out, and a client drops it.
 */
export type InterruptStatus = "pending" | "resolved" | "discarded"

export type SubagentStatus = "pending" | "completed" | "error"

/** Why the model stopped, the same for every provider. */
export type EndReason =
  | "end_turn"
  | "tool_use"
  | "max_tokens"
  | "refusal"
  | "other"

/**
 * Whether the agent got a turn's input: queued until its run starts, then
 * delivered, or undelivered when the run ended before the input reached the
 * thread's state.
 */
export const INPUT_STATUS = {
  queued: "queued",
  delivered: "delivered",
  undelivered: "undelivered",
} as const

export type InputStatus = (typeof INPUT_STATUS)[keyof typeof INPUT_STATUS]

export const TURN_STATUS = {
  queued: "queued",
  running: "running",
  paused: "paused",
  completed: "completed",
  error: "error",
  cancelled: "cancelled",
  /** Stream only: the turn left the transcript, as a taken steer's does. A client drops it. */
  discarded: "discarded",
} as const

export type TurnStatus = (typeof TURN_STATUS)[keyof typeof TURN_STATUS]

export interface TextBlock {
  type: "text" | "reasoning"
  text: string
  truncated?: boolean
  /** Bytes of the full text, when `text` is a preview. */
  size?: number
}

/**
 * LangChain's standard data block: a `url`, the bytes as `base64` with their
 * `mime_type`, or a `file_id` in the model provider's file store.
 */
interface DataBlockSource {
  url?: string
  base64?: string
  mime_type?: string
  file_id?: string
  /**
   * What a harness adds to the block, such as the `deepagents_blob` digest of
   * a block whose bytes Deep Agents moved out of thread state.
   */
  extras?: Record<string, unknown>
}

export interface ImageBlock extends DataBlockSource {
  type: "image"
}

/** A document, such as a PDF, that isn't an image, audio or video. */
export interface FileBlock extends DataBlockSource {
  type: "file"
  filename?: string
}

export interface MediaBlock extends DataBlockSource {
  type: "audio" | "video"
}

export type ContentBlock = TextBlock | ImageBlock | FileBlock | MediaBlock

export interface Subagent {
  name: string | null
  status: SubagentStatus
}

export interface MessageItem {
  type: "message"
  id: string | null
  /** A `Role`, or another LangChain message type as it is. */
  role: Role | (string & {})
  status: MessageStatus
  content: ContentBlock[]
  /** Assistant messages only. */
  name?: string | null
  end_reason?: EndReason | null
}

export interface InputItem {
  type: "message"
  id: string | null
  role: Role | (string & {})
  status: InputStatus
  content: ContentBlock[]
}

export interface ToolCallItem {
  type: "tool_call"
  id: string | null
  name: string | null
  /**
   * The JSON text so far while the model is still writing the call (`null`
   * before langchainplus#70006), then the parsed arguments. The hook doesn't
   * apply `args` deltas, so it holds the text as of the call's last item event.
   */
  args: unknown
  status: ToolCallStatus
  output: ContentBlock[] | null
  /** `task` calls only. */
  subagent?: Subagent
}

export interface InterruptItem {
  type: "interrupt"
  id: string | null
  /** The tool call a human-in-the-loop request holds for approval. */
  tool_call_id: string | null
  value: unknown
  status: InterruptStatus
  answer: unknown
}

export type Item = MessageItem | ToolCallItem | InterruptItem

export interface Turn {
  /** The run that started the turn, or the thread's id for messages from before its first run. */
  id: string
  status: TurnStatus
  run_ids: string[]
  inputs: InputItem[]
  /** Oldest first. */
  items: Item[]
  /** Where `edit` and `regenerate` start from. Absent when the turn can't be replaced. */
  edit_from?: string
}

/** `GET /threads/{id}/transcript?format=items` (`builder.py`). */
export interface Page {
  /** Newest first. */
  turns: Turn[]
  /** Opaque. Pass it as `cursor` for the page before this one. */
  next_cursor: string | null
  /** Opaque. Pass it as `after` to follow the stream from this page. */
  position: string
}

/** The `transcript` stream's events (`projection.py`, `reader.py`). */
export interface StreamEvents {
  /** A turn's record, without its items, which come as their own events. */
  turn: { turn: Omit<Turn, "items"> }
  item: { turn_id: string; item: Item }
  /**
   * Text to place at `offset` (UTF-16 code units). For `text` and `reasoning`,
   * `item_id` is a message and `index` the block's position in its `content`.
   * For `args`, `item_id` is a tool call, `index` is 0 and the offset is into
   * the raw JSON of its arguments.
   */
  delta: {
    turn_id: string
    item_id: string
    part: "text" | "reasoning" | "args"
    index: number
    offset: number
    text: string
  }
  /** A root `custom` stream event, passed through. */
  custom: { turn_id: string; data: unknown }
  /** The stream can't continue. It closes after this, and the client rereads the page. */
  reset: { reason: "expired" | "branch" | "backlog" | (string & {}) }
}

export type Delta = StreamEvents["delta"]

/** One `transcript` stream event, as `onEvent` gets it: the SSE event's name and its data. */
export type TranscriptEvent = {
  [Name in keyof StreamEvents]: { event: Name; data: StreamEvents[Name] }
}[keyof StreamEvents]
