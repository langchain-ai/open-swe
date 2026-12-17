import {
  StoredCapture,
  type FrontendReport,
  type FrontendReviewRun,
  type FrontendScenario,
} from "./capture"

/**
 * Paired states: both sides captured. Whether a pair compares shows only on its
 * pull request's page, once its screenshots load.
 */
export function pairedScenarios(
  scenarios: readonly FrontendScenario[]
): FrontendScenario[] {
  return scenarios.filter(
    (scenario) =>
      scenario.status === "complete" &&
      (Boolean(scenario.before_url && scenario.after_url) ||
        StoredCapture.hasDark(scenario))
  )
}

export interface RunOverview {
  total: number
  paired: number
  interactions: number
  /** The first paired state, for the card's thumbnail. */
  cover: FrontendScenario | undefined
}

export function surfaceCoverage(
  report: Pick<FrontendReport, "surfaces" | "missed"> | null,
  paired: readonly FrontendScenario[]
) {
  const missed = [...(report?.missed ?? [])]
  const mapped = new Set(report?.surfaces)
  for (const { title } of missed) mapped.add(title)

  const unpaired = new Set(mapped)
  for (const { title } of paired) {
    unpaired.delete(
      mapped.has(title)
        ? title
        : title.replace(/ \(stubbed empty response\)$/, "")
    )
  }
  const covered = mapped.size - unpaired.size
  for (const { title } of missed) unpaired.delete(title)
  for (const title of unpaired) {
    missed.push({
      title,
      path: null,
      reason: "No screenshot pair or reason was saved.",
    })
  }
  return { covered, mapped: mapped.size, missed }
}

export function runOverview(run: FrontendReviewRun): RunOverview {
  const scenarios = run.report?.scenarios ?? []
  const paired = pairedScenarios(scenarios)
  return {
    total: scenarios.length,
    paired: paired.length,
    interactions: paired.filter((scenario) => scenario.interaction).length,
    cover: paired[0],
  }
}
