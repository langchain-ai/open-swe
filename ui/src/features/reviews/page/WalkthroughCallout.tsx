import { useMutation, useQueryClient } from "@tanstack/react-query"
import { Link } from "@tanstack/react-router"
import { useEffect, useId, useRef, useState } from "react"
import { ArrowClockwiseIcon } from "@phosphor-icons/react/dist/ssr/ArrowClockwise"
import { CaretDownIcon } from "@phosphor-icons/react/dist/ssr/CaretDown"
import { CaretRightIcon } from "@phosphor-icons/react/dist/ssr/CaretRight"
import { ListNumbersIcon } from "@phosphor-icons/react/dist/ssr/ListNumbers"
import { toast } from "sonner"

import { api, type ReviewDetail, type ScoutProgress } from "@/lib/api"
import { cn } from "@/lib/utils"
import { Button } from "@langchain/macaw-components/Button"
import { Spinner } from "@langchain/macaw-components/Spinner"
import { CopyErrorButton } from "@/components/CopyErrorButton"
import { agentThreadKeys } from "@/features/agents/lib/queries"
import { reviewQueries, type PullRequestRef } from "./queries"
import { plural } from "./text"

/** Runs the review scout alone, so a reading order exists without a full review. */
export function WalkthroughCallout({
  pr,
  detail,
}: {
  pr: PullRequestRef
  detail: ReviewDetail
}) {
  const queryClient = useQueryClient()
  const key = reviewQueries.detail(pr).queryKey
  const scout = useMutation({
    mutationFn: () => api.runReviewScout(pr.owner, pr.repo, pr.number),
    meta: { errorTitle: "Couldn't build walkthrough" },
    onSuccess: ({ started }) => {
      if (started)
        queryClient.setQueryData(key, (old) =>
          old ? { ...old, walkthrough_running: true } : old
        )
      void queryClient.invalidateQueries({ queryKey: agentThreadKeys.lists })
      void queryClient.invalidateQueries({ queryKey: key })
    },
  })
  const running = detail.walkthrough_running || scout.isPending
  const delayedUntil =
    running || !detail.walkthrough_delayed_until
      ? null
      : new Date(detail.walkthrough_delayed_until).toLocaleTimeString([], {
          hour: "numeric",
          minute: "2-digit",
        })
  const failure =
    running || delayedUntil || !detail.walkthrough_error?.trim()
      ? null
      : detail.walkthrough_error
  const failureSummary = failure?.includes("SandboxUnreachableError:")
    ? "Robin couldn't start a sandbox for the walkthrough."
    : "The walkthrough couldn't be built."
  const wasRunning = useRef(detail.walkthrough_running)
  useEffect(() => {
    if (
      wasRunning.current &&
      !detail.walkthrough_running &&
      !detail.walkthrough_delayed_until
    ) {
      toast.error("The walkthrough failed to build", {
        description: failure
          ? "Try again or open Details on the walkthrough card."
          : "The review scout finished without producing steps. Try again, or check its review-scout run in LangSmith.",
      })
    }
    wasRunning.current = detail.walkthrough_running
  }, [detail.walkthrough_running, detail.walkthrough_delayed_until, failure])
  useEffect(() => {
    if (!failure) return
    console.error("Review scout failed", {
      pr: `${pr.owner}/${pr.repo}#${pr.number}`,
      headSha: detail.head_sha,
      scoutThreadId: detail.walkthrough_scout_thread_id,
      error: failure,
    })
  }, [failure, pr, detail.head_sha, detail.walkthrough_scout_thread_id])

  return (
    <div className="flex items-start gap-space-3 rounded-xl border border-default bg-surface-level-1 px-space-4 py-space-3">
      <ListNumbersIcon
        className="mt-0.5 size-4 shrink-0 text-brand-primary"
        weight="regular"
      />
      <div className="min-w-0 flex-1 text-xs">
        <p className="text-xs font-medium text-primary">
          {running ? "Building the walkthrough…" : "Read this PR step by step"}
        </p>
        <p className="mt-0.5 text-secondary">
          {running
            ? "Robin is ordering the changes into narrated steps. This takes a few minutes; the page updates on its own."
            : "Robin orders the changes into narrated steps and moves mechanical edits to the end."}
        </p>
        {running && detail.walkthrough_progress && (
          <ScoutProgressPreview progress={detail.walkthrough_progress} />
        )}
        {delayedUntil && (
          <p className="mt-space-1 text-secondary">
            GitHub is rate-limiting Robin, so the walkthrough starts again
            around {delayedUntil}.
          </p>
        )}
        {failure && (
          <div className="mt-space-1">
            <p className="text-error-secondary">{failureSummary}</p>
            <details className="group/details mt-space-1">
              <summary className="inline-flex cursor-pointer list-none items-center gap-space-1 text-secondary hover:text-primary [&::-webkit-details-marker]:hidden">
                <CaretRightIcon
                  aria-hidden
                  className="size-3 group-open/details:rotate-90"
                />
                Details
              </summary>
              <p className="mt-space-1 max-h-40 overflow-auto rounded-md bg-surface-level-2 p-space-2 font-mono text-xxs break-words whitespace-pre-wrap text-secondary">
                {failure}
              </p>
              <div className="mt-space-1 flex flex-wrap items-center gap-x-space-2">
                <CopyErrorButton
                  error={failure}
                  details={{
                    "Pull request": `${pr.owner}/${pr.repo}#${pr.number}`,
                    "Head commit": detail.head_sha,
                    "Scout thread": detail.walkthrough_scout_thread_id,
                  }}
                />
                {detail.walkthrough_scout_thread_id && (
                  <Link
                    to="/agents/$threadId"
                    params={{ threadId: detail.walkthrough_scout_thread_id }}
                    className="text-secondary underline-offset-2 hover:text-primary hover:underline"
                  >
                    Open thread
                  </Link>
                )}
              </div>
            </details>
          </div>
        )}
        {running && detail.walkthrough_scout_thread_id && (
          <Link
            to="/agents/$threadId"
            params={{ threadId: detail.walkthrough_scout_thread_id }}
            className="mt-space-1 inline-block text-secondary underline-offset-2 hover:text-primary hover:underline"
          >
            Open thread
          </Link>
        )}
      </div>
      <Button
        size="sm"
        color="secondary"
        variant="outlined"
        leftDecorator={failure ? ArrowClockwiseIcon : ListNumbersIcon}
        loading={running}
        disabled={running}
        onClick={() => scout.mutate()}
      >
        {running ? "Building…" : failure ? "Retry" : "Build walkthrough"}
      </Button>
    </div>
  )
}

function ScoutProgressPreview({ progress }: { progress: ScoutProgress }) {
  const { recent } = progress
  const [expanded, setExpanded] = useState(false)
  const activityId = useId()
  const summary = `${plural(progress.steps, "step")} committed`
  return (
    <div className="mt-space-2 text-secondary">
      {recent.length > 0 ? (
        <Button
          size="sm"
          color="secondary"
          variant="plain"
          leftDecorator={expanded ? CaretDownIcon : CaretRightIcon}
          aria-label={`${summary}, walkthrough activity`}
          aria-expanded={expanded}
          aria-controls={activityId}
          onClick={() => setExpanded(!expanded)}
        >
          {summary}
        </Button>
      ) : (
        <p>{summary}</p>
      )}
      {recent.length > 0 && (
        <ol
          id={activityId}
          hidden={!expanded}
          className="mt-space-1 space-y-0.5 font-mono text-xxs"
        >
          {recent.map((action, index) => {
            const current = progress.running && index === recent.length - 1
            return (
              <li
                key={index}
                className={cn(
                  "flex min-w-0 gap-space-2",
                  current && "text-primary"
                )}
              >
                <span className="shrink-0">
                  {current ? (
                    <Spinner size="xxs" className="inline-block" />
                  ) : (
                    "·"
                  )}
                </span>
                <span className="shrink-0">{action.tool}</span>
                {action.target && (
                  <span className="min-w-0 truncate">{action.target}</span>
                )}
              </li>
            )
          })}
        </ol>
      )}
    </div>
  )
}
