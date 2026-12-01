import { AgentsApiError } from "@/features/agents/lib/api"
import { withRequestTiming } from "@/lib/perf/fetchTiming"

const timedFetch = withRequestTiming((input, init) => fetch(input, init))

/**
 * The bytes behind a dashboard image URL, fetched with the session cookie. An
 * `<img src>` would carry it only same-origin (a split deployment's images are
 * a third-party request), so the caller shows the blob instead.
 */
export async function fetchImageBlob(url: string): Promise<Blob> {
  const response = await timedFetch(url, { credentials: "include" })
  if (!response.ok) throw await AgentsApiError.fromResponse(response)
  return await response.blob()
}
