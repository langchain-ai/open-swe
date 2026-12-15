# Robin dashboard shell

Robin's UI moved to LangSmith (`smith-frontend/src/Pages/Robin`).
This TanStack Start app redirects page loads there (`server/dashboard-redirect.ts`), shows a moved notice where no redirect is configured, and keeps fronting the backend routes (`server/backend-proxy.ts`).
