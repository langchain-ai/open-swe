import { Badge, type BadgeProps } from "@langchain/macaw-components/Badge"
import { GitMergeIcon } from "@phosphor-icons/react/dist/ssr/GitMerge"
import { GitPullRequestIcon } from "@phosphor-icons/react/dist/ssr/GitPullRequest"

import { cn } from "@/lib/utils"
import { statusLabels } from "../lib/status"
import { usePullRequestStatus } from "../lib/usePullRequestStatus"
import { StatusPill } from "./StatusPill"

export type PullRequestState = "draft" | "open" | "merged" | "closed"

/** How each place in the UI draws a pull request's GitHub state. Macaw's badge has no purple, so merged sets it itself, as GitHub does. */
export const PULL_REQUEST_STATES = {
  draft: {
    label: "Draft",
    icon: GitPullRequestIcon,
    color: "secondary",
    badgeClassName: undefined,
    text: "text-secondary",
  },
  open: {
    label: "Open",
    icon: GitPullRequestIcon,
    color: "success",
    badgeClassName: undefined,
    text: "text-success-secondary",
  },
  merged: {
    label: "Merged",
    icon: GitMergeIcon,
    color: "secondary",
    badgeClassName: "bg-purple text-purple",
    text: "text-purple",
  },
  closed: {
    label: "Closed",
    icon: GitPullRequestIcon,
    color: "error",
    badgeClassName: undefined,
    text: "text-error-secondary",
  },
} as const satisfies Record<
  PullRequestState,
  {
    label: string
    icon: typeof GitPullRequestIcon
    color: BadgeProps["color"]
    badgeClassName: string | undefined
    text: string
  }
>

/** A pull request's GitHub state, the same pill everywhere. */
export function PullRequestStateBadge({
  state,
  size = "sm",
  className,
}: {
  state: PullRequestState
  size?: "xs" | "sm"
  className?: string
}) {
  const { label, icon, color, badgeClassName } = PULL_REQUEST_STATES[state]
  return (
    <Badge
      size={size}
      color={color}
      leftDecorator={icon}
      className={cn("shrink-0", badgeClassName, className)}
    >
      {label}
    </Badge>
  )
}

/**
 * Where an open pull request stands, in the PR list's own pills; its GitHub
 * state once it is merged or closed, or while its status is unread.
 */
export function PullRequestStatusBadges({
  repo,
  number,
  state,
  queued = false,
  size = "sm",
  compact = false,
}: {
  repo: string
  number: number
  state: PullRequestState
  queued?: boolean
  size?: "xs" | "sm"
  /** Show only the most urgent pill until the enclosing container is wide. */
  compact?: boolean
}) {
  const live = state === "open" || state === "draft"
  const status = usePullRequestStatus(repo, number, { enabled: live }).data
  if (live && status?.state === "open")
    return (
      <span
        className={cn(
          "flex shrink-0 items-center gap-space-1",
          compact &&
            "[&>*:not(:first-child)]:hidden @2xl:[&>*:not(:first-child)]:inline-flex"
        )}
      >
        {statusLabels(status).map((label) => (
          <StatusPill key={label} status={label} size={size} />
        ))}
      </span>
    )
  if (live && status)
    return <PullRequestStateBadge state={status.state} size={size} />
  if (state === "open" && queued)
    return <StatusPill status="Queued" size={size} />
  return <PullRequestStateBadge state={state} size={size} />
}
