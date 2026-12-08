/** @vitest-environment jsdom */

import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react"
import { afterEach, beforeEach, expect, it, vi } from "vitest"
import { toast } from "sonner"

import {
  api,
  ApiError,
  type PRMergeRateCohort,
  type PRMergeRatePayload,
  type PRMergeRateResponse,
  type UsageLeaderboardPayload,
  type UsageLeaderboardRow,
  type UsageHealthPayload,
} from "@/lib/api"
import { TooltipProvider } from "@langchain/macaw-components/Tooltip"
import { makeQueryClient } from "@/lib/query"

import { UsageAnalytics, UsageDateRange } from "./usage"

vi.mock("sonner", () => ({
  toast: { success: vi.fn(), error: vi.fn() },
}))

const FETCHED_AT = "2026-09-11T12:01:30Z"

function report(payload: PRMergeRatePayload): PRMergeRateResponse {
  return { payload, fetchedAt: FETCHED_AT }
}

const captured: PRMergeRatePayload = {
  status: "no_prs",
  metric: "pr_outcomes_by_opening_invocation_configured_model",
  definition: "PR outcomes",
  maturity_days: 21,
  period: "30d",
  suppression_threshold: 5,
  cohorts: [],
  unavailable_thread_ids: [],
  reporting_cutover_at: "2026-09-11T11:00:00Z",
  collection_started_at: "2026-09-11T12:00:00Z",
  last_processed_at: null,
  data_source: "event_projections",
  completeness: "observed_events_only",
  has_pending_events: true,
  has_failed_events: false,
  as_of: "2026-09-11T12:01:00Z",
}

const emptyUsage: UsageLeaderboardPayload = {
  ...captured,
  has_pending_events: false,
  rows: [],
  total_members: 0,
  current_user_rank: null,
  generated_at_ms: null,
  bot_activity: {
    accounts: 0,
    invocations: 0,
    threads: 0,
    total_tokens: 0,
    total_cost_usd: 0,
    invocations_without_cost: 0,
    invocations_with_partial_cost: 0,
  },
  reviewer_stats: {
    period: "30d",
    reviewed_prs: 0,
    prs_with_findings: 0,
    findings_recorded: 0,
    surfaced_findings: 0,
    addressed_findings: 0,
    resolved_after_update: 0,
    dismissed_findings: 0,
    unresolved_surfaced_findings: 0,
    resolution_rate: 0,
    human_replies: 0,
    severity_counts: {},
    top_categories: [],
    generated_at_ms: null,
  },
}

const emptyHealth: UsageHealthPayload = {
  ...emptyUsage,
  cache: {
    hit_rate: null,
    prompt_tokens: null,
    cache_read_tokens: null,
    preservation_added_at: "2026-11-10T03:09:59Z",
    period_predates_fix: true,
    missing_usage_runs: 0,
    observed_runs: 0,
    data_note:
      "Older runs may not contain cache counters. Only runs reporting both counters are included.",
  },
}

beforeEach(() => {
  vi.spyOn(api, "usageLeaderboard").mockResolvedValue(emptyUsage)
  vi.spyOn(api, "usageHealth").mockResolvedValue(emptyHealth)
})

function mountReport(onPeriodChange = (_period: string) => {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  })
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <UsageDateRange period="30d" onPeriodChange={onPeriodChange} />
        <UsageAnalytics period="30d" login="reader" isAdmin={false} />
      </TooltipProvider>
    </QueryClientProvider>
  )
  return client
}

function metricCell(row: HTMLTableRowElement, label: string) {
  const table = row.closest("table")!
  const header = within(table).getByRole("columnheader", { name: label })
  const index = within(table).getAllByRole("columnheader").indexOf(header)
  return row.cells[index]!
}

function modelRows(table: HTMLTableElement) {
  return Array.from(table.tBodies[0]!.rows)
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

it("labels the shared date range and changes it independently of usage scope", async () => {
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(report(captured))
  const onPeriodChange = vi.fn()
  mountReport(onPeriodChange)
  const range = screen.getByRole("combobox", { name: "Date range" })
  const outcomes = screen.getByText("PR Outcomes", { selector: "h2" })
  expect(
    range.compareDocumentPosition(outcomes) & Node.DOCUMENT_POSITION_FOLLOWING
  ).toBeTruthy()
  expect(
    screen.getByRole("group", { name: "Usage scope" }).contains(range)
  ).toBe(false)
  fireEvent.click(range)
  const option = await screen.findByRole("option", { name: "Last 24h" })
  fireEvent.click(option)
  expect(onPeriodChange).toHaveBeenCalledWith("24h")
  fireEvent.click(screen.getByRole("button", { name: "threads" }))
  expect(onPeriodChange).toHaveBeenCalledTimes(1)
})

it("shows org-wide cache usage independently of leaderboard scope", async () => {
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(report(captured))
  vi.mocked(api.usageHealth).mockResolvedValue({
    ...emptyHealth,
    activity: {
      runs_without_cost: 0,
      definition: "Active: people with a Robin run that day.",
      days: [
        {
          ends_at: "2026-12-04T12:00:00Z",
          active_people: 4,
          cost_usd: 30,
          runs_without_cost: 0,
        },
      ],
      active_people: 4,
      cost_usd: 30,
      cost_per_active_person_day: 7.5,
      avg_daily_active_people: 4,
    },
    cache: {
      ...emptyHealth.cache,
      hit_rate: 0.75,
      prompt_tokens: 4000,
      cache_read_tokens: 3000,
      observed_runs: 2,
      missing_usage_runs: 1,
    },
  })
  // The activity chart animates with react-spring, which asks for reduced motion.
  vi.stubGlobal("matchMedia", () => ({
    matches: true,
    addEventListener: () => {},
    removeEventListener: () => {},
  }))
  const client = mountReport()
  const cache = await screen.findByLabelText("Prompt cache hit rate")
  expect(
    within(screen.getByLabelText("Cost per Active Person per Day")).getByText(
      "$7.50"
    )
  ).toBeTruthy()
  expect(
    within(screen.getByLabelText("Daily Active People")).getByText(
      "4 people in this range"
    )
  ).toBeTruthy()
  expect(
    within(screen.getByLabelText("Daily Active People")).getByText("4.0")
  ).toBeTruthy()
  expect(
    screen
      .getByRole("heading", { name: "Reviewer Stats" })
      .compareDocumentPosition(
        screen.getByRole("heading", { name: "Usage Health" })
      ) & Node.DOCUMENT_POSITION_FOLLOWING
  ).toBeTruthy()
  expect(within(cache).getByText("75%")).toBeTruthy()
  expect(
    within(cache).getByText("3,000 cached / 4,000 prompt tokens")
  ).toBeTruthy()
  expect(
    within(cache).getByText(
      /Runs with both counters: 2. Excluded for missing or inconsistent counters: 1./
    )
  ).toBeTruthy()
  expect(
    screen.getByText("Historical cache coverage is incomplete")
  ).toBeTruthy()
  expect(screen.getByText(emptyHealth.cache.data_note)).toBeTruthy()
  fireEvent.click(screen.getByRole("button", { name: "invocations" }))
  expect(within(cache).getByText("75%")).toBeTruthy()
  client.clear()
})

it("distinguishes missing cache counters from a measured zero hit rate and recovers from refresh failure", async () => {
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(report(captured))
  const client = mountReport()
  expect(await screen.findByLabelText("Prompt cache hit rate")).toBeTruthy()
  expect(
    within(screen.getByLabelText("Prompt cache hit rate")).getByText("No data")
  ).toBeTruthy()
  expect(screen.queryByText("0%")).toBeNull()
  expect(screen.queryByLabelText("Daily Active People")).toBeNull()
  vi.mocked(api.usageHealth).mockResolvedValue({
    ...emptyHealth,
    cache: {
      ...emptyHealth.cache,
      hit_rate: 0,
      prompt_tokens: 100,
      cache_read_tokens: 0,
      observed_runs: 1,
      period_predates_fix: false,
    },
  })
  await act(() => client.invalidateQueries({ queryKey: ["usageHealth"] }))
  expect(
    await within(screen.getByLabelText("Prompt cache hit rate")).findByText(
      "0%"
    )
  ).toBeTruthy()
  expect(
    screen.queryByText("Historical cache coverage is incomplete")
  ).toBeNull()
  expect(screen.getByText(emptyHealth.cache.data_note)).toBeTruthy()
  vi.mocked(api.usageHealth).mockRejectedValue(new ApiError(503, "unavailable"))
  await act(() => client.invalidateQueries({ queryKey: ["usageHealth"] }))
  expect(await screen.findByText("Usage health is unavailable")).toBeTruthy()
  expect(screen.queryByLabelText("Prompt cache hit rate")).toBeNull()
  vi.mocked(api.usageHealth).mockResolvedValue(emptyHealth)
  fireEvent.click(screen.getByRole("button", { name: "Retry usage health" }))
  expect(await screen.findByLabelText("Prompt cache hit rate")).toBeTruthy()
  client.clear()
})

it("does not retain health metrics across date ranges or signed-in identities", async () => {
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(report(captured))
  vi.mocked(api.usageHealth)
    .mockResolvedValueOnce({
      ...emptyHealth,
      cache: {
        ...emptyHealth.cache,
        hit_rate: 0.75,
        prompt_tokens: 4000,
        cache_read_tokens: 3000,
      },
    })
    .mockImplementation(() => new Promise(() => {}))
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  })
  const view = render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <UsageAnalytics period="30d" login="reader" isAdmin={false} />
      </TooltipProvider>
    </QueryClientProvider>
  )
  expect(await screen.findByText("75%")).toBeTruthy()
  view.rerender(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <UsageAnalytics period="7d" login="reader" isAdmin={false} />
      </TooltipProvider>
    </QueryClientProvider>
  )
  expect(screen.queryByText("75%")).toBeNull()
  expect(screen.getByLabelText("Loading usage health")).toBeTruthy()
  expect(api.usageHealth).toHaveBeenLastCalledWith("7d")
  await act(() =>
    client.setQueryData(["usageHealth", "7d", "reader", false], emptyHealth)
  )
  expect(await screen.findByLabelText("Prompt cache hit rate")).toBeTruthy()
  view.rerender(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <UsageAnalytics period="7d" login="other-reader" isAdmin={false} />
      </TooltipProvider>
    </QueryClientProvider>
  )
  expect(screen.queryByLabelText("Prompt cache hit rate")).toBeNull()
  expect(screen.getByLabelText("Loading usage health")).toBeTruthy()
  client.clear()
})

it("shows delivery lag separately from suppression, then refreshes to a populated report", async () => {
  const query = vi
    .spyOn(api, "prMergeRateByModel")
    .mockResolvedValue(report(captured))
  const client = mountReport()
  expect(await screen.findByText(/No PRs have been recorded/)).toBeTruthy()
  expect(screen.getByText("Analytics are updating")).toBeTruthy()
  fireEvent.click(screen.getByText("Details"))
  expect(
    screen.getAllByText(/still waiting to be processed/).length
  ).toBeGreaterThan(0)
  expect(screen.getByText(/Reporting since/)).toBeTruthy()
  expect(
    screen
      .getByText(new Date(captured.reporting_cutover_at).toLocaleString())
      .getAttribute("datetime")
  ).toBe(captured.reporting_cutover_at)
  expect(screen.queryByText(/too small to show/)).toBeNull()

  query.mockResolvedValue(
    report({
      ...captured,
      status: "ready",
      as_of: "2026-09-11T12:02:00Z",
      last_processed_at: "2026-09-11T12:02:00Z",
      has_pending_events: false,
      cohorts: [
        {
          model_id: "example-model",
          model_attribution_quality: "configured",
          merged: 3,
          closed_without_merge: 1,
          mature_pending: 1,
          waiting: 0,
          cohort_size: 5,
          decided_denominator: 4,
          decided_merge_rate: 0.75,
          mature_denominator: 5,
          mature_cohort_merge_share: 0.6,
          avg_merge_seconds: 172800,
          avg_delivery_seconds: 7200,
          efforts: [
            {
              effort: "high",
              merged: 3,
              closed_without_merge: 1,
              mature_pending: 1,
              waiting: 0,
              cohort_size: 5,
              decided_denominator: 4,
              decided_merge_rate: 0.75,
              mature_denominator: 5,
              mature_cohort_merge_share: 0.6,
            },
          ],
          median_distance_basis_points: 1750,
          distance_sample_size: 3,
        },
      ],
    })
  )
  await act(() => client.invalidateQueries())
  expect(await screen.findByText("example-model")).toBeTruthy()
  expect(screen.getByText("Analytics are up to date")).toBeTruthy()
  expect(
    screen.getByLabelText("Analytics coverage").querySelector("details")?.open
  ).toBe(true)
  expect(screen.getAllByText(/Last event processed/).length).toBe(1)
  client.clear()
})

it.each([0, 1, 4, 5])(
  "shows median, mean, coverage and flags small nonempty distance samples (%i measured)",
  async (samples) => {
    vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(
      report({
        ...captured,
        status: "ready",
        cohorts: [
          {
            model_id: "sample-model",
            model_attribution_quality: "configured",
            merged: 8,
            closed_without_merge: 0,
            mature_pending: 0,
            waiting: 0,
            cohort_size: 8,
            decided_denominator: 8,
            decided_merge_rate: 1,
            mature_denominator: 8,
            mature_cohort_merge_share: 1,
            efforts: [],
            median_distance_basis_points: samples ? 1750 : null,
            mean_distance_basis_points: samples ? 2500 : null,
            distance_sample_size: samples,
            avg_merge_seconds: null,
            avg_delivery_seconds: null,
          },
        ],
      })
    )
    const client = mountReport()
    const row = (await screen.findByText("sample-model")).closest("tr")!
    const medianCell = metricCell(row, "Median distance")
    const meanCell = metricCell(row, "Mean distance")
    expect(
      within(medianCell).getByRole("button", { name: samples ? "17.5%" : "—" })
    ).toBeTruthy()
    expect(
      within(meanCell).getByRole("button", { name: samples ? "25.0%" : "—" })
    ).toBeTruthy()
    for (const cell of [medianCell, meanCell]) {
      expect(within(cell).getByText(`${samples}/8 measured`)).toBeTruthy()
      expect(within(cell).queryAllByText("Small sample")).toHaveLength(
        samples > 0 && samples < 5 ? 1 : 0
      )
    }
    client.clear()
  }
)

it("orders opening model rows by sample size and calculates shares within each row", async () => {
  const cohort = (
    model: string,
    size: number,
    merged: number
  ): PRMergeRateCohort => ({
    model_id: model,
    model_attribution_quality: "configured",
    merged,
    closed_without_merge: size - merged - 1,
    mature_pending: 0,
    waiting: 1,
    cohort_size: size,
    decided_denominator: size - 1,
    decided_merge_rate: merged / (size - 1),
    mature_denominator: size - 1,
    mature_cohort_merge_share: merged / (size - 1),
    avg_merge_seconds: 60,
    avg_delivery_seconds: 60,
    efforts: [],
  })
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(
    report({
      ...captured,
      status: "ready",
      cohorts: [cohort("small-model", 4, 1), cohort("large-model", 10, 6)],
    })
  )
  mountReport()
  const table = (await screen.findByText("large-model")).closest("table")!
  const rows = modelRows(table)
  expect(rows.map((row) => row.cells[0]!.textContent)).toEqual([
    "large-modelUnknown / legacy · configured attribution",
    "small-modelUnknown / legacy · configured attribution",
  ])
  const values = (label: string) =>
    rows.map((row) => metricCell(row, label).textContent)
  expect(values("PRs opened (base)")).toEqual(["10 (100%)", "4 (100%)"])
  expect(values("Merged")).toEqual(["6 (60%)", "1 (25%)"])
  expect(values("Closed without merge")).toEqual(["3 (30%)", "2 (50%)"])
  expect(values("Open")).toEqual(["1 (10%)", "1 (25%)"])
})

it("keeps displayed outcome percentages at 100 with repeating fractions", async () => {
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(
    report({
      ...captured,
      status: "ready",
      cohorts: [
        {
          model_id: "thirds-model",
          model_attribution_quality: "configured",
          merged: 1,
          closed_without_merge: 1,
          mature_pending: 0,
          waiting: 1,
          cohort_size: 3,
          decided_denominator: 2,
          decided_merge_rate: 0.5,
          mature_denominator: 2,
          mature_cohort_merge_share: 0.5,
          avg_merge_seconds: null,
          avg_delivery_seconds: null,
          efforts: [],
        },
      ],
    })
  )
  mountReport()
  const row = (await screen.findByText("thirds-model")).closest("tr")!
  expect(
    ["Merged", "Closed without merge", "Open"].map(
      (label) => metricCell(row, label).textContent
    )
  ).toEqual(["1 (34%)", "1 (33%)", "1 (33%)"])
})

it.each([
  [14, "hover", "high", "High"],
  [21, "focus", "low", "Low"],
  [7, "tap", null, "Unknown / legacy"],
] as const)(
  "shows Open totals and age breakdown at %i days on %s",
  async (maturityDays, interaction, effort, effortLabel) => {
    vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(
      report({
        ...captured,
        status: "ready",
        maturity_days: maturityDays,
        cohorts: [
          {
            model_id: "example-model",
            model_attribution_quality: "configured",
            merged: 3,
            closed_without_merge: 1,
            mature_pending: 1,
            waiting: 2,
            cohort_size: 7,
            decided_denominator: 4,
            decided_merge_rate: 0.75,
            mature_denominator: 5,
            mature_cohort_merge_share: 0.6,
            avg_merge_seconds: 90000,
            avg_delivery_seconds: 7200,
            efforts: [
              {
                effort,
                merged: 3,
                closed_without_merge: 1,
                mature_pending: 1,
                waiting: 2,
                cohort_size: 7,
                decided_denominator: 4,
                decided_merge_rate: 0.75,
                mature_denominator: 5,
                mature_cohort_merge_share: 0.6,
              },
            ],
            median_distance_basis_points: 1750,
            distance_sample_size: 3,
          },
        ],
      })
    )
    const client = mountReport()
    const row = (await screen.findByText("example-model")).closest("tr")!
    expect(row.cells[0]!.textContent).toContain(
      `example-model${effortLabel} · configured attribution`
    )
    expect(
      within(row).queryByRole("button", { name: /reasoning efforts/ })
    ).toBeNull()
    const table = row.closest("table")!
    const cell = (label: string) => metricCell(row, label)
    expect(cell("Merged").nextElementSibling).toBe(cell("Mature merge rate"))
    expect(cell("PRs opened (base)").textContent).toBe("7 (100%)")
    expect(cell("Merged").textContent).toBe("3 (43%)")
    expect(cell("Open").textContent).toBe("3 (43%)")

    const openCount = within(row).getByRole("button", { name: "3 (43%)" })
    if (interaction === "hover") {
      fireEvent.pointerMove(openCount, { pointerType: "mouse" })
    } else if (interaction === "focus") {
      act(() => openCount.focus())
    } else {
      fireEvent.pointerDown(openCount, { pointerType: "touch" })
      fireEvent.pointerUp(openCount, { pointerType: "touch" })
      fireEvent.click(openCount)
    }
    const breakdown = (
      await screen.findByText(`2 open for less than ${maturityDays} days`)
    ).parentElement!
    expect(
      within(breakdown).getByText(`2 open for less than ${maturityDays} days`)
    ).toBeTruthy()
    expect(
      within(breakdown).getByText(`1 open for ${maturityDays} days or longer`)
    ).toBeTruthy()
    fireEvent.mouseLeave(openCount)
    act(() => openCount.blur())
    fireEvent.keyDown(openCount, { key: "Escape" })

    expect(cell("Mature merge rate").textContent).toBe("60%3/5 eligible")
    expect(cell("Time to merge").textContent).toBe("1d")
    const mergeRate = within(table).getByText("Mature merge rate")
    act(() => mergeRate.focus())
    expect(
      await screen.findByText(/Includes merged and closed PRs/)
    ).toBeTruthy()

    expect(within(row).queryByRole("button", { name: "1d" })).toBeNull()
    const avgTime = within(table).getByText("Time to merge")
    act(() => avgTime.focus())
    expect(
      await screen.findByText(/Average time from PR opened to merged/)
    ).toBeTruthy()
    act(() => avgTime.blur())
    fireEvent.keyDown(avgTime, { key: "Escape" })

    const timeToPR = within(table).getByText("Time to PR")
    act(() => timeToPR.focus())
    expect(
      await screen.findByText(
        /Average time from opening-run start to PR creation/
      )
    ).toBeTruthy()
    act(() => timeToPR.blur())
    fireEvent.keyDown(timeToPR, { key: "Escape" })

    fireEvent.click(screen.getByText("How these numbers work"))
    expect(
      screen.getByText("Open", { selector: "strong" }).closest("p")?.textContent
    ).toContain("includes PRs that haven’t been merged or closed")
    expect(screen.queryByText(/resolved merge rate/)).toBeNull()
    expect(screen.getByText(/Merge rate = merged/)).toBeTruthy()
    expect(screen.queryByText(/Resolved merge rate = merged/)).toBeNull()
    client.clear()
  }
)

it("shows unavailable attribution thread IDs for admin triage", async () => {
  const threadId = "73b0906a-ff36-59c7-9cc5-ad622fff673e"
  const writeText = vi.fn().mockResolvedValue(undefined)
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText },
  })
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(
    report({
      ...captured,
      unavailable_thread_ids: [threadId],
    })
  )
  const client = mountReport()
  fireEvent.click(await screen.findByText("Unavailable model attribution (1)"))
  expect(screen.getByText(threadId)).toBeTruthy()
  fireEvent.click(screen.getByRole("button", { name: "Copy" }))
  expect(writeText).toHaveBeenCalledWith(threadId)
  client.clear()
})

it("keeps reasoning effort subrows under their model when sorting and collapsing", async () => {
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(
    report({
      ...captured,
      status: "ready",
      cohorts: [
        {
          model_id: "example-model",
          model_attribution_quality: "configured",
          avg_merge_seconds: 172800,
          avg_delivery_seconds: 5400,
          merged: 3,
          closed_without_merge: 1,
          mature_pending: 0,
          waiting: 0,
          cohort_size: 4,
          decided_denominator: 4,
          decided_merge_rate: 0.75,
          mature_denominator: 4,
          mature_cohort_merge_share: 0.75,
          efforts: [
            {
              effort: "low",
              merged: 1,
              closed_without_merge: 1,
              mature_pending: 0,
              waiting: 0,
              cohort_size: 2,
              decided_denominator: 2,
              decided_merge_rate: 0.5,
              mature_denominator: 2,
              mature_cohort_merge_share: 0.5,
              median_distance_basis_points: null,
              distance_sample_size: 0,
              avg_delivery_seconds: null,
              avg_merge_seconds: null,
            },
            {
              effort: "high",
              merged: 2,
              closed_without_merge: 0,
              mature_pending: 0,
              waiting: 0,
              cohort_size: 2,
              decided_denominator: 2,
              decided_merge_rate: 1,
              mature_denominator: 2,
              mature_cohort_merge_share: 1,
              median_distance_basis_points: 250,
              distance_sample_size: 2,
              avg_delivery_seconds: 1800,
              avg_merge_seconds: 3600,
            },
          ],
        },
        {
          model_id: "another-model",
          model_attribution_quality: "configured",
          merged: 1,
          closed_without_merge: 0,
          mature_pending: 0,
          waiting: 0,
          cohort_size: 1,
          decided_denominator: 1,
          decided_merge_rate: 1,
          mature_denominator: 1,
          mature_cohort_merge_share: 1,
          avg_merge_seconds: 60,
          efforts: [],
        },
      ],
    })
  )
  const client = mountReport()
  expect(await screen.findByText("example-model")).toBeTruthy()
  expect(screen.queryByText("Low")).toBeNull()
  fireEvent.click(
    screen.getByRole("button", { name: /Expand.*reasoning efforts/ })
  )
  const table = screen.getByText("example-model").closest("table")!
  expect(modelRows(table).map((row) => row.cells[0]!.textContent)).toEqual([
    "example-modelAll efforts · configured attribution",
    "Low",
    "High",
    "another-modelUnknown / legacy · configured attribution",
  ])
  const values = (label: string) =>
    modelRows(table)
      .slice(0, 3)
      .map((row) => metricCell(row, label).textContent)
  expect(values("Merged")).toEqual(["3 (75%)", "1 (50%)", "2 (100%)"])
  expect(values("Median distance")).toEqual([
    "—",
    "—0/1 measured",
    "2.5%2/2 measuredSmall sample",
  ])
  expect(values("Mean distance")).toEqual(["—", "—", "—"])
  expect(values("Time to PR")).toEqual(["2h", "—", "30m"])
  expect(values("Time to merge")).toEqual(["2d", "—", "1h"])
  const names = () => modelRows(table).map((row) => row.cells[0]!.textContent)
  const header = within(table).getByRole("columnheader", {
    name: "Opening model",
  })
  fireEvent.click(within(header).getByRole("button"))
  expect(header.getAttribute("aria-sort")).toBe("ascending")
  expect(names()).toEqual([
    "another-modelUnknown / legacy · configured attribution",
    "example-modelAll efforts · configured attribution",
    "Low",
    "High",
  ])
  fireEvent.click(within(header).getByRole("button"))
  expect(header.getAttribute("aria-sort")).toBe("descending")
  expect(names()).toEqual([
    "example-modelAll efforts · configured attribution",
    "Low",
    "High",
    "another-modelUnknown / legacy · configured attribution",
  ])
  fireEvent.click(within(table).getByRole("button", { name: "Merged" }))
  fireEvent.click(within(table).getByRole("button", { name: "Merged" }))
  expect(names()).toEqual([
    "another-modelUnknown / legacy · configured attribution",
    "example-modelAll efforts · configured attribution",
    "Low",
    "High",
  ])
  fireEvent.click(
    within(table).getByRole("button", { name: /Collapse.*reasoning efforts/ })
  )
  expect(names()).toEqual([
    "another-modelUnknown / legacy · configured attribution",
    "example-modelAll efforts · configured attribution",
  ])
  expect(within(table).queryByText("Low")).toBeNull()
  expect(within(table).queryByText("High")).toBeNull()
  client.clear()
})

it("shows an em dash for avg time to merge when a group has no merges", async () => {
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(
    report({
      ...captured,
      status: "ready",
      cohorts: [
        {
          model_id: "example-model",
          model_attribution_quality: "configured",
          merged: 0,
          closed_without_merge: 2,
          mature_pending: 0,
          waiting: 0,
          cohort_size: 2,
          decided_denominator: 2,
          decided_merge_rate: 0,
          mature_denominator: 2,
          mature_cohort_merge_share: 0,
          avg_merge_seconds: null,
          avg_delivery_seconds: null,
          efforts: [],
        },
      ],
    })
  )
  const client = mountReport()
  const row = (await screen.findByText("example-model")).closest("tr")!
  const cell = metricCell(row, "Time to merge")
  expect(cell.textContent).toBe("\u2014")
  expect(cell.textContent).not.toContain("Based on")
  client.clear()
})

it.each([
  {
    name: "unsupported on an older backend when the key is omitted",
    withKey: false,
    expected: "Metric unavailable from this backend",
  },
  {
    name: "empty when no PR has valid timing (null)",
    withKey: true,
    expected: "No PRs with valid timing in this group",
  },
])("marks avg time to PR $name", async ({ withKey, expected }) => {
  const cohort = {
    model_id: "example-model",
    model_attribution_quality: "configured",
    merged: 0,
    closed_without_merge: 2,
    mature_pending: 0,
    waiting: 0,
    cohort_size: 2,
    decided_denominator: 2,
    decided_merge_rate: 0,
    mature_denominator: 2,
    mature_cohort_merge_share: 0,
    avg_merge_seconds: null,
    efforts: [] as PRMergeRateCohort["efforts"],
    ...(withKey ? { avg_delivery_seconds: null } : {}),
  } as PRMergeRateCohort
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(
    report({ ...captured, status: "ready", cohorts: [cohort] })
  )
  const client = mountReport()
  const row = (await screen.findByText("example-model")).closest("tr")!
  const deliveryCell = metricCell(row, "Time to PR")
  expect(deliveryCell.textContent).toBe("\u2014")
  expect(within(deliveryCell).getByTitle(expected)).toBeTruthy()
  client.clear()
})

it("renders a zero avg time to PR as a real duration, not an empty marker", async () => {
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(
    report({
      ...captured,
      status: "ready",
      cohorts: [
        {
          model_id: "example-model",
          model_attribution_quality: "configured",
          merged: 1,
          closed_without_merge: 0,
          mature_pending: 0,
          waiting: 0,
          cohort_size: 1,
          decided_denominator: 1,
          decided_merge_rate: 1,
          mature_denominator: 1,
          mature_cohort_merge_share: 1,
          avg_merge_seconds: 0,
          avg_delivery_seconds: 0,
          efforts: [],
        },
      ],
    })
  )
  const client = mountReport()
  const row = (await screen.findByText("example-model")).closest("tr")!
  const deliveryCell = metricCell(row, "Time to PR")
  expect(deliveryCell.textContent).not.toBe("\u2014")
  expect(deliveryCell.textContent).toContain("0")
  expect(
    within(deliveryCell).queryByTitle(/valid timing|unavailable/i)
  ).toBeNull()
  client.clear()
})

it("shortens model paths while preserving providers across usage tables", async () => {
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(
    report({
      ...captured,
      status: "ready",
      cohorts: [
        {
          model_id: "fireworks:accounts/fireworks/models/glm-5p3-flash",
          model_attribution_quality: "configured",
          merged: 1,
          closed_without_merge: 0,
          mature_pending: 0,
          waiting: 0,
          cohort_size: 1,
          decided_denominator: 1,
          decided_merge_rate: 1,
          mature_denominator: 1,
          mature_cohort_merge_share: 1,
          avg_merge_seconds: 3600,
          avg_delivery_seconds: 1800,
          efforts: [
            {
              effort: "medium",
              merged: 1,
              closed_without_merge: 0,
              mature_pending: 0,
              waiting: 0,
              cohort_size: 1,
              decided_denominator: 1,
              decided_merge_rate: 1,
              mature_denominator: 1,
              mature_cohort_merge_share: 1,
            },
          ],
        },
      ],
    })
  )
  vi.mocked(api.usageLeaderboard).mockResolvedValue({
    ...emptyUsage,
    total_members: 1,
    rows: [
      {
        rank: 1,
        user: { name: "Model Reader", github_login: "reader", email: null },
        favorite_model: "fireworks:accounts/fireworks/models/glm-5p3-flash",
        favorite_model_effort: "high",
        invocations: 1,
        prs_opened: 1,
        merged_prs: 1,
        agent_loc: 1,
        feedback_given: 0,
        additions: 1,
        deletions: 0,
        total_tokens: 1,
        total_cost_usd: 0,
        invocations_without_cost: 0,
        invocations_with_partial_cost: 0,
        avg_invocation_seconds: 1,
      },
    ],
  })

  const client = mountReport()
  expect(await screen.findAllByText("fireworks:glm-5p3-flash")).toHaveLength(2)
  expect(screen.getByText("high")).toBeTruthy()
  expect(screen.queryByText(/accounts\/fireworks\/models/)).toBeNull()
  client.clear()
})

it("offers recovery from unavailability without claiming an empty or suppressed report", async () => {
  const query = vi
    .spyOn(api, "prMergeRateByModel")
    .mockRejectedValue(new ApiError(503, "unavailable"))
  const client = mountReport()
  expect(await screen.findByRole("alert")).toBeTruthy()
  expect(
    screen.queryByText(/No PRs have been recorded|too small to show/)
  ).toBeNull()
  expect(
    screen.queryByRole("status", { name: "Analytics coverage" })
  ).toBeTruthy()

  query.mockResolvedValue(
    report({
      ...captured,
      status: "not_started",
      collection_started_at: null,
      completeness: "not_started",
      has_pending_events: false,
    })
  )
  fireEvent.click(screen.getByRole("button", { name: "Retry" }))
  expect(
    await screen.findByText(
      /No analytics records have been captured since the reporting cutover/
    )
  ).toBeTruthy()
  expect(screen.queryByRole("alert")).toBeNull()
  client.clear()
})

it("refreshes usage health, leaderboard and merge rate report from the coverage footer", async () => {
  let pendingReport: () => void = () => {}
  vi.spyOn(api, "prMergeRateByModel")
    .mockResolvedValueOnce(report(captured))
    .mockImplementationOnce(
      () =>
        new Promise<PRMergeRateResponse>((resolve) => {
          pendingReport = () => resolve(report(captured))
        })
    )
    .mockResolvedValue(report(captured))
  const client = mountReport()
  expect(await screen.findByText("Analytics are updating")).toBeTruthy()

  const beforeUsage = vi.mocked(api.usageLeaderboard).mock.calls.length
  const beforeReport = vi.mocked(api.prMergeRateByModel).mock.calls.length
  const beforeHealth = vi.mocked(api.usageHealth).mock.calls.length
  const button = screen.getByRole("button", { name: "Refresh now" })
  fireEvent.click(button)
  expect(vi.mocked(api.usageLeaderboard).mock.calls.length).toBe(
    beforeUsage + 1
  )
  expect(vi.mocked(api.prMergeRateByModel).mock.calls.length).toBe(
    beforeReport + 1
  )

  expect(vi.mocked(api.usageHealth).mock.calls.length).toBe(beforeHealth + 1)
  const refreshing = await screen.findByRole("button", {
    name: "Refreshing…",
  })
  expect(refreshing).toHaveProperty("disabled", true)
  fireEvent.click(refreshing)
  expect(vi.mocked(api.prMergeRateByModel).mock.calls.length).toBe(
    beforeReport + 1
  )

  await act(() => pendingReport())
  expect(
    await screen.findByRole("button", { name: "Refresh now" })
  ).toBeTruthy()
  expect(
    screen.getByLabelText("Analytics coverage").querySelector("details")?.open
  ).toBe(false)
  client.clear()
})

it("announces a failed refresh while keeping the last good PR report", async () => {
  const query = vi
    .spyOn(api, "prMergeRateByModel")
    .mockResolvedValue(report(captured))
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  })
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <UsageAnalytics period="30d" login="reader" isAdmin={false} />
      </TooltipProvider>
    </QueryClientProvider>
  )
  expect(await screen.findByText(/No PRs have been recorded/)).toBeTruthy()

  fireEvent.click(screen.getByText("Details"))
  query.mockRejectedValue(new ApiError(503, "unavailable"))
  fireEvent.click(screen.getByRole("button", { name: "Refresh now" }))
  expect(await screen.findByText(/Last PR report refresh failed/)).toBeTruthy()
  expect(screen.getByText(/HTTP 503/)).toBeTruthy()
  // The retained report and its last successful fetch timestamp stay on screen.
  expect(screen.getByText(/No PRs have been recorded/)).toBeTruthy()
  expect(screen.getByText(/last fetched by this browser:/)).toBeTruthy()
  expect(
    screen.getByText(/last fetched by this browser:/).textContent
  ).toContain(new Date(FETCHED_AT).toLocaleString())

  query.mockResolvedValue(report(captured))
  fireEvent.click(screen.getByRole("button", { name: "Refresh now" }))
  await waitFor(() =>
    expect(screen.queryByText(/Last PR report refresh failed/)).toBeNull()
  )
  client.clear()
})

it("clears a failed refresh announcement when an automatic refetch succeeds", async () => {
  const query = vi
    .spyOn(api, "prMergeRateByModel")
    .mockResolvedValue(report(captured))
  const client = makeQueryClient()
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <UsageAnalytics period="30d" login="reader" isAdmin={false} />
      </TooltipProvider>
    </QueryClientProvider>
  )
  expect(await screen.findByText(/No PRs have been recorded/)).toBeTruthy()

  fireEvent.click(screen.getByText("Details"))
  query.mockRejectedValue(new ApiError(503, "unavailable"))
  fireEvent.click(screen.getByRole("button", { name: "Refresh now" }))
  expect(await screen.findByText(/Last PR report refresh failed/)).toBeTruthy()

  // A success the user did not trigger (interval/focus refetch) also clears it.
  query.mockResolvedValue(report(captured))
  await act(() => client.refetchQueries({ queryKey: ["prMergeRateByModel"] }))
  await waitFor(() =>
    expect(screen.queryByText(/Last PR report refresh failed/)).toBeNull()
  )
  client.clear()
})

it("keeps failed delivery visible when all PR groups are suppressed", async () => {
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(
    report({
      ...captured,
      status: "suppressed",
      has_pending_events: false,
      has_failed_events: true,
    })
  )
  const client = mountReport()
  expect(await screen.findByText(/too small to show/)).toBeTruthy()
  expect(screen.getByText("Analytics need attention")).toBeTruthy()
  expect(
    screen.getAllByText(/Some events could not be processed/).length
  ).toBeGreaterThan(0)
  expect(screen.queryByRole("table")).toBeNull()
  expect(screen.queryByText(/No PRs have been recorded/)).toBeNull()
  client.clear()
})

it("preserves table sorting and scope while resetting pagination when the period changes", async () => {
  vi.spyOn(api, "prMergeRateByModel").mockImplementation(async (period) =>
    report({
      ...captured,
      period: period ?? "30d",
      status: "ready",
      cohorts: [
        {
          model_id: "sample-model",
          model_attribution_quality: "configured",
          merged: 8,
          closed_without_merge: 0,
          mature_pending: 0,
          waiting: 0,
          cohort_size: 8,
          decided_denominator: 8,
          decided_merge_rate: 1,
          mature_denominator: 8,
          mature_cohort_merge_share: 1,
          efforts: [],
          avg_merge_seconds: null,
        },
      ],
    })
  )
  vi.mocked(api.usageLeaderboard).mockImplementation(
    async (period, _limit, cursor) => ({
      ...emptyUsage,
      period: period ?? "30d",
      total_members: 11,
      next_cursor: cursor ? null : "next-page",
      rows: [{ ...costRow, rank: cursor ? 11 : 1 }],
    })
  )
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  })
  const view = render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <UsageAnalytics period="30d" login="reader" isAdmin={false} />
      </TooltipProvider>
    </QueryClientProvider>
  )
  await screen.findByText("sample-model")
  fireEvent.click(screen.getByRole("button", { name: "Opening model" }))
  fireEvent.click(screen.getByRole("button", { name: "Opening model" }))
  fireEvent.click(screen.getByRole("button", { name: "invocations" }))
  fireEvent.click(
    screen.getByRole("button", { name: "Avg Invocation Duration" })
  )
  fireEvent.click(
    screen.getByRole("button", { name: "Avg Invocation Duration" })
  )
  await waitFor(() =>
    expect(
      screen.getByRole("button", { name: "Next" }).hasAttribute("disabled")
    ).toBe(false)
  )
  fireEvent.click(screen.getByRole("button", { name: "Next" }))
  expect(await screen.findByText("Page 2 of 2")).toBeTruthy()

  view.rerender(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <UsageAnalytics period="7d" login="reader" isAdmin={false} />
      </TooltipProvider>
    </QueryClientProvider>
  )
  expect(await screen.findByText("Page 1 of 2")).toBeTruthy()
  expect(api.usageLeaderboard).toHaveBeenLastCalledWith(
    "7d",
    10,
    undefined,
    "avg_invocation_seconds",
    "asc"
  )
  expect(
    screen
      .getByRole("columnheader", { name: "Avg Invocation Duration" })
      .getAttribute("aria-sort")
  ).toBe("ascending")
  expect(
    screen
      .getByRole("button", { name: "invocations" })
      .getAttribute("aria-pressed")
  ).toBe("true")
  await screen.findByText("sample-model")
  expect(
    screen
      .getByRole("columnheader", { name: "Opening model" })
      .getAttribute("aria-sort")
  ).toBe("descending")
  client.clear()
})

it("defaults usage counts and duration to threads and can switch to invocations", async () => {
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(report(captured))
  vi.mocked(api.usageLeaderboard).mockResolvedValue({
    ...emptyUsage,
    total_members: 1,
    rows: [
      {
        ...costRow,
        invocations: 4,
        threads: 2,
        avg_invocation_seconds: 30,
        avg_thread_seconds: 90,
      },
    ],
  })
  const client = mountReport()
  expect(
    await screen.findByRole("columnheader", { name: "Threads" })
  ).toBeTruthy()
  expect(
    screen.getByRole("columnheader", { name: "Avg Thread Duration" })
  ).toBeTruthy()
  expect(
    screen.getByRole("button", { name: "threads" }).getAttribute("aria-pressed")
  ).toBe("true")
  const row = screen.getByText("Cost Reader").closest("tr")!
  expect(within(row).getByText("2")).toBeTruthy()
  expect(within(row).getByText("2m")).toBeTruthy()

  fireEvent.click(screen.getByRole("button", { name: "invocations" }))

  expect(screen.getByRole("columnheader", { name: "Invocations" })).toBeTruthy()
  expect(
    screen.getByRole("columnheader", { name: "Avg Invocation Duration" })
  ).toBeTruthy()
  expect(within(row).getByText("4")).toBeTruthy()
  expect(within(row).getByText("30s")).toBeTruthy()
  client.clear()
})

it("keeps bot usage visible when the people's leaderboard is empty", async () => {
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(report(captured))
  vi.mocked(api.usageLeaderboard).mockResolvedValue({
    ...emptyUsage,
    bot_activity: {
      accounts: 1,
      invocations: 4,
      threads: 2,
      total_tokens: 109461393,
      total_cost_usd: 820.86,
      invocations_without_cost: 1,
      invocations_with_partial_cost: 0,
    },
  })
  const client = mountReport()
  expect(await screen.findByText("109,461,393")).toBeTruthy()
  expect(screen.getByText("$820.86")).toBeTruthy()
  expect(screen.getByRole("button", { name: "Cost incomplete" })).toBeTruthy()
  expect(screen.getByText("Bot Activity")).toBeTruthy()
  expect(screen.getByText(/No Robin Agent usage/)).toBeTruthy()
  expect(screen.queryByRole("columnheader", { name: "PRs Opened" })).toBeNull()
  client.clear()
})

it("distinguishes unavailable usage from empty usage and recovers without duplicate coverage notices", async () => {
  vi.mocked(api.usageHealth).mockRejectedValue(new ApiError(503, "unavailable"))
  vi.mocked(api.usageLeaderboard).mockRejectedValue(
    new ApiError(503, "unavailable")
  )
  vi.spyOn(api, "prMergeRateByModel").mockRejectedValue(
    new ApiError(503, "unavailable")
  )
  const client = mountReport()
  expect(
    await screen.findByText(
      "Usage analytics is unavailable on this deployment."
    )
  ).toBeTruthy()
  expect(screen.queryByText(/No Robin Agent usage/)).toBeNull()
  expect(screen.queryByText("Reviewed PRs")).toBeNull()
  expect(screen.queryByLabelText("Analytics coverage")).toBeNull()

  vi.mocked(api.usageLeaderboard).mockResolvedValue({
    ...emptyUsage,
    has_pending_events: true,
  })
  fireEvent.click(screen.getByRole("button", { name: "Retry usage analytics" }))
  expect(await screen.findByText(/No Robin Agent usage/)).toBeTruthy()
  expect(screen.getByLabelText("Analytics coverage")).toBeTruthy()
  expect(screen.getByText("Analytics are updating")).toBeTruthy()
  fireEvent.click(screen.getByText("Details"))
  expect(screen.getByText(/Reporting since/)).toBeTruthy()
  expect(
    screen.getAllByText(/still waiting to be processed/).length
  ).toBeGreaterThan(0)
  expect(screen.getByText("Reviewed PRs")).toBeTruthy()
  expect(screen.queryByText("Bot Activity")).toBeNull()
  expect(
    screen.queryByText("Usage analytics is unavailable on this deployment.")
  ).toBeNull()
  client.clear()
})

it("shows usage metrics but removes stale results when a refresh becomes unavailable", async () => {
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(report(captured))
  vi.mocked(api.usageLeaderboard).mockResolvedValue({
    ...emptyUsage,
    total_members: 1,
    generated_at_ms: Date.parse(captured.as_of),
    rows: [
      {
        rank: 1,
        user: { name: "Example Reader", github_login: "reader", email: null },
        favorite_model: "configured-model",
        invocations: 12,
        prs_opened: 8,
        merged_prs: 4,
        merged_prs_per_thread: 0.25,
        agent_loc: 35,
        feedback_given: 0,
        additions: 50,
        deletions: 15,
        total_tokens: 1234,
        total_cost_usd: 2.5,
        invocations_without_cost: 0,
        invocations_with_partial_cost: 0,
        avg_invocation_seconds: 90,
      },
    ],
    reviewer_stats: { ...emptyUsage.reviewer_stats, human_replies: 7 },
  })
  const client = mountReport()
  expect(await screen.findByText("Example Reader")).toBeTruthy()
  expect(screen.getByText("configured-model")).toBeTruthy()
  expect(screen.getByText("1,234")).toBeTruthy()
  expect(screen.getByText("$2.50")).toBeTruthy()
  expect(screen.getByRole("columnheader", { name: "Threads" })).toBeTruthy()
  expect(screen.getByText("0.25")).toBeTruthy()
  expect(screen.getByTitle("50 additions, 15 deletions").textContent).toBe("35")
  expect(screen.getByText("7 human replies tracked")).toBeTruthy()

  vi.mocked(api.usageLeaderboard).mockRejectedValue(
    new ApiError(503, "unavailable")
  )
  await act(() => client.invalidateQueries({ queryKey: ["usageLeaderboard"] }))
  expect(
    await screen.findByText(
      "Usage analytics is unavailable on this deployment."
    )
  ).toBeTruthy()
  expect(screen.queryByText("Example Reader")).toBeNull()
  expect(screen.queryByText(/Updated /)).toBeNull()
  expect(screen.queryByText("7 human replies tracked")).toBeNull()
  client.clear()
})

it("hides a GitHub login when it duplicates the user name", async () => {
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(report(captured))
  vi.mocked(api.usageLeaderboard).mockResolvedValue({
    ...emptyUsage,
    total_members: 1,
    rows: [
      {
        rank: 1,
        user: { name: "reader", github_login: "reader", email: null },
        favorite_model: "configured-model",
        invocations: 1,
        prs_opened: 0,
        merged_prs: 0,
        agent_loc: 0,
        feedback_given: 0,
        additions: 0,
        deletions: 0,
        total_tokens: 100,
        total_cost_usd: 0,
        invocations_without_cost: 1,
        invocations_with_partial_cost: 0,
        avg_invocation_seconds: 30,
      },
    ],
  })
  const client = mountReport()
  expect(await screen.findAllByText("reader")).toHaveLength(1)
  client.clear()
})

it("shows the GitHub username and marks the current user", async () => {
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(report(captured))
  vi.mocked(api.usageLeaderboard).mockResolvedValue({
    ...emptyUsage,
    total_members: 1,
    current_user_rank: 1,
    rows: [
      {
        ...costRow,
        user: {
          name: "Mason Daugherty",
          github_login: "mdrxy",
          email: "mason@example.com",
        },
      },
    ],
  })
  const client = mountReport()
  const row = (await screen.findByText("Mason Daugherty")).closest("tr")!
  expect(within(row).getByText("mdrxy")).toBeTruthy()
  expect(within(row).getByText("You")).toBeTruthy()
  expect(within(row).queryByText("mason@example.com")).toBeNull()
  client.clear()
})

it("links the user name and avatar to their GitHub profile only when a login exists", async () => {
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(report(captured))
  vi.mocked(api.usageLeaderboard).mockResolvedValue({
    ...emptyUsage,
    total_members: 2,
    rows: [
      { ...costRow, rank: 1 },
      {
        ...costRow,
        rank: 2,
        user: {
          name: "Anonymous Reader",
          github_login: null,
          email: "r@example.com",
        },
      },
    ],
  })
  const client = mountReport()
  const linked = await screen.findByRole("link", { name: "Cost Reader" })
  expect(linked.getAttribute("href")).toBe("https://github.com/reader")
  expect(linked.getAttribute("target")).toBe("_blank")
  expect(linked.getAttribute("rel")).toBe("noreferrer")
  expect(screen.queryByRole("link", { name: "Anonymous Reader" })).toBeNull()
  const avatarLink = linked
    .closest("td")!
    .querySelector('a[aria-hidden="true"]')
  expect(avatarLink?.getAttribute("href")).toBe("https://github.com/reader")
  expect(avatarLink?.getAttribute("target")).toBe("_blank")
  expect(avatarLink?.getAttribute("rel")).toBe("noreferrer")
  expect(
    screen.getByText("Anonymous Reader").closest("td")!.querySelector("a")
  ).toBeNull()
  client.clear()
})

const costRow: UsageLeaderboardRow = {
  rank: 1,
  user: { name: "Cost Reader", github_login: "reader", email: null },
  favorite_model: "example-model",
  invocations: 2,
  prs_opened: 0,
  merged_prs: 0,
  agent_loc: 0,
  feedback_given: 0,
  additions: 0,
  deletions: 0,
  total_tokens: 100,
  total_cost_usd: 0,
  invocations_without_cost: 0,
  invocations_with_partial_cost: 0,
  avg_invocation_seconds: 90,
}

it.each([
  [5, 2, "2.5"],
  [0, 0, "—"],
  [5, undefined, "—"],
])(
  "shows average invocations per thread for %s invocations and %s threads",
  async (invocations, threads, expected) => {
    vi.mocked(api.usageLeaderboard).mockResolvedValue({
      ...emptyUsage,
      total_members: 1,
      rows: [{ ...costRow, invocations, threads }],
    })
    const client = mountReport()
    const header = await screen.findByRole("columnheader", {
      name: "Avg Invocations / Thread",
    })
    const table = header.closest("table")!
    expect(within(table).getAllByRole("row")[1]?.children[4]?.textContent).toBe(
      expected
    )
    fireEvent.click(within(header).getByRole("button"))
    await waitFor(() =>
      expect(api.usageLeaderboard).toHaveBeenLastCalledWith(
        "30d",
        10,
        undefined,
        "avg_invocations_per_thread",
        "desc"
      )
    )
    fireEvent.click(screen.getByRole("button", { name: "threads" }))
    expect(within(table).getAllByRole("row")[1]?.children[4]?.textContent).toBe(
      expected
    )
    client.clear()
  }
)

it.each([
  ["Invocations", "Threads", "invocations", "threads"],
  [
    "Avg Invocation Duration",
    "Avg Thread Duration",
    "avg_invocation_seconds",
    "avg_thread_seconds",
  ],
] as const)(
  "keeps sorting the visible %s metric when switching scopes",
  async (invocationLabel, threadLabel, invocationSort, threadSort) => {
    vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(report(captured))
    vi.mocked(api.usageLeaderboard).mockImplementation(
      async (_period, _limit, cursor) => ({
        ...emptyUsage,
        total_members: 11,
        next_cursor: cursor ? null : "next-page",
        rows: [costRow],
      })
    )
    const client = mountReport()
    fireEvent.click(screen.getByRole("button", { name: "invocations" }))
    fireEvent.click(
      await screen.findByRole("button", { name: invocationLabel })
    )
    await waitFor(() =>
      expect(
        screen.getByRole<HTMLButtonElement>("button", { name: "Next" }).disabled
      ).toBe(false)
    )
    fireEvent.click(await screen.findByRole("button", { name: "Next" }))
    expect(await screen.findByText("Page 2 of 2")).toBeTruthy()

    fireEvent.click(screen.getByRole("button", { name: "threads" }))
    await waitFor(() =>
      expect(api.usageLeaderboard).toHaveBeenLastCalledWith(
        "30d",
        10,
        undefined,
        threadSort,
        "desc"
      )
    )
    expect(await screen.findByText("Page 1 of 2")).toBeTruthy()
    expect(
      (
        await screen.findByRole("columnheader", { name: threadLabel })
      ).getAttribute("aria-sort")
    ).toBe("descending")

    fireEvent.click(screen.getByRole("button", { name: "invocations" }))
    await waitFor(() =>
      expect(api.usageLeaderboard).toHaveBeenLastCalledWith(
        "30d",
        10,
        undefined,
        invocationSort,
        "desc"
      )
    )
    expect(
      (
        await screen.findByRole("columnheader", { name: invocationLabel })
      ).getAttribute("aria-sort")
    ).toBe("descending")
    client.clear()
  }
)

it("keeps sort controls focused while loading and prevents using a stale page cursor", async () => {
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(report(captured))
  const initial: UsageLeaderboardPayload = {
    ...emptyUsage,
    total_members: 11,
    next_cursor: "rank-cursor",
    rows: [costRow],
  }
  let resolveSorted!: (value: UsageLeaderboardPayload) => void
  const sorted = new Promise<UsageLeaderboardPayload>((resolve) => {
    resolveSorted = resolve
  })
  vi.mocked(api.usageLeaderboard)
    .mockResolvedValueOnce(initial)
    .mockReturnValue(sorted)
  const client = mountReport()
  fireEvent.click(screen.getByRole("button", { name: "invocations" }))
  const header = await screen.findByRole("button", {
    name: "Invocations",
  })
  act(() => header.focus())
  fireEvent.click(header)
  await waitFor(() =>
    expect(api.usageLeaderboard).toHaveBeenLastCalledWith(
      "30d",
      10,
      undefined,
      "invocations",
      "desc"
    )
  )
  expect(document.activeElement).toBe(header)
  expect(
    screen.getByRole<HTMLButtonElement>("button", { name: "Next" }).disabled
  ).toBe(true)

  await act(async () =>
    resolveSorted({
      ...initial,
      next_cursor: "invocations-cursor",
      rows: [
        {
          ...costRow,
          rank: 11,
          user: { ...costRow.user, name: "Sorted Reader" },
        },
      ],
    })
  )
  const row = (await screen.findByText("Sorted Reader")).closest("tr")!
  expect(within(row).getAllByRole("cell")[0]?.textContent).toBe("11")
  expect(document.activeElement).toBe(header)
  fireEvent.click(screen.getByRole("button", { name: "Next" }))
  await waitFor(() =>
    expect(api.usageLeaderboard).toHaveBeenLastCalledWith(
      "30d",
      10,
      "invocations-cursor",
      "invocations",
      "desc"
    )
  )
  client.clear()
})

// Counts are most interesting highest-first; names and ranks read best ascending.
it.each([
  ["Invocations", "invocations", "desc", "asc"],
  ["Merged PRs / Thread", "merged_prs_per_thread", "desc", "asc"],
  ["User", "user", "asc", "desc"],
] as const)(
  "sorts %s from its natural direction and toggles on the next click",
  async (label, sortKey, first, second) => {
    vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(report(captured))
    vi.mocked(api.usageLeaderboard).mockResolvedValue({
      ...emptyUsage,
      total_members: 1,
      rows: [costRow],
    })
    const client = mountReport()
    await screen.findByText("Cost Reader")
    if (label === "Invocations") {
      fireEvent.click(screen.getByRole("button", { name: "invocations" }))
    }

    for (const direction of [first, second]) {
      fireEvent.click(screen.getByRole("button", { name: label }))
      await waitFor(() =>
        expect(api.usageLeaderboard).toHaveBeenLastCalledWith(
          "30d",
          10,
          undefined,
          sortKey,
          direction
        )
      )
      expect(
        (await screen.findByRole("columnheader", { name: label })).getAttribute(
          "aria-sort"
        )
      ).toBe(direction === "asc" ? "ascending" : "descending")
    }
    client.clear()
  }
)

it.each([
  {
    name: "confirmed zero",
    cost: 0,
    missing: 0,
    partial: 0,
    amount: "$0.00",
    label: null,
  },
  {
    name: "complete cost",
    cost: 2.5,
    missing: 0,
    partial: 0,
    amount: "$2.50",
    label: null,
  },
  {
    name: "all missing",
    cost: 0,
    missing: 2,
    partial: 0,
    amount: "—",
    label: "Unavailable",
  },
  {
    name: "mixed zero and missing",
    cost: 0,
    missing: 1,
    partial: 0,
    amount: "$0.00",
    label: "Incomplete",
  },
  {
    name: "partial cost",
    cost: 2.5,
    missing: 0,
    partial: 1,
    amount: "$2.50",
    label: "Incomplete",
  },
  {
    name: "unknown zero coverage",
    cost: 0,
    missing: undefined,
    partial: undefined,
    amount: "—",
    label: "Unavailable",
  },
  {
    name: "unknown positive coverage",
    cost: 2.5,
    missing: undefined,
    partial: undefined,
    amount: "$2.50",
    label: "Incomplete",
  },
])(
  "distinguishes $name in the cost column",
  async ({ cost, missing, partial, amount, label }) => {
    vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(report(captured))
    vi.mocked(api.usageLeaderboard).mockResolvedValue({
      ...emptyUsage,
      total_members: 1,
      rows: [
        {
          ...costRow,
          total_cost_usd: cost,
          invocations_without_cost: missing,
          invocations_with_partial_cost: partial,
        },
      ],
    })
    const client = mountReport()
    const row = (await screen.findByText("Cost Reader")).closest("tr")!
    expect(
      within(row.children[6] as HTMLElement).getByText(amount)
    ).toBeTruthy()
    const indicator = within(row).queryByRole("button", {
      name: /Cost (unavailable|incomplete)/,
    })
    expect(indicator?.textContent ?? null).toBe(label)
    client.clear()
  }
)

it("explains incomplete coverage on focus and removes the indicator when costs recover", async () => {
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(report(captured))
  vi.mocked(api.usageLeaderboard).mockResolvedValue({
    ...emptyUsage,
    total_members: 1,
    rows: [
      {
        ...costRow,
        total_cost_usd: 2.5,
        invocations_without_cost: 1,
        invocations_with_partial_cost: 1,
      },
    ],
  })
  const client = mountReport()
  const trigger = await screen.findByRole("button", { name: "Cost incomplete" })
  act(() => trigger.focus())
  const tooltip = await screen.findByText(/Recorded cost so far/)
  expect(tooltip.textContent).toContain(
    "Costs are missing for 1 of 2 invocations (50%)."
  )
  expect(tooltip.textContent).toContain(
    "Costs are partial for 1 of 2 invocations."
  )

  vi.mocked(api.usageLeaderboard).mockResolvedValue({
    ...emptyUsage,
    total_members: 1,
    rows: [{ ...costRow, total_cost_usd: 3.75 }],
  })
  await act(() => client.invalidateQueries({ queryKey: ["usageLeaderboard"] }))
  expect(await screen.findByText("$3.75")).toBeTruthy()
  expect(screen.queryByRole("button", { name: "Cost incomplete" })).toBeNull()
  client.clear()
})

function stubClipboard(
  writeText: (text: string) => Promise<void> = () => Promise.resolve()
) {
  const stub = vi.fn().mockImplementation(writeText)
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText: stub },
  })
  return stub
}

it("copies an allowlisted diagnostics snapshot to the clipboard", async () => {
  const cohort = {
    model_id: "example-model",
    model_attribution_quality: "configured",
    merged: 0,
    closed_without_merge: 1,
    mature_pending: 0,
    waiting: 0,
    cohort_size: 1,
    decided_denominator: 1,
    decided_merge_rate: 0,
    mature_denominator: 1,
    mature_cohort_merge_share: 0,
    avg_merge_seconds: null,
    efforts: [],
  } as PRMergeRateCohort
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(
    report({ ...captured, status: "ready", cohorts: [cohort] })
  )
  const writeText = stubClipboard()
  const client = mountReport()
  fireEvent.click(await screen.findByText("Details"))
  const copy = screen.getByRole("button", { name: "Copy diagnostics" })
  fireEvent.click(copy)
  await waitFor(() =>
    expect(toast.success).toHaveBeenCalledWith(
      "Diagnostics copied to clipboard."
    )
  )

  expect(writeText).toHaveBeenCalledTimes(1)
  const text = writeText.mock.calls[0]?.[0] as string
  const copied = JSON.parse(text)
  expect(copied.report).toBe("open-swe-analytics-diagnostics")
  expect(copied.period).toBe("30d")
  expect(copied.pr_report.fetched_at).toBe(FETCHED_AT)
  expect(copied.pr_report.server_as_of).toBe(captured.as_of)
  expect(copied.event_processing.status).toBe("pending")
  expect(copied.event_processing.reporting_since).toBe(
    captured.reporting_cutover_at
  )
  expect(copied.metrics.avg_delivery_seconds).toEqual({
    state: "unsupported_by_backend",
  })
  // Nothing beyond the allowlisted display state leaves the page.
  expect(text).not.toContain("unavailable_thread_ids")
  expect(text).not.toContain("login")
  expect(text).not.toContain("thread")
  client.clear()
})

it.each([
  [60, 7200],
  [7200, 60],
  [null, 0],
  [null, null],
])(
  "copies retained-report availability without a report average (%s, %s)",
  async (first, second) => {
    const cohort = {
      model_id: "example-model",
      model_attribution_quality: "configured",
      merged: 1,
      closed_without_merge: 0,
      mature_pending: 0,
      waiting: 0,
      cohort_size: 1,
      decided_denominator: 1,
      decided_merge_rate: 1,
      mature_denominator: 1,
      mature_cohort_merge_share: 1,
      avg_merge_seconds: 3600,
      avg_delivery_seconds: 7200,
      efforts: [],
    } as PRMergeRateCohort
    const query = vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(
      report({
        ...captured,
        status: "ready",
        cohorts: [
          { ...cohort, avg_delivery_seconds: first },
          { ...cohort, model_id: "other-model", avg_delivery_seconds: second },
        ],
      })
    )
    const writeText = stubClipboard()
    const client = mountReport()
    fireEvent.click(await screen.findByText("Details"))

    // The refresh fails, but the report and its metrics stay on screen.
    query.mockRejectedValue(new ApiError(503, "unavailable"))
    fireEvent.click(screen.getByRole("button", { name: "Refresh now" }))
    expect(
      await screen.findByText(/Last PR report refresh failed/)
    ).toBeTruthy()

    fireEvent.click(screen.getByRole("button", { name: "Copy diagnostics" }))
    await waitFor(() =>
      expect(toast.success).toHaveBeenCalledWith(
        "Diagnostics copied to clipboard."
      )
    )
    const copied = JSON.parse(writeText.mock.calls[0]?.[0] as string)
    expect(copied.pr_report.last_refresh_failed).toBe(true)
    expect(copied.metrics.avg_delivery_seconds).toEqual({
      state: first == null && second == null ? "no_valid_samples" : "numeric",
    })
    client.clear()
  }
)

it("copies diagnostics from the keyboard and reports a denied clipboard", async () => {
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(report(captured))
  const writeText = stubClipboard(() =>
    Promise.reject(new DOMException("denied", "NotAllowedError"))
  )
  const client = mountReport()
  fireEvent.click(await screen.findByText("Details"))
  const copy = screen.getByRole("button", { name: "Copy diagnostics" })
  act(() => copy.focus())
  expect(document.activeElement).toBe(copy)
  fireEvent.keyDown(copy, { key: "Enter" })
  fireEvent.click(copy)
  await waitFor(() =>
    expect(toast.error).toHaveBeenCalledWith(
      "Clipboard unavailable. Check the browser's clipboard permission."
    )
  )
  expect(writeText).toHaveBeenCalled()
  client.clear()
})

it("renders agent LOC and resets pagination when sorting LOC in either direction", async () => {
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(report(captured))
  vi.mocked(api.usageLeaderboard).mockImplementation(
    async (_period, _limit, cursor) => ({
      ...emptyUsage,
      total_members: 11,
      next_cursor: cursor ? null : "next-page",
      rows: [{ ...costRow, agent_loc: 1234 }],
    })
  )
  const client = mountReport()
  const header = await screen.findByRole("columnheader", {
    name: "Agent LOC",
  })
  const table = header.closest("table")!
  expect(within(table).getByText("1,234")).toBeTruthy()
  fireEvent.click(screen.getByRole("button", { name: "Next" }))
  expect(await screen.findByText("Page 2 of 2")).toBeTruthy()
  fireEvent.click(within(header).getByRole("button"))
  await waitFor(() =>
    expect(api.usageLeaderboard).toHaveBeenLastCalledWith(
      "30d",
      10,
      undefined,
      "agent_loc",
      "desc"
    )
  )
  expect(await screen.findByText("Page 1 of 2")).toBeTruthy()
  expect(header.getAttribute("aria-sort")).toBe("descending")
  fireEvent.click(within(header).getByRole("button"))
  await waitFor(() =>
    expect(api.usageLeaderboard).toHaveBeenLastCalledWith(
      "30d",
      10,
      undefined,
      "agent_loc",
      "asc"
    )
  )
  expect(header.getAttribute("aria-sort")).toBe("ascending")
  fireEvent.click(screen.getByRole("button", { name: "threads" }))
  expect(within(table).getByText("1,234")).toBeTruthy()
  expect(header.getAttribute("aria-sort")).toBe("ascending")
  client.clear()
})

it("sorts model rows by mean distance and observed merge rate", async () => {
  const makeCohort = (
    model: string,
    merged: number,
    distance: number | null
  ): PRMergeRateCohort => ({
    model_id: model,
    model_attribution_quality: "configured",
    merged,
    closed_without_merge: 0,
    mature_pending: 0,
    waiting: 5,
    cohort_size: merged + 5,
    decided_denominator: merged,
    decided_merge_rate: merged ? 1 : null,
    mature_denominator: merged,
    mature_cohort_merge_share: merged ? 1 : null,
    avg_merge_seconds: null,
    efforts: [],
    mean_distance_basis_points: distance,
  })
  vi.spyOn(api, "prMergeRateByModel").mockResolvedValue(
    report({
      ...captured,
      status: "ready",
      cohorts: [
        makeCohort("a-small-model", 3, 5000),
        makeCohort("z-large-model", 30, 1000),
        makeCohort("no-eligible-model", 0, null),
      ],
    })
  )
  const client = mountReport()
  const table = (await screen.findByText("a-small-model")).closest("table")!
  const models = () => modelRows(table).map((row) => row.cells[0]!.textContent)
  const values = (label: string) =>
    modelRows(table).map((row) => metricCell(row, label).textContent)
  fireEvent.click(within(table).getByRole("button", { name: "Mean distance" }))
  expect(models()).toEqual([
    "a-small-modelUnknown / legacy · configured attribution",
    "z-large-modelUnknown / legacy · configured attribution",
    "no-eligible-modelUnknown / legacy · configured attribution",
  ])
  fireEvent.click(within(table).getByRole("button", { name: "Mean distance" }))
  expect(models()[0]).toContain("z-large-model")
  expect(models()[2]).toContain("no-eligible-model")
  fireEvent.click(
    within(table).getByRole("button", { name: "Mature merge rate" })
  )
  expect(values("Mature merge rate")).toEqual([
    "100%3/3 eligibleSmall sample",
    "100%30/30 eligible",
    "—",
  ])
  client.clear()
})
