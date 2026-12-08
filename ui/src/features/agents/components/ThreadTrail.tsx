import { BreadcrumbLink } from "@langchain/macaw-components/Breadcrumb"
import { IconButton } from "@langchain/macaw-components/IconButton"
import { Tooltip } from "@langchain/macaw-components/Tooltip"
import { FolderIcon } from "@phosphor-icons/react/dist/ssr/Folder"
import { Link } from "@tanstack/react-router"
import { Fragment, useContext, useState } from "react"

import { Skeleton } from "@/components/Skeleton"
import {
  useSidebarRepos,
  useTaskCoordinator,
  type AncestorThread,
} from "@/features/agents/lib/queries"
import { useSidebarPrefs } from "@/features/agents/lib/sidebarPrefs"
import { ThreadPaneContext } from "@/features/agents/lib/threadPane"
import { ThreadSplit } from "@/features/agents/lib/threadSplit"
import { useOpenAgentThread } from "@/features/agents/lib/useOpenAgentThread"
import type { AgentThread } from "@/features/agents/lib/types"
import { threadProject, useProjects } from "@/features/projects/lib/projects"
import { cn } from "@/lib/utils"

export interface ThreadFolder {
  kind: "Project" | "Repository"
  name: string
}

/** What a thread's header leads its title with: where it's filed, then the threads above it, outermost first. */
export interface ThreadLineage {
  folder?: ThreadFolder
  ancestors: ReadonlyArray<AncestorThread>
}

/** The folder the sidebar files the thread under: its project, else its repository. */
function useThreadFolder(thread?: AgentThread): ThreadFolder | undefined {
  const { prefs } = useSidebarPrefs()
  const cloudRepos = useSidebarRepos({
    ...prefs.filters,
    enabled: false,
  })
  const { projects } = useProjects()
  if (!thread) return undefined
  const project = threadProject(projects, thread)
  if (project) return { kind: "Project", name: project.name }
  const repo = thread.repoFullName.trim()
  const repoName =
    cloudRepos.data?.find(
      (candidate) =>
        !candidate.projectId &&
        candidate.repoFullName?.toLowerCase() === repo.toLowerCase()
    )?.name ?? (repo ? thread.repo || repo : undefined)
  return repoName ? { kind: "Repository", name: repoName } : undefined
}

/** The thread's folder and, for a worker, the coordinator it reports to. */
export function useThreadLineage(thread?: AgentThread): ThreadLineage {
  const folder = useThreadFolder(thread)
  const coordinator = useTaskCoordinator(thread)
  return { folder, ancestors: coordinator ? [coordinator] : [] }
}

export function ThreadFolderIcon({ kind, name }: ThreadFolder) {
  const [open, setOpen] = useState(false)
  return (
    <Tooltip title={name} side="bottom" open={open} onOpenChange={setOpen}>
      <IconButton
        color="secondary"
        variant="plain"
        size="sm"
        icon={FolderIcon}
        iconWeight="regular"
        label={`${kind}: ${name}`}
        tooltipProps={{ disabled: true }}
        className="size-7 shrink-0"
        type="button"
        onClick={(event) => {
          event.preventDefault()
          setOpen(true)
        }}
        onPointerLeave={() => setOpen(false)}
        onBlur={() => setOpen(false)}
        data-no-drag=""
      />
    </Tooltip>
  )
}

function TrailSeparator({ className }: { className?: string }) {
  return (
    <span
      aria-hidden="true"
      className={cn("font-normal text-quaternary", className)}
    >
      /
    </span>
  )
}

/**
 * A thread above this one, linked. It truncates before the title does and is
 * set like the folder: small above the title where the header stacks them,
 * title-sized beside it otherwise.
 */
function AncestorCrumb({ ancestor }: { ancestor: AncestorThread }) {
  const pane = useContext(ThreadPaneContext)
  const openThread = useOpenAgentThread()
  if (ancestor.state === "loading") {
    return <Skeleton className="h-3 w-24 shrink-[3]" />
  }
  const { thread } = ancestor
  return (["sm", "md"] as const).map((variant) => (
    <BreadcrumbLink
      key={variant}
      variant={variant}
      as={
        <Link
          to="/agents/$threadId"
          params={{ threadId: thread.id }}
          search={(prev) =>
            pane &&
            ThreadSplit.parse(prev).panes?.split(",").includes(thread.id)
              ? { ...prev, subagent: undefined, draftFocused: undefined }
              : {}
          }
          onClick={(event) => {
            if (
              !pane ||
              event.defaultPrevented ||
              event.button !== 0 ||
              event.metaKey ||
              event.ctrlKey ||
              event.shiftKey ||
              event.altKey
            )
              return
            event.preventDefault()
            openThread(thread.id)
          }}
        />
      }
      data-no-drag=""
      className={cn(
        "shrink-[3] text-tertiary hover:text-secondary",
        variant === "sm" ? "@xl:hidden" : "hidden @xl:inline-flex"
      )}
    >
      {thread.title}
    </BreadcrumbLink>
  ))
}

/**
 * The lineage leading a header's title, inside a `@container` that stacks it
 * above the title below `@xl` and sets it beside the title from there.
 */
export function ThreadTrail({ folder, ancestors }: ThreadLineage) {
  return (
    <nav
      aria-label="Breadcrumb"
      className="flex max-w-full min-w-0 shrink-[8] items-center gap-space-2 px-space-2 text-xs leading-4 text-tertiary select-none @xl:pr-space-1 @xl:text-sm @xl:leading-normal"
    >
      {folder && (
        <span
          aria-hidden="true"
          title={folder.name}
          className="max-w-40 shrink-0 cursor-default truncate @xl:max-w-60"
        >
          {folder.name}
        </span>
      )}
      {ancestors.map((ancestor, index) => (
        <Fragment
          key={
            ancestor.state === "ready" ? ancestor.thread.id : `loading-${index}`
          }
        >
          {(folder || index > 0) && <TrailSeparator />}
          <AncestorCrumb ancestor={ancestor} />
        </Fragment>
      ))}
      <TrailSeparator className="hidden @xl:inline" />
    </nav>
  )
}

export function hasTrail({ folder, ancestors }: ThreadLineage): boolean {
  return Boolean(folder) || ancestors.length > 0
}
