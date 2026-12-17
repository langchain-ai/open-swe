import {
  AIMessage,
  HumanMessage,
  ToolMessage,
  type BaseMessage,
} from "@langchain/core/messages"

import {
  senderContexts,
  shownMessage,
  type SenderContext,
} from "./inputEnvelope"
import { isObject, messageText, stringAt } from "./models"

export type TodoStatus = "pending" | "in_progress" | "completed"

export interface TodoItem {
  content: string
  status: TodoStatus
}

export function decodeTodo(value: unknown): TodoItem | null {
  const content = stringAt(value, "content")
  if (!content) return null
  const status = stringAt(value, "status")
  return {
    content,
    status:
      status === "in_progress" || status === "completed" ? status : "pending",
  }
}

/**
 * An image in a message: one carried inline as a data URL, or one the
 * dashboard API serves at `path` (under `/dashboard/api`) behind the session.
 */
export type TranscriptImage =
  | { kind: "inline"; uri: string }
  | { kind: "stored"; path: string }

/** Where the dashboard serves a thread's stored attachment, as messages link to it. */
const STORED_IMAGE_PATH =
  /^\/dashboard\/api(\/threads\/[^/?#]+\/(?:transcript\/)?attachments\/[^/?#]+)$/

/** The SHA-256 digest MDA names an image by after moving its bytes out of thread state. */
const BLOB_DIGEST = /^[0-9a-f]{64}$/

const DATA_URL_IMAGE = /^data:image\/[^;]+;base64,/

/**
 * The images in a message's content blocks, read as the dashboard reads them:
 * inline bytes (`image` with `data`/`base64`, or a data URL), an attachment the
 * thread stored, or an image MDA offloaded, which carries only its digest.
 */
export function messageImages(
  content: unknown,
  threadID: string | null
): TranscriptImage[] {
  if (!Array.isArray(content)) return []
  return content.flatMap((block): TranscriptImage[] => {
    if (!isObject(block)) return []
    const image = contentImage(block, threadID)
    return image ? [image] : []
  })
}

function contentImage(
  block: Record<string, unknown>,
  threadID: string | null
): TranscriptImage | null {
  if (block.type === "image_url") {
    const url = isObject(block.image_url)
      ? stringAt(block.image_url, "url")
      : stringAt(block, "image_url")
    return url && DATA_URL_IMAGE.test(url) ? { kind: "inline", uri: url } : null
  }
  if (block.type !== "image") return null
  const data = stringAt(block, "data") ?? stringAt(block, "base64")
  const mimeType = stringAt(block, "mime_type") ?? stringAt(block, "mimeType")
  if (data && mimeType)
    return { kind: "inline", uri: `data:${mimeType};base64,${data}` }
  const url = stringAt(block, "url")
  if (url && DATA_URL_IMAGE.test(url)) return { kind: "inline", uri: url }
  const stored = url ? STORED_IMAGE_PATH.exec(url)?.[1] : undefined
  if (stored) return { kind: "stored", path: stored }
  const extras = isObject(block.extras) ? block.extras : {}
  const digest =
    stringAt(block, "deepagents_blob") ?? stringAt(extras, "deepagents_blob")
  return digest && BLOB_DIGEST.test(digest) && threadID
    ? {
        kind: "stored",
        path: `/threads/${encodeURIComponent(threadID)}/blobs/${digest}`,
      }
    : null
}

export type ToolKind = "read" | "search" | "edit" | "command" | "other"

/** One tool call the agent made, reduced to what a row shows. */
export interface ToolActivity {
  name: string
  detail?: string
  kind: ToolKind
  /** What the tool answered, once it has. */
  output?: ToolOutput
}

export interface ToolOutput {
  text: string
  images: TranscriptImage[]
  failed: boolean
}

const DETAIL_KEYS = [
  "file_path",
  "path",
  "pattern",
  "command",
  "query",
  "url",
  "description",
]

export function toolActivity(
  name: string,
  detail?: string,
  output?: ToolOutput
): ToolActivity {
  return { name, detail, kind: toolKind(name), ...(output ? { output } : {}) }
}

/** A tool call from its name, arguments and, once it answered, its result. */
export function toolActivityFromCall(
  name: string,
  args: unknown,
  output?: ToolOutput
): ToolActivity {
  const detail = DETAIL_KEYS.map((key) => stringAt(args, key)).find(
    (value) => value !== undefined
  )
  return toolActivity(name, detail, output)
}

function toolKind(raw: string): ToolKind {
  const name = raw.toLowerCase()
  const has = (parts: string[]) => parts.some((part) => name.includes(part))
  if (has(["grep", "search", "find"])) return "search"
  if (has(["edit", "write", "patch", "str_replace", "create_file"]))
    return "edit"
  if (name === "ls" || has(["read", "glob", "view", "list_"])) return "read"
  if (has(["execute", "bash", "shell", "run_command"])) return "command"
  return "other"
}

/** A run of consecutive tool calls, summarised the way the transcript shows them. */
export interface ActivityGroup {
  tools: ToolActivity[]
}

export function activityVerb(group: ActivityGroup): string {
  return group.tools.some((tool) => tool.kind === "edit")
    ? "Edited"
    : "Explored"
}

export function activitySummary(group: ActivityGroup): string {
  const ofKind = (kind: ToolKind) =>
    group.tools.filter((tool) => tool.kind === kind)
  const edited = new Set(
    ofKind("edit")
      .map((tool) => tool.detail)
      .filter(Boolean)
  ).size
  const read = ofKind("read").length
  const searches = ofKind("search").length
  const commands = ofKind("command").length
  const other = ofKind("other").length
  const count = (n: number, noun: string, plural = `${noun}s`) =>
    `${n} ${n === 1 ? noun : plural}`
  const parts: string[] = []
  if (edited > 0) parts.push(count(edited, "file"))
  if (read > 0)
    parts.push((edited > 0 ? "explored " : "") + count(read, "file"))
  if (searches > 0) parts.push(count(searches, "search", "searches"))
  if (commands > 0) parts.push(count(commands, "command"))
  if (other > 0) parts.push(count(other, "other tool"))
  return parts.join(", ")
}

export type TranscriptItem =
  | {
      id: string
      kind: "user"
      text: string
      images?: TranscriptImage[]
      queued?: boolean
      /** Written by a system sender, such as an automation, rather than a person. */
      system?: boolean
      /** Sent from this device, and refused by the server. */
      failed?: boolean
    }
  | { id: string; kind: "assistant"; text: string }
  | { id: string; kind: "activity"; group: ActivityGroup }
  | { id: string; kind: "todos"; todos: TodoItem[] }

/**
 * Collects transcript entries in order: consecutive tool calls fold into one
 * activity row, and the to-do list shows once, where it was last written.
 */
export class TranscriptBuilder {
  private items: TranscriptItem[] = []
  private pending: ToolActivity[] = []
  private pendingID = ""
  private todosIndex: number | null = null
  private contexts: ReadonlyMap<string, SenderContext> = new Map()
  private outputs: ReadonlyMap<string, ToolOutput> = new Map()

  /** `threadID` names the thread whose offloaded images the messages link to. */
  constructor(private readonly threadID: string | null = null) {}

  user(
    id: string,
    raw: string,
    queued = false,
    failed = false,
    images: TranscriptImage[] = []
  ) {
    // A message of only images shows them; otherwise its text decides.
    const shown =
      raw.trim() || !images.length
        ? shownMessage(raw, this.contexts)
        : { text: "", system: false }
    if (!shown) return
    this.flush()
    this.items.push({
      id,
      kind: "user",
      text: shown.text,
      ...(images.length ? { images } : {}),
      ...(queued ? { queued } : {}),
      ...(failed ? { failed } : {}),
      ...(shown.system ? { system: true } : {}),
    })
  }

  /**
   * A thread's messages in order: what people wrote, the agent's replies and
   * its tool calls. Like the dashboard, it skips conversation summaries and
   * replies the agent superseded.
   */
  messages(messages: readonly BaseMessage[]): this {
    this.contexts = senderContexts(
      messages
        .filter((message) => HumanMessage.isInstance(message))
        .map((message) => messageText(message.content))
    )
    this.outputs = new Map(
      messages
        .filter((message) => ToolMessage.isInstance(message))
        .map((message) => [
          message.tool_call_id,
          {
            text: messageText(message.content).trim(),
            images: messageImages(message.content, this.threadID),
            failed: message.status === "error",
          },
        ])
    )
    messages.forEach((message, index) => {
      if (
        HumanMessage.isInstance(message) &&
        message.additional_kwargs.lc_source === "memory_update"
      )
        return
      const id = message.id ?? `m${index}`
      if (message.additional_kwargs?.lc_source === "summarization") return
      if (HumanMessage.isInstance(message)) {
        this.user(
          id,
          messageText(message.content),
          false,
          false,
          messageImages(message.content, this.threadID)
        )
      } else if (AIMessage.isInstance(message)) {
        if (message.response_metadata?.open_swe_superseded === true) return
        this.assistant(id, messageText(message.content))
        message.tool_calls?.forEach((call, offset) =>
          this.tool(call.id ?? `${id}-tools-${offset}`, call.name, call.args)
        )
      }
    })
    return this
  }

  assistant(id: string, raw: string) {
    const text = raw.trim()
    if (!text) return
    this.flush()
    this.items.push({ id, kind: "assistant", text })
  }

  tool(id: string, name: string, args: unknown) {
    if (name === "write_todos") {
      this.flush()
      const todos =
        isObject(args) && Array.isArray(args.todos)
          ? args.todos.map(decodeTodo).filter((todo) => todo !== null)
          : []
      this.todosIndex = this.items.length
      this.items.push({ id, kind: "todos", todos })
      return
    }
    if (this.pending.length === 0) this.pendingID = id
    this.pending.push(toolActivityFromCall(name, args, this.outputs.get(id)))
  }

  finish(): TranscriptItem[] {
    this.flush()
    const keep = this.todosIndex
    return this.items.filter(
      (item, index) => item.kind !== "todos" || index === keep
    )
  }

  private flush() {
    if (this.pending.length === 0) return
    this.items.push({
      id: this.pendingID,
      kind: "activity",
      group: { tools: this.pending },
    })
    this.pending = []
  }
}
