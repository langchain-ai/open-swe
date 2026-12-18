import { Button } from "@langchain/macaw-components/Button"
import { Card } from "@langchain/macaw-components/Card"
import { GroupedTabs } from "@langchain/macaw-components/GroupedTabs"
import { Link } from "@langchain/macaw-components/Link"
import { StatusBadge } from "@langchain/macaw-components/StatusBadge"
import {
  TabGroup,
  TabLabel,
  TabList,
  TabPanel,
  TabPanels,
} from "@langchain/macaw-components/Tabs"
import { cn } from "@langchain/macaw-components/utils/cn"
import { useHostContext, usePluginHost } from "@openswe/plugin-sdk/react"
import { ArrowSquareOutIcon } from "@phosphor-icons/react/dist/ssr/ArrowSquareOut"
import { MoonIcon } from "@phosphor-icons/react/dist/ssr/Moon"
import { SunIcon } from "@phosphor-icons/react/dist/ssr/Sun"
import { useId, useState } from "react"

import { clip } from "../lib/ask"
import { Assessment } from "../lib/assessment"
import {
  CaptureAttempt,
  StoredCapture,
  type FrontendReviewRun,
  type FrontendRunStatus,
  type FrontendScenario,
  type ScenarioShots,
  type ShotTheme,
} from "../lib/capture"
import { pairedScenarios, surfaceCoverage } from "../lib/coverage"
import { scenarioLinks } from "../lib/links"
import { useNearViewport } from "../lib/media"
import { repositoryOf, type PullRequestRef } from "../lib/pullRequest"
import { usePixelChange, type RunMedia } from "../lib/queries"
import type { FindingsView } from "../lib/route"
import { useUsage } from "../lib/usage"
import { AgentFindings } from "./AgentFindings"
import { AskAboutChange } from "./AskAboutChange"
import { EvidenceViewer } from "./EvidenceViewer"

const STATUS_LABELS: Record<FrontendRunStatus, string> = {
  pending: "Queued",
  running: "Capturing",
  complete: "Complete",
  blocked: "Blocked",
  failed: "Failed",
}

export function ReportView({
  pr,
  run,
  comparisonScenarios: scenarios,
  currentHeadSha,
  findings,
  onViewChange,
  onAsk,
}: {
  pr: PullRequestRef
  run: FrontendReviewRun
  comparisonScenarios: FrontendScenario[]
  currentHeadSha?: string | null
  findings?: FindingsView
  onViewChange: (findings?: FindingsView) => void
  onAsk: (scenario: FrontendScenario, shots: ScenarioShots) => void
}) {
  const report = run.report
  const comparisonId = useId()
  const hasScreenshots = (scenario: FrontendScenario) =>
    Boolean(
      scenario.before_url ||
      scenario.after_url ||
      StoredCapture.hasDark(scenario)
    )
  const comparisons = scenarios
    .filter(hasScreenshots)
    .map((scenario, index) => ({
      scenario,
      id: `${comparisonId}-${scenario.id}`,
      label: `${index + 1}. ${scenario.title}`,
    }))
  const withoutScreenshots = scenarios.filter(
    (scenario) => !hasScreenshots(scenario)
  )
  const hasSavedScreenshots = report?.scenarios.some(hasScreenshots)
  const media = { repository: repositoryOf(pr), pull: pr.number, run: run.id }
  const designSystem =
    report?.ai_review_status === "complete" ? report.design_system : null
  const verdict = designSystem ? Assessment.designSystem(designSystem) : null
  const counts = [
    { severity: "error", count: verdict?.errors ?? 0 },
    { severity: "warning", count: verdict?.warnings ?? 0 },
  ] as const
  return (
    <div className="flex min-w-0 flex-col gap-space-4">
      {currentHeadSha && currentHeadSha !== run.head_sha && (
        <p role="status" className="text-sm text-warning-secondary">
          This run is for {run.head_sha.slice(0, 7) || "an earlier commit"}. The
          latest commit is {currentHeadSha.slice(0, 7)}.
        </p>
      )}
      <TabGroup
        selectedIndex={findings === undefined ? 0 : 1}
        onChange={(index) => onViewChange(index === 0 ? undefined : "all")}
      >
        <div className="flex flex-wrap items-center justify-between gap-x-space-4 gap-y-space-2 border-b border-default">
          <TabList className="border-b-0">
            <TabLabel label="Before / After" data-track-value="comparisons" />
            <TabLabel label="Agent Findings" data-track-value="findings" />
          </TabList>
          {verdict && (verdict.errors > 0 || verdict.warnings > 0) && (
            <div
              className="flex flex-wrap items-center gap-space-1"
              role="group"
              aria-label="Filter agent findings"
            >
              {counts.map(
                ({ severity, count }) =>
                  count > 0 && (
                    <Button
                      key={severity}
                      size="sm"
                      color="secondary"
                      variant={findings === severity ? "outlined" : "plain"}
                      aria-label={`Show ${Assessment.findingCount(severity, count)}`}
                      aria-pressed={findings === severity}
                      onClick={() =>
                        onViewChange(findings === severity ? "all" : severity)
                      }
                    >
                      <StatusBadge size="sm" variant={severity}>
                        {Assessment.findingCount(severity, count)}
                      </StatusBadge>
                    </Button>
                  )
              )}
            </div>
          )}
        </div>
        <TabPanels className="min-w-0 pt-space-4">
          <TabPanel className="flex flex-col gap-space-4">
            {comparisons.length > 0 ? (
              <nav aria-label="Jump to comparison">
                <ul className="flex flex-wrap gap-x-space-4 gap-y-space-1">
                  {comparisons.map(({ id, label }) => (
                    <li key={id} className="min-w-0 max-w-full wrap-anywhere">
                      <Link
                        href={`#${id}`}
                        variant="xs"
                        className="min-h-6"
                        onClick={(event) => {
                          const card =
                            event.currentTarget.ownerDocument.getElementById(id)
                          if (!card) return
                          event.preventDefault()
                          card.focus({ preventScroll: true })
                          card.scrollIntoView({ block: "start" })
                        }}
                      >
                        {label}
                      </Link>
                    </li>
                  ))}
                </ul>
              </nav>
            ) : (
              run.status === "complete" && (
                <p role="status" className="text-sm text-secondary">
                  {hasSavedScreenshots
                    ? "No visible changes in the saved comparisons."
                    : "No screenshots were saved for this run."}
                </p>
              )
            )}
            {comparisons.map(({ scenario, id, label }) => (
              <ScenarioCard
                key={scenario.id}
                pr={pr}
                run={run}
                scenario={scenario}
                id={id}
                label={label}
                media={media}
                currentHeadSha={currentHeadSha}
                onAsk={onAsk}
              />
            ))}
            <CaptureNotice run={run} secondary={comparisons.length > 0} />
            <CaptureDetails run={run} withoutScreenshots={withoutScreenshots} />
          </TabPanel>
          <TabPanel>
            <AgentFindings
              media={media}
              report={report}
              review={designSystem}
              filter={findings ?? "all"}
            />
          </TabPanel>
        </TabPanels>
      </TabGroup>
    </div>
  )
}

function CaptureNotice({
  run,
  secondary,
}: {
  run: FrontendReviewRun
  secondary: boolean
}) {
  if (run.status === "complete" && !run.error) return null
  const label =
    run.status === "blocked"
      ? new CaptureAttempt({
          ...run,
          status: "blocked",
          reason: run.error ?? "",
        }).label
      : run.status === "pending"
        ? "Capture queued"
        : run.status === "running"
          ? "Capturing screenshots…"
          : run.status === "failed"
            ? "Capture failed"
            : "Capture notice"

  if (secondary) {
    return run.error ? (
      <details className="max-w-prose wrap-anywhere text-xs text-secondary">
        <summary className="w-fit cursor-pointer">{label}</summary>
        <p className="mt-space-1">{run.error}</p>
      </details>
    ) : (
      <p role="status" className="text-xs text-secondary">
        {label}
      </p>
    )
  }
  return (
    <Card role="status" className="flex flex-col gap-space-1 p-space-4 text-sm">
      <h3 className="font-medium">{label}</h3>
      {run.error && (
        <p className="max-w-prose wrap-anywhere text-secondary">{run.error}</p>
      )}
    </Card>
  )
}

function CaptureDetails({
  run,
  withoutScreenshots,
}: {
  run: FrontendReviewRun
  withoutScreenshots: FrontendScenario[]
}) {
  const report = run.report
  const scenarios = report?.scenarios ?? []
  const paired = pairedScenarios(scenarios)
  const interactions = scenarios.filter((item) => item.interaction).length
  const pairedInteractions = paired.filter((item) => item.interaction).length
  const { covered, mapped, missed } = surfaceCoverage(report, paired)
  return (
    <details className="text-xs text-secondary">
      <summary className="w-fit cursor-pointer">
        Capture Details
        {mapped > 0 && ` · Covered ${covered} of ${mapped}`}
        {(missed.length > 0 || withoutScreenshots.length > 0) &&
          " · Coverage Gaps"}
      </summary>
      <div className="mt-space-3 flex max-w-prose flex-col gap-space-2 wrap-anywhere">
        <p>Status: {STATUS_LABELS[run.status]}</p>
        <p>
          Build:{" "}
          {report?.build_verification === "verified"
            ? "Verified"
            : "Unverified"}
        </p>
        <p>Changed routes captured: {paired.length - pairedInteractions}</p>
        <p>
          Interactions: {pairedInteractions}/{interactions} states paired
        </p>
        <p>
          Base {run.base_sha.slice(0, 12)}: {run.base_url}
        </p>
        <p>
          PR {run.head_sha.slice(0, 12)}: {run.head_url}
        </p>
        <p>
          Recordings:{" "}
          {report?.video_status === "recorded" ? "Available" : "None saved"}
        </p>
        {missed.length > 0 && (
          <div>
            <h3 className="font-medium text-primary">Unavailable Surfaces</h3>
            <ul className="mt-space-1 list-inside list-disc">
              {missed.map((surface, index) => (
                <li key={index}>
                  {surface.title}
                  {surface.path && ` (${surface.path})`}
                  {surface.reason && `: ${surface.reason}`}
                </li>
              ))}
            </ul>
          </div>
        )}
        {withoutScreenshots.map((scenario) => (
          <div key={scenario.id} className="border-t border-default pt-space-2">
            <h3 className="font-medium text-primary">{scenario.title}</h3>
            <p className="font-mono">{scenario.path}</p>
            <p>
              {scenario.error ?? "No screenshots were saved for this state."}
            </p>
            <ScenarioNotes scenario={scenario} className="mt-space-1" />
          </div>
        ))}
      </div>
    </details>
  )
}

/**
 * One scenario: its links, pixel change and screenshots, in light or, when it
 * was also shot in dark mode, dark. The theme starts on the dashboard's and
 * switching it changes only this card.
 */
function ScenarioCard({
  pr,
  run,
  scenario,
  id,
  label,
  media,
  currentHeadSha,
  onAsk,
}: {
  pr: PullRequestRef
  run: FrontendReviewRun
  scenario: FrontendScenario
  id: string
  label: string
  media: RunMedia
  currentHeadSha: string | null | undefined
  onAsk: (scenario: FrontendScenario, shots: ScenarioShots) => void
}) {
  const host = usePluginHost()
  const { theme: dashboard } = useHostContext()
  const [chosen, setChosen] = useState<ShotTheme | null>(null)
  const record = useUsage()
  const hasLight = Boolean(scenario.before_url || scenario.after_url)
  const canSwitchTheme = hasLight && StoredCapture.hasDark(scenario)
  const shots = StoredCapture.shots(
    scenario,
    chosen ?? (hasLight ? dashboard : "dark")
  )
  return (
    <section
      id={id}
      aria-labelledby={`${id}-title`}
      tabIndex={-1}
      className="scroll-mt-space-4 min-w-0 overflow-hidden rounded-lg border border-default bg-surface-level-2 focus:outline-2 focus:outline-offset-2 focus:outline-focus"
    >
      <div className="flex flex-wrap items-center justify-between gap-space-3 px-space-4 py-space-3">
        <div className="min-w-0">
          <h3
            id={`${id}-title`}
            className="wrap-anywhere text-sm font-semibold"
          >
            {label}
          </h3>
          <div className="mt-space-1 flex flex-wrap items-center gap-x-space-3 gap-y-space-1 text-xs text-secondary">
            <ChangedShare media={media} shots={shots} />
            {scenarioLinks(run, scenario.path).map(
              ({ label: linkLabel, href }) => (
                <Link
                  key={linkLabel}
                  href={href}
                  variant="xs"
                  rightDecorator={ArrowSquareOutIcon}
                  title={href}
                  onClick={(event) => {
                    event.preventDefault()
                    void host.nav.openExternal(href)
                  }}
                >
                  {linkLabel}
                </Link>
              )
            )}
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-space-2">
          {canSwitchTheme && (
            <GroupedTabs
              size="sm"
              value={shots.theme}
              onChange={(next) => {
                record(next === "dark" ? "theme_dark" : "theme_light")
                setChosen(next)
              }}
              options={[
                { value: "light", display: "Light", icon: SunIcon },
                { value: "dark", display: "Dark", icon: MoonIcon },
              ]}
            />
          )}
          <AskAboutChange
            pr={pr}
            run={run}
            scenario={scenario}
            shots={shots}
            currentHeadSha={currentHeadSha}
            onAsk={() => onAsk(scenario, shots)}
          />
        </div>
      </div>
      <EvidenceViewer media={media} scenario={scenario} shots={shots} />
      <ScenarioNotes
        scenario={scenario}
        className="border-t border-default px-space-4 py-space-2"
      />
    </section>
  )
}

function ScenarioNotes({
  scenario,
  className,
}: {
  scenario: FrontendScenario
  className?: string
}) {
  const notes = [
    ...new Set(
      [
        scenario.before_error && "Base: " + scenario.before_error,
        scenario.after_error && "PR: " + scenario.after_error,
        ...scenario.layout_warnings,
      ].flatMap((note) => (note?.trim() ? [note.trim()] : []))
    ),
  ]
  if (!notes.length && scenario.actions.length === 0) return null
  const brief = notes
    .slice(0, 2)
    .map((note) => clip(note.replace(/\s+/g, " "), 140))
  const hasMore =
    notes.length > brief.length ||
    brief.some((note, index) => note !== notes[index])
  return (
    <div
      className={cn(
        "flex flex-wrap gap-x-space-4 gap-y-space-1 text-xs text-secondary",
        className
      )}
    >
      {notes.length > 0 && (
        <details className="min-w-0 open:basis-full">
          <summary className="w-fit cursor-pointer">Capture Notes</summary>
          <div className="mt-space-2 space-y-space-2 rounded-md bg-surface-level-1 px-space-3 py-space-2 text-sm wrap-anywhere">
            <ul className="list-disc space-y-space-1 pl-space-4">
              {brief.map((note, index) => (
                <li key={index}>{note}</li>
              ))}
            </ul>
            {hasMore && (
              <details>
                <summary className="w-fit cursor-pointer text-xs">
                  Full capture notes ({notes.length})
                </summary>
                <ul className="mt-space-2 list-disc space-y-space-2 pl-space-4">
                  {notes.map((note) => (
                    <li key={note}>{note}</li>
                  ))}
                </ul>
              </details>
            )}
          </div>
        </details>
      )}
      {scenario.actions.length > 0 && (
        <details className="min-w-0 open:basis-full">
          <summary className="w-fit cursor-pointer">Replay Steps</summary>
          <ol className="mt-space-2 max-w-prose list-inside list-decimal wrap-anywhere">
            {scenario.actions.map((action, actionIndex) => (
              <li key={actionIndex}>{action}</li>
            ))}
          </ol>
        </details>
      )}
    </div>
  )
}

/**
 * The share of a pair's pixels that differ, measured once its card comes near
 * the screen, as its screenshots load.
 */
function ChangedShare({
  media,
  shots,
}: {
  media: RunMedia
  shots: ScenarioShots
}) {
  const [ref, near] = useNearViewport<HTMLSpanElement>()
  const change = usePixelChange(media, shots, near)
  return (
    <span ref={ref}>
      {change.data ? (
        <span title="Pixels that differ between the two screenshots. Change extent is not issue severity.">
          {(change.data.ratio * 100).toFixed(2)}% changed
        </span>
      ) : change.data === null ? (
        <span title="The screenshots differ in size, or are too large to compare here.">
          Not compared
        </span>
      ) : null}
    </span>
  )
}
