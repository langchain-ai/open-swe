import type { ReactNode } from "react"
import { HeadContent, Scripts, createRootRoute } from "@tanstack/react-router"

// Robin's UI lives in LangSmith (smith-frontend/src/Pages/Robin). Deployments
// redirect page loads there (server/dashboard-redirect.ts); this page only shows
// where none is configured. The server keeps fronting the backend routes.
export const Route = createRootRoute({
  head: () => ({
    meta: [
      { charSet: "utf-8" },
      { name: "viewport", content: "width=device-width, initial-scale=1" },
      { title: "Robin" },
    ],
  }),
  shellComponent: RootDocument,
  notFoundComponent: MovedNotice,
})

export function MovedNotice() {
  return (
    <main>
      <h1>Robin has moved to LangSmith</h1>
      <p>
        Open Robin from <a href="https://smith.langchain.com">LangSmith</a>.
      </p>
    </main>
  )
}

function RootDocument({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <head>
        <HeadContent />
      </head>
      <body>
        {children}
        <Scripts />
      </body>
    </html>
  )
}
