import { Badge } from "@langchain/macaw-components/Badge"
import { Button } from "@langchain/macaw-components/Button"
import { Card } from "@langchain/macaw-components/Card"
import { GroupedTabs } from "@langchain/macaw-components/GroupedTabs"
import { Input } from "@langchain/macaw-components/Input"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@langchain/macaw-components/Popover"
import { Select } from "@langchain/macaw-components/Select"
import { Skeleton } from "@langchain/macaw-components/Skeleton"
import { StatusBadge } from "@langchain/macaw-components/StatusBadge"
import { cn } from "@langchain/macaw-components/utils/cn"
import type { Person } from "@openswe/plugin-sdk"
import { useHostContext } from "@openswe/plugin-sdk/react"
import { CaretLeftIcon } from "@phosphor-icons/react/dist/ssr/CaretLeft"
import { CaretRightIcon } from "@phosphor-icons/react/dist/ssr/CaretRight"
import { EyeIcon } from "@phosphor-icons/react/dist/ssr/Eye"
import { PushPinIcon } from "@phosphor-icons/react/dist/ssr/PushPin"
import { UsersIcon } from "@phosphor-icons/react/dist/ssr/Users"
import { useQueryClient } from "@tanstack/react-query"
import { useState } from "react"

import { Assessment } from "../lib/assessment"
import { StoredCapture, type FrontendScenario } from "../lib/capture"
import { runOverview } from "../lib/coverage"
import { useImage, useNearViewport } from "../lib/media"
import {
  DESIGN_QA_REPOSITORY,
  splitRepository,
  supportsRepository,
} from "../lib/pullRequest"
import {
  DesignQa,
  errorMessage,
  isForbidden,
  useInboxChanges,
  useInboxPage,
  useInboxPreferences,
  useInboxSearch,
  usePeople,
  usePrefetchInbox,
  useRepositoryCaptures,
  useMedia,
  useRepositories,
  useTitle,
  useVisibleCaptures,
  type InboxItem,
  type RunMedia,
} from "../lib/queries"
import {
  InboxOrder,
  PAGE_SIZES,
  SORTS,
  type InboxLayout,
} from "../lib/inboxOrder"
import type { InboxRoute, InboxScope } from "../lib/route"
import { RouteLink, useRouter } from "../lib/router"
import { Author } from "./Author"
import { OpenPullRequestInput } from "./OpenPullRequestInput"
import { PersonPicker } from "./PersonPicker"
import { RepositoryUnavailable } from "./RepositoryUnavailable"
import { CaptureAction, useCaptureAttempt } from "./CaptureAction"
import { PinButton } from "./PinButton"
import { UpdateBanner } from "./UpdateBanner"
import { useUsage, type UsageAction } from "../lib/usage"

/** Open pull requests and their capture status. */
export function InboxPage() {
  useTitle(null)
  const repositories = useRepositories()
  const { route, inbox, navigate } = useRouter()
  const current = route.page === "inbox" ? route : inbox
  const record = useUsage()

  return (
    <main className="mx-auto flex w-full max-w-6xl flex-col gap-space-5 px-space-5 py-space-6 sm:px-space-6">
      <UpdateBanner />
      <header className="flex flex-wrap items-center justify-between gap-space-3">
        <h1 className="text-2xl font-semibold tracking-tight text-primary">
          Design QA
        </h1>
        <div className="w-full max-w-sm min-w-0 sm:w-80">
          <OpenPullRequestInput />
        </div>
      </header>

      {repositories.isPending ? (
        <Skeleton
          className="h-48 w-full"
          aria-label="Checking access to langchainplus"
        />
      ) : repositories.isError && !isForbidden(repositories.error) ? (
        <Card role="alert" className="p-space-5 text-sm text-error-secondary">
          Could not check access to langchainplus:{" "}
          {errorMessage(repositories.error)}
        </Card>
      ) : !repositories.data?.some(({ fullName }) =>
          supportsRepository(fullName)
        ) ? (
        <RepositoryUnavailable />
      ) : (
        <>
          <div className="flex flex-wrap items-center justify-between gap-space-3">
            <GroupedTabs<InboxScope>
              size="sm"
              className="w-fit"
              value={current.scope}
              onChange={(scope) => {
                record(TAB_ACTIONS[scope])
                navigate({ page: "inbox", scope, index: 0 })
              }}
              options={[
                {
                  value: "review-requested",
                  display: "Requested from you",
                  "aria-label": `Requested from you${current.scope === "review-requested" ? ", selected" : ""}`,
                },
                {
                  value: "mine",
                  display: "My PRs",
                  "aria-label": `My PRs${current.scope === "mine" ? ", selected" : ""}`,
                },
                {
                  value: "pinned",
                  display: "Pinned",
                  icon: PushPinIcon,
                  "aria-label": `Pinned${current.scope === "pinned" ? ", selected" : ""}`,
                },
                {
                  value: "people",
                  display: "People",
                  icon: UsersIcon,
                  "aria-label": `People${current.scope === "people" ? ", selected" : ""}`,
                },
              ]}
            />
          </div>
          <PullRequests key={current.scope} route={current} />
        </>
      )}
    </main>
  )
}

const TAB_ACTIONS = {
  "review-requested": "tab_requested",
  mine: "tab_mine",
  pinned: "tab_pinned",
  people: "tab_people",
} as const satisfies Record<InboxScope, UsageAction>

const REPOSITORIES = [DESIGN_QA_REPOSITORY] as const

const EMPTY: Record<InboxScope, { title: string; body: string }> = {
  "review-requested": {
    title: "No open PRs requesting your review",
    body: "PRs appear here when you or a team you belong to are requested as reviewers. Open any PR above to view its QA page.",
  },
  mine: {
    title: "No open langchainplus PRs",
    body: "Your open PRs appear here once a capture saves a before-and-after pair. Open any PR above to view its QA page.",
  },
  pinned: {
    title: "You don't have anything pinned yet! Get to pinning!",
    body: "Pin a PR from its card or its QA page to keep it here.",
  },
  people: {
    title: "No open PRs from them",
    body: "Their open langchainplus PRs appear here once a capture saves a before-and-after pair.",
  },
}

function PullRequests({ route }: { route: InboxRoute }) {
  const { scope, person } = route
  const { navigate } = useRouter()
  const queryClient = useQueryClient()
  useInboxChanges(REPOSITORIES)
  usePrefetchInbox(scope)
  const search = useInboxSearch(scope, person)
  const choosing = scope === "people" && !person
  const [text, setText] = useState("")
  const { preferences, canChange, loadError, retry, change } =
    useInboxPreferences()
  const record = useUsage()
  const { pageSize, sort, layout } = preferences
  const pulls = search.pulls ?? []
  const captures = useRepositoryCaptures(REPOSITORIES)
  const hidden = pulls.filter(({ repository, number }) =>
    DesignQa.hidden(captures.byRepository.get(repository), number)
  )
  const filter = text.trim().toLowerCase()
  const matching = pulls.filter(
    (pull) =>
      !hidden.includes(pull) &&
      `${pull.repository} #${pull.number} ${pull.title}`
        .toLowerCase()
        .includes(filter)
  )
  const ordered = InboxOrder.sorted(
    matching,
    ({ repository, number }) =>
      captures.byRepository.get(repository)?.runs.get(number),
    sort
  )
  const pageCount = Math.max(1, Math.ceil(ordered.length / pageSize))
  const index = search.more ? route.index : Math.min(route.index, pageCount - 1)
  const first = index * pageSize
  const shown = ordered.slice(first, first + pageSize)
  const visibleCaptures = useVisibleCaptures(captures.byRepository, shown)
  const page = useInboxPage(
    scope,
    shown,
    ordered.slice(first + pageSize, first + 2 * pageSize),
    visibleCaptures.byRepository
  )
  const items = page.items
  const people = usePeople(
    scope === "mine" ? [] : items.map(({ pull }) => pull.author)
  )
  if (isForbidden(search.error)) return <RepositoryUnavailable />

  const loading =
    search.pulls === undefined
      ? !search.error
      : captures.pending || (shown.length === 0 && search.more)
  const fetching = search.fetching || page.fetching
  const failed = search.error ?? captures.error
  const turnTo = (next: number) => navigate({ ...route, index: next })

  return (
    <section
      aria-label={
        scope === "mine"
          ? "My PRs for Design QA"
          : scope === "pinned"
            ? "Pinned PRs for Design QA"
            : scope === "people"
              ? "A person's PRs for Design QA"
              : "Requested PRs for Design QA"
      }
    >
      {scope === "people" && (
        <div className="mb-space-3 flex flex-wrap items-baseline gap-x-space-2 gap-y-space-1 text-xs text-secondary">
          <p>Find open langchainplus PRs by name or GitHub handle.</p>
        </div>
      )}
      <div className="mb-space-4 flex flex-wrap items-center gap-space-3">
        {scope === "people" && (
          <PersonPicker
            selected={person}
            onPick={(login) => {
              if (login) record("person_picked")
              navigate({
                page: "inbox",
                scope: "people",
                index: 0,
                ...(login ? { person: login } : {}),
              })
            }}
          />
        )}
        {!choosing && (
          <>
            <Input
              size="sm"
              className="min-w-40 flex-1 sm:max-w-sm"
              aria-label="Filter pull requests"
              placeholder="Filter by title, repo, or number…"
              debounceMs={0}
              value={text}
              onChange={(next) => {
                setText(next)
                if (route.index !== 0) turnTo(0)
              }}
            />
            <Select
              size="sm"
              aria-label="Sort pull requests"
              disabled={!canChange}
              triggerClassName="w-auto"
              value={sort}
              options={[...SORTS]}
              renderValue={(option) => `Sort: ${option.label ?? option.value}`}
              onChange={(next) => {
                if (!next) return
                record("sort_changed")
                change({ sort: next })
                if (route.index !== 0) turnTo(0)
              }}
            />
            <div role="group" aria-label="PR results layout">
              <GroupedTabs<InboxLayout>
                size="sm"
                disabled={!canChange}
                value={layout}
                onChange={(next) => {
                  record(next === "list" ? "inbox_list" : "inbox_cards")
                  change({ layout: next })
                }}
                options={[
                  { value: "cards", display: "Cards" },
                  { value: "list", display: "List" },
                ]}
              />
            </div>
            <span className="text-xs text-secondary" aria-live="polite">
              {search.pulls === undefined
                ? "Loading pull requests…"
                : `${matching.length}${search.more ? "+" : ""} candidate PR${matching.length === 1 && !search.more ? "" : "s"}${filter ? " match" : ""}${search.more ? " · loading more…" : ""}`}
            </span>
            <Button
              size="sm"
              color="secondary"
              variant="outlined"
              disabled={fetching}
              onClick={() => {
                void queryClient.invalidateQueries({ queryKey: ["inbox"] })
              }}
            >
              {fetching ? "Refreshing…" : "Refresh"}
            </Button>
          </>
        )}
      </div>

      {loadError && (
        <div className="mb-space-4 flex flex-wrap items-center gap-space-2 text-sm text-secondary">
          <p role="status">Could not load your inbox settings.</p>
          <Button
            size="sm"
            color="secondary"
            variant="plain"
            onClick={() => void retry()}
          >
            Retry loading settings
          </Button>
        </div>
      )}
      {failed && (
        <Card
          role="alert"
          className="mb-space-4 p-space-4 text-sm text-error-secondary"
        >
          {items.length > 0
            ? "Could not refresh every PR. Showing the loaded results. "
            : "Could not load pull requests. "}
          {errorMessage(failed)}
        </Card>
      )}
      {(search.incomplete || page.incomplete) && (
        <p role="status" className="mb-space-4 text-sm text-warning-secondary">
          GitHub returned a partial list. Some pull requests may be missing;
          refresh to try again.
        </p>
      )}
      {loading ? (
        <div
          aria-label="Loading pull requests"
          className={cn(
            "grid gap-space-4",
            layout === "cards" && "sm:grid-cols-2 xl:grid-cols-3"
          )}
        >
          {Array.from({ length: Math.min(shown.length || 6, 6) }, (_, slot) => (
            <Skeleton
              key={slot}
              className={cn("w-full", layout === "list" ? "h-12" : "h-64")}
            />
          ))}
        </div>
      ) : choosing ? (
        <Card className="flex flex-col items-center gap-space-2 p-space-8 text-center">
          <UsersIcon
            size={28}
            className="text-icon-secondary"
            aria-hidden="true"
          />
          <h2 className="text-sm font-medium text-primary">
            Pick someone to see their PRs
          </h2>
          <p className="max-w-sm text-sm text-secondary">
            Search for anyone who uses Robin by name or GitHub handle.
          </p>
        </Card>
      ) : items.length === 0 && !failed ? (
        <Card className="flex flex-col items-center gap-space-2 p-space-8 text-center">
          <EyeIcon
            size={28}
            className="text-icon-secondary"
            aria-hidden="true"
          />
          <h2 className="text-sm font-medium text-primary">
            {shown.length > 0
              ? "Nothing to check on this page"
              : filter
                ? "No PRs match your filter"
                : hidden.length > 0
                  ? "Nothing to check in Design QA"
                  : EMPTY[scope].title}
          </h2>
          <p className="max-w-sm text-sm text-secondary">
            {shown.length > 0
              ? "This page's captures changed less than 0.1%, so they are left out. Try another page or open a PR above to request a new capture."
              : filter
                ? "Try a different title, repository, or PR number."
                : hidden.length > 0
                  ? "PRs still capturing, waiting for a preview, or without a saved capture are left out. Open a PR above to see why or request a capture."
                  : EMPTY[scope].body}
          </p>
        </Card>
      ) : (
        <ul
          aria-busy={search.remembered}
          className={cn(
            layout === "list"
              ? "divide-y divide-default rounded-lg border border-default bg-surface-level-2"
              : "grid auto-rows-fr gap-space-4 sm:grid-cols-2 xl:grid-cols-3"
          )}
        >
          {items.map((item) => (
            <PullRequestResult
              key={`${item.repository}#${item.pull.number}`}
              item={item}
              layout={layout}
              authorLogin={scope === "mine" ? null : item.pull.author}
              author={
                scope !== "mine" && item.pull.author
                  ? people.get(item.pull.author.toLowerCase())
                  : undefined
              }
            />
          ))}
        </ul>
      )}
      {ordered.length > PAGE_SIZES[0] && (
        <nav
          aria-label="Pull request pages"
          className="mt-space-4 flex flex-wrap items-center justify-between gap-space-3"
        >
          <div className="flex items-center gap-space-3 text-xs text-secondary">
            <span>
              {first + 1}–{first + shown.length} of {ordered.length} candidates
            </span>
            <label className="flex items-center gap-space-2">
              Per page
              <Select
                size="sm"
                aria-label="Pull requests per page"
                disabled={!canChange}
                triggerClassName="w-auto"
                value={String(pageSize)}
                options={PAGE_SIZES.map((size) => ({ value: String(size) }))}
                onChange={(next) => {
                  if (!next) return
                  record("page_size_changed")
                  change({ pageSize: Number(next) })
                  if (route.index !== 0) turnTo(0)
                }}
              />
            </label>
          </div>
          <div
            className={cn(
              "flex items-center gap-space-2",
              pageCount < 2 && "hidden"
            )}
          >
            <Button
              size="sm"
              color="secondary"
              variant="outlined"
              leftDecorator={CaretLeftIcon}
              disabled={index === 0}
              onClick={() => turnTo(index - 1)}
            >
              Previous
            </Button>
            <span className="text-xs text-secondary tabular-nums">
              Page {index + 1} of {pageCount}
            </span>
            <Button
              size="sm"
              color="secondary"
              variant="outlined"
              rightDecorator={CaretRightIcon}
              disabled={index >= pageCount - 1}
              onClick={() => turnTo(index + 1)}
            >
              Next
            </Button>
          </div>
        </nav>
      )}
    </section>
  )
}

function PullRequestResult({
  item,
  layout,
  authorLogin,
  author,
}: {
  item: InboxItem
  layout: InboxLayout
  authorLogin: string | null
  author: Person | undefined
}) {
  const { pull: pr, run, attempt } = item
  const repository = splitRepository(item.repository)
  const head = "headSha" in pr ? pr.headSha : undefined
  const stale = run && head && run.head_sha !== head
  const tried = useCaptureAttempt(attempt)
  const captureLabel = attempt
    ? tried.label
    : stale
      ? "Newer commit available"
      : null
  const color = tried.previewPending
    ? "primary"
    : attempt?.status === "failed"
      ? "error"
      : attempt?.status === "blocked" || tried.stalled
        ? "warning"
        : "secondary"
  const reason = tried.stalled
    ? "No result after 90 minutes. You can retry the capture."
    : attempt?.reason
  const review = !stale && run?.report?.ai_review_status
  const report = !stale && run?.status === "complete" ? run.report : null
  const reviewed = report?.ai_review_status === "complete"
  const risk = reviewed && report.risk ? Assessment.risk(report.risk) : null
  const designSystem =
    reviewed && report.design_system
      ? Assessment.designSystem(report.design_system)
      : null
  const closed =
    "state" in pr && pr.state !== "open"
      ? pr.merged
        ? "Merged"
        : "Closed"
      : null
  if (!repository) return null
  const ref = { ...repository, number: pr.number }

  const to = { page: "pull", pr: ref, run: run?.id ?? null } as const
  const compact = layout === "list"
  const identifier = item.repository + " #" + pr.number
  const content = (
    <>
      <RouteLink
        to={to}
        aria-label={pr.title + ", " + identifier}
        className={cn(
          "group min-w-0 rounded-lg outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-focus",
          compact && "flex-1 basis-52"
        )}
      >
        {!compact && (
          <div className="flex aspect-[16/6] items-center justify-center overflow-hidden border-b border-default bg-surface-level-3">
            <Thumbnail
              media={{
                repository: item.repository,
                pull: pr.number,
                run: run?.id ?? "",
              }}
              cover={run ? runOverview(run).cover : undefined}
            />
          </div>
        )}
        <div
          className={cn(
            "flex min-w-0 flex-col gap-space-1",
            !compact && "px-space-4 pt-space-2"
          )}
        >
          <div className="flex flex-wrap items-center gap-x-space-2 gap-y-space-1">
            <span
              className="min-w-0 truncate text-xs text-secondary"
              title={identifier}
            >
              {identifier}
            </span>
            {(closed ?? pr.draft) && (
              <Badge color="secondary" size="xs">
                {closed ?? "Draft"}
              </Badge>
            )}
          </div>
          <h2 className="line-clamp-2 wrap-anywhere text-sm font-semibold text-primary underline-offset-4 group-hover:underline">
            {pr.title}
          </h2>
        </div>
      </RouteLink>
      {(captureLabel ||
        review === "running" ||
        review === "failed" ||
        risk ||
        designSystem) && (
        <div
          className={cn(
            "flex min-w-0 flex-wrap items-center gap-space-2",
            !compact && "px-space-4"
          )}
        >
          {captureLabel && (
            <Badge color={color} size="sm" role="status">
              {captureLabel}
            </Badge>
          )}
          {(stale || reason) && (
            <Popover>
              <PopoverTrigger asChild>
                <Button
                  size="sm"
                  variant="plain"
                  color="secondary"
                  aria-label={"Capture details for " + identifier}
                >
                  Details
                </Button>
              </PopoverTrigger>
              <PopoverContent
                align="start"
                collisionPadding={12}
                aria-label="Capture details"
                className="flex max-h-[min(60vh,var(--radix-popover-content-available-height))] w-80 max-w-[calc(100vw-24px)] flex-col gap-space-2 overflow-y-auto p-space-3 text-sm wrap-anywhere text-secondary"
              >
                {stale && (
                  <p>
                    Showing screenshots from{" "}
                    <code>
                      {run.head_sha.slice(0, 7) || "an earlier commit"}
                    </code>
                    . The latest commit is <code>{head.slice(0, 7)}</code>.
                  </p>
                )}
                {reason ? (
                  <p>{reason}</p>
                ) : (
                  stale &&
                  !attempt && (
                    <p>
                      Automatic capture needs a successful preview for that
                      commit. You can also request a capture once the preview is
                      ready.
                    </p>
                  )
                )}
              </PopoverContent>
            </Popover>
          )}
          {review === "running" && (
            <Badge color="primary" size="sm">
              AI reviewing
            </Badge>
          )}
          {review === "failed" && (
            <Badge color="warning" size="sm">
              AI review failed
            </Badge>
          )}
          {risk && (
            <StatusBadge variant={risk.tone} size="sm">
              {risk.label}
            </StatusBadge>
          )}
          {designSystem && !designSystem.errors && !designSystem.warnings && (
            <StatusBadge variant={designSystem.tone} size="sm">
              {designSystem.label}
            </StatusBadge>
          )}
          {designSystem &&
            (["error", "warning"] as const).map((severity) => {
              const count =
                severity === "error"
                  ? designSystem.errors
                  : designSystem.warnings
              if (!count) return null
              const label = Assessment.findingCount(severity, count)
              return (
                <RouteLink
                  key={severity}
                  to={{ ...to, findings: severity }}
                  aria-label={label + " in " + pr.title}
                  className="rounded-sm underline-offset-4 outline-none hover:underline focus-visible:ring-2 focus-visible:ring-focus"
                >
                  <StatusBadge variant={severity} size="sm">
                    {label}
                  </StatusBadge>
                </RouteLink>
              )
            })}
        </div>
      )}
      <div
        className={cn(
          "flex min-w-0 flex-wrap items-center gap-x-space-3 gap-y-space-2",
          !compact && "mt-auto px-space-4 pb-space-3"
        )}
      >
        <div
          className={cn(
            "flex min-w-0 flex-wrap gap-x-space-3 gap-y-space-1",
            stale && !compact ? "flex-col" : "items-center"
          )}
        >
          {authorLogin && <Author login={authorLogin} person={author} />}
          {run && (
            <span
              className="text-xs text-tertiary"
              title={new Date(run.created_at).toLocaleString()}
            >
              {stale
                ? "Screenshots from " +
                  (run.head_sha.slice(0, 7) || "an earlier commit")
                : "Run " + new Date(run.created_at).toLocaleDateString()}
            </span>
          )}
        </div>
        <div className="ml-auto flex items-center gap-space-2">
          <CaptureAction
            pr={ref}
            attempt={tried}
            currentHeadSha={head}
            hasCapture={Boolean(run)}
            run={run}
            disabled={closed !== null}
            showOutcome={false}
          />
          <PinButton pr={ref} title={pr.title} compact />
        </div>
      </div>
    </>
  )

  return compact ? (
    <li className="flex flex-wrap items-center gap-x-space-4 gap-y-space-2 px-space-4 py-space-2">
      {content}
    </li>
  ) : (
    <li className="min-w-0">
      <Card className="flex h-full min-w-0 flex-col gap-space-2 overflow-hidden p-0">
        {content}
      </Card>
    </li>
  )
}

/**
 * The PR screenshot of the first paired state, in the dashboard's theme when
 * the review shot it in both, read once the card nears the screen.
 */
function Thumbnail({
  media,
  cover,
}: {
  media: RunMedia
  cover: FrontendScenario | undefined
}) {
  const { theme } = useHostContext()
  const [container, near] = useNearViewport<HTMLDivElement>()
  const name = cover ? StoredCapture.shots(cover, theme).after : null
  const file = useMedia(media, name, near)
  const { image } = useImage(file.data)
  return (
    <div
      ref={container}
      className="flex h-full w-full items-center justify-center"
    >
      {image ? (
        <img
          src={image.url}
          alt=""
          className="h-full w-full object-cover object-top"
        />
      ) : (
        <EyeIcon size={28} className="text-icon-secondary" aria-hidden="true" />
      )}
    </div>
  )
}
