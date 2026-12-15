import { Button } from "@langchain/macaw-components/Button"
import { useDashboardTheme } from "@openswe/plugin-sdk/react"
import { useEffect } from "react"

import { InboxPage } from "./components/InboxPage"
import { PullRequestPage } from "./components/PullRequestPage"
import {
  pullRequestLabel,
  repositoryOf,
  supportsRepository,
} from "./lib/pullRequest"
import { useRouter } from "./lib/router"

export function App() {
  useDashboardTheme()
  const { path, route, inbox, navigate } = useRouter()
  // Newer browsers return a promise from scrollTo, which React would take for a cleanup.
  useEffect(() => {
    window.scrollTo({ top: 0 })
  }, [path])
  if (route.page === "inbox") return <InboxPage />
  if (!supportsRepository(repositoryOf(route.pr)))
    return (
      <main className="mx-auto flex max-w-6xl flex-col items-start gap-space-3 p-space-5">
        <p role="status">Design QA only supports langchain-ai/langchainplus.</p>
        <Button size="sm" onClick={() => navigate(inbox)}>
          Back to Design QA
        </Button>
      </main>
    )
  return (
    <PullRequestPage
      key={pullRequestLabel(route.pr)}
      pr={route.pr}
      runId={route.run}
      findings={route.findings}
    />
  )
}
