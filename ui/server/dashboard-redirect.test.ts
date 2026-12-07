import { afterEach, beforeEach, describe, expect, it } from "vitest"
import dashboardRedirect from "./dashboard-redirect"

const HTML = { accept: "text/html,application/xhtml+xml,*/*;q=0.8" }

function request(path: string, init: RequestInit = { headers: HTML }) {
  return { req: new Request(`https://robin.example.com${path}`, init) }
}

describe("dashboardRedirect", () => {
  beforeEach(() => {
    process.env.DASHBOARD_REDIRECT_URL = "https://smith.example.com/robin/"
  })

  afterEach(() => {
    delete process.env.DASHBOARD_REDIRECT_URL
  })

  it("sends a page load to the new home with its path and query", () => {
    const response = dashboardRedirect(request("/agents/abc?tab=plan"))

    expect(response?.status).toBe(302)
    expect(response?.headers.get("location")).toBe(
      "https://smith.example.com/robin/agents/abc?tab=plan"
    )
    expect(response?.headers.get("cache-control")).toBe("no-store")
  })

  it("sends the root to the new home itself", () => {
    expect(dashboardRedirect(request("/"))?.headers.get("location")).toBe(
      "https://smith.example.com/robin"
    )
  })

  it.each([
    ["/login?redirect=%2Fagents%2Fabc%3Ftab%3Dplan", "/agents/abc?tab=plan"],
    ["/login", "/agents"],
    ["/login?redirect=https%3A%2F%2Fevil.example%2F", "/agents"],
    ["/login?redirect=%2F%2Fevil.example", "/agents"],
  ])("sends sign-in link %s to the page it was for", (path, page) => {
    expect(dashboardRedirect(request(path))?.headers.get("location")).toBe(
      `https://smith.example.com/robin${page}`
    )
  })

  it.each([
    "/dashboard/api/auth/login?desktop=true",
    "/dashboard/api/auth/github/callback?code=x",
    "/webhooks/github",
    "/merge-queue/control",
    "/robin/mcp",
    "/.well-known/oauth-protected-resource",
    "/.well-known/apple-app-site-association",
    "/desktop-ui.json",
  ])("leaves %s to the server", (path) => {
    expect(dashboardRedirect(request(path))).toBeUndefined()
  })

  it("leaves requests that are not page loads alone", () => {
    expect(
      dashboardRedirect(
        request("/assets/index-abc.js", { headers: { accept: "*/*" } })
      )
    ).toBeUndefined()
    expect(
      dashboardRedirect(
        request("/agents/abc", { method: "POST", headers: HTML })
      )
    ).toBeUndefined()
  })

  it("serves the dashboard when no new home is configured", () => {
    delete process.env.DASHBOARD_REDIRECT_URL

    expect(dashboardRedirect(request("/agents/abc"))).toBeUndefined()
  })
})
