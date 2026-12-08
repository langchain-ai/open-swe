import { maybeDiffFromArgs, outputIframeDisplay } from "./toolDisplay"
import { AIMessage, HumanMessage, ToolMessage } from "@langchain/core/messages"
import { messageArrivalTimestamp } from "./messageTimestamps"
import {
  collectStructuredEntities,
  isSilentSender,
  parseStructuredInput,
} from "./structuredInputMessages"
import { humanizeToolName } from "./toolNames"
import type { BaseMessage } from "@langchain/core/messages"
import type { AssembledToolCall } from "@langchain/react"

import { dashboardApiUrl } from "@/lib/dashboard-fetch"

import type { StructuredEntity } from "./structuredInputMessages"
import type { PassageReply } from "@/features/agents/utils/passageReply"
import type {
  AnyImageChunk,
  Chunk,
  Message,
  ModelFallback,
  ToolExecutionChunk,
} from "./types"

function senderNote(entity: StructuredEntity | undefined): string | undefined {
  if (entity?.senderType === "bot") return undefined
  if (entity?.openSweAccount === "unlinked") return "not a Robin user"
  return undefined
}

const READ_TOOLS = new Set(["read_file", "read", "ls"])
const EDIT_TOOLS = new Set([
  "write_file",
  "edit_file",
  "str_replace",
  "write",
  "edit",
  "patch",
])
const EXECUTE_TOOLS = new Set(["execute", "bash", "shell", "run_terminal_cmd"])
const SEARCH_TOOLS = new Set(["glob", "grep", "web_search", "search"])
const FETCH_TOOLS = new Set(["fetch", "fetch_url", "http_request"])
/** Bookkeeping calls the transcript never shows. */
export const INTERNAL_TOOLS = new Set(["confirming_completion", "no_op"])

type ToolKind = ToolExecutionChunk["toolKind"]

export function toolKind(name: string): ToolKind {
  const lowered = name.toLowerCase()
  if (lowered.startsWith("mcp_")) return "other"
  if (lowered === "task") return "task"
  if (lowered === "eval") return "code"
  if (lowered === "background_execute") return "background"
  if (lowered === "read_only_sql") return "sql"
  if (lowered === "slack_reply") return "slack"
  if (
    lowered === "connect_managed_tools" ||
    lowered === "add_managed_tools_server"
  )
    return "managed-tools"
  if (lowered === "linear_comment") return "linear"
  if (
    EDIT_TOOLS.has(lowered) ||
    ["edit", "write", "replace"].some((t) => lowered.includes(t))
  ) {
    return "edit"
  }
  if (EXECUTE_TOOLS.has(lowered)) return "execute"
  if (FETCH_TOOLS.has(lowered)) return "fetch"
  if (SEARCH_TOOLS.has(lowered)) return "search"
  if (READ_TOOLS.has(lowered) || lowered.includes("read")) return "read"
  if (lowered === "think") return "think"
  return "other"
}

export function toolTitle(name: string, args: Record<string, unknown>): string {
  if (name.toLowerCase().startsWith("mcp_")) return humanizeToolName(name)
  const path = args.path ?? args.file_path ?? args.target_file
  if (typeof path === "string" && path.trim()) return `${name} ${path.trim()}`
  const command = args.command
  if (typeof command === "string" && command.trim()) {
    return command.trim().split("\n")[0]?.slice(0, 120) ?? ""
  }
  return humanizeToolName(name)
}

function parseToolArgs(raw: unknown): Record<string, unknown> {
  if (raw && typeof raw === "object" && !Array.isArray(raw))
    return raw as Record<string, unknown>
  if (typeof raw === "string") {
    try {
      const parsed = JSON.parse(raw)
      return parsed && typeof parsed === "object" && !Array.isArray(parsed)
        ? (parsed as Record<string, unknown>)
        : { raw }
    } catch {
      return { raw }
    }
  }
  return {}
}

type AgentTurn = {
  id: string
  author: Message["author"]
  timestamp: string
  turnKey?: string
  invocationIds: Array<string>
  modelFallback?: ModelFallback
  startedAt: string
  timestampIsFallback?: boolean
  chunks: Array<Chunk>
}

type MessageTimestamp = {
  value: string
  isFallback: boolean
}

/** Resolves a message's time from the one it carries, if any; see {@link MessageClock}. */
export type MessageTimeOf = (
  messageId: string,
  sentAt: string | undefined
) => string | undefined

function carriedCreatedAt(raw: BaseMessage): string | undefined {
  const msg = raw as unknown as Record<string, unknown>
  const createdAt = msg.created_at
  if (typeof createdAt === "string" && createdAt) return createdAt
  const responseMetadata = msg.response_metadata
  if (responseMetadata && typeof responseMetadata === "object") {
    const metadataCreatedAt = (responseMetadata as Record<string, unknown>)
      .created_at
    if (typeof metadataCreatedAt === "string" && metadataCreatedAt)
      return metadataCreatedAt
  }
  return undefined
}

/** The planned and answering models MDA stamps on a reply its fallback gave. */
function modelFallbackOf(raw: AIMessage): ModelFallback | undefined {
  const value: unknown = raw.response_metadata?.open_swe_model_fallback
  if (!value || typeof value !== "object") return undefined
  const { planned, answered } = value as Record<string, unknown>
  return typeof planned === "string" && typeof answered === "string"
    ? { planned, answered }
    : undefined
}

function messageTimestamp(
  raw: BaseMessage,
  msgId: string,
  timeOf: MessageTimeOf | undefined,
  sentAt: string | undefined = carriedCreatedAt(raw)
): MessageTimestamp {
  const value = timeOf ? timeOf(msgId, sentAt) : sentAt
  return value
    ? { value, isFallback: false }
    : { value: new Date().toISOString(), isFallback: true }
}

/**
 * Pull reasoning ("thinking") text out of a message's standard content blocks.
 * `@langchain/core` v1 normalizes provider-specific reasoning (Anthropic
 * `thinking`, OpenAI reasoning, …) into `{ type: "reasoning", reasoning }`
 * blocks via the `contentBlocks` getter, so we don't have to parse each
 * provider's raw shape ourselves. Gemini's thoughts stay raw `thinking`
 * blocks: Python labels its messages `google_genai`, which has no translator.
 */
function reasoningText(raw: BaseMessage): string {
  let blocks: ReadonlyArray<{ type: string; [key: string]: unknown }>
  try {
    blocks = raw.contentBlocks
  } catch {
    return ""
  }
  let text = ""
  for (const block of blocks) {
    // Reasoning blocks can arrive without a summary (e.g. OpenAI reasoning
    // models emit `{ type: "reasoning", extras: { content: [] } }` with no
    // `reasoning` field) — skip those so we don't render a "Thought" block
    // whose body is the literal string "undefined".
    const reasoning: unknown =
      block.type === "reasoning"
        ? block.reasoning
        : block.type === "thinking"
          ? block.thinking
          : undefined
    if (typeof reasoning === "string") text += reasoning
  }
  return text.trim()
}

type InlineImage = { base64?: string; mimeType?: string }

function dataUrlImage(url: unknown): InlineImage {
  const match =
    typeof url === "string"
      ? /^data:(image\/[^;]+);base64,(.+)$/s.exec(url)
      : null
  return match ? { mimeType: match[1], base64: match[2] } : {}
}

/** The bytes an `image` or `image_url` content block carries inline, if any. */
function inlineImage(block: Record<string, unknown>): InlineImage {
  if (block.type === "image") {
    const data = block.data ?? block.base64
    const mimeType = block.mime_type ?? block.mimeType
    if (typeof data === "string" && typeof mimeType === "string")
      return { base64: data, mimeType }
    // The standard block's data-URL form, which MDA's browser screenshots use.
    return dataUrlImage(block.url)
  }
  if (block.type === "image_url") {
    const imageUrl = block.image_url
    return dataUrlImage(
      imageUrl && typeof imageUrl === "object"
        ? (imageUrl as Record<string, unknown>).url
        : undefined
    )
  }
  return {}
}

/**
 * Where the dashboard serves an image the state read links to in place of its
 * bytes: the thread's stored attachment, behind the thread's own read check.
 * Older backends serve it under `/transcript`; the path is kept as sent.
 */
const STORED_IMAGE_PATH =
  /^\/dashboard\/api(\/threads\/[^/?#]+\/(?:transcript\/)?attachments\/[^/?#]+)$/

function storedImagePath(url: string): string | undefined {
  return STORED_IMAGE_PATH.exec(url)?.[1]
}

/** The SHA-256 digest MDA names an image by after it moves the bytes out of thread state. */
const BLOB_DIGEST = /^[0-9a-f]{64}$/

/**
 * The digest of a block MDA offloaded, which carries no bytes or URL of its
 * own, under the block's `extras`, or on the block itself for stubs
 * deepagents wrote before 0.7.45.
 */
function blobDigest(block: Record<string, unknown>): string | undefined {
  const { extras } = block
  const digest =
    block.deepagents_blob ??
    (extras && typeof extras === "object" && !Array.isArray(extras)
      ? (extras as Record<string, unknown>).deepagents_blob
      : undefined)
  return typeof digest === "string" && BLOB_DIGEST.test(digest)
    ? digest
    : undefined
}

/** The digest of an image MDA offloaded. */
function offloadedDigest(block: Record<string, unknown>): string | undefined {
  return block.type === "image" ? blobDigest(block) : undefined
}

/** Where the dashboard serves a blob MDA offloaded from the thread's state. */
function blobUrl(threadId: string, digest: string): string {
  return dashboardApiUrl(
    `/threads/${encodeURIComponent(threadId)}/blobs/${digest}`
  )
}

/**
 * What a content block shows: its inline bytes, or the stored copy it links to,
 * which loads with the session when shown. A stored file (a `file` block, which
 * the server adds for what the run read from its sandbox) shows by its name. An
 * image MDA offloaded carries only its digest (`deepagents_blob`), which the
 * dashboard serves for the thread.
 */
function imageChunk(
  block: Record<string, unknown>,
  threadId: string | undefined
): AnyImageChunk | null {
  const fileName = block.fileName ?? block.file_name
  const named = typeof fileName === "string" && fileName ? { fileName } : {}
  const { base64, mimeType } = inlineImage(block)
  if (base64 && mimeType) return { kind: "image", base64, mimeType, ...named }
  const digest = offloadedDigest(block)
  if (digest && threadId) {
    const blobType = block.mime_type ?? block.mimeType
    return {
      kind: "image",
      url: blobUrl(threadId, digest),
      credentials: "session",
      ...(typeof blobType === "string" ? { mimeType: blobType } : {}),
      ...named,
    }
  }
  const path =
    (block.type === "image" || block.type === "file") &&
    typeof block.url === "string"
      ? storedImagePath(block.url)
      : undefined
  if (!path) return null
  const storedType = block.mime_type
  return {
    kind: "image",
    url: dashboardApiUrl(path),
    credentials: "session",
    ...(typeof storedType === "string" ? { mimeType: storedType } : {}),
    ...named,
  }
}

/**
 * A file a person attached, shown as a named chip as the composer showed it:
 * its inline bytes, or the digest MDA stored them under once it offloaded them.
 * A tool result names its files in its output text instead.
 */
function fileChunk(
  block: Record<string, unknown>,
  threadId: string | undefined
): AnyImageChunk | null {
  if (block.type !== "file") return null
  const { base64, mime_type: mimeType } = block
  if (typeof mimeType !== "string") return null
  const fileName = block.filename ?? block.file_name
  const named = typeof fileName === "string" && fileName ? { fileName } : {}
  if (typeof base64 === "string")
    return { kind: "image", base64, mimeType, ...named }
  const digest = blobDigest(block)
  if (threadId && digest)
    return {
      kind: "image",
      url: blobUrl(threadId, digest),
      credentials: "session",
      mimeType,
      ...named,
    }
  return null
}

function attachmentChunks(
  content: unknown,
  threadId: string | undefined
): Array<AnyImageChunk> {
  if (!Array.isArray(content)) return []
  return content.flatMap((item: unknown) => {
    if (!item || typeof item !== "object" || Array.isArray(item)) return []
    const block = item as Record<string, unknown>
    const chunk = imageChunk(block, threadId) ?? fileChunk(block, threadId)
    return chunk ? [chunk] : []
  })
}

function imageChunks(
  content: unknown,
  threadId: string | undefined
): Array<AnyImageChunk> {
  if (!Array.isArray(content)) return []

  const chunks: Array<AnyImageChunk> = []
  for (const item of content) {
    if (!item || typeof item !== "object" || Array.isArray(item)) continue
    const chunk = imageChunk(item as Record<string, unknown>, threadId)
    if (chunk) chunks.push(chunk)
  }
  return chunks
}

/**
 * Map the SDK's assembled tool-call lifecycle status onto the UI status.
 * `stream.toolCalls` exposes a fully-assembled, reactive view of each call
 * ({@link AssembledToolCall}) so we no longer hand-match AI `tool_calls` to
 * their `ToolMessage` results to derive status/output.
 */
function toolStatus(
  assembled: AssembledToolCall | undefined,
  toolMessage: ToolMessage | undefined
): ToolExecutionChunk["status"] {
  if (assembled) {
    if (assembled.status === "finished") return "completed"
    if (assembled.status === "error") return "error"
    if (assembled.status === "incomplete") return "stopped"
    return "in_progress"
  }
  if (toolMessage) return toolMessage.status === "error" ? "error" : "completed"
  return "in_progress"
}

function toolOutputText(
  assembled: AssembledToolCall | undefined,
  toolMessage: ToolMessage | undefined
): string | undefined {
  const value = assembled?.output
  if (value != null) {
    if (typeof value === "string") return value.trim() || undefined
    const content: unknown = toolMessage?.content
    if (Array.isArray(content)) {
      const lines = content.flatMap((item: unknown): Array<string> => {
        if (typeof item === "string") return [item]
        if (!item || typeof item !== "object") return []
        const block = item as Record<string, unknown>
        if (typeof block.text === "string") return [block.text]
        // imageChunks shows these.
        if (imageChunk(block, undefined) || offloadedDigest(block)) return []
        const mimeType = block.mime_type ?? block.mimeType
        const imageUrl = block.image_url
        const link =
          block.url ??
          (imageUrl && typeof imageUrl === "object"
            ? (imageUrl as Record<string, unknown>).url
            : imageUrl)
        const dataUrl = typeof link === "string" && link.startsWith("data:")
        const payload =
          block.base64 ??
          block.data ??
          (dataUrl ? link.slice(link.indexOf(",") + 1) : undefined)
        const size =
          typeof payload === "string"
            ? `, ${Math.ceil((payload.length * 3) / 4 / 1024)} KB`
            : ""
        const href = typeof link === "string" && !dataUrl ? ` ${link}` : ""
        return [
          `[${String(block.type ?? "block")}${typeof mimeType === "string" ? ` ${mimeType}` : ""}${size}]${href}`,
        ]
      })
      return lines.join("\n").trim() || undefined
    }
    try {
      return JSON.stringify(value)
    } catch {
      return String(value)
    }
  }
  const text = toolMessage?.text.trim()
  return text || undefined
}

type RawEntry =
  | { kind: "skip"; referencedSender?: string }
  | { kind: "entity"; id: string; entity: StructuredEntity }
  | { kind: "tool"; toolCallId: string }
  | {
      kind: "human"
      uiMessage: Message
      turnKey: string | undefined
      referencedSender: string | undefined
    }
  | {
      kind: "ai"
      msgId: string
      timestamp: string
      timestampIsFallback: boolean
      chunks: Array<Chunk>
      invocationId: string | undefined
      modelFallback: ModelFallback | undefined
      toolCallIds: Array<string>
    }

type BuiltTurn =
  | {
      kind: "human"
      startIndex: number
      endIndex: number
      uiMessage: Message
      turnKeyAfter: string | undefined
    }
  | {
      kind: "agent"
      startIndex: number
      endIndex: number
      uiMessage: AgentTurn
      turnKeyAfter: string | undefined
    }

/**
 * Incrementally projects SDK messages and assembled tool calls into dashboard
 * UI turns, reusing unchanged finalized turns and earlier AI message chunks by
 * reference across streaming updates.
 */
export class StreamTranscript {
  private threadId: string | undefined
  private hasTimeOf: boolean | undefined
  private prevMessages: Array<BaseMessage> = []
  private prevToolCalls: Array<AssembledToolCall> = []
  private prevUiMessages: Array<Message> = []
  private toolCallsById = new Map<string, AssembledToolCall>()
  private toolMessagesById = new Map<string, ToolMessage>()
  private entities = new Map<string, StructuredEntity>()
  private rawEntries: Array<RawEntry> = []
  private turns: Array<BuiltTurn> = []
  private toolCallOwners = new Map<string, Set<number>>()
  private senderOwners = new Map<string, Set<number>>()

  static buildOnce(
    messages: ReadonlyArray<BaseMessage>,
    toolCalls: ReadonlyArray<AssembledToolCall> = [],
    timeOf?: MessageTimeOf,
    threadId?: string
  ): Array<Message> {
    const toolCallsById = new Map<string, AssembledToolCall>()
    for (const toolCall of toolCalls) {
      const id = toolCall.id || toolCall.callId
      if (id) toolCallsById.set(id, toolCall)
    }

    const toolMessagesById = new Map<string, ToolMessage>()
    for (const raw of messages) {
      if (ToolMessage.isInstance(raw) && typeof raw.tool_call_id === "string") {
        toolMessagesById.set(raw.tool_call_id, raw)
      }
    }

    const entities = collectStructuredEntities(
      messages
        .filter((message) => HumanMessage.isInstance(message))
        .map((message) => message.text)
    )

    const uiMessages: Array<Message> = []
    let agentTurn: AgentTurn | null = null
    let turnKey: string | undefined

    for (let index = 0; index < messages.length; index++) {
      const entry = StreamTranscript.buildRawEntry(
        messages[index]!,
        index,
        entities,
        toolCallsById,
        toolMessagesById,
        timeOf,
        threadId
      )
      if (entry.kind === "human") {
        if (agentTurn) {
          uiMessages.push(agentTurn)
          agentTurn = null
        }
        turnKey = entry.turnKey
        uiMessages.push(entry.uiMessage)
      } else if (entry.kind === "ai") {
        agentTurn = StreamTranscript.appendAgentEntry(agentTurn, entry, turnKey)
      }
    }

    if (agentTurn) uiMessages.push(agentTurn)
    return uiMessages
  }

  private static sameEntity(
    a: StructuredEntity | undefined,
    b: StructuredEntity | undefined
  ): boolean {
    if (a === b) return true
    if (!a || !b) return false
    return (
      a.kind === b.kind &&
      a.displayName === b.displayName &&
      a.handle === b.handle &&
      a.senderType === b.senderType &&
      a.openSweAccount === b.openSweAccount
    )
  }

  private static appendAgentEntry(
    agentTurn: AgentTurn | null,
    entry: Extract<RawEntry, { kind: "ai" }>,
    turnKey: string | undefined
  ): AgentTurn {
    if (!agentTurn) {
      return {
        id: entry.msgId,
        author: "agent",
        timestamp: entry.timestamp,
        turnKey,
        invocationIds: entry.invocationId ? [entry.invocationId] : [],
        ...(entry.modelFallback ? { modelFallback: entry.modelFallback } : {}),
        startedAt: entry.timestamp,
        timestampIsFallback: entry.timestampIsFallback,
        chunks: [...entry.chunks],
      }
    }
    // Only the turn's last reply decides the note: an earlier fallback was recovered from.
    if (entry.modelFallback) agentTurn.modelFallback = entry.modelFallback
    else delete agentTurn.modelFallback
    if (!entry.timestampIsFallback) {
      if (agentTurn.timestampIsFallback) agentTurn.startedAt = entry.timestamp
      agentTurn.timestamp = entry.timestamp
      agentTurn.timestampIsFallback = false
    }
    if (
      entry.invocationId &&
      !agentTurn.invocationIds.includes(entry.invocationId)
    ) {
      agentTurn.invocationIds.push(entry.invocationId)
    }
    agentTurn.chunks.push(...entry.chunks)
    return agentTurn
  }

  private static buildRawEntry(
    raw: BaseMessage,
    index: number,
    structuredEntities: ReadonlyMap<string, StructuredEntity>,
    toolCallsById: ReadonlyMap<string, AssembledToolCall>,
    toolMessagesById: ReadonlyMap<string, ToolMessage>,
    timeOf: MessageTimeOf | undefined,
    threadId: string | undefined
  ): RawEntry {
    const msgId = typeof raw.id === "string" && raw.id ? raw.id : `msg-${index}`

    if (HumanMessage.isInstance(raw)) {
      if (raw.additional_kwargs.lc_source === "summarization")
        return { kind: "skip" }
      const content = (raw as unknown as { content?: unknown }).content
      const chunks: Array<Chunk> = attachmentChunks(content, threadId)
      const parsed = parseStructuredInput(raw.text, structuredEntities)
      if (parsed.type === "entity") {
        return {
          kind: "entity",
          id: parsed.id,
          entity: {
            kind: parsed.kind,
            displayName: parsed.displayName,
            handle: parsed.handle,
            senderType: parsed.senderType,
            openSweAccount: parsed.openSweAccount,
          },
        }
      }
      if (parsed.type === "message" && isSilentSender(parsed.sender))
        return { kind: "skip" }
      const referencedSender =
        parsed.type === "message" ? parsed.sender : undefined
      const entity =
        referencedSender !== undefined
          ? structuredEntities.get(referencedSender)
          : undefined
      // Our own replies reach the transcript twice: once forwarded as thread
      // context, once as the `slack_reply` call that sent them.
      if (entity?.senderType === "self")
        return { kind: "skip", referencedSender }
      const taskEvent = parsed.type === "message" ? parsed.taskEvent : undefined
      const text = taskEvent?.content ?? parsed.content
      // The copy this tab sent has no envelope yet; its replies ride beside its text.
      const sentReplies: unknown = raw.additional_kwargs.replies
      const replies =
        parsed.type === "message"
          ? parsed.replies
          : Array.isArray(sentReplies) && sentReplies.length
            ? (sentReplies as Array<PassageReply>)
            : undefined
      if (text.trim()) chunks.push({ kind: "text", text })
      if (!chunks.length && !taskEvent && !replies)
        return { kind: "skip", referencedSender }
      const { value: timestamp, isFallback: timestampIsFallback } =
        messageTimestamp(
          raw,
          msgId,
          timeOf,
          parsed.type === "message" && parsed.slackOccurredAt !== undefined
            ? new Date(parsed.slackOccurredAt * 1000).toISOString()
            : undefined
        )
      return {
        kind: "human",
        turnKey: typeof raw.id === "string" ? raw.id : undefined,
        referencedSender,
        uiMessage: {
          id: msgId,
          ...(taskEvent ? { taskEvent } : {}),
          author:
            parsed.type === "message" && parsed.senderKind === "system"
              ? "system"
              : "user",
          timestamp,
          timestampIsFallback,
          chunks,
          ...(replies ? { replies } : {}),
          ...(parsed.type === "message"
            ? {
                structuredSenderId: parsed.sender,
                structuredSenderKind: parsed.senderKind,
                structuredSurface: parsed.surface,
                ...(parsed.slackMessageUrl
                  ? { slackMessageUrl: parsed.slackMessageUrl }
                  : {}),
                structuredSenderName:
                  entity?.displayName ??
                  (entity?.handle ? `@${entity.handle}` : undefined),
                structuredSenderNote: senderNote(entity),
                structuredSenderIsBot: entity?.senderType === "bot",
              }
            : {}),
        },
      }
    }

    if (AIMessage.isInstance(raw)) {
      if (raw.response_metadata?.open_swe_superseded === true)
        return { kind: "skip" }
      if (raw.additional_kwargs.lc_source === "summarization")
        return { kind: "skip" }
      const { value: timestamp, isFallback: timestampIsFallback } =
        messageTimestamp(raw, msgId, timeOf)
      const chunks: Array<Chunk> = []
      const reasoning = reasoningText(raw)
      if (reasoning) chunks.push({ kind: "reasoning", text: reasoning })
      const text = raw.text.trim()
      if (text) {
        chunks.push({
          kind: "text",
          text,
          ...(timestampIsFallback ? {} : { timestamp }),
        })
      }

      const toolCallIds: Array<string> = []
      for (const toolCall of raw.tool_calls ?? []) {
        const name = toolCall.name || "tool"
        if (INTERNAL_TOOLS.has(name)) continue
        const toolCallId = toolCall.id || `tool-${index}-${chunks.length}`
        toolCallIds.push(toolCallId)
        const args = parseToolArgs(toolCall.args)
        const assembled = toolCallsById.get(toolCallId)
        const toolMessage = toolMessagesById.get(toolCallId)
        const chunk: ToolExecutionChunk = {
          kind: "tool-execution",
          toolCallId,
          toolName: name,
          timestamp: messageArrivalTimestamp(toolCallId),
          title: toolTitle(name, args),
          toolKind: toolKind(name),
          input: args,
          status: toolStatus(assembled, toolMessage),
        }
        const output = toolOutputText(assembled, toolMessage)
        if (output) chunk.output = output
        const display = outputIframeDisplay(toolMessage?.artifact)
        if (display) chunk.display = display
        const images = imageChunks(toolMessage?.content, threadId)
        if (images.length) chunk.images = images
        const diffData = maybeDiffFromArgs(args)
        if (diffData) chunk.diffData = diffData
        chunks.push(chunk)
      }

      if (!chunks.length) return { kind: "skip" }
      const invocationId = raw.response_metadata?.open_swe_invocation_id
      return {
        kind: "ai",
        msgId,
        timestamp,
        timestampIsFallback,
        chunks,
        invocationId:
          typeof invocationId === "string" ? invocationId : undefined,
        modelFallback: modelFallbackOf(raw),
        toolCallIds,
      }
    }

    if (ToolMessage.isInstance(raw) && typeof raw.tool_call_id === "string") {
      return { kind: "tool", toolCallId: raw.tool_call_id }
    }

    return { kind: "skip" }
  }

  private reset(threadId: string | undefined, hasTimeOf: boolean): void {
    this.threadId = threadId
    this.hasTimeOf = hasTimeOf
    this.prevMessages = []
    this.prevToolCalls = []
    this.prevUiMessages = []
    this.toolCallsById.clear()
    this.toolMessagesById.clear()
    this.entities.clear()
    this.rawEntries = []
    this.turns = []
    this.toolCallOwners.clear()
    this.senderOwners.clear()
  }

  private indexRawEntry(index: number, entry: RawEntry): void {
    if (entry.kind === "ai") {
      for (const toolCallId of entry.toolCallIds) {
        let owners = this.toolCallOwners.get(toolCallId)
        if (!owners) {
          owners = new Set()
          this.toolCallOwners.set(toolCallId, owners)
        }
        owners.add(index)
      }
      return
    }
    if (
      (entry.kind === "human" || entry.kind === "skip") &&
      entry.referencedSender !== undefined
    ) {
      let owners = this.senderOwners.get(entry.referencedSender)
      if (!owners) {
        owners = new Set()
        this.senderOwners.set(entry.referencedSender, owners)
      }
      owners.add(index)
    }
  }

  private unindexRawEntry(index: number, entry: RawEntry): void {
    if (entry.kind === "ai") {
      for (const toolCallId of entry.toolCallIds) {
        const owners = this.toolCallOwners.get(toolCallId)
        if (!owners) continue
        owners.delete(index)
        if (owners.size === 0) this.toolCallOwners.delete(toolCallId)
      }
      return
    }
    if (
      (entry.kind === "human" || entry.kind === "skip") &&
      entry.referencedSender !== undefined
    ) {
      const owners = this.senderOwners.get(entry.referencedSender)
      if (!owners) return
      owners.delete(index)
      if (owners.size === 0) this.senderOwners.delete(entry.referencedSender)
    }
  }

  private syncToolCalls(
    toolCalls: ReadonlyArray<AssembledToolCall>,
    changedToolCallIds: Set<string>
  ): void {
    const minLen = Math.min(this.prevToolCalls.length, toolCalls.length)
    let prefix = 0
    while (
      prefix < minLen &&
      this.prevToolCalls[prefix] === toolCalls[prefix]
    ) {
      prefix++
    }
    if (prefix === this.prevToolCalls.length && prefix === toolCalls.length) {
      return
    }

    if (prefix === this.prevToolCalls.length) {
      for (let i = prefix; i < toolCalls.length; i++) {
        const next = toolCalls[i]!
        const id = next.id || next.callId
        if (!id) continue
        if (this.toolCallsById.get(id) !== next) {
          this.toolCallsById.set(id, next)
          changedToolCallIds.add(id)
        }
      }
      this.prevToolCalls = toolCalls.slice()
      return
    }

    const tailById = new Map<string, AssembledToolCall>()
    for (let i = prefix; i < toolCalls.length; i++) {
      const next = toolCalls[i]!
      const id = next.id || next.callId
      if (id) tailById.set(id, next)
    }

    let removedId = false
    for (let i = prefix; i < this.prevToolCalls.length; i++) {
      const prev = this.prevToolCalls[i]!
      const id = prev.id || prev.callId
      if (!id) continue
      if (!tailById.has(id)) {
        removedId = true
        changedToolCallIds.add(id)
      } else if (tailById.get(id) !== prev) {
        changedToolCallIds.add(id)
      }
    }

    if (!removedId) {
      for (const [id, next] of tailById) {
        if (this.toolCallsById.get(id) !== next) {
          this.toolCallsById.set(id, next)
          changedToolCallIds.add(id)
        }
      }
    } else {
      const rebuilt = new Map<string, AssembledToolCall>()
      for (let i = 0; i < toolCalls.length; i++) {
        const tc = toolCalls[i]!
        const id = tc.id || tc.callId
        if (id) rebuilt.set(id, tc)
      }
      for (const [id, next] of tailById) {
        if (this.toolCallsById.get(id) !== next) changedToolCallIds.add(id)
      }
      this.toolCallsById = rebuilt
    }

    this.prevToolCalls = toolCalls.slice()
  }

  build(
    messages: ReadonlyArray<BaseMessage>,
    toolCalls: ReadonlyArray<AssembledToolCall> = [],
    timeOf?: MessageTimeOf,
    threadId?: string
  ): Array<Message> {
    const hasTimeOf = timeOf !== undefined
    if (this.threadId !== threadId || this.hasTimeOf !== hasTimeOf) {
      this.reset(threadId, hasTimeOf)
    }
    if (messages.length === 0) {
      if (this.prevMessages.length > 0 || this.prevToolCalls.length > 0) {
        this.reset(threadId, hasTimeOf)
      }
      return this.prevUiMessages
    }

    const minRaw = Math.min(this.prevMessages.length, messages.length)
    let rawPrefix = 0
    while (
      rawPrefix < minRaw &&
      this.prevMessages[rawPrefix] === messages[rawPrefix]
    ) {
      rawPrefix++
    }

    const changedToolCallIds = new Set<string>()
    this.syncToolCalls(toolCalls, changedToolCallIds)

    if (
      rawPrefix === this.prevMessages.length &&
      rawPrefix === messages.length &&
      changedToolCallIds.size === 0
    ) {
      return this.prevUiMessages
    }

    let entityTailRemoved = false
    const removedToolMessageIds = new Set<string>()
    for (let i = rawPrefix; i < this.rawEntries.length; i++) {
      const entry = this.rawEntries[i]!
      if (entry.kind === "entity") entityTailRemoved = true
      else if (entry.kind === "tool")
        removedToolMessageIds.add(entry.toolCallId)
      this.unindexRawEntry(i, entry)
    }
    this.rawEntries.length = rawPrefix

    for (const id of removedToolMessageIds) {
      let replacement: ToolMessage | undefined
      for (let i = rawPrefix - 1; i >= 0; i--) {
        const candidate = messages[i]!
        if (
          ToolMessage.isInstance(candidate) &&
          candidate.tool_call_id === id
        ) {
          replacement = candidate
          break
        }
      }
      if (replacement) this.toolMessagesById.set(id, replacement)
      else this.toolMessagesById.delete(id)
      changedToolCallIds.add(id)
    }

    const tailEntities = new Map<string, StructuredEntity>()
    for (let i = rawPrefix; i < messages.length; i++) {
      const raw = messages[i]!
      if (ToolMessage.isInstance(raw) && typeof raw.tool_call_id === "string") {
        this.toolMessagesById.set(raw.tool_call_id, raw)
        changedToolCallIds.add(raw.tool_call_id)
      } else if (
        HumanMessage.isInstance(raw) &&
        raw.text.trimStart().startsWith("<dynamic-context")
      ) {
        const parsed = parseStructuredInput(raw.text)
        if (parsed.type === "entity") {
          tailEntities.set(parsed.id, {
            kind: parsed.kind,
            displayName: parsed.displayName,
            handle: parsed.handle,
            senderType: parsed.senderType,
            openSweAccount: parsed.openSweAccount,
          })
        }
      }
    }

    const dirtyPrefixIndices = new Set<number>()
    if (entityTailRemoved || tailEntities.size > 0) {
      const prevEntities = this.entities
      const nextEntities = entityTailRemoved
        ? new Map<string, StructuredEntity>()
        : new Map(prevEntities)
      if (entityTailRemoved) {
        for (let i = 0; i < rawPrefix; i++) {
          const entry = this.rawEntries[i]!
          if (entry.kind === "entity") nextEntities.set(entry.id, entry.entity)
        }
      }
      for (const [id, entity] of tailEntities) nextEntities.set(id, entity)

      for (const [id, prev] of prevEntities) {
        if (!StreamTranscript.sameEntity(prev, nextEntities.get(id))) {
          const owners = this.senderOwners.get(id)
          if (owners) {
            for (const owner of owners) {
              if (owner < rawPrefix) dirtyPrefixIndices.add(owner)
            }
          }
        }
      }
      for (const [id, next] of nextEntities) {
        if (!StreamTranscript.sameEntity(prevEntities.get(id), next)) {
          const owners = this.senderOwners.get(id)
          if (owners) {
            for (const owner of owners) {
              if (owner < rawPrefix) dirtyPrefixIndices.add(owner)
            }
          }
        }
      }
      this.entities = nextEntities
    }

    for (const tcId of changedToolCallIds) {
      const owners = this.toolCallOwners.get(tcId)
      if (!owners) continue
      for (const owner of owners) {
        if (owner < rawPrefix) dirtyPrefixIndices.add(owner)
      }
    }

    let earliestDirtyIndex = rawPrefix
    for (const index of dirtyPrefixIndices) {
      if (index < earliestDirtyIndex) earliestDirtyIndex = index
    }

    for (const index of dirtyPrefixIndices) {
      this.unindexRawEntry(index, this.rawEntries[index]!)
      const rebuilt = StreamTranscript.buildRawEntry(
        messages[index]!,
        index,
        this.entities,
        this.toolCallsById,
        this.toolMessagesById,
        timeOf,
        threadId
      )
      this.rawEntries[index] = rebuilt
      this.indexRawEntry(index, rebuilt)
    }

    for (let index = rawPrefix; index < messages.length; index++) {
      const built = StreamTranscript.buildRawEntry(
        messages[index]!,
        index,
        this.entities,
        this.toolCallsById,
        this.toolMessagesById,
        timeOf,
        threadId
      )
      this.rawEntries.push(built)
      this.indexRawEntry(index, built)
    }

    let keptTurnCount = this.turns.length
    while (
      keptTurnCount > 0 &&
      this.turns[keptTurnCount - 1]!.endIndex > earliestDirtyIndex
    ) {
      keptTurnCount--
    }
    this.turns.length = keptTurnCount

    const lastKept = keptTurnCount > 0 ? this.turns[keptTurnCount - 1] : null
    const rebuildFrom = lastKept ? lastKept.endIndex : 0
    let turnKey = lastKept ? lastKept.turnKeyAfter : undefined
    let openAgentTurn: AgentTurn | null = null
    let openAgentStart = rebuildFrom
    let openAgentEnd = rebuildFrom
    let pendingClosedAgentTurn: Extract<BuiltTurn, { kind: "agent" }> | null =
      lastKept?.kind === "agent" ? lastKept : null

    for (let index = rebuildFrom; index < this.rawEntries.length; index++) {
      const entry = this.rawEntries[index]!
      if (entry.kind === "human") {
        if (openAgentTurn) {
          this.turns.push({
            kind: "agent",
            startIndex: openAgentStart,
            endIndex: openAgentEnd,
            uiMessage: openAgentTurn,
            turnKeyAfter: turnKey,
          })
          openAgentTurn = null
        }
        pendingClosedAgentTurn = null
        turnKey = entry.turnKey
        this.turns.push({
          kind: "human",
          startIndex: index,
          endIndex: index + 1,
          uiMessage: entry.uiMessage,
          turnKeyAfter: turnKey,
        })
      } else if (entry.kind === "ai") {
        if (!openAgentTurn && pendingClosedAgentTurn) {
          this.turns.pop()
          const prev = pendingClosedAgentTurn.uiMessage
          openAgentTurn = {
            ...prev,
            invocationIds: [...prev.invocationIds],
            chunks: [...prev.chunks],
          }
          openAgentStart = pendingClosedAgentTurn.startIndex
          pendingClosedAgentTurn = null
        } else if (!openAgentTurn) {
          openAgentStart = index
        }
        openAgentTurn = StreamTranscript.appendAgentEntry(
          openAgentTurn,
          entry,
          turnKey
        )
        openAgentEnd = index + 1
      }
    }

    if (openAgentTurn) {
      this.turns.push({
        kind: "agent",
        startIndex: openAgentStart,
        endIndex: openAgentEnd,
        uiMessage: openAgentTurn,
        turnKeyAfter: turnKey,
      })
    }

    this.prevMessages = messages.slice()
    this.prevUiMessages = this.turns.map((turn) => turn.uiMessage)
    return this.prevUiMessages
  }
}

/**
 * Convert the SDK's live projections into the dashboard chunk model so the
 * transcript streams (and hydrates) directly from the SDK instead of a
 * hand-rolled, server-mirrored adapter.
 *
 * - `messages` ({@link BaseMessage}[]) drives ordering, text, and reasoning.
 * - `toolCalls` ({@link AssembledToolCall}[], i.e. `stream.toolCalls`) drives
 *   each tool call's status and output — no `pendingTools` bookkeeping.
 * - `toolKind` / `title` stay a pure mapping of name+args (known at call time,
 *   already persisted) so the in-progress card renders instantly.
 * - `diffData` is derived from the call's own args, which is all that is
 *   available before an edit is applied (what a pending approval renders). What
 *   a turn actually changed comes from its persisted run diff.
 */
export function streamMessagesToUi(
  messages: Array<BaseMessage>,
  toolCalls: ReadonlyArray<AssembledToolCall> = [],
  timeOf?: MessageTimeOf,
  /** The thread the messages are on, which serves the images MDA offloaded from them. */
  threadId?: string
): Array<Message> {
  return StreamTranscript.buildOnce(messages, toolCalls, timeOf, threadId)
}
