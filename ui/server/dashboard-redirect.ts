import { sanitizeAuthRedirect } from "../src/lib/auth-redirect-core"
import { isDeployedServerPath } from "./backend-prefixes"

/**
 * Where `DASHBOARD_REDIRECT_URL` names another home for the dashboard, such as
 * `https://smith.langchain.com/robin`, page loads go there with their path and
 * query. Everything else this server answers keeps working here: the backend
 * prefixes (API, webhooks, OAuth callbacks, MCP), the desktop UI descriptor, and
 * the files the browser loads for a page already open. Read per request, so the
 * deployment, not the image, decides.
 *
 * The redirect is temporary and uncached, so unsetting the variable restores the
 * dashboard at once.
 */
export default function dashboardRedirect(event: {
  req: Request
}): Response | undefined {
  const movedTo = process.env.DASHBOARD_REDIRECT_URL?.trim().replace(/\/$/, "")
  if (!movedTo) return undefined

  const { req } = event
  if (req.method !== "GET" && req.method !== "HEAD") return undefined
  const accept = req.headers.get("accept") ?? ""
  if (!accept.includes("text/html")) return undefined

  const url = new URL(req.url)
  if (isDeployedServerPath(url.pathname)) return undefined

  return new Response(null, {
    status: 302,
    headers: {
      location: `${movedTo}${redirectedPath(url)}`,
      "cache-control": "no-store",
    },
  })
}

// The new home signs people in itself, and its own login page serves only the
// desktop app, so a sign-in link goes straight to the page it was for.
function redirectedPath({ pathname, search, searchParams }: URL): string {
  if (/^\/login\/?$/.test(pathname)) {
    return sanitizeAuthRedirect(searchParams.get("redirect"))
  }
  return `${pathname === "/" ? "" : pathname}${search}`
}
