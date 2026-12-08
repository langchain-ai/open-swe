import { useEffect, useRef, useState } from "react"

import { IconButton } from "@langchain/macaw-components/IconButton"
import { ArrowsInSimpleIcon } from "@phosphor-icons/react/dist/ssr/ArrowsInSimple"
import { ArrowsOutSimpleIcon } from "@phosphor-icons/react/dist/ssr/ArrowsOutSimple"
import { PlusIcon } from "@phosphor-icons/react/dist/ssr/Plus"
import { XIcon } from "@phosphor-icons/react/dist/ssr/X"
import { createFileRoute, useRouter } from "@tanstack/react-router"

import { AgentThreadPage } from "@/features/agents/components/AgentThreadPage"
import { AgentsHome } from "@/features/agents/components/AgentsHome"
import { ThreadPaneDivider } from "@/features/agents/components/ThreadPaneDivider"
import { useAgentThreadTitle } from "@/features/agents/lib/queries"
import { ThreadPaneContext } from "@/features/agents/lib/threadPane"
import { ThreadSplit } from "@/features/agents/lib/threadSplit"
import { useRegisterAppCommands } from "@/lib/appCommands"
import { useSidebarCollapsed } from "@/components/sidebar-layout"
import { useSession } from "@/lib/session"
import { cn } from "@/lib/utils"

export const Route = createFileRoute("/agents/$threadId")({
  staticData: { historyControls: true },
  validateSearch: (search: Record<string, unknown>) =>
    ThreadSplit.parse(search),
  component: AgentThreadRoute,
})

function AgentThreadRoute() {
  const { threadId } = Route.useParams()
  const search = Route.useSearch()
  const navigate = Route.useNavigate()
  const router = useRouter()
  const sidebarCollapsed = useSidebarCollapsed()
  const user = useSession().data?.user_id
  const desktop =
    typeof window !== "undefined" &&
    Boolean(window.openSweDesktop?.onThreadFocus)
  const ids = desktop ? ThreadSplit.ids(threadId, search) : [threadId]
  const hasDraft = desktop && search.draft && ids.length < ThreadSplit.limit
  const panes = hasDraft ? [...ids, ThreadSplit.draftPane] : ids
  const split = panes.length > 1
  const container = useRef<HTMLDivElement>(null)
  const [narrow, setNarrow] = useState(false)
  const [dragOver, setDragOver] = useState(false)
  const draftFocused = hasDraft && search.draftFocused
  const minLayoutWidth = panes.length * ThreadSplit.minWidth
  const tiled = split && !search.expanded && !narrow
  const showOnlyDraft = hasDraft && draftFocused && !tiled
  const weights = ThreadSplit.weights(search, panes.length)
  useEffect(() => {
    const element = container.current
    if (!element) return
    const observer = new ResizeObserver(([entry]) => {
      if (entry) setNarrow(entry.contentRect.width < minLayoutWidth)
    })
    observer.observe(element)
    return () => observer.disconnect()
  }, [minLayoutWidth])

  useEffect(() => {
    if (desktop && user) ThreadSplit.save(user, threadId, search)
  }, [desktop, search, threadId, user])

  useEffect(() => {
    if (!search.subagent) return
    return window.openSweDesktop?.onShowParentThread?.((pathname) => {
      if (window.location.pathname.replace(/\/$/, "") !== pathname) return
      void navigate({ search: (prev) => ({ ...prev, subagent: undefined }) })
    })
  }, [navigate, search.subagent])

  useEffect(() => {
    return window.openSweDesktop?.onThreadFocus?.((href) => {
      const url = new URL(href, "https://robin.invalid")
      const id = /^\/agents\/([a-z\d_-]+)\/?$/i.exec(url.pathname)?.[1]
      if (!id || !ThreadSplit.validId(id)) return
      const next = ThreadSplit.parse(router.options.parseSearch(url.search))
      void navigate({
        ...ThreadSplit.location(id, ThreadSplit.ids(id, next), {
          ...next,
          draftFocused: undefined,
        }),
        replace: true,
      })
    })
  }, [navigate, router])

  const focus = (id: string, expanded = Boolean(search.expanded)) => {
    const focusDraft = id === ThreadSplit.draftPane
    const nextId = focusDraft ? threadId : id
    if (
      Boolean(draftFocused) === focusDraft &&
      nextId === threadId &&
      Boolean(search.expanded) === expanded
    )
      return
    void navigate({
      ...ThreadSplit.location(nextId, ids, {
        ...search,
        draftFocused: focusDraft ? true : undefined,
        subagent: nextId === threadId ? search.subagent : undefined,
        expanded: expanded ? true : undefined,
      }),
      replace: true,
    })
  }

  const close = (id: string) => {
    if (id === ThreadSplit.draftPane) {
      void navigate(
        ThreadSplit.location(threadId, ids, {
          subagent: search.subagent,
          widths: ThreadSplit.widthsWithout(
            search,
            panes.length,
            panes.length - 1
          ),
        })
      )
      return
    }
    const remaining = ids.filter((entry) => entry !== id)
    const next = id === threadId ? remaining[0] : threadId
    if (!next) {
      void navigate({ to: "/agents" })
      return
    }
    void navigate(
      ThreadSplit.location(next, remaining, {
        draft: search.draft,
        draftFocused: search.draftFocused,
        expanded: search.expanded,
        widths: ThreadSplit.widthsWithout(
          search,
          panes.length,
          ids.indexOf(id)
        ),
        subagent: next === threadId ? search.subagent : undefined,
      })
    )
  }

  const add = (id: string) => {
    if (ids.includes(id)) {
      focus(id)
      return
    }
    if (!ThreadSplit.validId(id) || panes.length >= ThreadSplit.limit) return
    void navigate(
      ThreadSplit.location(id, [...ids, id], { draft: search.draft })
    )
  }

  const addDraft = () => {
    void navigate(
      ThreadSplit.location(threadId, ids, {
        subagent: search.subagent,
        draft: true,
        draftFocused: true,
      })
    )
  }
  useRegisterAppCommands(
    desktop && !hasDraft && panes.length < ThreadSplit.limit
      ? [
          {
            id: "new-thread-in-split",
            label: "New thread in split view",
            group: "Workspace",
            run: addDraft,
          },
        ]
      : []
  )

  return (
    <div className="relative flex min-h-0 min-w-0 flex-1 flex-col">
      {split && (
        <div
          data-desktop-drag-region=""
          className={cn(
            "flex h-11 shrink-0 items-center gap-space-1 overflow-x-auto border-b border-muted px-space-2",
            sidebarCollapsed && "pl-48"
          )}
        >
          {panes.map((id) => (
            <ThreadSplitTab
              key={id}
              id={id}
              focused={
                draftFocused ? id === ThreadSplit.draftPane : id === threadId
              }
              onFocus={() => focus(id)}
              onClose={() => close(id)}
            />
          ))}
          {panes.length < ThreadSplit.limit && !hasDraft && (
            <IconButton
              icon={PlusIcon}
              data-no-drag=""
              label="New thread in split view"
              size="xs"
              variant="plain"
              color="secondary"
              onClick={addDraft}
            />
          )}
          {search.expanded && (
            <IconButton
              icon={ArrowsInSimpleIcon}
              label="Return to split view"
              size="xs"
              variant="plain"
              color="secondary"
              onClick={() => focus(threadId, false)}
            />
          )}
        </div>
      )}
      <div
        ref={container}
        className={cn(
          "relative min-h-0 min-w-0 flex-1",
          tiled ? "grid grid-rows-[minmax(0,1fr)]" : "flex"
        )}
        style={
          tiled
            ? { gridTemplateColumns: ThreadSplit.columns(weights) }
            : undefined
        }
        onDragOver={(event) => {
          if (
            !desktop ||
            !event.dataTransfer.types.includes(ThreadSplit.dragType) ||
            panes.length >= ThreadSplit.limit ||
            event.clientX <
              event.currentTarget.getBoundingClientRect().right - 80
          ) {
            if (dragOver) setDragOver(false)
            return
          }
          event.preventDefault()
          event.dataTransfer.dropEffect = "move"
          setDragOver(true)
        }}
        onDragLeave={(event) => {
          if (
            !(event.relatedTarget instanceof Node) ||
            !event.currentTarget.contains(event.relatedTarget)
          )
            setDragOver(false)
        }}
        onDrop={(event) => {
          setDragOver(false)
          if (
            !desktop ||
            !event.dataTransfer.types.includes(ThreadSplit.dragType) ||
            event.clientX <
              event.currentTarget.getBoundingClientRect().right - 80
          )
            return
          event.preventDefault()
          add(event.dataTransfer.getData(ThreadSplit.dragType))
        }}
      >
        {panes.map((id, index) => {
          const isDraft = id === ThreadSplit.draftPane
          const focused = draftFocused ? isDraft : threadId === id
          const shown = tiled || (showOnlyDraft ? isDraft : threadId === id)
          return (
            <section
              key={id}
              data-thread-pane={id}
              aria-label={
                isDraft ? "New thread pane" : "Thread pane " + (index + 1)
              }
              className={cn(
                "relative min-h-0 min-w-0 flex-1 flex-col",
                shown ? "flex" : "hidden",
                tiled && index > 0 && "border-l border-muted"
              )}
              onPointerDownCapture={() => {
                if (tiled && !focused) focus(id)
              }}
              onFocusCapture={() => {
                if (tiled && !focused) focus(id)
              }}
            >
              {tiled && index > 0 && (
                <ThreadPaneDivider
                  layout={container}
                  index={index}
                  weights={weights}
                  onResize={(widths) => {
                    void navigate({
                      search: { ...search, widths },
                      replace: true,
                    })
                  }}
                />
              )}
              {tiled && !isDraft && (
                <IconButton
                  icon={ArrowsOutSimpleIcon}
                  label="Expand thread pane"
                  size="xs"
                  variant="plain"
                  color="secondary"
                  className="absolute right-2 bottom-2 z-resize-handle"
                  onClick={() => focus(id, true)}
                />
              )}
              <ThreadPaneContext.Provider
                value={
                  split
                    ? {
                        focused,
                        split: tiled || !focused,
                        onExpand: () => focus(id, true),
                      }
                    : null
                }
              >
                {isDraft ? (
                  <AgentsHome
                    inSplit
                    focused={focused}
                    onThreadStarted={(newId) => {
                      const location = router.state.location
                      const active = /^\/agents\/([a-z\d_-]+)\/?$/i.exec(
                        location.pathname
                      )?.[1]
                      const liveSearch = ThreadSplit.parse(location.search)
                      if (!active || !liveSearch.draft) return
                      const openIds = ThreadSplit.ids(active, liveSearch)
                      if (openIds.length >= ThreadSplit.limit) return
                      void navigate(
                        ThreadSplit.location(
                          liveSearch.draftFocused ? newId : active,
                          [...openIds, newId],
                          {
                            widths: liveSearch.widths,
                            expanded: liveSearch.expanded,
                            subagent: liveSearch.draftFocused
                              ? undefined
                              : liveSearch.subagent,
                          }
                        )
                      )
                    }}
                  />
                ) : (
                  <AgentThreadPage
                    threadId={id}
                    ownsTitle={focused}
                    subagentId={threadId === id ? search.subagent : undefined}
                  />
                )}
              </ThreadPaneContext.Provider>
            </section>
          )
        })}
        {dragOver && (
          <div
            aria-hidden
            className="pointer-events-none absolute inset-y-0 right-0 w-20 border-l border-brand bg-brand-subtle"
          />
        )}
      </div>
    </div>
  )
}

function ThreadSplitTab({
  id,
  focused,
  onFocus,
  onClose,
}: {
  id: string
  focused: boolean
  onFocus: () => void
  onClose: () => void
}) {
  const draft = id === ThreadSplit.draftPane
  const title = useAgentThreadTitle(id)
  const label = draft ? "New thread" : title || "Thread"
  return (
    <div
      data-no-drag=""
      className={cn(
        "flex min-w-0 shrink-0 items-center rounded-md",
        focused && "bg-selected"
      )}
    >
      <button
        type="button"
        className="max-w-36 truncate px-space-2 py-space-1 text-xs text-primary"
        aria-pressed={focused}
        onClick={onFocus}
      >
        {label}
      </button>
      <IconButton
        icon={XIcon}
        size="xs"
        color="secondary"
        variant="plain"
        label={"Close pane: " + label}
        onClick={onClose}
      />
    </div>
  )
}
