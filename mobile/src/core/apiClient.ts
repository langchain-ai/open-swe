import { Client } from "@langchain/langgraph-sdk"
import { fetch as nitroFetch } from "react-native-nitro-fetch"

import { isObject, stringAt } from "./models"

export class APIError extends Error {
  constructor(
    readonly status: number,
    readonly detail: string
  ) {
    super(status === 0 ? detail : `HTTP ${status}: ${detail}`)
    this.name = "APIError"
  }

  get isUnauthorized(): boolean {
    return this.status === 401
  }

  /** What to show a person for any thrown value. */
  static describe(error: unknown): string {
    if (error instanceof Error) return error.message
    if (isObject(error))
      return stringAt(error, "message") ?? "Something went wrong."
    return String(error)
  }

  /** The error for a non-2xx answer, using the body's `detail` or `message` when it has one. */
  static fromResponse(body: string, status: number): APIError {
    try {
      const json: unknown = JSON.parse(body)
      const detail = stringAt(json, "detail") ?? stringAt(json, "message")
      if (detail) return new APIError(status, detail.slice(0, 600))
    } catch {
      // Not JSON; fall through to the raw text.
    }
    const text = body.slice(0, 600).trim()
    return new APIError(status, text || `Request failed with status ${status}`)
  }
}

type Query = Record<string, string>

/**
 * The Agent Server thread API, as `useStream` needs it. The stream's own
 * requests (the event stream and its thread reads) take `fetch` directly
 * rather than going through the client's, so both carry it.
 */
export interface LangGraphConnection {
  client: Client
  fetch: typeof fetch
  trackRunAcceptance(messageID: string): () => Promise<boolean>
}

export class InsecureBackendError extends Error {
  constructor() {
    super("The backend must use https (http is allowed only for localhost).")
  }
}

/**
 * Client for `<backend>/dashboard/api`, signed in with a dashboard session.
 *
 * The session JWT goes out as the dashboard's own cookie, with the backend's
 * own `Origin`, the way the CLI and desktop app send it. Requests omit
 * credentials, so the system cookie store stays out of it; on a redirect,
 * React Native rebuilds the request's headers from that store alone, so the
 * session never follows a redirect to another host.
 */
export class APIClient {
  private readonly submissions = new Map<
    string,
    { response?: Promise<boolean> }
  >()

  constructor(
    readonly backend: string,
    private readonly sessionToken: string
  ) {}

  /** Reduce what someone typed to a backend origin, refusing plain http off this machine. */
  static origin(input: string): string {
    let text = input.trim().replace(/\/+$/, "")
    if (!/^https?:\/\//i.test(text)) text = `https://${text}`
    const match = /^(https?):\/\/(\[[^\]]+\]|[^/:?#\s]+)(?::(\d+))?\/?$/i.exec(
      text
    )
    if (!match) throw new APIError(0, "The backend URL is not valid.")
    const scheme = match[1].toLowerCase()
    const host = match[2].toLowerCase()
    if (
      scheme !== "https" &&
      !(scheme === "http" && APIClient.isLocalHost(host))
    )
      throw new InsecureBackendError()
    return `${scheme}://${host}${match[3] ? `:${match[3]}` : ""}`
  }

  /** Whether an origin such as `http://127.0.0.1:2024` is on this machine. */
  static isLocalOrigin(origin: string): boolean {
    const authority = origin.replace(/^https?:\/\//i, "")
    const host = authority.startsWith("[")
      ? authority.slice(0, authority.indexOf("]") + 1)
      : authority.split(":")[0]
    return APIClient.isLocalHost(host)
  }

  private static isLocalHost(host: string): boolean {
    const lower = host.toLowerCase()
    return (
      ["localhost", "127.0.0.1", "::1", "[::1]"].includes(lower) ||
      lower.endsWith(".localhost")
    )
  }

  url(path: string, query?: Query): string {
    const parts = Object.entries(query ?? {}).map(
      ([key, value]) =>
        `${encodeURIComponent(key)}=${encodeURIComponent(value)}`
    )
    const search = parts.length ? `?${parts.join("&")}` : ""
    return `${this.backend}/dashboard/api${path}${search}`
  }

  private get session(): Record<string, string> {
    return {
      Cookie: `osw_session=${this.sessionToken}`,
      Origin: this.backend,
    }
  }

  private headers(accept: string, json: boolean): Record<string, string> {
    return {
      Accept: accept,
      ...this.session,
      ...(json ? { "Content-Type": "application/json" } : {}),
    }
  }

  /**
   * `fetch` for the LangGraph SDK, signed in with the session. It goes through
   * nitro-fetch, so an event stream's body arrives as a stream the SDK's own
   * SSE decoder reads. A redirect fails the request: URLSession would carry the
   * session cookie set here to wherever the redirect points.
   */
  readonly fetch = (
    input: RequestInfo | URL,
    init?: RequestInit
  ): Promise<Response> => {
    const headers = new Headers(init?.headers)
    for (const [name, value] of Object.entries(this.session))
      headers.set(name, value)
    const url =
      typeof input === "string"
        ? input
        : "url" in input
          ? input.url
          : input.href
    const streamed =
      headers.get("Accept")?.includes("text/event-stream") === true ||
      new URL(url).pathname.endsWith("/stream")
    const response = nitroFetch(input, {
      ...init,
      headers,
      credentials: "omit",
      redirect: "error",
      stream: streamed,
    })
    if (
      init?.method?.toUpperCase() === "POST" &&
      /\/threads\/[^/]+\/runs(?:\/stream)?$/.test(new URL(url).pathname) &&
      typeof init.body === "string"
    ) {
      const body: unknown = JSON.parse(init.body)
      const values = isObject(body) ? body.input : undefined
      const messages =
        isObject(values) && Array.isArray(values.messages)
          ? values.messages
          : []
      for (const message of messages) {
        const id = stringAt(message, "id")
        const submission = id ? this.submissions.get(id) : undefined
        if (!submission) continue
        submission.response = response
          .then(async (result) => {
            if (!result.ok) return false
            if (streamed)
              return /\/runs\/[^/?]+$/.test(
                result.headers.get("content-location") ?? ""
              )
            return stringAt(await result.clone().json(), "run_id") != null
          })
          .catch(() => false)
      }
    }
    return response
  }

  /** Observe acceptance of this message independently of its run's eventual outcome. */
  private trackRunAcceptance = (messageID: string) => {
    const submission: { response?: Promise<boolean> } = {}
    this.submissions.set(messageID, submission)
    return async () => {
      try {
        return (await submission.response) ?? false
      } finally {
        this.submissions.delete(messageID)
      }
    }
  }

  /** The Agent Server thread API the dashboard proxies, which `useStream` reads runs from. */
  langGraph(): LangGraphConnection {
    return {
      client: new Client({
        apiUrl: `${this.backend}/dashboard/api`,
        apiKey: null,
        callerOptions: { fetch: this.fetch },
      }),
      fetch: this.fetch,
      trackRunAcceptance: this.trackRunAcceptance,
    }
  }

  async get(path: string, query?: Query): Promise<unknown> {
    const text = await this.send("GET", path, { query })
    return text ? JSON.parse(text) : null
  }

  /**
   * An image the API serves behind the session, as a data URL, so the image
   * view shows it without being handed the session itself.
   */
  async imageDataURL(path: string): Promise<string> {
    let response: Response
    try {
      response = await fetch(this.url(path), {
        headers: this.headers("image/*", false),
        credentials: "omit",
      })
    } catch (error) {
      throw new APIError(0, String((error as Error).message ?? error))
    }
    if (!response.ok)
      throw APIError.fromResponse(await response.text(), response.status)
    const blob = await response.blob()
    return new Promise((resolve, reject) => {
      const reader = new FileReader()
      reader.onload = () =>
        typeof reader.result === "string"
          ? resolve(reader.result)
          : reject(new Error("The image could not be read."))
      reader.onerror = () =>
        reject(reader.error ?? new Error("The image could not be read."))
      reader.readAsDataURL(blob)
    })
  }

  /** Send a request and return its body text; throws `APIError` on a non-2xx answer. */
  async send(
    method: string,
    path: string,
    options: { query?: Query; json?: unknown } = {}
  ): Promise<string> {
    const controller = new AbortController()
    const timeout = setTimeout(() => controller.abort(), 30_000)
    let response: Response
    try {
      response = await fetch(this.url(path, options.query), {
        method,
        headers: this.headers("application/json", options.json !== undefined),
        body:
          options.json === undefined ? undefined : JSON.stringify(options.json),
        credentials: "omit",
        signal: controller.signal,
      })
    } catch (error) {
      throw new APIError(
        0,
        controller.signal.aborted
          ? "The request timed out."
          : String((error as Error).message ?? error)
      )
    } finally {
      clearTimeout(timeout)
    }
    const text = await response.text()
    if (!response.ok) throw APIError.fromResponse(text, response.status)
    return text
  }
}
