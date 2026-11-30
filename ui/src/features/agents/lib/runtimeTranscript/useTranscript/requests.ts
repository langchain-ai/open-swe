/**
 * The reads: the paged `/transcript` and the `transcript` stream.
 *
 * The SDK's `Client` has no method for either (and `joinStream` can't send
 * `after`), so these are plain `fetch` calls built from the same
 * `ClientConfig` the way `Client` builds its own: the same URL, headers, API
 * key, `onRequest` hook and custom `callerOptions.fetch`. Retries are the
 * caller's: the connection loop has its own policy.
 */
import { getApiKey, type ClientConfig } from "@langchain/langgraph-sdk"

import type { Page } from "./types"

/** An `Error`, with the HTTP status when a request failed with one. */
export type TranscriptError = Error & { status?: number }

/** The server's base URL, as `Client` resolves it. */
export function apiUrlOf(options: ClientConfig | undefined) {
  return options?.apiUrl?.replace(/\/$/, "") || "http://localhost:8123"
}

export async function readPage(
  options: ClientConfig | undefined,
  threadId: string,
  {
    limit,
    cursor,
    signal,
  }: { limit: number; cursor?: string; signal?: AbortSignal }
): Promise<Page> {
  const timeout =
    options?.timeoutMs != null
      ? AbortSignal.timeout(options.timeoutMs)
      : undefined
  const response = await request(
    options,
    `/threads/${encodeURIComponent(threadId)}/transcript`,
    { limit: String(limit), cursor, format: "items" },
    {
      headers: { accept: "application/json" },
      signal:
        timeout && signal
          ? AbortSignal.any([signal, timeout])
          : (timeout ?? signal),
    }
  )
  if (!response.ok) throw await httpError(response)
  return response.json()
}

/**
 * Open the thread's transcript stream after `position`. Resolves with the
 * response whatever its status: the caller decides what each one means.
 */
export function openStream(
  options: ClientConfig | undefined,
  threadId: string,
  {
    position,
    lastEventId,
    signal,
  }: { position: string; lastEventId?: string; signal: AbortSignal }
): Promise<Response> {
  return request(
    options,
    `/threads/${encodeURIComponent(threadId)}/stream`,
    { stream_modes: "transcript", after: position },
    {
      headers: {
        accept: "text/event-stream",
        ...(lastEventId !== undefined && { "last-event-id": lastEventId }),
      },
      signal,
    }
  )
}

export async function httpError(response: Response): Promise<TranscriptError> {
  const text = await response.text().catch(() => response.statusText)
  return Object.assign(new Error(`HTTP ${response.status}: ${text}`), {
    status: response.status,
  })
}

export function toError(error: unknown): TranscriptError {
  return error instanceof Error ? error : new Error(String(error))
}

async function request(
  options: ClientConfig | undefined,
  path: string,
  params: Record<string, string | undefined>,
  { headers, signal }: { headers: Record<string, string>; signal?: AbortSignal }
) {
  const url = new URL(`${apiUrlOf(options)}${path}`)
  for (const [name, value] of Object.entries(params)) {
    if (value !== undefined) url.searchParams.set(name, value)
  }
  const merged = new Headers()
  for (const [name, value] of Object.entries(options?.defaultHeaders ?? {})) {
    if (value != null) merged.set(name, value)
  }
  const apiKey = getApiKey(options?.apiKey)
  if (apiKey) merged.set("x-api-key", apiKey)
  for (const [name, value] of Object.entries(headers)) merged.set(name, value)

  let init: RequestInit = {
    method: "GET",
    headers: Object.fromEntries(merged),
    signal,
  }
  if (options?.onRequest) init = await options.onRequest(url, init)
  const fetchImpl: typeof fetch = options?.callerOptions?.fetch ?? fetch
  return fetchImpl(url.toString(), init)
}
