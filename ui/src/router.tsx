import { createRouter as createTanStackRouter } from "@tanstack/react-router"
import { setupRouterSsrQueryIntegration } from "@tanstack/react-router-ssr-query"

import { ContextNavigation } from "./lib/contextNavigation"
import { onRouterNavigation } from "./lib/perf/threadLoad"
import { makeQueryClient } from "./lib/query"
import { routeTree } from "./routeTree.gen"
import { LoadError } from "./components/LoadError"
import { reviewLocationRewrite } from "./features/reviews/reviewLocation"

export function getRouter() {
  const queryClient = makeQueryClient()
  const router = createTanStackRouter({
    routeTree,
    context: { queryClient },
    // Vite's `base`, so a build made for a mount prefix routes under it.
    basepath: import.meta.env.BASE_URL,
    rewrite: reviewLocationRewrite,
    // With a rewrite, the router treats any location whose origin isn't http(s)
    // as external and blocks navigating to it, which would block every route in
    // the desktop app's `robin://app`. Parse paths against an http origin there.
    origin:
      typeof window !== "undefined" && /^https?:\/\//.test(window.origin)
        ? window.origin
        : "http://localhost",

    scrollRestoration: ({ location }): boolean =>
      !router
        .matchRoutes(location)
        .some((match) => match.routeId === "/agents/$threadId"),
    scrollToTopSelectors: [".review-code-view"],
    defaultPreload: "intent",
    defaultErrorComponent: ({ error }) => <LoadError error={error} />,
    defaultPreloadStaleTime: 0,
  })

  ContextNavigation.for(router)
  setupRouterSsrQueryIntegration({ router, queryClient })

  // The thread-load clock starts at the navigation, not at the route mount.
  router.subscribe("onBeforeNavigate", (event) =>
    onRouterNavigation(event.toLocation.pathname, event.fromLocation?.pathname)
  )

  return router
}

declare module "@tanstack/react-router" {
  interface Register {
    router: ReturnType<typeof getRouter>
  }
  interface StaticDataRouteOption {
    /** Show the desktop Back/Forward buttons beside the sidebar toggle. */
    historyControls?: boolean
  }
}
