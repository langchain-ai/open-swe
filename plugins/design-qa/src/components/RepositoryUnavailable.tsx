import { EmptyState } from "@langchain/macaw-components/EmptyState"
import { KanbanIcon } from "@phosphor-icons/react/dist/ssr/Kanban"

export function RepositoryUnavailable() {
  return (
    <EmptyState
      className="py-space-8"
      icon={KanbanIcon}
      title="Design QA can’t access langchainplus"
      description="You need GitHub access to langchain-ai/langchainplus and a Design QA repository grant. If you already have GitHub access, ask a Robin admin to check the app’s repository grant."
    />
  )
}
