/** @vitest-environment jsdom */

import { TooltipProvider } from "@langchain/macaw-components/Tooltip"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { cleanup, render, screen } from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"

import { GatewaySpendHistory } from "./GatewaySpendHistory"

vi.mock("@tanstack/react-start/server", () => ({
  getRequest: () => new Request("http://localhost:3000/"),
  getRequestHeader: () => undefined,
}))

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

function serve(body: unknown) {
  // The chart animates with react-spring, which asks for reduced motion.
  vi.stubGlobal("matchMedia", () => ({
    matches: true,
    addEventListener: () => {},
    removeEventListener: () => {},
  }))
  const fetch = vi.fn().mockResolvedValue(Response.json(body))
  vi.stubGlobal("fetch", fetch)
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TooltipProvider>
        <GatewaySpendHistory userId="alice" />
      </TooltipProvider>
    </QueryClientProvider>
  )
  return fetch
}

it("totals the person's Robin spend by how Robin's budget counts it", async () => {
  const fetch = serve({
    status: "ready",
    days: [
      { day: "2026-12-05", auto_usd: "10.5", other_usd: "2" },
      { day: "2026-12-06", auto_usd: "0", other_usd: "4.25" },
    ],
  })

  expect(await screen.findByText("$16.75")).toBeTruthy()
  expect(
    screen.getByText(/\$10\.50 on Auto · \$6\.25 everything else/)
  ).toBeTruthy()
  expect(String(fetch.mock.calls[0]?.[0])).toContain(
    "/analytics/gateway-spend/history"
  )
})

it("says why when LangSmith won't show the person their spend", async () => {
  serve({ status: "forbidden", days: [] })

  expect(
    await screen.findByText(/cannot read the model gateway's usage/)
  ).toBeTruthy()
})
