import { useCallback } from "react"
import { useNavigate } from "@tanstack/react-router"
import { reportError } from "@/lib/errorReporting"
import { pendingThreadStarts } from "./pendingThreadStarts"
import { ThreadSplit } from "./threadSplit"

export function useOpenAgentThread() {
  const navigate = useNavigate()
  return useCallback(
    (id: string, options?: { pending?: boolean; preferTab?: boolean }) => {
      const open = async () => {
        const desktop = window.openSweDesktop
        const url = new URL(window.location.href)
        const current = desktop?.onThreadFocus && ThreadSplit.fromUrl(url)
        const isSplit =
          current && (current.ids.length > 1 || current.search.draft)
        if (isSplit && current) {
          if (current.ids.includes(id)) {
            await navigate(
              ThreadSplit.location(id, current.ids, {
                ...current.search,
                draftFocused: undefined,
                subagent: undefined,
              })
            )
            return
          }
          if (options?.pending) {
            if (
              current.search.draft &&
              pendingThreadStarts.read().submissionId === id
            ) {
              await navigate({
                ...ThreadSplit.location(current.threadId, current.ids, {
                  ...current.search,
                  draftFocused: true,
                }),
                replace: true,
              })
              return
            }
            const ids =
              current.ids.length + Number(Boolean(current.search.draft)) <
              ThreadSplit.limit
                ? [...current.ids, id]
                : current.ids.map((entry) =>
                    entry === current.threadId ? id : entry
                  )
            await navigate(
              ThreadSplit.location(id, ids, {
                ...current.search,
                draftFocused: undefined,
                subagent: undefined,
              })
            )
            return
          }
        }
        const href = new URL("/agents/" + encodeURIComponent(id), url).href
        if (!options?.pending && (await desktop?.focusExistingThread?.(href)))
          return
        if ((isSplit || options?.preferTab) && desktop?.openThreadTab) {
          await desktop.openThreadTab(href)
        } else if (isSplit && desktop?.openThreadWindow) {
          await desktop.openThreadWindow(href)
        } else {
          await navigate({ to: "/agents/$threadId", params: { threadId: id } })
        }
      }
      void open().catch((error: unknown) =>
        reportError({ title: "Could not open thread", error })
      )
    },
    [navigate]
  )
}
