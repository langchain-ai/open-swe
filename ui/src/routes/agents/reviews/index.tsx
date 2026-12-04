import { Button } from "@langchain/macaw-components/Button"
import { ArrowLeftIcon } from "@langchain/macaw-components/icons"
import { Text } from "@langchain/macaw-components/Text"
import { createFileRoute, redirect } from "@tanstack/react-router"
import { useEffect } from "react"

import { useContextReturn } from "@/lib/contextNavigation"
import { pageTitle } from "@/lib/pageTitle"
import { useSession } from "@/lib/session"
import { cn } from "@/lib/utils"
import { OpenPullRequests } from "@/features/reviews/OpenPullRequests"
import { ReviewedPullRequests } from "@/features/reviews/ReviewedPullRequests"
import { reviewFilterMemory } from "@/features/reviews/reviewFilters"
import { isLegacyReviewHref } from "@/features/reviews/reviewLocation"
import { OpenPullRequestInput } from "@/features/reviews/OpenPullRequestInput"
import { PullRequestWorkspace } from "@/features/reviews/PullRequestWorkspace"
import { ReviewBookmarklet } from "@/features/reviews/ReviewBookmarklet"
import { ReviewTabs } from "@/features/reviews/ReviewTabs"
import {
  parsePullRequestSelection,
  validateReviewsSearch,
  type ReviewsSearch,
} from "@/features/reviews/search"

export const Route = createFileRoute("/agents/reviews/")({
  validateSearch: validateReviewsSearch,
  ssr: false,
  beforeLoad: ({ search, location }) => {
    if (isLegacyReviewHref(location.publicHref, import.meta.env.BASE_URL))
      throw redirect({
        to: "/agents/reviews",
        search,
        hash: location.hash,
        replace: true,
      })
  },
  head: () => ({ meta: [{ title: pageTitle("Pull Requests") }] }),
  component: ReviewsPage,
})

function ReviewsPage() {
  const session = useSession()
  const returnNavigation = useContextReturn("review-exit")
  const search = Route.useSearch()
  const filters = reviewFilterMemory.resolve(search)
  const navigate = Route.useNavigate()
  const tab = filters.tab ?? "mine"
  const isDesktop =
    typeof window !== "undefined" && Boolean(window.openSweDesktop)
  const changeFilters = (changes: Partial<ReviewsSearch>, replace = false) => {
    if ("repo" in changes) reviewFilterMemory.rememberRepos(changes.repo)
    void navigate({
      replace,
      search: (previous) => ({
        ...previous,
        ...changes,
        ...(Object.keys(changes).some((key) =>
          ["repo", "q", "status", "sort", "direction"].includes(key)
        )
          ? { page: undefined }
          : {}),
        ...("pr" in changes ? { files: undefined, at: undefined } : {}),
      }),
    })
  }
  useEffect(() => {
    reviewFilterMemory.rememberTab(search.tab)
  }, [search.tab])
  const selection = parsePullRequestSelection(filters.pr)

  const back = (
    <Button
      size="sm"
      color="secondary"
      variant="plain"
      leftDecorator={ArrowLeftIcon}
      aria-label={returnNavigation.label}
      className="border-0"
      onClick={returnNavigation.returnToOrigin}
    >
      <span className={cn(isDesktop && "max-md:sr-only")}>
        {returnNavigation.label}
      </span>
    </Button>
  )
  const heading = (
    <Text as="h1" variant="h3" weight="medium" color="primary">
      Pull Requests
    </Text>
  )

  const header = isDesktop ? (
    <div
      data-desktop-drag-region=""
      className="flex h-11 shrink-0 items-center gap-space-3 border-b border-muted pr-space-3 pl-[80px] [.desktop-fullscreen_&]:pl-space-3"
    >
      {back}
      <div className="flex items-center gap-space-3 max-lg:hidden">
        <span aria-hidden className="h-5 border-l border-muted" />
        {heading}
      </div>
      <div className="flex-1" />
      <ReviewTabs />
      <div className="flex-1" />
      <OpenPullRequestInput className="min-w-24 shrink" />
    </div>
  ) : (
    <header className="flex flex-col gap-space-4">
      <div className="flex flex-wrap items-center justify-between gap-space-4">
        <div className="flex items-center gap-space-3">
          {back}
          <span aria-hidden className="h-5 border-l border-muted" />
          {heading}
        </div>
        <div className="flex items-center gap-space-2">
          <OpenPullRequestInput />
          <ReviewBookmarklet />
        </div>
      </div>
      <ReviewTabs />
    </header>
  )

  return (
    <main className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
      {isDesktop && !selection && header}
      <div
        className={cn(
          "flex min-h-0 w-full flex-1 flex-col",
          !selection && "px-space-5 py-space-5"
        )}
      >
        <div
          className={cn(
            "mx-auto flex min-h-0 w-full flex-1 flex-col gap-space-6",
            !selection && "max-w-6xl"
          )}
        >
          {!isDesktop && !selection && header}

          {session.data && (
            <PullRequestWorkspace
              pr={selection}
              onClose={() => changeFilters({ pr: undefined, queue: undefined })}
            >
              {(onSelect) =>
                tab === "all" ? (
                  <ReviewedPullRequests
                    page={filters.page ?? 0}
                    selected={filters.pr}
                    onSelect={(pr) => {
                      changeFilters({ pr, queue: undefined })
                      onSelect()
                    }}
                    onPageChange={(page) =>
                      changeFilters({ page: page || undefined })
                    }
                  />
                ) : (
                  <OpenPullRequests
                    key={`${tab}-${Boolean(filters.github)}`}
                    login={session.data!.login}
                    scope={
                      tab === "mine"
                        ? "mine"
                        : filters.github
                          ? "review-requested"
                          : "review-assigned"
                    }
                    filters={filters}
                    onFiltersChange={changeFilters}
                    onSelect={onSelect}
                  />
                )
              }
            </PullRequestWorkspace>
          )}
        </div>
      </div>
    </main>
  )
}
