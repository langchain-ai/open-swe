// Backend paths a deployed dashboard fronts: its API, webhook deliveries, and the
// remote MCP server with the OAuth discovery an MCP client fetches from its origin.
export const DEPLOYED_PREFIXES = [
  "/dashboard/api",
  "/webhooks",
  "/merge-queue",
  "/robin",
  "/.well-known/oauth-protected-resource",
  "/.well-known/oauth-authorization-server",
]

// Single paths the server answers itself, outside the app router.
export const DEPLOYED_PATHS = [
  "/desktop-ui.json",
  "/.well-known/apple-app-site-association",
]

export function isDeployedServerPath(pathname: string): boolean {
  return (
    DEPLOYED_PATHS.includes(pathname) ||
    DEPLOYED_PREFIXES.some(
      (prefix) => pathname === prefix || pathname.startsWith(`${prefix}/`)
    )
  )
}
