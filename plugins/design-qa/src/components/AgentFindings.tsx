import { Button } from "@langchain/macaw-components/Button"
import { Card } from "@langchain/macaw-components/Card"
import { StatusBadge } from "@langchain/macaw-components/StatusBadge"
import { usePluginHost } from "@openswe/plugin-sdk/react"

import {
  StoredCapture,
  type DesignSystemFinding,
  type DesignSystemReview,
  type FrontendReport,
  type FrontendScenario,
} from "../lib/capture"
import type { RunMedia } from "../lib/queries"
import type { FindingsView } from "../lib/route"
import { EvidenceViewer } from "./EvidenceViewer"

export function AgentFindings({
  media,
  report,
  review,
  filter,
}: {
  media: RunMedia
  report: FrontendReport | null
  review: DesignSystemReview | null
  filter: FindingsView
}) {
  const host = usePluginHost()
  const thread = report?.assessment_thread_id
  const scenarios = report?.scenarios ?? []
  const findings = (review?.findings ?? [])
    .filter(({ severity }) => filter === "all" || filter === severity)
    .sort(
      (a, b) => Number(b.severity === "error") - Number(a.severity === "error")
    )
  const savedHints =
    filter === "all"
      ? scenarios.filter(({ annotations }) => annotations.length > 0)
      : []
  return (
    <div className="flex min-w-0 flex-col gap-space-4">
      {findings.length > 0 ? (
        findings.map((finding, index) => (
          <FindingCard
            key={`${filter}-${index}`}
            finding={finding}
            scenario={scenarios.find(({ id }) => id === finding.scenario)}
            media={media}
          />
        ))
      ) : (
        <div
          role="status"
          className="flex flex-col gap-space-2 wrap-anywhere text-sm text-secondary"
        >
          <p>
            {report?.ai_review_status === "running"
              ? "Robin is reviewing this capture."
              : report?.ai_review_status === "failed"
                ? "Agent review could not finish."
                : review
                  ? filter === "error"
                    ? "No design system violations were found."
                    : filter === "warning"
                      ? "No design system warnings were found."
                      : "No design system findings were reported."
                  : "No design system review was saved for this run."}
          </p>
          {report?.assessment_error && (
            <details className="max-w-prose text-xs">
              <summary className="w-fit cursor-pointer">
                Agent Review Details
              </summary>
              <p className="mt-space-1">{report.assessment_error}</p>
            </details>
          )}
        </div>
      )}
      {savedHints.length > 0 && (
        <details className="text-sm text-secondary">
          <summary className="w-fit cursor-pointer">
            Saved Screenshot Hints
          </summary>
          <div className="mt-space-3 flex flex-col gap-space-3">
            {savedHints.map((scenario) => {
              const shots = StoredCapture.shots(
                scenario,
                scenario.before_url && scenario.after_url ? "light" : "dark"
              )
              return (
                <Card key={scenario.id} className="min-w-0 overflow-hidden p-0">
                  <h3 className="px-space-4 py-space-2 font-medium text-primary">
                    {scenario.title}
                  </h3>
                  {shots.before && shots.after ? (
                    <EvidenceViewer
                      media={media}
                      scenario={scenario}
                      shots={shots}
                    />
                  ) : (
                    <div className="flex flex-col gap-space-2 border-t border-default p-space-4 wrap-anywhere">
                      <p>
                        No paired screenshots are available for these hints.
                      </p>
                      <ul className="list-inside list-disc">
                        {scenario.annotations.map((note, index) => (
                          <li key={index}>
                            <span className="font-medium text-primary">
                              {note.title}
                            </span>
                            {note.body && `: ${note.body}`}
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                </Card>
              )
            })}
          </div>
        </details>
      )}
      {thread && (
        <Button
          size="sm"
          color="secondary"
          variant="plain"
          className="w-fit"
          onClick={() => void host.nav.openThread(thread)}
        >
          Open agent review conversation
        </Button>
      )}
    </div>
  )
}

function FindingCard({
  finding,
  scenario,
  media,
}: {
  finding: DesignSystemFinding
  scenario?: FrontendScenario
  media: RunMedia
}) {
  const { rule, body, recommendation, region, severity, location, title } =
    finding
  const comparison = scenario ? { ...scenario, annotations: [] } : null
  const shots = comparison
    ? StoredCapture.shots(
        comparison,
        comparison.before_url && comparison.after_url ? "light" : "dark"
      )
    : null
  const inViewport =
    region &&
    comparison &&
    (comparison.width === null ||
      region.x + region.width <= comparison.width) &&
    (comparison.height === null ||
      region.y + region.height <= comparison.height)
  const annotation =
    region && inViewport && shots?.before && shots.after
      ? { ...region, severity, title: "Affected area", body: "" }
      : undefined
  return (
    <Card className="min-w-0 overflow-hidden p-0">
      <div className="flex flex-wrap items-center gap-space-2 wrap-anywhere px-space-4 py-space-3">
        <StatusBadge variant={severity}>
          {severity === "error" ? "Violation" : "Warning"}
        </StatusBadge>
        <h3 className="text-sm font-semibold text-primary">{title}</h3>
      </div>
      {comparison && shots && (shots.before || shots.after) && (
        <div className="mb-space-3 border-y border-default">
          <EvidenceViewer
            media={media}
            scenario={comparison}
            shots={shots}
            annotation={annotation}
          />
        </div>
      )}
      <div className="flex max-w-prose flex-col gap-space-2 wrap-anywhere px-space-4 pb-space-3">
        {!shots?.before && !shots?.after && (
          <p className="text-xs text-secondary">
            {comparison
              ? "No screenshots were saved for the linked state."
              : finding.scenario
                ? "The linked comparison is not available in this run."
                : "No comparison was linked to this finding."}
          </p>
        )}
        {body && <p className="text-sm text-primary">{body}</p>}
        {recommendation && (
          <p className="text-sm text-secondary">
            <span className="font-medium text-primary">Recommended Fix:</span>{" "}
            {recommendation}
          </p>
        )}
        {(rule || location || comparison) && (
          <details className="text-xs text-secondary">
            <summary className="w-fit cursor-pointer">Finding Details</summary>
            <dl className="mt-space-2 flex flex-col gap-space-1">
              {rule && (
                <div>
                  <dt className="inline font-medium text-primary">Rule:</dt>{" "}
                  <dd className="inline">{rule}</dd>
                </div>
              )}
              {location && (
                <div>
                  <dt className="inline font-medium text-primary">
                    Code Location:
                  </dt>{" "}
                  <dd className="inline font-mono">{location}</dd>
                </div>
              )}
              {comparison && (
                <div>
                  <dt className="inline font-medium text-primary">
                    Linked State:
                  </dt>{" "}
                  <dd className="inline">
                    {comparison.title} · {comparison.path}
                  </dd>
                </div>
              )}
            </dl>
          </details>
        )}
      </div>
    </Card>
  )
}
