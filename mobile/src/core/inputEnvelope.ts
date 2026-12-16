/**
 * Which human messages a transcript shows, and as what, following the
 * dashboard's rules (`structuredInputMessages.ts`, `streamMessagesToUi.ts` and
 * `Messages.tsx` in smith-frontend's Robin pages):
 *
 * - `<dynamic-context id="…" kind="…">` messages describe a sender for the
 *   model; hidden, and read for what they say about senders.
 * - `<input-message sender="…">` wraps what someone wrote, beside data
 *   elements (`<issue>`, `<replying_to>`, …); the transcript shows the text.
 * - Silent system senders, and Robin's own replies forwarded back as context
 *   (a sender whose context says `sender_type: self`), are hidden.
 * - Other system senders are hidden too, except task events, background task
 *   and monitor reports, sandbox handoffs and automation prompts.
 * - A message whose envelope does not parse is shown as it is.
 */

export interface SenderContext {
  kind: string
  senderType?: string
}

/** What a human message shows: text, and whether a system sender wrote it. */
export interface ShownMessage {
  text: string
  system: boolean
}

const SILENT_SENDERS = new Set([
  "system:sender-context",
  "system:dashboard-handoff",
  "system:slack-note",
  "system:reminder",
])
const PROMPT_SENDER_PREFIXES = [
  "system:schedule:",
  "system:bot/",
  "system:api_key/",
  "system:github_actions/",
]
const CONTEXT =
  /^\s*<dynamic-context\b([^>]*)>([\s\S]*?)<\/dynamic-context>\s*$/
const MESSAGE = /^\s*<input-message\b([^>]*)>([\s\S]*?)<\/input-message>\s*$/
const OPEN_TAG = /^\s*<([A-Za-z_][\w:.-]*)>/
const ATTRIBUTE = /([A-Za-z_][\w:.-]*)\s*=\s*("[^"]*"|'[^']*')/g
const FIELD = /^([A-Za-z_][\w.-]*):(?: (.*))?$/
const ELEMENT_FIELD = /<([A-Za-z_][\w.-]*)(?:\s[^>]*)?>([\s\S]*?)<\/\1>/g
const UUID =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i

/** The senders the thread's `<dynamic-context>` messages describe, by id. */
export function senderContexts(
  contents: Iterable<string>
): Map<string, SenderContext> {
  const contexts = new Map<string, SenderContext>()
  for (const content of contents) {
    const match = CONTEXT.exec(content)
    if (!match) continue
    const attributes = parseAttributes(match[1] ?? "")
    if (!attributes?.id || !attributes.kind) continue
    contexts.set(attributes.id, {
      kind: attributes.kind.toLowerCase(),
      senderType: fields(match[2] ?? "").get("sender_type"),
    })
  }
  return contexts
}

/** What to show for a human message, or null when it is not for readers of the thread. */
export function shownMessage(
  raw: string,
  contexts: ReadonlyMap<string, SenderContext> = new Map()
): ShownMessage | null {
  const context = CONTEXT.exec(raw)
  if (context) {
    const attributes = parseAttributes(context[1] ?? "")
    if (attributes?.id && attributes.kind) return null
  }
  const message = MESSAGE.exec(raw)
  const attributes = message ? parseAttributes(message[1] ?? "") : null
  const split = message ? splitContent(message[2] ?? "") : null
  if (!attributes?.sender || !split || !consumeDataElements(split.remainder))
    return visible(raw, false)

  const sender = attributes.sender
  if (SILENT_SENDERS.has(sender)) return null
  const entity = contexts.get(sender)
  if (entity?.senderType === "self") return null
  const taskEvent = taskEventContent(attributes)
  const text = taskEvent ?? decodeXml(split.content)
  const system = senderKind(attributes, entity) === "system"
  if (
    system &&
    taskEvent === undefined &&
    !isBackgroundEvent(sender, text) &&
    sender !== "system:sandbox-handoff" &&
    !PROMPT_SENDER_PREFIXES.some((prefix) => sender.startsWith(prefix))
  )
    return null
  return visible(text, system)
}

function visible(text: string, system: boolean): ShownMessage | null {
  const trimmed = text.trim()
  return trimmed ? { text: trimmed, system } : null
}

function senderKind(
  attributes: Record<string, string>,
  entity: SenderContext | undefined
): "person" | "system" {
  if (entity?.senderType === "bot") return "person"
  const explicit = attributes.kind?.toLowerCase()
  if (explicit === "system" || explicit === "automation") return "system"
  if (explicit === "human" || explicit === "person") return "person"
  return entity?.kind === "system" ? "system" : "person"
}

/** A sandbox background command's or a monitor's report, which the dashboard shows. */
function isBackgroundEvent(sender: string, text: string): boolean {
  return (
    (sender === "system:background-task" &&
      text.startsWith("A sandbox background command finished.")) ||
    (sender === "system:monitor" &&
      /^Monitor `[^`]+` \([^\n]*\) (?:emitted|ended:)/.test(text))
  )
}

/** The text of a task event between a coordinator and its workers. */
function taskEventContent(
  attributes: Record<string, string>
): string | undefined {
  if (
    attributes.sender !== "system:event-subscription" ||
    attributes.kind !== "system" ||
    attributes.surface !== "automation" ||
    !UUID.test(attributes.event_match ?? "") ||
    !attributes.task_event
  )
    return undefined
  try {
    const event: unknown = JSON.parse(attributes.task_event)
    if (typeof event !== "object" || event === null) return undefined
    const { version, task_id, sender_thread_id, content } = event as Record<
      string,
      unknown
    >
    return version === 1 &&
      typeof task_id === "string" &&
      UUID.test(task_id) &&
      typeof sender_thread_id === "string" &&
      UUID.test(sender_thread_id) &&
      typeof content === "string"
      ? content
      : undefined
  } catch {
    return undefined
  }
}

function parseAttributes(source: string): Record<string, string> | null {
  const attributes: Record<string, string> = {}
  let cursor = 0
  ATTRIBUTE.lastIndex = 0
  for (
    let match = ATTRIBUTE.exec(source);
    match;
    match = ATTRIBUTE.exec(source)
  ) {
    if (source.slice(cursor, match.index).trim()) return null
    const name = match[1]
    const quoted = match[2]
    if (!name || !quoted || name in attributes) return null
    attributes[name] = decodeXml(quoted.slice(1, -1))
    cursor = ATTRIBUTE.lastIndex
  }
  return source.slice(cursor).trim() ? null : attributes
}

/** Consume the balanced data elements after the text; false for anything else. */
function consumeDataElements(source: string): boolean {
  let rest = source
  for (;;) {
    if (!rest.trim()) return true
    const name = OPEN_TAG.exec(rest)?.[1]
    if (!name) return false
    const openTag = `<${name}>`
    const closeTag = `</${name}>`
    let cursor = (OPEN_TAG.exec(rest)?.[0] ?? "").length
    let depth = 1
    while (depth > 0) {
      const nextClose = rest.indexOf(closeTag, cursor)
      if (nextClose === -1) return false
      const nextOpen = rest.indexOf(openTag, cursor)
      if (nextOpen !== -1 && nextOpen < nextClose) {
        depth += 1
        cursor = nextOpen + openTag.length
      } else {
        depth -= 1
        cursor = nextClose + closeTag.length
      }
    }
    rest = rest.slice(cursor)
  }
}

/** Drop the one newline the serializer adds on each side of the text. */
function unwrap(text: string): string {
  const start = text.startsWith("\n") ? 1 : 0
  const end = text.endsWith("\n") ? text.length - 1 : text.length
  return text.slice(start, Math.max(start, end))
}

/** The envelope's text, and the data elements around it. */
function splitContent(
  body: string
): { content: string; remainder: string } | null {
  const start = body.lastIndexOf("<content>")
  if (start !== -1) {
    const end = body.indexOf("</content>", start)
    if (end === -1) return null
    return {
      content: body.slice(start + "<content>".length, end),
      remainder: `${body.slice(0, start)}${body.slice(end + "</content>".length)}`,
    }
  }
  if (body.startsWith("<") && OPEN_TAG.test(body))
    return { content: "", remainder: body }
  for (
    let index = body.indexOf("\n<");
    index !== -1;
    index = body.indexOf("\n<", index + 1)
  ) {
    const remainder = body.slice(index + 1)
    if (!OPEN_TAG.test(remainder)) continue
    return { content: unwrap(body.slice(0, index + 1)), remainder }
  }
  return { content: unwrap(body), remainder: "" }
}

/** A context body's `field: value` lines, or a tag per field in older messages. */
function fields(body: string): Map<string, string> {
  if (OPEN_TAG.test(body))
    return new Map(
      [...body.matchAll(ELEMENT_FIELD)].map(([, name, value]) => [
        name ?? "",
        decodeXml(value ?? ""),
      ])
    )
  const result = new Map<string, string>()
  for (const line of body.split("\n")) {
    const match = FIELD.exec(line)
    if (match?.[1]) result.set(match[1], decodeXml(match[2] ?? ""))
  }
  return result
}

function decodeXml(value: string): string {
  return value.replace(
    /&(?:#(\d+)|#x([\da-fA-F]+)|amp|lt|gt|quot|apos);/g,
    (entity, decimal: string | undefined, hex: string | undefined) => {
      if (decimal || hex) {
        const codePoint = Number.parseInt(
          decimal ?? hex ?? "",
          decimal ? 10 : 16
        )
        if (
          !Number.isInteger(codePoint) ||
          codePoint < 0 ||
          codePoint > 0x10ffff
        )
          return entity
        return String.fromCodePoint(codePoint)
      }
      const named: Record<string, string> = {
        "&amp;": "&",
        "&lt;": "<",
        "&gt;": ">",
        "&quot;": '"',
        "&apos;": "'",
      }
      return named[entity] ?? entity
    }
  )
}
