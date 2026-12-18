import { Button } from "@langchain/macaw-components/Button"
import { IconButton } from "@langchain/macaw-components/IconButton"
import { ArrowClockwiseIcon } from "@phosphor-icons/react/dist/ssr/ArrowClockwise"
import type { ReviewOutcome } from "@openswe/plugin-sdk"
import { usePluginHost } from "@openswe/plugin-sdk/react"
import { useMutation, useQueryClient } from "@tanstack/react-query"
import { useEffect, useState, type ReactNode } from "react"

import { repositoryOf, type PullRequestRef } from "../lib/pullRequest"
import { Usage } from "../lib/usage"
import { CaptureAttempt, type FrontendReviewRun } from "../lib/capture"
import { errorMessage, keys, type PullRequestRuns } from "../lib/queries"

export function useCaptureAttempt(
  outcome: ReviewOutcome | null,
  run?: FrontendReviewRun | null
) {
  const [, setNow] = useState(0)
  const attempt = new CaptureAttempt(outcome)
  const waiting =
    attempt.previewPending ||
    (outcome?.status === "queued" && !attempt.stalled) ||
    attempt.waitingForPreview(run)
  useEffect(() => {
    if (!waiting) return
    const timer = setInterval(() => setNow(Date.now()), 60_000)
    return () => clearInterval(timer)
  }, [waiting])
  return attempt
}

/**
 * Capture is requested through the host, which checks app and repository
 * access. The latest attempt's outcome shows only when it didn't capture, and
 * not at all without `showOutcome`.
 */
export function CaptureAction({
  pr,
  attempt,
  hasCapture,
  run,
  disabled = false,
  currentHeadSha,
  showOutcome = true,
  children,
}: {
  pr: PullRequestRef
  attempt: CaptureAttempt
  hasCapture: boolean
  run?: FrontendReviewRun | null
  disabled?: boolean
  currentHeadSha?: string
  showOutcome?: boolean
  children?: ReactNode
}) {
  const host = usePluginHost()
  const client = useQueryClient()
  const { outcome } = attempt
  const repository = repositoryOf(pr)
  const update = (next: ReviewOutcome) => {
    client.setQueryData<PullRequestRuns>(
      keys.runs(pr),
      (value) => value && { ...value, outcome: next }
    )
    client.setQueryData<ReviewOutcome[]>(
      keys.inboxOutcome(repository, pr.number),
      (previous = []) => [
        ...previous.filter(
          (one) => one.id !== "requesting" && one.id !== next.id
        ),
        next,
      ]
    )
  }
  const capture = useMutation({
    mutationFn: () => host.github(repository).requestReview(pr.number),
    onMutate: async () => {
      await Promise.all([
        client.cancelQueries({ queryKey: keys.runs(pr) }),
        client.cancelQueries({
          queryKey: keys.inboxOutcome(repository, pr.number),
        }),
      ])
      const previous = client.getQueryData<PullRequestRuns>(keys.runs(pr))
      const previousOutcome = client.getQueryData<ReviewOutcome[]>(
        keys.inboxOutcome(repository, pr.number)
      )
      update({
        id: "requesting",
        head_sha: currentHeadSha ?? "",
        status: "queued",
        reason: "Requesting capture…",
        created_at: new Date().toISOString(),
      })
      return { previous, previousOutcome }
    },
    onSuccess: (result) => update(result),
    onError: (error, _variables, context) => {
      if (context?.previous)
        client.setQueryData(keys.runs(pr), context.previous)
      if (context)
        client.setQueryData(
          keys.inboxOutcome(repository, pr.number),
          context.previousOutcome ?? []
        )
      void host.ui.toast({
        title: "Could not request capture",
        description: errorMessage(error),
        intent: "error",
      })
    },
  })
  const earlierCommit = Boolean(
    currentHeadSha && outcome?.head_sha && outcome.head_sha !== currentHeadSha
  )
  const queued =
    outcome?.status === "queued" && !earlierCommit && !attempt.stalled
  const currentRun = run && (!currentHeadSha || run.head_sha === currentHeadSha)
  const previewPending =
    (!earlierCommit &&
      attempt.previewPending &&
      (!currentRun ||
        !outcome ||
        Date.parse(run.created_at) < Date.parse(outcome.created_at))) ||
    Boolean(
      currentRun &&
      attempt.waitingForPreview(run) &&
      (!outcome ||
        run.head_sha !== outcome.head_sha ||
        Date.parse(run.created_at) >= Date.parse(outcome.created_at))
    )
  const capturing =
    currentRun && (run.status === "pending" || run.status === "running")
  const request = () => {
    Usage.record(host, "capture_requested")
    capture.mutate()
  }
  const activeStatus = previewPending
    ? "Preview pending"
    : capturing
      ? "Capturing screenshots…"
      : queued
        ? "Capture queued"
        : null
  const outcomeLabel = attempt.label
  const stale = run && !currentRun
  const retry = outcome && !earlierCommit && outcome.status !== "complete"
  const showAttempt = showOutcome && outcome && outcome.status !== "complete"
  const outcomeMatchesStatus = !earlierCommit && activeStatus === outcomeLabel
  if (activeStatus && !showOutcome) return null
  return (
    <div className="flex max-w-full flex-col items-start gap-space-2">
      <div className="flex max-w-full flex-wrap items-center gap-space-3">
        {activeStatus ? (
          <p role="status" className="text-xs text-secondary">
            {activeStatus}
          </p>
        ) : (hasCapture || outcome) && !stale && !retry ? (
          <IconButton
            size="sm"
            color="secondary"
            variant="outlined"
            icon={ArrowClockwiseIcon}
            label="Retry capture"
            loading={capture.isPending}
            disabled={disabled}
            onClick={request}
          />
        ) : (
          <Button
            size="sm"
            color="secondary"
            variant="outlined"
            loading={capture.isPending}
            disabled={disabled}
            onClick={request}
          >
            {retry ? "Retry capture" : stale ? "Capture latest" : "Capture"}
          </Button>
        )}
        {children}
      </div>
      {showAttempt && (outcome.reason || !outcomeMatchesStatus) && (
        <div className="max-w-prose wrap-anywhere text-xs text-secondary">
          {outcome.reason ? (
            <details>
              <summary className="w-fit cursor-pointer">
                {outcomeMatchesStatus ? "Capture status details" : outcomeLabel}
                {earlierCommit ? " (earlier commit)" : ""}
              </summary>
              <p className="mt-space-1">{outcome.reason}</p>
            </details>
          ) : (
            <p role="status">
              {outcomeLabel}
              {earlierCommit ? " (earlier commit)" : ""}
            </p>
          )}
        </div>
      )}
      {capture.isError && (
        <p role="alert" className="text-xs text-error-secondary">
          {errorMessage(capture.error)}
        </p>
      )}
    </div>
  )
}
