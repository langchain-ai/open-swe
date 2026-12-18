import { Button } from "@langchain/macaw-components/Button"
import { Card } from "@langchain/macaw-components/Card"
import { Select } from "@langchain/macaw-components/Select"
import { animation } from "@langchain/macaw-components/utils/animation"
import { cn } from "@langchain/macaw-components/utils/cn"
import zIndices from "@langchain/macaw-components/utils/zIndices"
import type { JsonObject, PullRequest } from "@openswe/plugin-sdk"
import { usePluginHost } from "@openswe/plugin-sdk/react"
import { ArrowLeftIcon } from "@phosphor-icons/react/dist/ssr/ArrowLeft"
import { ArrowSquareOutIcon } from "@phosphor-icons/react/dist/ssr/ArrowSquareOut"
import { CaretDownIcon } from "@phosphor-icons/react/dist/ssr/CaretDown"
import { GithubLogoIcon } from "@phosphor-icons/react/dist/ssr/GithubLogo"
import { useEffect, useId, useState, type MouseEvent } from "react"

import type {
  FrontendReviewRun,
  FrontendScenario,
  ShotTheme,
} from "../lib/capture"
import {
  chatName,
  clip,
  MAX_LABEL,
  pullRequestContext,
  scenarioContext,
} from "../lib/ask"
import {
  pullRequestLabel,
  pullRequestUrl,
  repositoryOf,
  type PullRequestRef,
} from "../lib/pullRequest"
import {
  errorMessage,
  isForbidden,
  useCaptureChanges,
  usePeople,
  useRun,
  useRuns,
  useTitle,
  useVisibleRun,
} from "../lib/queries"
import type { FindingsView } from "../lib/route"
import { useRouter } from "../lib/router"
import { Usage } from "../lib/usage"
import { MarkdownDescription } from "./MarkdownDescription"
import { ReportView } from "./ReportView"
import { Author } from "./Author"
import { CaptureAction, useCaptureAttempt } from "./CaptureAction"
import { PinButton } from "./PinButton"
import { RobinIcon } from "./RobinIcon"
import { RepositoryUnavailable } from "./RepositoryUnavailable"
import { UpdateBanner } from "./UpdateBanner"

/** One pull request's saved Design QA runs. */
export function PullRequestPage({
  pr,
  runId,
  findings,
}: {
  pr: PullRequestRef
  runId: string | null
  findings?: FindingsView
}) {
  const host = usePluginHost()
  const { inbox, navigate } = useRouter()
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (
        event.defaultPrevented ||
        event.isComposing ||
        !event.metaKey ||
        event.altKey ||
        event.ctrlKey ||
        event.shiftKey ||
        event.key !== "["
      )
        return

      const target = event.target
      if (
        target instanceof HTMLElement &&
        (target.isContentEditable ||
          target.closest('input, textarea, select, [role="dialog"]'))
      )
        return

      event.preventDefault()
      navigate(inbox)
    }
    window.addEventListener("keydown", onKeyDown)
    return () => window.removeEventListener("keydown", onKeyDown)
  }, [inbox, navigate])
  const label = pullRequestLabel(pr)
  const descriptionId = useId()
  const [describedPull, setDescribedPull] = useState<string | null>(null)
  const showDescription = describedPull === label
  useTitle(clip(label, MAX_LABEL))
  const runs = useRuns(pr)
  useCaptureChanges(pr)
  useEffect(() => Usage.record(host, "pull_opened"), [host])
  const attempt = useCaptureAttempt(
    runs.data?.outcome ?? null,
    runs.data?.runs[0]
  )
  const current = runs.data?.pull
  const selectedId = runId ?? runs.data?.runs[0]?.id
  const detail = useRun(pr, selectedId)
  const run = detail.data ?? undefined
  const visibleRun = useVisibleRun(
    { repository: repositoryOf(pr), pull: pr.number, run: selectedId ?? "" },
    run
  )
  // The scenario last asked about, kept in the shared context until the person
  // asks about another or opens another run.
  const [asked, setAsked] = useState<{
    run: string
    scenario: string
    theme: ShotTheme
  } | null>(null)
  const askedScenario =
    run && asked?.run === run.id
      ? visibleRun?.report?.scenarios.find(({ id }) => id === asked.scenario)
      : undefined
  usePullRequestChat(pr, run, current, askedScenario, asked?.theme ?? "light")
  const author = current?.author ?? null
  const people = usePeople([author])
  const empty = runs.isSuccess && !selectedId
  const title = current?.title ?? `Pull request #${pr.number}`
  const github = pullRequestUrl(pr)
  const openGitHub = (event: MouseEvent) => {
    if (event.type === "auxclick" && event.button !== 1) return
    event.preventDefault()
    Usage.record(host, "github_opened")
    void host.nav.openExternal(github)
  }
  const openReview = () => {
    Usage.record(host, "robin_view_opened")
    return host.nav
      .openReview(repositoryOf(pr), pr.number)
      .catch((error: unknown) =>
        host.ui.toast({
          title: "Could not open Robin's PR view",
          description: errorMessage(error),
          intent: "error",
        })
      )
  }
  const options = (runs.data?.runs ?? []).map(runOption)
  if (run && !options.some((option) => option.value === run.id))
    options.push(runOption(run))

  return (
    <main className="mx-auto flex w-full max-w-[1500px] flex-col gap-space-5 p-space-5 max-sm:p-space-3">
      <UpdateBanner />
      <nav
        aria-label="Design QA navigation"
        className="sticky top-0 border-b border-subtle bg-surface-level-1 py-space-1"
        style={{ zIndex: zIndices.stickyHeader }}
      >
        <Button
          size="sm"
          color="secondary"
          variant="plain"
          leftDecorator={ArrowLeftIcon}
          aria-keyshortcuts="Meta+["
          onClick={() => navigate(inbox)}
        >
          Design QA
        </Button>
      </nav>
      <header className="flex flex-col gap-space-3">
        <div className="flex flex-wrap items-start justify-between gap-space-3">
          <div className="min-w-0 flex-1 basis-72">
            <div className="flex flex-wrap items-center gap-x-space-2 gap-y-space-1 text-xs text-secondary">
              <span>
                {label}
                {current?.draft ? " (Draft)" : ""}
              </span>
              {author && (
                <Author
                  login={author}
                  person={people.get(author.toLowerCase())}
                />
              )}
            </div>
            <h1 className="mt-space-1 wrap-anywhere text-xl font-semibold tracking-tight text-primary">
              {title}
            </h1>
          </div>
          <div className="flex max-w-full flex-wrap items-center gap-space-2">
            <Button
              as={
                <a
                  href={github}
                  target="_blank"
                  rel="noreferrer"
                  onAuxClick={openGitHub}
                />
              }
              size="sm"
              color="primary"
              leftDecorator={GithubLogoIcon}
              rightDecorator={ArrowSquareOutIcon}
              onClick={openGitHub}
            >
              Open GitHub
            </Button>
            {run?.head_url && (
              <Button
                size="sm"
                color="secondary"
                variant="outlined"
                rightDecorator={ArrowSquareOutIcon}
                onClick={() => void host.nav.openExternal(run.head_url)}
              >
                Open preview
              </Button>
            )}
            <PinButton pr={pr} title={title} />
          </div>
        </div>
        <div>
          <div className="flex flex-wrap items-center gap-space-2">
            <Button
              type="button"
              size="sm"
              color="secondary"
              variant="plain"
              leftDecorator={RobinIcon}
              rightDecorator={ArrowSquareOutIcon}
              onClick={() => void openReview()}
            >
              Robin PR view
            </Button>
            {current?.body && (
              <Button
                type="button"
                size="sm"
                color="secondary"
                variant="plain"
                rightDecorator={CaretDownIcon}
                className={cn(
                  "[&_svg]:transition-transform [&_svg]:duration-normal motion-reduce:[&_svg]:transition-none",
                  !showDescription && "[&_svg]:-rotate-90"
                )}
                aria-expanded={showDescription}
                aria-controls={descriptionId}
                onClick={() => setDescribedPull(showDescription ? null : label)}
              >
                PR description
              </Button>
            )}
          </div>
          {current?.body && (
            <div
              id={descriptionId}
              className={cn(
                animation.contentResize,
                "w-full max-w-4xl motion-reduce:transition-none",
                showDescription ? "grid-rows-[1fr]" : "grid-rows-[0fr]"
              )}
            >
              <div className="min-h-0 overflow-hidden" inert={!showDescription}>
                <div className="pt-space-3">
                  <MarkdownDescription body={current.body} />
                </div>
              </div>
            </div>
          )}
        </div>
      </header>
      {runs.isSuccess && (
        <section aria-label="Screenshot capture" className="min-w-0">
          <CaptureAction
            pr={pr}
            attempt={attempt}
            currentHeadSha={current?.headSha}
            hasCapture={runs.data.runs.length > 0}
            run={runs.data.runs[0]}
            disabled={current?.state !== "open"}
          >
            {options.length > 1 && (
              <label className="flex max-w-full min-w-0 flex-wrap items-center gap-space-3 text-xs text-secondary">
                Review run
                <Select
                  aria-label="Review run"
                  size="sm"
                  triggerClassName="w-auto min-w-0 max-w-full"
                  value={selectedId}
                  onChange={(id) => {
                    if (id) navigate({ page: "pull", pr, run: id, findings })
                  }}
                  options={options}
                />
              </label>
            )}
          </CaptureAction>
        </section>
      )}
      {isForbidden(runs.error) || isForbidden(detail.error) ? (
        <RepositoryUnavailable />
      ) : runs.isError ? (
        <ErrorCard message={errorMessage(runs.error)} />
      ) : detail.isError ? (
        <ErrorCard message={errorMessage(detail.error)} />
      ) : (
        <>
          {runs.isPending && (
            <p role="status" className="text-sm text-secondary">
              Loading Design QA reviews…
            </p>
          )}
          {empty && (
            <Card role="status" className="p-space-4 text-sm text-secondary">
              No screenshots are available for this PR yet. Design QA needs a
              deployed preview and a working base site to compare.
            </Card>
          )}
          {selectedId && detail.isPending && (
            <p role="status" className="text-sm text-secondary">
              Loading review evidence…
            </p>
          )}
          {run && (
            <ReportView
              key={run.id}
              pr={pr}
              run={run}
              comparisonScenarios={visibleRun?.report?.scenarios ?? []}
              currentHeadSha={current?.headSha}
              findings={findings}
              onViewChange={(next) =>
                navigate({ page: "pull", pr, run: run.id, findings: next })
              }
              onAsk={(scenario, shots) =>
                setAsked({
                  run: run.id,
                  scenario: scenario.id,
                  theme: shots.theme,
                })
              }
            />
          )}
        </>
      )}
    </main>
  )
}

const runOption = (run: FrontendReviewRun) => ({
  value: run.id,
  label: `${new Date(run.created_at).toLocaleString()} (${run.status}, ${run.head_sha.slice(0, 7)})`,
})

/**
 * Once a run is readable, points the agent dock at this pull request's chat
 * and tells the agent which run, and which scenario of it the person asked
 * about, they have open with each message they send from it.
 */
function usePullRequestChat(
  pr: PullRequestRef,
  run: FrontendReviewRun | undefined,
  current: PullRequest | null | undefined,
  asked: FrontendScenario | undefined,
  theme: ShotTheme
) {
  const host = usePluginHost()
  const name = chatName(pr)
  const repository = repositoryOf(pr)
  const known = { title: current?.title, headSha: current?.headSha }
  const label = clip(
    asked
      ? `${pullRequestLabel(pr)} · ${asked.title}${theme === "dark" ? " · Dark" : ""}`
      : pullRequestLabel(pr),
    MAX_LABEL
  )
  const context = run
    ? JSON.stringify(
        asked
          ? scenarioContext(pr, run, asked, known, theme)
          : pullRequestContext(pr, run, known)
      )
    : null
  useEffect(() => {
    if (!context) return
    void host.agent.use({ name, repository })
    void host.agent.share(JSON.parse(context) as JsonObject, { label })
  }, [host, name, repository, context, label])
}

function ErrorCard({ message }: { message: string }) {
  return (
    <Card role="alert" className="p-space-4 text-sm text-error-secondary">
      Could not load Design QA: {message}.
    </Card>
  )
}
