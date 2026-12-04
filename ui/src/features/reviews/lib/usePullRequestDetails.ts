import { useQueries } from "@tanstack/react-query"

import type { OpenPullRequest } from "@/lib/api"
import { expiresInBrowser } from "@/lib/query"

import { leftOpenList, pullRequestStatusQuery } from "./cache"
import { pullRequestKey } from "./status"

/**
 * Fill in the lightweight listing rows with their per-PR detail reads.
 *
 * `requested` is the window actually on screen, so only those rows cost a
 * request, and none do until the list is `active`; a row whose
 * detail read comes back null has been closed or merged elsewhere drops out
 * unless a local action retains its row until refresh.
 */
export function usePullRequestDetails(
  login: string,
  rows: OpenPullRequest[],
  requested: OpenPullRequest[],
  retained: ReadonlySet<string>,
  active: boolean
) {
  const detailQueries = useQueries({
    queries: requested.map((pr) => ({
      ...pullRequestStatusQuery(login, pr),
      enabled: active && pr.detailsLoading === true,
      ...expiresInBrowser,
      refetchOnWindowFocus: false,
      refetchOnReconnect: false,
      retry: false,
    })),
  })
  const all = rows.flatMap((pr) => {
    const index = requested.findIndex(
      (row) => row.repo === pr.repo && row.number === pr.number
    )
    const detail = detailQueries[index]
    if (leftOpenList(detail?.data) && !retained.has(pullRequestKey(pr)))
      return []
    if (detail?.data)
      return [
        {
          ...pr,
          ...detail.data,
          detailsLoading: false,
          detailsError: false,
          title: detail.data.title || pr.title,
          createdAt: detail.data.createdAt || pr.createdAt,
          updatedAt: detail.data.updatedAt || pr.updatedAt,
          assignment: pr.assignment,
        },
      ]
    return [
      {
        ...pr,
        detailsLoading: pr.detailsLoading && !detail?.isError,
        detailsError: detail?.isError,
      },
    ]
  })
  return {
    all,
    detailsLoading: detailQueries.some((detail) => detail.isFetching),
  }
}
