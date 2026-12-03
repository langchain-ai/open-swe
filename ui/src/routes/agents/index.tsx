import { useEffect } from "react"

import { createFileRoute } from "@tanstack/react-router"

import { AgentsHome } from "@/features/agents/components/AgentsHome"

interface AgentsIndexSearch {
  prompt?: string
  repo?: string
  noRepo?: boolean
  project?: string
  importSetup?: boolean
}

export const Route = createFileRoute("/agents/")({
  staticData: { historyControls: true },
  validateSearch: (search: Record<string, unknown>): AgentsIndexSearch => ({
    ...(typeof search.prompt === "string" && search.prompt.trim()
      ? { prompt: search.prompt }
      : {}),
    ...(typeof search.repo === "string" && search.repo.trim()
      ? { repo: search.repo.trim() }
      : {}),
    ...(search.noRepo === true || search.noRepo === "true"
      ? { noRepo: true }
      : {}),
    ...(typeof search.project === "string" && search.project.trim()
      ? { project: search.project.trim() }
      : {}),
    ...(search.importSetup === true || search.importSetup === "true"
      ? { importSetup: true }
      : {}),
  }),
  component: AgentsIndexPage,
})

function AgentsIndexPage() {
  const { prompt, repo, noRepo, project, importSetup } = Route.useSearch()
  const navigate = Route.useNavigate()
  useEffect(() => {
    if (!prompt && !importSetup) return
    void navigate({
      search: (previous) => ({
        ...previous,
        prompt: undefined,
        importSetup: undefined,
      }),
      replace: true,
    })
  }, [navigate, prompt, importSetup])
  return (
    <AgentsHome
      key={`${repo ?? ""}:${noRepo ?? ""}:${project ?? ""}`}
      initialPrompt={prompt}
      initialProject={project}
      initialRepo={repo}
      initialNoRepo={noRepo}
      initialImportSetup={importSetup}
    />
  )
}
