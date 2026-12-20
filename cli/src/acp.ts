import { ApiClient, ApiError } from "./api.ts"
import type { RunConfig } from "./config.ts"
import { SessionCredential } from "./credentials.ts"
import {
  errorMessage,
  isRecord,
  parseJson,
  type JsonObject,
  type JsonValue,
} from "./json.ts"

/** The ACP version Robin speaks, which a client asking for a newer one falls back to. */
const PROTOCOL_VERSION = 1
/** What a client runs, as this same command with these arguments, to sign in. */
const LOGIN_METHOD: JsonObject = {
  type: "terminal",
  id: "robin-login",
  name: "Log in to Robin",
  description: "Sign in with your Robin account in the browser",
  args: ["login"],
}
/**
 * What Robin's agent (`openswe/acp/agent.py`) can do, told to a client that initializes
 * before signing in, since ACP negotiates it only once.
 */
const AGENT_CAPABILITIES: JsonObject = {
  loadSession: true,
  promptCapabilities: { image: true, embeddedContext: true },
  mcpCapabilities: { http: false, sse: false },
  sessionCapabilities: { list: {}, delete: {}, resume: {}, close: {} },
}
/** The `_meta` key the agent takes a prompt's message id from. */
const MESSAGE_ID_META = "robin/messageId"
const SIGN_IN = "Run `robin login` to sign in"
const MACHINE_REFUSED =
  "Robin's ACP agent serves people: set OPEN_SWE_API_KEY to a personal access token, or run `robin login`"
const AUTH_REQUIRED = -32000
const INTERNAL_ERROR = -32603
const INVALID_PARAMS = -32602
const RESOURCE_NOT_FOUND = -32002
const RECONNECT_FIRST_MS = 500
const RECONNECT_MAX_MS = 10_000

type RequestId = string | number

interface Forwarded {
  method: string
  params: Record<string, unknown>
}

/** A request of the relay's own, answered on the socket it was sent on. */
interface Asked {
  socket: WebSocket
  resolve: (message: Record<string, unknown>) => void
  reject: (cause: ConnectionLost) => void
}

/**
 * One session the client has open: how to open it again on a new connection, and what
 * the client was shown of it, so reloading it there shows the client only the rest.
 */
class OpenSession {
  /** Options the client chose, chosen again on a new connection. */
  readonly options = new Map<string, JsonValue>()
  /** Characters of each message's text and reasoning shown, by kind and message id. */
  private readonly texts = new Map<string, number>()
  /** People's messages shown, the client's own included. */
  private readonly messages = new Set<string>()
  private readonly toolCalls = new Set<string>()
  /**
   * While the session's history arrives whole: the messages shown before a reload, which
   * it shows again, or `"all"` while learning a history the client has all of.
   */
  private replaying: Set<string> | "all" | null = null

  constructor(readonly cwd: string) {}

  /** The client shows `messageId` itself, as it sent it. */
  sent(messageId: string): void {
    this.messages.add(messageId)
  }

  /**
   * The session's history is about to arrive whole, or has (`null`). A reload shows the
   * client what it doesn't have yet; learning the history of a session the client resumed
   * shows it nothing, as it has all of it.
   */
  replay(mode: "reload" | "learn" | null): void {
    this.replaying =
      mode === "reload"
        ? new Set(this.messages)
        : mode === "learn"
          ? "all"
          : null
  }

  /** `update` as the client should get it, or null when it holds all of it already. */
  shown(update: Record<string, unknown>): Record<string, unknown> | null {
    const kind = update["sessionUpdate"]
    const content = isRecord(update["content"]) ? update["content"] : null
    const messageId = update["messageId"]
    if (
      (kind === "agent_message_chunk" || kind === "agent_thought_chunk") &&
      typeof messageId === "string" &&
      typeof content?.["text"] === "string"
    ) {
      const key = `${kind}:${messageId}`
      const before = this.texts.get(key) ?? 0
      if (this.replaying === null) {
        this.texts.set(key, before + content["text"].length)
        return update
      }
      // A reload sends each message's text whole.
      const text = content["text"]
      if (text.length <= before) return null
      this.texts.set(key, text.length)
      if (this.replaying === "all") return null
      return { ...update, content: { ...content, text: text.slice(before) } }
    }
    if (kind === "user_message_chunk" && typeof messageId === "string") {
      const shown =
        this.replaying === "all" || this.replaying?.has(messageId) === true
      this.messages.add(messageId)
      return shown ? null : update
    }
    const toolCallId = update["toolCallId"]
    if (
      (kind === "tool_call" || kind === "tool_call_update") &&
      typeof toolCallId === "string"
    ) {
      const known = this.toolCalls.has(toolCallId)
      this.toolCalls.add(toolCallId)
      if (this.replaying === "all") return null
      // A reload starts each call again; the client has it, so it is an update there.
      return kind === "tool_call" && known
        ? { ...update, sessionUpdate: "tool_call_update" }
        : update
    }
    return this.replaying === "all" ? null : update
  }
}

class SignedOut extends Error {}
class InsecureAgent extends Error {}
/** The socket a request of the relay's own went out on closed before answering it. */
class ConnectionLost extends Error {}

/**
 * Relays an ACP client on stdio, one JSON-RPC message per line, to Robin's ACP agent at
 * the URL the backend names, one message per WebSocket text frame.
 *
 * Without a credential, the relay answers `initialize` itself with Robin's sign-in method,
 * and connects once `authenticate` finds the session `robin login` stored. A dropped
 * connection is opened again, and the sessions open on it loaded again, so the client's
 * sessions outlive it and show what their runs did meanwhile; requests it was answering
 * fail, while their runs go on.
 */
export class AcpRelay {
  private config: RunConfig | null = null
  private socket: WebSocket | null = null
  /** A new connection whose sessions are being opened again, before it becomes {@link socket}. */
  private restoring: WebSocket | null = null
  private connecting: Promise<void> | null = null
  /** The client's `initialize`, sent again on each new connection. */
  private initialize: Record<string, unknown> | null = null
  private readonly sessions = new Map<string, OpenSession>()
  private readonly forwarded = new Map<RequestId, Forwarded>()
  private readonly asked = new Map<string, Asked>()
  private nextAsked = 0
  private closed = false
  /** Why requests can't reach Robin while there is no connection. */
  private unavailable = SIGN_IN

  constructor(
    private readonly loadConfig: () => Promise<RunConfig | null>,
    private readonly write: (line: string) => void,
    private readonly note: (text: string) => void
  ) {}

  /** Relay until the client closes its input. */
  async run(lines: AsyncIterable<string>): Promise<number> {
    this.config = await this.loadConfig()
    for await (const line of lines) {
      if (line.trim()) await this.fromClient(line)
    }
    this.closed = true
    this.socket?.close(1000)
    this.restoring?.close(1000)
    return 0
  }

  private async fromClient(line: string): Promise<void> {
    const message = parseJson(line)
    if (!isRecord(message)) return this.send(line)
    const id = message["id"]
    const method = message["method"]
    const params = isRecord(message["params"]) ? message["params"] : {}
    const request =
      typeof method === "string" &&
      (typeof id === "string" || typeof id === "number")
        ? { id, method }
        : null
    if (request?.method === "authenticate" && this.socket === null)
      return this.authenticate(request.id)
    const connected = await this.connected()
    if (method === "initialize") {
      // Kept to initialize every later connection; this one gets the client's own.
      this.initialize = params
      if (!connected && request !== null)
        return this.answer(request.id, this.signedOut(params))
    }
    if (method === "session/set_config_option") this.remember(params)
    if (method === "session/load") this.opening(params)
    if (request?.method === "session/resume" && this.socket !== null)
      return this.resume(request.id, params, this.socket)
    if (request?.method === "session/prompt")
      return this.prompt(request.id, params)
    if (request !== null)
      this.forwarded.set(request.id, { method: request.method, params })
    this.send(line)
  }

  /** Forward a prompt with a message id, by which a reload tells the client's own message. */
  private prompt(id: RequestId, params: Record<string, unknown>): void {
    const messageId = Bun.randomUUIDv7()
    const sessionId = params["sessionId"]
    if (typeof sessionId === "string")
      this.sessions.get(sessionId)?.sent(messageId)
    const meta = isRecord(params["_meta"]) ? params["_meta"] : {}
    const stamped = {
      ...params,
      _meta: { ...meta, [MESSAGE_ID_META]: messageId },
    }
    this.forwarded.set(id, { method: "session/prompt", params: stamped })
    this.send(
      JSON.stringify({
        jsonrpc: "2.0",
        id,
        method: "session/prompt",
        params: stamped,
      })
    )
  }

  /** Whether the relay is connected, once it has tried with the stored credential. */
  private async connected(): Promise<boolean> {
    if (this.socket !== null) return true
    if (this.config === null) return false
    try {
      await this.connect()
    } catch (cause) {
      if (cause instanceof InsecureAgent) {
        this.note(`robin: ${cause.message}`)
        this.unavailable = cause.message
      } else if (!(cause instanceof SignedOut)) throw cause
      this.config = null
    }
    return this.socket !== null
  }

  private signedOut(params: Record<string, unknown>): JsonObject {
    const asked = params["protocolVersion"]
    return {
      protocolVersion:
        typeof asked === "number"
          ? Math.min(asked, PROTOCOL_VERSION)
          : PROTOCOL_VERSION,
      agentCapabilities: AGENT_CAPABILITIES,
      authMethods: [LOGIN_METHOD],
      agentInfo: { name: "robin", title: "Robin", version: "relay" },
    }
  }

  private async authenticate(id: RequestId): Promise<void> {
    const config = await this.loadConfig()
    this.config = config
    if (config === null) return this.fail(id, AUTH_REQUIRED, SIGN_IN)
    try {
      await this.connect()
    } catch (cause) {
      if (!(cause instanceof SignedOut))
        return this.fail(id, INTERNAL_ERROR, errorMessage(cause))
      this.config = null
      return this.fail(
        id,
        AUTH_REQUIRED,
        config.credential.machine ? MACHINE_REFUSED : config.credential.rejected
      )
    }
    this.answer(id, {})
  }

  /** Open the connection, retrying one the network drops; a refused credential raises {@link SignedOut}. */
  private connect(): Promise<void> {
    this.connecting ??= this.open().finally(() => {
      this.connecting = null
    })
    return this.connecting
  }

  private async open(): Promise<void> {
    const config = this.config
    // The agent serves people; a service key is the workspace's bot.
    if (config === null || config.credential.machine) throw new SignedOut()
    let delay = RECONNECT_FIRST_MS
    while (!this.closed) {
      const socket = await this.handshake(config).catch(
        async (cause: unknown) => {
          if (cause instanceof InsecureAgent) throw cause
          await this.assertSignedIn(config)
          this.note(
            `robin: could not reach ${config.backend}: ${errorMessage(cause)}`
          )
          return null
        }
      )
      if (socket !== null && this.closed) socket.close(1000)
      else if (socket !== null) {
        // The socket is the client's only once restored, so its requests wait for their sessions.
        this.restoring = socket
        const restored = await this.restore(socket)
          .then(
            () => socket.readyState === WebSocket.OPEN,
            (cause: unknown) => {
              if (cause instanceof ConnectionLost) return false
              socket.close()
              throw cause
            }
          )
          .finally(() => {
            this.restoring = null
          })
        if (restored) {
          this.socket = socket
          return
        }
        if (this.closed) return
        this.note(
          `robin: lost the connection to ${config.backend} while restoring sessions`
        )
      }
      await Bun.sleep(delay)
      delay = Math.min(delay * 2, RECONNECT_MAX_MS)
    }
  }

  private async handshake(config: RunConfig): Promise<WebSocket> {
    const api = new ApiClient(config.backend, config.credential)
    const url = new URL(await api.acpUrl())
    // The socket carries the credential, so only a local agent may go without TLS.
    if (
      url.protocol !== "wss:" &&
      !["localhost", "127.0.0.1", "[::1]"].includes(url.hostname)
    )
      throw new InsecureAgent(
        `${config.backend} names an unencrypted agent at ${url.origin}; Robin connects only over wss`
      )
    const socket = new WebSocket(url, {
      headers: await config.credential.headers(config.backend),
    })
    await new Promise<void>((resolve, reject) => {
      socket.addEventListener("open", () => resolve(), { once: true })
      socket.addEventListener(
        "close",
        (event) => reject(new Error(event.reason || `closed (${event.code})`)),
        { once: true }
      )
    })
    socket.addEventListener("message", (event) => this.fromServer(event.data))
    socket.addEventListener(
      "close",
      (event) => void this.dropped(socket, event)
    )
    return socket
  }

  /** Raises {@link SignedOut} when the backend refuses the credential itself. */
  private async assertSignedIn(config: RunConfig): Promise<void> {
    const api = new ApiClient(config.backend, config.credential)
    try {
      if (config.credential instanceof SessionCredential) await api.me()
      else await api.verifyMachine()
    } catch (cause) {
      if (
        cause instanceof ApiError &&
        (cause.status === 401 || cause.status === 403)
      )
        throw new SignedOut()
    }
  }

  /** Initialize the new connection as the client did, and open its sessions on it again. */
  private async restore(socket: WebSocket): Promise<void> {
    if (this.initialize === null) return
    await this.ask(socket, "initialize", this.initialize)
    const reopened = await Promise.all(
      Array.from(this.sessions, ([sessionId, session]) =>
        this.reopen(socket, sessionId, session)
      )
    )
    for (const reply of reopened) {
      const error = isRecord(reply["error"]) ? reply["error"] : null
      if (error !== null)
        this.note(
          `robin: could not restore a session: ${String(error["message"])}`
        )
    }
  }

  /**
   * Load the session again on `socket`, showing the client what it missed meanwhile,
   * and choose the client's options again.
   */
  private async reopen(
    socket: WebSocket,
    sessionId: string,
    session: OpenSession
  ): Promise<Record<string, unknown>> {
    const reopened = await this.load(socket, sessionId, session, "reload")
    for (const [configId, value] of session.options)
      await this.ask(socket, "session/set_config_option", {
        sessionId,
        configId,
        value,
      })
    return reopened
  }

  /**
   * Resume a session as a load whose history the client isn't shown, so the relay knows
   * what the session showed it, and a reload on a new connection shows only what came after.
   */
  private async resume(
    id: RequestId,
    params: Record<string, unknown>,
    socket: WebSocket
  ): Promise<void> {
    const sessionId = params["sessionId"]
    if (typeof sessionId !== "string")
      return this.fail(id, INVALID_PARAMS, "sessionId must be a string")
    const session = new OpenSession(
      typeof params["cwd"] === "string" ? params["cwd"] : "/"
    )
    this.sessions.set(sessionId, session)
    let reply: Record<string, unknown>
    try {
      reply = await this.load(socket, sessionId, session, "learn")
    } catch (cause) {
      this.sessions.delete(sessionId)
      if (!(cause instanceof ConnectionLost)) throw cause
      return this.fail(id, INTERNAL_ERROR, "Lost the connection to Robin")
    }
    if (isRecord(reply["error"])) this.sessions.delete(sessionId)
    this.write(JSON.stringify({ ...reply, id }))
  }

  /**
   * Load the session on `socket`; one whose thread its first prompt hasn't created yet,
   * which the agent doesn't find, is resumed instead, as it has no history.
   */
  private async load(
    socket: WebSocket,
    sessionId: string,
    session: OpenSession,
    mode: "reload" | "learn"
  ): Promise<Record<string, unknown>> {
    const params = { sessionId, cwd: session.cwd }
    session.replay(mode)
    let loaded: Record<string, unknown>
    try {
      loaded = await this.ask(socket, "session/load", {
        ...params,
        mcpServers: [],
      })
    } finally {
      session.replay(null)
    }
    const error = isRecord(loaded["error"]) ? loaded["error"] : null
    return error?.["code"] === RESOURCE_NOT_FOUND
      ? this.ask(socket, "session/resume", params)
      : loaded
  }

  /** A request of the relay's own; rejects with {@link ConnectionLost} if `socket` closes first. */
  private ask(
    socket: WebSocket,
    method: string,
    params: Record<string, unknown>
  ): Promise<Record<string, unknown>> {
    if (socket.readyState !== WebSocket.OPEN)
      return Promise.reject(new ConnectionLost())
    const id = `robin-relay-${this.nextAsked++}`
    const reply = new Promise<Record<string, unknown>>((resolve, reject) =>
      this.asked.set(id, { socket, resolve, reject })
    )
    socket.send(JSON.stringify({ jsonrpc: "2.0", id, method, params }))
    return reply
  }

  private fromServer(data: unknown): void {
    const text = typeof data === "string" ? data : String(data)
    const message = parseJson(text)
    if (!isRecord(message)) return this.write(text)
    const id = message["id"]
    const asked = typeof id === "string" ? this.asked.get(id) : undefined
    if (asked !== undefined) {
      this.asked.delete(String(id))
      return asked.resolve(message)
    }
    if (message["method"] === "session/update" && isRecord(message["params"])) {
      const params = message["params"]
      const session =
        typeof params["sessionId"] === "string"
          ? this.sessions.get(params["sessionId"])
          : undefined
      if (session !== undefined && isRecord(params["update"])) {
        const update = session.shown(params["update"])
        if (update === null) return
        if (update !== params["update"])
          return this.write(
            JSON.stringify({ ...message, params: { ...params, update } })
          )
      }
    }
    if (
      (typeof id === "string" || typeof id === "number") &&
      !("method" in message)
    ) {
      const request = this.forwarded.get(id)
      this.forwarded.delete(id)
      if (request !== undefined)
        this.track(
          request,
          isRecord(message["result"]) ? message["result"] : null
        )
    }
    this.write(text)
  }

  /** Start keeping a session the client loads, before its history arrives. */
  private opening(params: Record<string, unknown>): void {
    const sessionId = params["sessionId"]
    const cwd = typeof params["cwd"] === "string" ? params["cwd"] : "/"
    if (typeof sessionId === "string")
      this.sessions.set(sessionId, new OpenSession(cwd))
  }

  /** Keep the open sessions, to open them again on a new connection; `result` is null for an error. */
  private track(
    request: Forwarded,
    result: Record<string, unknown> | null
  ): void {
    const { method, params } = request
    const sessionId =
      method === "session/new" ? result?.["sessionId"] : params["sessionId"]
    if (typeof sessionId !== "string") return
    if (method === "session/new" && result !== null) {
      const cwd = typeof params["cwd"] === "string" ? params["cwd"] : "/"
      this.sessions.set(sessionId, new OpenSession(cwd))
    } else if (method === "session/load" && result === null)
      this.sessions.delete(sessionId)
    else if (method === "session/close" || method === "session/delete")
      this.sessions.delete(sessionId)
  }

  private remember(params: Record<string, unknown>): void {
    const sessionId = params["sessionId"]
    const configId = params["configId"]
    const value = params["value"]
    if (typeof sessionId !== "string" || typeof configId !== "string") return
    if (typeof value === "string" || typeof value === "boolean")
      this.sessions.get(sessionId)?.options.set(configId, value)
  }

  /** The connection dropped: fail what it was answering, and open another. */
  private async dropped(socket: WebSocket, event: CloseEvent): Promise<void> {
    for (const [id, asked] of this.asked)
      if (asked.socket === socket) {
        this.asked.delete(id)
        asked.reject(new ConnectionLost())
      }
    if (this.socket !== socket || this.closed) return
    this.socket = null
    for (const [id, request] of this.forwarded) {
      this.fail(
        id,
        INTERNAL_ERROR,
        request.method === "session/prompt"
          ? "Lost the connection to Robin; the run goes on, and the session shows it once reconnected"
          : `Lost the connection to Robin (${event.reason || event.code})`
      )
    }
    this.forwarded.clear()
    try {
      await this.connect()
    } catch (cause) {
      this.note(`robin: ${errorMessage(cause)}`)
    }
  }

  private send(line: string): void {
    if (this.socket === null) {
      const message = parseJson(line)
      const id = isRecord(message) ? message["id"] : undefined
      if (typeof id === "string" || typeof id === "number") {
        this.forwarded.delete(id)
        this.fail(id, AUTH_REQUIRED, this.unavailable)
      }
      return
    }
    this.socket.send(line)
  }

  private answer(id: RequestId, result: JsonObject): void {
    this.write(JSON.stringify({ jsonrpc: "2.0", id, result }))
  }

  private fail(id: RequestId, code: number, message: string): void {
    this.write(JSON.stringify({ jsonrpc: "2.0", id, error: { code, message } }))
  }
}
