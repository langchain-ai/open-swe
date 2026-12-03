import { useEffect } from "react"

import { createFileRoute } from "@tanstack/react-router"

import { AgentThreadPage } from "@/features/agents/components/AgentThreadPage"

export const Route = createFileRoute("/agents/$threadId")({
  staticData: { historyControls: true },
  // `subagent` is the `task` call id of a subagent to view instead of the thread.
  validateSearch: (search: Record<string, unknown>): { subagent?: string } => {
    const subagent = search["subagent"]
    return typeof subagent === "string" && subagent ? { subagent } : {}
  },
  component: AgentThreadRoute,
})

function AgentThreadRoute() {
  const { threadId } = Route.useParams()
  const { subagent } = Route.useSearch()
  const navigate = Route.useNavigate()
  useEffect(() => {
    if (!subagent) return
    return window.openSweDesktop?.onShowParentThread?.((pathname) => {
      if (window.location.pathname.replace(/\/$/, "") !== pathname) return
      void navigate({ search: {} })
    })
  }, [navigate, subagent])
  return <AgentThreadPage threadId={threadId} subagentId={subagent} />
}
