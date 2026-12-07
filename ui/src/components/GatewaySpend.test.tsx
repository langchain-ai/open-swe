/** @vitest-environment jsdom */

import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { cleanup, render, screen } from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"

import { GatewaySpend } from "./GatewaySpend"

vi.mock("@tanstack/react-start/server", () => ({
  getRequest: () => new Request("http://localhost:3000/"),
  getRequestHeader: () => undefined,
}))

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

it("shows personal cap windows without treating missing spend as zero", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      Response.json({
        status: "ready",
        limits: [
          {
            policy_id: "budget",
            name: "Personal budget",
            window: "daily",
            providers: [],
            limit_usd: "10",
            spend_usd: "12.50",
            resets_at: "2026-11-15T00:00:00Z",
          },
          {
            policy_id: "budget",
            name: "Personal budget",
            window: "monthly",
            providers: ["openai"],
            limit_usd: "100",
            spend_usd: null,
            resets_at: "2026-12-01T00:00:00Z",
          },
          {
            policy_id: "98ee1099-328c-4a17-a136-87699e9000ff",
            name: "98ee1099-328c-4a17-a136-87699e9000ff",
            window: "weekly",
            providers: [],
            limit_usd: "2000",
            spend_usd: "733.04",
            resets_at: "2026-12-07T00:00:00Z",
          },
          {
            policy_id: "hourly",
            name: "Hourly",
            window: "hourly",
            providers: [],
            limit_usd: "19.99",
            spend_usd: "19.95",
            resets_at: "2026-11-15T01:00:00Z",
          },
        ],
      })
    )
  )
  render(
    <QueryClientProvider client={new QueryClient()}>
      <GatewaySpend userId="user" />
    </QueryClientProvider>
  )
  expect(await screen.findByText("$13")).toBeTruthy()
  expect(screen.getByText("Limit reached")).toBeTruthy()
  expect(screen.getByText("Spend unavailable")).toBeTruthy()
  expect(screen.getByText("monthly · openai (BYOK)")).toBeTruthy()
  expect(screen.getByText("Weekly limit")).toBeTruthy()
  expect(screen.getByText("36% used")).toBeTruthy()
  expect(screen.getByText("$733")).toBeTruthy()
  expect(screen.getByText("$19.95")).toBeTruthy()
  expect(screen.queryByText(/98ee1099/)).toBeNull()
  expect(screen.getByRole("button", { name: "Copy policy IDs" })).toBeTruthy()
  expect(screen.getAllByText(/^Resets\b/)).toHaveLength(4)
  expect(
    screen.getByText(/^Resets\b/, {
      selector: 'span:has(time[datetime="2026-12-01T00:00:00Z"])',
    })
  ).toBeTruthy()
})

it("shows Robin's budget apart from everything else", async () => {
  const monthly = {
    window: "monthly",
    providers: [],
    resets_at: "2027-01-01T00:00:00Z",
  }
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      Response.json({
        status: "ready",
        limits: [
          {
            ...monthly,
            budget: "robin",
            policy_id: "robin",
            name: "Robin auto-route",
            limit_usd: "5000",
            spend_usd: "40",
          },
          {
            ...monthly,
            budget: "personal",
            policy_id: "personal",
            name: "Default User Spend",
            limit_usd: "2000",
            spend_usd: "500",
          },
        ],
      })
    )
  )
  render(
    <QueryClientProvider client={new QueryClient()}>
      <GatewaySpend userId="user" />
    </QueryClientProvider>
  )
  const robin = (await screen.findByText("Robin")).closest("section")
  const rest = screen.getByText("Everything else").closest("section")
  expect(robin?.textContent).toContain("$40")
  expect(robin?.textContent).toContain("$5,000")
  expect(robin?.textContent).not.toContain("$2,000")
  expect(rest?.textContent).toContain("$500")
  expect(rest?.textContent).toContain("$2,000")
})

it("does not describe an empty cap list as unlimited", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(Response.json({ status: "ready", limits: [] }))
  )
  render(
    <QueryClientProvider client={new QueryClient()}>
      <GatewaySpend userId="user" />
    </QueryClientProvider>
  )
  expect(
    await screen.findByText(/This does not mean your model usage is unlimited/)
  ).toBeTruthy()
})

it("explains missing permission instead of displaying zero spend", async () => {
  vi.stubGlobal(
    "fetch",
    vi
      .fn()
      .mockResolvedValue(Response.json({ status: "forbidden", limits: [] }))
  )
  render(
    <QueryClientProvider client={new QueryClient()}>
      <GatewaySpend userId="user" />
    </QueryClientProvider>
  )
  expect((await screen.findByRole("status")).textContent).toContain(
    "cannot read spend limits"
  )
  expect(screen.queryByText("$0.00")).toBeNull()
})
