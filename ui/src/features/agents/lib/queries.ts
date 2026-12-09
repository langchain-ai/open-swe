import {
  mergeTaskFamily,
  sidebarRefreshInterval,
  taskWorkerTopics,
  threadFamily,
} from "./sidebarThreads"
import {
  queryOptions,
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query"
import { useNavigate } from "@tanstack/react-router"

import { ThreadSplit } from "@/features/agents/lib/threadSplit"
import { useOpenAgentThread } from "./useOpenAgentThread"
import { useEffect, useRef } from "react"

import { agentsApi } from "./api"
import { pendingThreadStarts } from "./pendingThreadStarts"
import type {
  InfiniteData,
  QueryCache,
  QueryClient,
  QueryKey,
} from "@tanstack/react-query"
import type {
  ScheduleUpdateRequest,
  ThreadBrowser,
  ThreadsPage,
  ThreadsPageParams,
} from "./api"
import type {
  AgentPullRequestStatusResponse,
  AgentSchedule,
  AgentStatus,
  AgentThread,
  Chunk,
  ImageChunk,
  Message,
  ReviewPageRef,
  WorkflowApprovalStatus,
  WorkflowPushApprovalsResponse,
} from "./types"
import { pendingSenderName } from "./queuedMessages"
import type { PassageReply } from "@/features/agents/utils/passageReply"
import { useSidebarPrefsHydrated } from "./sidebarPrefs"
import type { ChatSort } from "./sidebarPrefs"
import type { SessionUser, Skill, SkillInput } from "@/lib/api"
import { pullRequestStateTopic } from "@/features/reviews/lib/cache"
import { invalidationTopic } from "@/lib/invalidations/topics"
import { api } from "@/lib/api"
import { sessionQueryOptions, useSession } from "@/lib/session"
import { optimisticUpdate } from "@/lib/optimistic"
import { useThreadListLoad } from "@/lib/perf/threadListLoad"

export const agentThreadKeys = {
  lists: ["agent-threads", "lists"] as const,
  pinned: ["agent-threads", "lists", "pinned"] as const,
  repos: (params: {
    includeResolved: boolean
    includeAutomations: boolean
    owned: boolean
    includeSlack: boolean
  }) => ["agent-threads", "lists", "repos", params] as const,
  sidebarActive: (threadId: string) =>
    ["agent-threads", "lists", "sidebar-active", threadId] as const,
  detail: (threadId: string) => ["agent-threads", threadId] as const,
  pullRequestStatus: (threadId: string) =>
    ["agent-threads", threadId, "pull-request-status"] as const,
  queuedMessages: (threadId: string) =>
    ["agent-threads", threadId, "queued-messages"] as const,
  backgroundWork: (threadId: string) =>
    ["agent-threads", threadId, "background-work"] as const,
  backgroundOutput: (threadId: string, taskId: string) =>
    ["agent-threads", threadId, "background-work", taskId, "output"] as const,
  branchDiff: (threadId: string) =>
    ["agent-threads", threadId, "branch-diff"] as const,
  workingTreeDiff: (threadId: string) =>
    ["agent-threads", threadId, "working-tree-diff"] as const,
  workflowApprovals: (threadId: string) =>
    ["agent-threads", threadId, "workflow-approvals"] as const,
  browser: (threadId: string) =>
    ["agent-threads", threadId, "browser"] as const,
  page: (params: ThreadsPageParams) =>
    ["agent-threads", "lists", "page", params] as const,
  infinitePages: (params: Omit<ThreadsPageParams, "offset">) =>
    ["agent-threads", "lists", "infinite-pages", params] as const,
}

export function invalidateAgentThreadLists(queryClient: QueryClient): void {
  void queryClient.invalidateQueries({ queryKey: agentThreadKeys.lists })
}

function patchAgentThread(
  queryClient: QueryClient,
  threadId: string,
  patch: Partial<AgentThread>,
  responseId?: string | null
): void {
  const update = (thread: AgentThread): AgentThread =>
    thread.id === threadId
      ? responseId === undefined ||
        (thread.unreadResponseId ?? null) === responseId
        ? { ...thread, ...patch }
        : thread
      : thread.taskWorkers
        ? { ...thread, taskWorkers: thread.taskWorkers.map(update) }
        : thread
  queryClient.setQueryData<AgentThread>(
    agentThreadKeys.detail(threadId),
    (prev) => (prev ? update(prev) : prev)
  )
  queryClient.setQueriesData<Array<AgentThread>>(
    { queryKey: agentThreadKeys.pinned },
    (prev) => prev?.map(update)
  )
  queryClient.setQueriesData<InfiniteData<ThreadsPage>>(
    { queryKey: ["agent-threads", "lists", "infinite-pages"] },
    (prev) =>
      prev && {
        ...prev,
        pages: prev.pages.map((page) => ({
          ...page,
          items: page.items.map(update),
        })),
      }
  )
  queryClient.setQueriesData<ThreadsPage>(
    { queryKey: ["agent-threads", "lists", "page"] },
    (prev) => prev && { ...prev, items: prev.items.map(update) }
  )
  queryClient.setQueryData<AgentThread>(
    agentThreadKeys.sidebarActive(threadId),
    (prev) => (prev ? update(prev) : prev)
  )
}

/** A thread's cached summaries, refetched when its transcript settles a turn. */
export class ThreadSummaryCache {
  constructor(
    private readonly queryClient: QueryClient,
    private readonly threadId: string
  ) {}

  reconcile(): void {
    void this.queryClient.invalidateQueries({
      queryKey: agentThreadKeys.detail(this.threadId),
      exact: true,
    })
    invalidateAgentThreadLists(this.queryClient)
  }

  /**
   * A thread page's summary. As a thread opens, its sidebar row asks for the
   * same summary under a key of its own, just before the page does. Until the
   * page holds a summary it takes that request rather than sending a copy, so
   * the response can't predate a change made since. A shared request that
   * fails or is cancelled is retried as the page's own. The sidebar never waits
   * for the page, so neither can end up waiting on the other.
   */
  static fetchForPage(
    queries: QueryCache,
    threadId: string,
    held: boolean
  ): Promise<AgentThread> {
    const sidebar = held
      ? undefined
      : queries.find<AgentThread>({
          queryKey: agentThreadKeys.sidebarActive(threadId),
          exact: true,
        })
    return sidebar && sidebar.state.fetchStatus !== "idle"
      ? sidebar.fetch().catch(() => agentsApi.getThread(threadId))
      : agentsApi.getThread(threadId)
  }
}

export function setAgentThreadStatus(
  queryClient: QueryClient,
  threadId: string,
  status: AgentStatus
): void {
  patchAgentThread(queryClient, threadId, { status })
}

export function setAgentThreadTitle(
  queryClient: QueryClient,
  threadId: string,
  title: string
): void {
  patchAgentThread(queryClient, threadId, { title })
}

function findCachedAgentThread(
  queryClient: QueryClient,
  threadId: string
): AgentThread | undefined {
  const matches = (thread: AgentThread) => thread.id === threadId
  return (
    queryClient.getQueryData<AgentThread>(agentThreadKeys.detail(threadId)) ??
    queryClient.getQueryData<AgentThread>(
      agentThreadKeys.sidebarActive(threadId)
    ) ??
    queryClient
      .getQueriesData<Array<AgentThread>>({ queryKey: agentThreadKeys.pinned })
      .flatMap(([, threads]) => threads ?? [])
      .flatMap(threadFamily)
      .find(matches) ??
    queryClient
      .getQueriesData<InfiniteData<ThreadsPage>>({
        queryKey: ["agent-threads", "lists", "infinite-pages"],
      })
      .flatMap(([, data]) => data?.pages.flatMap((page) => page.items) ?? [])
      .flatMap(threadFamily)
      .find(matches) ??
    queryClient
      .getQueriesData<ThreadsPage>({
        queryKey: ["agent-threads", "lists", "page"],
      })
      .flatMap(([, data]) => data?.items ?? [])
      .flatMap(threadFamily)
      .find(matches)
  )
}

function setAgentThreadPinned(
  queryClient: QueryClient,
  threadId: string,
  pinned: boolean
): void {
  const thread = findCachedAgentThread(queryClient, threadId)
  for (const [key] of queryClient.getQueriesData<Array<AgentThread>>({
    queryKey: agentThreadKeys.pinned,
  })) {
    queryClient.setQueryData<Array<AgentThread>>(key, (prev) => {
      if (!prev) return prev
      const isPinned = prev.some((candidate) => candidate.id === threadId)
      if (pinned) return isPinned || !thread ? prev : [...prev, thread]
      return isPinned
        ? prev.filter((candidate) => candidate.id !== threadId)
        : prev
    })
  }
}

function updateThreadPageResolved(
  page: ThreadsPage,
  params: ThreadsPageParams,
  threadId: string,
  resolved: boolean
): ThreadsPage {
  const thread = page.items.find((item) => item.id === threadId)
  if (!thread)
    return {
      ...page,
      items: page.items.map((item) =>
        item.taskWorkers
          ? {
              ...item,
              taskWorkers: item.taskWorkers.flatMap((worker) =>
                worker.id !== threadId
                  ? [worker]
                  : params.resolved != null && params.resolved !== resolved
                    ? []
                    : [{ ...worker, resolved }]
              ),
            }
          : item
      ),
    }
  if (params.resolved != null && params.resolved !== resolved) {
    return {
      ...page,
      items: page.items.filter((item) => item.id !== threadId),
      ...(page.total != null ? { total: Math.max(0, page.total - 1) } : {}),
    }
  }
  return {
    ...page,
    items: page.items.map((item) =>
      item.id === threadId ? { ...item, resolved } : item
    ),
  }
}

export type AgentThreadQuerySnapshot = [QueryKey, unknown, boolean]

function snapshotAgentThreadQueries(
  queryClient: QueryClient,
  threadId: string
): Array<AgentThreadQuerySnapshot> {
  const directKeys = [
    agentThreadKeys.detail(threadId),
    agentThreadKeys.sidebarActive(threadId),
  ]
  const direct = directKeys.map((key): AgentThreadQuerySnapshot => {
    const state = queryClient.getQueryState(key)
    return [key, state?.data, Boolean(state)]
  })
  const lists = [
    ...queryClient.getQueriesData({
      queryKey: agentThreadKeys.pinned,
    }),
    ...queryClient.getQueriesData({
      queryKey: ["agent-threads", "lists", "infinite-pages"],
    }),
    ...queryClient.getQueriesData({
      queryKey: ["agent-threads", "lists", "page"],
    }),
  ].map(([key, data]): AgentThreadQuerySnapshot => [key, data, true])
  return [...direct, ...lists]
}

export interface AgentThreadOptimisticUpdate {
  previous: Array<AgentThreadQuerySnapshot>
  optimistic: Map<QueryKey, number | undefined>
}

/** Cancel in-flight reads of a thread's caches, snapshot them, then apply. */
export async function beginAgentThreadUpdate(
  queryClient: QueryClient,
  threadId: string,
  apply: () => void
): Promise<AgentThreadOptimisticUpdate> {
  await Promise.all([
    queryClient.cancelQueries({
      queryKey: agentThreadKeys.detail(threadId),
      exact: true,
    }),
    queryClient.cancelQueries({
      queryKey: agentThreadKeys.sidebarActive(threadId),
      exact: true,
    }),
    queryClient.cancelQueries({
      queryKey: agentThreadKeys.pinned,
    }),
    queryClient.cancelQueries({
      queryKey: ["agent-threads", "lists", "infinite-pages"],
    }),
    queryClient.cancelQueries({
      queryKey: ["agent-threads", "lists", "page"],
    }),
  ])
  const previous = snapshotAgentThreadQueries(queryClient, threadId)
  apply()
  const optimistic = new Map<QueryKey, number | undefined>(
    previous.map(([key]) => [
      key,
      queryClient.getQueryState(key)?.dataUpdatedAt,
    ])
  )
  return { previous, optimistic }
}

export function restoreAgentThreadQueries(
  queryClient: QueryClient,
  { previous: snapshots, optimistic }: AgentThreadOptimisticUpdate
): void {
  for (const [key, data, existed] of snapshots) {
    if (queryClient.getQueryState(key)?.dataUpdatedAt !== optimistic.get(key)) {
      continue
    }
    if (existed) queryClient.setQueryData(key, data)
    else queryClient.removeQueries({ queryKey: key, exact: true })
  }
}

export function markAgentThreadViewed(
  queryClient: QueryClient,
  threadId: string
): void {
  patchAgentThread(queryClient, threadId, {
    viewed: true,
    viewedAt: Date.now(),
  })
}

export function useSetAgentThreadViewed() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationKey: ["agent-thread-read-state"],
    mutationFn: (vars: {
      threadId: string
      viewed: boolean
      responseId?: string | null
    }) =>
      agentsApi.setThreadViewed(vars.threadId, vars.viewed, vars.responseId),
    meta: { errorTitle: "Couldn't update thread read state" },
    onMutate: (vars) =>
      beginAgentThreadUpdate(queryClient, vars.threadId, () =>
        patchAgentThread(
          queryClient,
          vars.threadId,
          {
            viewed: vars.viewed,
            viewedAt: vars.viewed ? Date.now() : null,
          },
          vars.responseId
        )
      ),
    onSuccess: (result, vars) => {
      patchAgentThread(
        queryClient,
        vars.threadId,
        { viewed: result.viewed },
        vars.responseId
      )
      if (vars.viewed && !result.viewed) {
        void queryClient.invalidateQueries({
          queryKey: agentThreadKeys.detail(vars.threadId),
          exact: true,
        })
      }
    },
    onError: (_error, _vars, context) => {
      if (context) restoreAgentThreadQueries(queryClient, context)
    },
    onSettled: () => {
      void queryClient.invalidateQueries({
        queryKey: agentThreadKeys.lists,
        predicate: (query) => {
          const kind = query.queryKey[2]
          const params = query.queryKey[3]
          return (
            (kind === "page" || kind === "infinite-pages") &&
            typeof params === "object" &&
            params !== null &&
            "viewed" in params &&
            params.viewed != null
          )
        },
      })
    },
  })
}

/** Review pages record views through their own endpoint. */
export function markReviewViewed(
  queryClient: QueryClient,
  review: ReviewPageRef,
  threadId?: string
): void {
  if (threadId) markAgentThreadViewed(queryClient, threadId)
  api
    .markReviewViewed(review.owner, review.repo, review.number)
    .catch((error: unknown) =>
      console.warn("Could not mark the review read", { review, error })
    )
}

export function setAgentThreadResolved(
  queryClient: QueryClient,
  threadId: string,
  resolved: boolean
): void {
  const update = (thread: AgentThread): AgentThread =>
    thread.id === threadId
      ? { ...thread, resolved }
      : thread.taskWorkers
        ? { ...thread, taskWorkers: thread.taskWorkers.map(update) }
        : thread
  const cachedThread = findCachedAgentThread(queryClient, threadId)

  queryClient.setQueryData<AgentThread>(
    agentThreadKeys.detail(threadId),
    (prev) => (prev ? update(prev) : prev)
  )
  queryClient.setQueriesData<Array<AgentThread>>(
    { queryKey: agentThreadKeys.pinned },
    (prev) => prev?.map(update)
  )
  for (const [key] of queryClient.getQueriesData<InfiniteData<ThreadsPage>>({
    queryKey: ["agent-threads", "lists", "infinite-pages"],
  })) {
    const params = key[3] as Omit<ThreadsPageParams, "offset">
    queryClient.setQueryData<InfiniteData<ThreadsPage>>(key, (prev) =>
      prev
        ? {
            ...prev,
            pages: prev.pages.map((page) =>
              updateThreadPageResolved(page, params, threadId, resolved)
            ),
          }
        : prev
    )
  }
  for (const [key] of queryClient.getQueriesData<ThreadsPage>({
    queryKey: ["agent-threads", "lists", "page"],
  })) {
    const params = key[3] as ThreadsPageParams
    queryClient.setQueryData<ThreadsPage>(key, (prev) =>
      prev ? updateThreadPageResolved(prev, params, threadId, resolved) : prev
    )
  }
  if (cachedThread) {
    queryClient.setQueryData(
      agentThreadKeys.sidebarActive(threadId),
      update(cachedThread)
    )
  }
}

export function seedAgentThreadLists(
  queryClient: QueryClient,
  thread: AgentThread
): void {
  queryClient.setQueryData(agentThreadKeys.sidebarActive(thread.id), thread)
}

export const agentScheduleKeys = {
  all: ["agent-schedules"] as const,
  list: (allUsers: boolean) =>
    [...agentScheduleKeys.all, { allUsers }] as const,
}

export const agentMutationKeys = {
  pin: ["agent-threads", "pin"] as const,
  resolve: ["agent-threads", "resolve"] as const,
  updateSchedule: ["agent-schedules", "update"] as const,
  workflowDecision: (threadId: string) =>
    ["workflow-approvals", threadId, "decision"] as const,
}
const pinMutationKey = agentMutationKeys.pin

export const agentSkillKeys = {
  personal: ["agent-skills", "personal"] as const,
  organization: ["agent-skills", "organization"] as const,
}

const BUNDLED_SKILLS: Array<Skill> = [
  {
    name: "baby-sit",
    description:
      "Monitor a GitHub pull request until CI is green, diagnose failures, and rerun only evidence-backed flaky GitHub Actions jobs.",
    instructions: "",
  },
  {
    name: "migrate",
    description:
      "Bring your local Claude Code and Codex setup into Robin: sessions, instructions, skills, commands and MCP servers.",
    instructions: "",
  },
]

async function listPersonalSkills() {
  const items = []
  let offset = 0
  do {
    const page = await api.listSkills(offset)
    items.push(...page.items)
    offset = page.next_offset ?? 0
  } while (offset)
  return items
}

async function listOrganizationSkills() {
  const items: Array<Skill> = []
  let cursor: string | null = null
  let readOnly: boolean | undefined
  do {
    const page = await api.listOrganizationSkills(cursor)
    items.push(...page.items)
    cursor = page.next_cursor
    readOnly = page.read_only
  } while (cursor)
  return { items, readOnly }
}

export function usePersonalAgentSkills(enabled = true) {
  return useQuery({
    queryKey: agentSkillKeys.personal,
    queryFn: listPersonalSkills,
    staleTime: 60_000,
    enabled,
  })
}

export function useOrganizationAgentSkills(enabled = true) {
  return useQuery({
    queryKey: agentSkillKeys.organization,
    queryFn: listOrganizationSkills,
    staleTime: 60_000,
    enabled,
  })
}

export function useAgentSkills(options: { enabled?: boolean } = {}) {
  const enabled = options.enabled ?? true
  const personal = usePersonalAgentSkills(enabled)
  const organization = useOrganizationAgentSkills(enabled)
  return {
    personal: personal.data ?? [],
    organization: organization.data?.items ?? [],
    refetch: async () => {
      const [personalResult, organizationResult] = await Promise.all([
        personal.refetch(),
        organization.refetch(),
      ])
      if (personalResult.error) throw personalResult.error
      if (organizationResult.error) throw organizationResult.error
      return {
        personal: personalResult.data ?? [],
        organization: organizationResult.data?.items ?? [],
      }
    },
    data: [
      ...new Map(
        [
          ...BUNDLED_SKILLS,
          ...(personal.data ?? []),
          ...(organization.data?.items ?? []),
        ].map((skill) => [skill.name, skill])
      ).values(),
    ],
    error: personal.error ?? organization.error,
    isError: personal.isError || organization.isError,
    isLoading: personal.isLoading || organization.isLoading,
  }
}

function useSkillMutation(
  mutationFn: (vars: SkillInput & { name: string }) => Promise<Skill>,
  queryKey: ReadonlyArray<string>
) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn,
    meta: { silent: true },
    onSuccess: () => queryClient.invalidateQueries({ queryKey }),
  })
}

export function useCreateAgentSkill(organization = false) {
  return useSkillMutation(
    ({ name, ...body }) =>
      organization
        ? api.createOrganizationSkill(name, body)
        : api.createSkill(name, body),
    organization ? agentSkillKeys.organization : agentSkillKeys.personal
  )
}

export function useUpdateAgentSkill(organization = false) {
  return useSkillMutation(
    ({ name, ...body }) =>
      organization
        ? api.saveOrganizationSkill(name, body)
        : api.saveSkill(name, body),
    organization ? agentSkillKeys.organization : agentSkillKeys.personal
  )
}

export function useDeleteAgentSkill(organization = false) {
  const queryClient = useQueryClient()
  const queryKey = organization
    ? agentSkillKeys.organization
    : agentSkillKeys.personal
  return useMutation({
    mutationFn: organization ? api.deleteOrganizationSkill : api.deleteSkill,
    meta: { errorTitle: "Couldn't delete skill" },
    onSuccess: () => queryClient.invalidateQueries({ queryKey }),
  })
}

// Sidebar lists and detail reads return the same per-thread summary, so warming
// the detail cache from the already-fetched sidebar avoids a fan-out of one
// request per thread. Navigation stays instant; the real (mark-viewed) fetch
// fires only when a thread is actually opened.
export function useSeedAgentThreadDetails(
  threads: Array<AgentThread>,
  activeThreadId?: string
) {
  const queryClient = useQueryClient()

  useEffect(() => {
    for (const thread of threads.flatMap(threadFamily)) {
      if (thread.id === activeThreadId) {
        const key = agentThreadKeys.detail(thread.id)
        const detail = queryClient.getQueryData<AgentThread>(key)
        if (detail && thread.updatedAt > detail.updatedAt) {
          queryClient.setQueryData<AgentThread>(key, {
            ...detail,
            updatedAt: thread.updatedAt,
            traceUrl: thread.traceUrl,
            sandboxId: thread.sandboxId,
            sourceUrl: thread.sourceUrl,
            sourceAppUrl: thread.sourceAppUrl,
            automationId: thread.automationId,
          })
        }
        continue
      }
      // Seed as already-stale: the detail GET is what marks a thread viewed
      // server-side, so opening a seeded entry must still refetch despite the
      // detail query's `staleTime` (which exists for the optimistic seed).
      const key = agentThreadKeys.detail(thread.id)
      const detail = queryClient.getQueryData<AgentThread>(key)
      if (
        thread.threadCategory === "automation" &&
        thread.automationCanPost == null &&
        detail?.automationCanPost != null
      ) {
        queryClient.setQueryData(
          key,
          { ...thread, automationCanPost: detail.automationCanPost },
          { updatedAt: 0 }
        )
      } else {
        queryClient.setQueryData(key, thread, { updatedAt: 0 })
      }
    }
  }, [activeThreadId, queryClient, threads])
}

export const SIDEBAR_PAGE_SIZE = 25

function sidebarPageParams({
  includeAutomations,
  includeResolved,
  owned,
  includeSlack,
}: {
  includeAutomations: boolean
  includeResolved: boolean
  owned: boolean
  includeSlack: boolean
}): Omit<ThreadsPageParams, "offset"> {
  return {
    limit: SIDEBAR_PAGE_SIZE,
    hierarchy: true,
    ...(includeResolved ? {} : { resolved: false }),
    scope: includeAutomations ? "all" : "interactive",
    ...(owned ? { owned } : {}),
    ...(!includeSlack ? { excludeSources: ["slack"] } : {}),
  }
}

export function useSidebarPinnedThreads({
  enabled = true,
  measure = false,
  refetchOnMount = "always",
}: {
  enabled?: boolean
  measure?: boolean
  refetchOnMount?: boolean | "always"
} = {}) {
  const queryClient = useQueryClient()
  const { data: user } = useSession()
  const query = useQuery({
    queryKey: agentThreadKeys.pinned,
    queryFn: () =>
      agentsApi.listPinnedThreads(
        !queryClient.getQueryState(agentThreadKeys.pinned)?.dataUpdatedAt
      ),
    enabled,
    refetchOnMount,
    refetchOnWindowFocus: "always",
    refetchInterval: (current) => sidebarRefreshInterval(current.state.data),
    meta: {
      invalidatedBy: (data) => [
        ...(user?.user_id ? [invalidationTopic("threads", user.user_id)] : []),
        ...taskWorkerTopics(data as Array<AgentThread> | undefined),
      ],
    },
  })
  useThreadListLoad({
    scope: "pinned",
    identity: "pinned",
    enabled: enabled && measure,
    pending: query.isPending,
    failed: query.isError,
    items: query.data?.length ?? 0,
  })
  return query
}

export function useSidebarRepos({
  measure = false,
  includeAutomations = false,
  includeResolved = false,
  owned = false,
  includeSlack = true,
  enabled = true,
}: {
  measure?: boolean
  includeAutomations?: boolean
  includeResolved?: boolean
  owned?: boolean
  includeSlack?: boolean
  enabled?: boolean
}) {
  const { data: user } = useSession()
  const params = { includeAutomations, includeResolved, owned }
  const hydrated = useSidebarPrefsHydrated()
  const queryClient = useQueryClient()
  const reposKey = agentThreadKeys.repos({
    ...params,
    includeSlack,
  })
  const query = useQuery({
    queryKey: reposKey,
    meta: {
      invalidatedBy: [
        ...(user?.user_id ? [invalidationTopic("threads", user.user_id)] : []),
        ...(!owned && user && user.auth_provider !== "langsmith"
          ? [invalidationTopic("threads", "public")]
          : []),
      ],
    },
    queryFn: ({ queryKey }) =>
      agentsApi.listThreadRepos(
        {
          ...params,
          ...(!includeSlack ? { excludeSources: ["slack"] } : {}),
        },
        !queryClient.getQueryState(queryKey)?.dataUpdatedAt
      ),
    enabled: enabled && hydrated,
    refetchOnMount: "always",
    refetchOnWindowFocus: "always",
  })
  useThreadListLoad({
    scope: "repositories",
    identity: JSON.stringify({ ...params, includeSlack }),
    enabled: enabled && measure,
    pending: query.isPending,
    failed: query.isError,
    items: query.data?.length ?? 0,
  })
  return query
}

export function useCachedAgentThread(
  threadId?: string
): AgentThread | undefined {
  const queryClient = useQueryClient()
  return useQuery({
    ...agentThreadDetailOptions(threadId ?? "", queryClient),
    enabled: false,
  }).data
}

/** A thread's summary as the sidebar loads it when no loaded page lists it. */
function sidebarThreadOptions(threadId: string | undefined) {
  return queryOptions({
    queryKey: agentThreadKeys.sidebarActive(threadId ?? ""),
    queryFn: () => agentsApi.getThread(threadId!),
    enabled: Boolean(threadId),
    meta: {
      invalidatedBy: threadId
        ? [invalidationTopic("task-workers", threadId)]
        : [],
    },
    retry: false,
  })
}

function useFetchedSidebarThread(
  threadId: string | undefined,
  enabled: boolean
): AgentThread | undefined {
  return useQuery({
    ...sidebarThreadOptions(threadId),
    enabled: enabled && Boolean(threadId),
    refetchOnMount: "always",
    refetchOnWindowFocus: "always",
    refetchInterval: (current) =>
      sidebarRefreshInterval(current.state.data ? [current.state.data] : []),
  }).data
}

/** A thread a header links back to, such as a worker's coordinator. */
export type AncestorThread =
  | { state: "loading" }
  | { state: "ready"; thread: AgentThread }

/**
 * A worker's coordinator, or nothing for any other thread or a coordinator the
 * viewer can't read. It reads the coordinator's open-thread copy when there is
 * one and otherwise shares the sidebar's request for its row, without polling.
 */
export function useTaskCoordinator(
  thread: AgentThread | undefined
): AncestorThread | undefined {
  const membership = thread?.taskMembership
  const coordinatorId =
    membership?.role === "worker"
      ? (membership.coordinatorThreadId ?? undefined)
      : undefined
  const detail = useCachedAgentThread(coordinatorId)
  const fetched = useQuery({
    ...sidebarThreadOptions(coordinatorId),
    enabled: Boolean(coordinatorId) && !detail,
  })
  const coordinator = detail ?? fetched.data
  if (coordinator) return { state: "ready", thread: coordinator }
  return coordinatorId && fetched.isPending ? { state: "loading" } : undefined
}

/**
 * The open thread itself, for commands that act on it. It shares the page's
 * summary query, so with the page open there is one request between them.
 * With no page, such as a review chat in a closed side sheet, it loads the
 * thread itself and polls a live run as the page would.
 */
export function useActiveAgentThread(
  threadId: string | undefined
): AgentThread | undefined {
  const queryClient = useQueryClient()
  return useQuery({
    ...agentThreadDetailOptions(threadId ?? "", queryClient),
    enabled: Boolean(threadId),
  }).data
}

/**
 * The open thread's sidebar row. An open worker's row is its coordinator's:
 * listed on its own it would show unnested, as it does whenever the sidebar
 * page has not picked up a just-started worker yet.
 */
export function useSidebarActiveThread({
  activeThreadId,
  loadedThreads,
  enabled = true,
}: {
  activeThreadId?: string
  loadedThreads: Array<AgentThread>
  enabled?: boolean
}): AgentThread | undefined {
  const active = useCachedAgentThread(activeThreadId)
  const rootId =
    (active?.taskMembership?.role === "worker"
      ? active.taskMembership.coordinatorThreadId
      : null) ?? activeThreadId
  const rootDetail = useCachedAgentThread(rootId)
  const listed = loadedThreads.find(
    (thread) =>
      thread.id === rootId ||
      threadFamily(thread).some((member) => member.id === activeThreadId)
  )
  const fetched = useFetchedSidebarThread(
    rootId,
    enabled && !listed && !rootDetail
  )
  const row = listed ?? rootDetail ?? fetched ?? active
  return row && !row.concierge
    ? mergeTaskFamily(
        row,
        [rootDetail, fetched, active].flatMap((thread) =>
          thread ? [thread] : []
        )
      )
    : undefined
}

function useSidebarThreadPages(
  params: Omit<ThreadsPageParams, "offset">,
  enabled: boolean
) {
  const hydrated = useSidebarPrefsHydrated()
  const query = useInfiniteThreadsPages(params, {
    enabled: enabled && hydrated,
    pollWhileRunning: true,
  })
  useThreadListLoad({
    scope: params.project || params.repo ? "folder" : "recents",
    identity: JSON.stringify(params),
    enabled,
    pending: query.isPending,
    failed: query.isError,
    items: query.data?.pages.flatMap((page) => page.items).length ?? 0,
  })
  return {
    items: query.data?.pages.flatMap((page) => page.items) ?? [],
    hasMore: query.hasNextPage,
    isFetchingNextPage: query.isFetchingNextPage,
    isPending: query.isPending,
    isError: query.isError,
    error: query.error,
    refetch: query.refetch,
    fetchNextPage: () => void query.fetchNextPage(),
  }
}

/** Exported so the head-script warmup can be tested against the real request. */
export function sidebarRecentsParams({
  repoMode,
  includeAutomations = false,
  includeResolved = false,
  owned = false,
  includeSlack = true,
  sort = "created",
}: {
  repoMode: boolean
  includeAutomations?: boolean
  includeResolved?: boolean
  owned?: boolean
  includeSlack?: boolean
  sort?: ChatSort
}): Omit<ThreadsPageParams, "offset"> {
  return {
    ...sidebarPageParams({
      includeAutomations,
      includeResolved,
      owned,
      includeSlack,
    }),
    ...(repoMode ? { ownerless: true } : {}),
    sortBy: sort === "created" ? "created_at" : "updated_at",
  }
}

export function useSidebarRecents({
  repoMode,
  includeAutomations = false,
  includeResolved = false,
  owned = false,
  includeSlack = true,
  sort = "created",
  enabled = true,
}: {
  repoMode: boolean
  includeAutomations?: boolean
  includeResolved?: boolean
  owned?: boolean
  includeSlack?: boolean
  sort?: ChatSort
  enabled?: boolean
}) {
  return useSidebarThreadPages(
    sidebarRecentsParams({
      repoMode,
      includeAutomations,
      includeResolved,
      owned,
      includeSlack,
      sort,
    }),
    enabled
  )
}

export function useSidebarRepoThreads({
  repoFullName,
  projectId = null,
  includeAutomations = false,
  includeResolved = false,
  owned = false,
  includeSlack = true,
  sort = "created",
  enabled = true,
}: {
  repoFullName: string | null
  /** A project folder lists the project's threads instead of the repository's. */
  projectId?: string | null
  includeAutomations?: boolean
  includeResolved?: boolean
  owned?: boolean
  includeSlack?: boolean
  sort?: ChatSort
  enabled?: boolean
}) {
  return useSidebarThreadPages(
    {
      ...sidebarPageParams({
        includeAutomations,
        includeResolved,
        owned,
        includeSlack,
      }),
      ...(projectId
        ? { project: projectId }
        : repoFullName
          ? { repo: repoFullName }
          : {}),
      sortBy: sort === "created" ? "created_at" : "updated_at",
    },
    enabled && Boolean(projectId || repoFullName)
  )
}

// Run costs land through a deferred refresh 15s+ after a run ends (see
// `agent_cost._RETRY_DELAYS_SECONDS`), after the running-state poll has stopped.
const RUN_COST_REFETCH_DELAYS_MS = [20_000, 60_000, 120_000]

function agentThreadDetailOptions(threadId: string, queryClient: QueryClient) {
  return queryOptions({
    queryKey: agentThreadKeys.detail(threadId),
    queryFn: async ({ queryKey }) => {
      const thread = await ThreadSummaryCache.fetchForPage(
        queryClient.getQueryCache(),
        threadId,
        queryClient.getQueryData(queryKey) !== undefined
      )
      const cached = queryClient.getQueryData<AgentThread>(queryKey)
      const pendingMessages = cached?.pendingMessages
      if (!pendingMessages?.length) return thread
      return { ...thread, pendingMessages }
    },
    // Server truth heartbeat while a run is live. The SDK's SSE transport does
    // not reconnect once a custom `fetch` is supplied (it needs the dashboard
    // session cookie), so a dropped event stream must not leave the view, or
    // its stop button, believing the run already ended. With no page open, the
    // shell's observer is what keeps the sidebar row fresh. Every fetch
    // restarts each observer's timer, so the page and the shell poll as one.
    refetchInterval: (current) =>
      current.state.data?.status === "running" ||
      current.state.data?.waitingForDelegatedWork
        ? 3000
        : current.state.data?.pendingWorkflowApproval
          ? 30_000
          : false,
    // Lets the optimistic detail seeded by `AgentsHome` survive until the
    // proxied run.start stamps the server-side thread; an immediate refetch
    // would 404 and replace the seeded view with a load error.
    staleTime: 30_000,
  })
}

export function useAgentThreadTitle(threadId: string) {
  return useQuery({
    queryKey: agentThreadKeys.detail(threadId),
    enabled: false,
    select: (thread: AgentThread) => thread.title,
  }).data
}

export function useAgentThread(threadId: string, active = true) {
  const queryClient = useQueryClient()
  const query = useQuery(agentThreadDetailOptions(threadId, queryClient))

  const { mutate: setViewed } = useSetAgentThreadViewed()
  const readVisit = useRef<{
    threadId: string
    status: string
    responseId: string | null
  } | null>(null)
  useEffect(() => {
    const readVisibleThread = () => {
      const thread = query.data
      if (!active) {
        readVisit.current = null
        return
      }
      if (!thread || document.visibilityState === "hidden") return
      const previous = readVisit.current
      readVisit.current = {
        threadId,
        status: thread.status,
        responseId: thread.unreadResponseId ?? null,
      }
      const opened = previous?.threadId !== threadId
      const completed =
        previous?.status === "running" && thread.status !== "running"
      if (
        (opened ||
          completed ||
          previous?.responseId !== (thread.unreadResponseId ?? null)) &&
        thread.status !== "running" &&
        !thread.viewed
      ) {
        setViewed({
          threadId,
          viewed: true,
          responseId: thread.unreadResponseId ?? null,
        })
      }
    }
    readVisibleThread()
    document.addEventListener("visibilitychange", readVisibleThread)
    return () =>
      document.removeEventListener("visibilitychange", readVisibleThread)
  }, [threadId, query.data, setViewed, active])

  const isRunning = query.data?.status === "running"
  const { refetch } = query
  const wasRunning = useRef(isRunning)
  useEffect(() => {
    const settled = wasRunning.current && !isRunning
    wasRunning.current = isRunning
    if (!settled) return
    const timers = RUN_COST_REFETCH_DELAYS_MS.map((delay) =>
      window.setTimeout(() => void refetch(), delay)
    )
    return () => timers.forEach(window.clearTimeout)
  }, [isRunning, refetch])

  return query
}

/**
 * The query a thread's pull request health lives in. The sidebar observes the same
 * query from cache, and a query keeps the options its latest observer set, so every
 * observer spreads these to keep its invalidation topics.
 */
export function agentThreadPullRequestStatusQuery(threadId: string) {
  return {
    queryKey: agentThreadKeys.pullRequestStatus(threadId),
    queryFn: () => agentsApi.getThreadPullRequestStatus(threadId),
    meta: {
      invalidatedBy: (data: unknown) =>
        (
          (data as AgentPullRequestStatusResponse | undefined)?.pullRequests ??
          []
        ).flatMap(({ repoFullName, number }) =>
          repoFullName && number !== null
            ? [pullRequestStateTopic({ repo: repoFullName, number })]
            : []
        ),
    },
  } as const
}

export function useAgentThreadPullRequestStatus(
  threadId: string,
  enabled: boolean
) {
  return useQuery({
    ...agentThreadPullRequestStatusQuery(threadId),
    enabled: enabled && Boolean(threadId),
    staleTime: 15_000,
    // GitHub reports no CI changes to Robin, so the poll is how CI and what GitHub
    // works out on its own (mergeability) show; everything GitHub does report
    // arrives on each pull request's state topic at once.
    refetchInterval: 30_000,
    refetchOnWindowFocus: "always",
    retry: false,
  })
}

export function useAgentThreadQueuedMessages(threadId: string) {
  return useQuery({
    queryKey: agentThreadKeys.queuedMessages(threadId),
    queryFn: () => agentsApi.getThreadQueuedMessages(threadId),
    enabled: Boolean(threadId),
    meta: { invalidatedBy: [invalidationTopic("thread-queues", threadId)] },
  })
}

// Each read mints a new act link, and a new link reloads the framed page. The
// thread's runs invalidate the browser as they start and first browse, so a
// read keeps the link it has for the same window until shortly before it
// expires, and that is also when a stale link is refetched.
const BROWSER_LINK_REFRESH_MARGIN_MS = 5 * 60_000

function linkExpiresIn(browser: ThreadBrowser) {
  return Date.parse(browser.expires_at) - Date.now()
}

function keepActLink(
  current: ThreadBrowser | undefined,
  fetched: ThreadBrowser
): ThreadBrowser {
  if (
    !current ||
    new URL(current.act_url).origin !== new URL(fetched.act_url).origin ||
    linkExpiresIn(current) <= BROWSER_LINK_REFRESH_MARGIN_MS
  )
    return fetched
  return {
    ...fetched,
    act_url: current.act_url,
    expires_at: current.expires_at,
  }
}

export function useAgentThreadBrowser(threadId: string, enabled: boolean) {
  return useQuery({
    queryKey: agentThreadKeys.browser(threadId),
    queryFn: async ({ client, queryKey }) =>
      keepActLink(
        client.getQueryData<ThreadBrowser>(queryKey),
        await agentsApi.getThreadBrowser(threadId)
      ),
    enabled: enabled && Boolean(threadId),
    retry: false,
    staleTime: (query) =>
      query.state.data
        ? Math.max(
            linkExpiresIn(query.state.data) - BROWSER_LINK_REFRESH_MARGIN_MS,
            0
          )
        : 0,
    meta: { invalidatedBy: [invalidationTopic("thread-browsers", threadId)] },
  })
}

// Opening creates a browser and a window, so the panel waits for them rather
// than showing one that isn't there yet.
export function useOpenAgentThreadBrowser(threadId: string) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: () => agentsApi.openThreadBrowser(threadId),
    meta: { errorTitle: "Couldn't open the browser" },
    onSuccess: (browser) =>
      queryClient.setQueryData(agentThreadKeys.browser(threadId), browser),
  })
}

export function useAgentThreadBackgroundWork(threadId: string) {
  return useQuery({
    queryKey: agentThreadKeys.backgroundWork(threadId),
    queryFn: () => agentsApi.getThreadBackgroundWork(threadId),
    enabled: Boolean(threadId),
    // Nothing is published when an event listener expires, so refetch then.
    refetchInterval: (query) => {
      const expiries = (query.state.data?.listeners ?? []).map(
        (listener) => listener.expires_at * 1000 - Date.now()
      )
      return expiries.length > 0
        ? Math.max(Math.min(...expiries), 1_000)
        : false
    },
    meta: {
      invalidatedBy: [invalidationTopic("thread-background-work", threadId)],
    },
  })
}

/** Output is not pushed, so it is polled while someone reads it. */
export function useAgentThreadBackgroundOutput(
  threadId: string,
  taskId: string,
  enabled: boolean
) {
  return useQuery({
    queryKey: agentThreadKeys.backgroundOutput(threadId, taskId),
    queryFn: () => agentsApi.getThreadBackgroundOutput(threadId, taskId),
    enabled,
    refetchInterval: 5_000,
    retry: false,
  })
}

export function useAgentThreadBranchDiff(threadId: string, enabled: boolean) {
  return useQuery({
    queryKey: agentThreadKeys.branchDiff(threadId),
    queryFn: () => agentsApi.getThreadBranchDiff(threadId),
    enabled,
    staleTime: 30_000,
    retry: false,
  })
}

export function useAgentThreadWorkingTreeDiff(
  threadId: string,
  enabled: boolean,
  pollWhileRunning = false
) {
  const query = useQuery({
    queryKey: agentThreadKeys.workingTreeDiff(threadId),
    queryFn: () => agentsApi.getThreadWorkingTreeDiff(threadId),
    enabled: enabled && Boolean(threadId),
    staleTime: 30_000,
    refetchInterval: pollWhileRunning
      ? 3000
      : (current) => (current.state.data?.status === "ready" ? false : 3000),
    retry: false,
  })

  const { refetch } = query
  const previous = useRef({ enabled: false, pollWhileRunning })
  useEffect(() => {
    const was = previous.current
    previous.current = { enabled, pollWhileRunning }
    if (was.enabled && was.pollWhileRunning && enabled && !pollWhileRunning) {
      const timers = [0, 1000, 3000].map((delay) =>
        window.setTimeout(() => void refetch(), delay)
      )
      return () => timers.forEach(window.clearTimeout)
    }
    if (!was.enabled && enabled && !pollWhileRunning) void refetch()
  }, [enabled, pollWhileRunning, refetch])

  return query
}

export function useWorkflowApprovals(
  threadId: string,
  { pollWhileActive = false }: { pollWhileActive?: boolean } = {}
) {
  const query = useQuery({
    queryKey: agentThreadKeys.workflowApprovals(threadId),
    queryFn: () => agentsApi.listWorkflowApprovals(threadId),
    enabled: Boolean(threadId),
    staleTime: (current) =>
      pollWhileActive ||
      current.state.data?.approvals.some(
        (approval) => approval.status === "pending"
      )
        ? 0
        : 60_000,
    refetchInterval: (current) =>
      pollWhileActive
        ? 3000
        : current.state.data?.approvals.some(
              (approval) => approval.status === "pending"
            )
          ? 30_000
          : false,
    retry: false,
  })
  const previous = useRef({ threadId, pollWhileActive })
  const refetch = query.refetch
  useEffect(() => {
    const was = previous.current
    previous.current = { threadId, pollWhileActive }
    if (was.threadId === threadId && was.pollWhileActive && !pollWhileActive)
      void refetch()
  }, [threadId, pollWhileActive, refetch])
  return query
}

export function useWorkflowApprovalDecision(threadId: string) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationKey: agentMutationKeys.workflowDecision(threadId),
    mutationFn: (vars: {
      fingerprint: string
      decision: "approve" | "reject"
    }) =>
      vars.decision === "approve"
        ? agentsApi.approveWorkflowPush(threadId, vars.fingerprint)
        : agentsApi.rejectWorkflowPush(threadId, vars.fingerprint),
    meta: { errorTitle: "Couldn't record workflow push decision" },
    onMutate: async (vars) => {
      const status: WorkflowApprovalStatus =
        vars.decision === "approve" ? "approved" : "rejected"
      return {
        undo: await optimisticUpdate<WorkflowPushApprovalsResponse>(
          queryClient,
          agentThreadKeys.workflowApprovals(threadId),
          (prev) => ({
            ...prev,
            approvals: prev.approvals.map((approval) =>
              approval.fingerprint === vars.fingerprint
                ? { ...approval, status }
                : approval
            ),
          })
        ),
      }
    },
    onError: (_error, _vars, context) => context?.undo(),
    onSettled: () => {
      void queryClient.invalidateQueries({
        queryKey: agentThreadKeys.workflowApprovals(threadId),
      })
      void queryClient.invalidateQueries({
        queryKey: agentThreadKeys.detail(threadId),
      })
      invalidateAgentThreadLists(queryClient)
    },
  })
}

/** The viewer's automations and admins' ones; `allUsers` (admins only) adds every member's. */
export function useAgentSchedules({ allUsers = false } = {}) {
  return useQuery({
    queryKey: agentScheduleKeys.list(allUsers),
    queryFn: () => agentsApi.listSchedules(allUsers),
  })
}

export function useCreateAgentSchedule() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: agentsApi.createSchedule,
    meta: { errorTitle: "Couldn't create automation" },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: agentScheduleKeys.all })
    },
  })
}

export function useUpdateAgentSchedule() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationKey: agentMutationKeys.updateSchedule,
    mutationFn: (vars: { scheduleId: string; body: ScheduleUpdateRequest }) =>
      agentsApi.updateSchedule(vars.scheduleId, vars.body),
    meta: { errorTitle: "Couldn't update automation" },
    onMutate: async (vars) => {
      const { enabled } = vars.body
      if (enabled == null) return undefined
      const undos = await Promise.all(
        queryClient
          .getQueriesData<Array<AgentSchedule>>({
            queryKey: agentScheduleKeys.all,
          })
          .map(([queryKey]) =>
            optimisticUpdate<Array<AgentSchedule>>(
              queryClient,
              queryKey,
              (prev) =>
                prev.map((schedule) =>
                  schedule.id === vars.scheduleId
                    ? { ...schedule, enabled }
                    : schedule
                )
            )
          )
      )
      return { undo: () => undos.forEach((undo) => undo()) }
    },
    onError: (_error, _vars, context) => context?.undo(),
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: agentScheduleKeys.all })
    },
  })
}

export function useTriggerAgentSchedule() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: agentsApi.triggerSchedule,
    meta: { errorTitle: "Couldn't run automation" },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: agentScheduleKeys.all })
      invalidateAgentThreadLists(queryClient)
    },
  })
}

export function useDeleteAgentSchedule() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: agentsApi.deleteSchedule,
    meta: { errorTitle: "Couldn't delete automation" },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: agentScheduleKeys.all })
    },
  })
}

export interface CreateAgentThreadVariables {
  visibility?: "public" | "private"
  prompt: string
  images?: Array<ImageChunk>
  /** Id the run was started with, shared with the graph's HumanMessage. */
  client_message_id?: string
  repo?: string | null
  repo_explicitly_none?: boolean
  model_id?: string | null
  effort?: string | null
}

/**
 * Build the placeholder thread shown the instant a run is started from the
 * home page — before the server has stamped the thread record. Seeded into
 * the detail + list caches by `AgentsHome` so the `$threadId` route renders
 * immediately (the 30s `staleTime` keeps it from refetching into a 404), then
 * reconciled to server truth by the list's running refetch + the stream's
 * `onCreated` / `onCompleted` invalidations.
 */
export function optimisticThread(
  threadId: string,
  vars: CreateAgentThreadVariables,
  options: {
    /** Who started it: the thread's owner, and the sender of its prompt. */
    owner?: SessionUser | null
    /** When the prompt was sent, so every placeholder built for it agrees. */
    sentAt?: number
  } = {}
): AgentThread {
  const now = options.sentAt ?? Date.now()
  const owner = options.owner
  const senderName = owner
    ? pendingSenderName([], owner.login, owner.display_name || undefined)
    : undefined
  const text = vars.prompt.trim()
  const repoFullName = vars.repo ?? ""
  const chunks: Array<Chunk> = [
    ...(vars.images ?? []),
    ...(text ? [{ kind: "text", text } satisfies Chunk] : []),
  ]
  const message: Message = {
    id: vars.client_message_id ?? `optimistic-user-${threadId}`,
    author: "user",
    timestamp: new Date(now).toISOString(),
    ...(senderName ? { structuredSenderName: senderName } : {}),
    chunks,
  }
  return {
    id: threadId,
    ...(owner ? { ownerLogin: owner.login, ownerId: owner.user_id } : {}),
    visibility: vars.visibility ?? "public",
    title: text.slice(0, 80) || "New agent",
    repo: repoFullName.split("/")[1] ?? "",
    repoFullName,
    branch: "main",
    model: vars.model_id ?? "Default",
    effort: vars.effort ?? null,
    source: "dashboard",
    status: "running",
    viewed: true,
    viewedAt: now,
    createdAt: now,
    updatedAt: now,
    traceUrl: null,
    sandboxId: null,
    messages: chunks.length > 0 ? [message] : [],
    // The thread page reads the transcript from its own source, which starts
    // empty while it hydrates. Carrying the prompt as a pending message keeps
    // it on screen across the handoff; the source drops it again as soon as it
    // has the message under the same id. Its run has already started.
    pendingMessages:
      chunks.length > 0
        ? [
            {
              id: message.id,
              content: text,
              images: vars.images,
              createdAt: now,
              status: "sent",
            },
          ]
        : [],
  }
}

export interface SendAgentMessageVariables {
  local_access_bridge_id?: string
  content: string
  images?: Array<ImageChunk>
  /** Passages the person replied to, each with its context and their comment. */
  replies?: Array<PassageReply>
  model_id?: string | null
  effort?: string | null
  model_selection_changed?: boolean
  inherit_model_selection?: boolean
  client_message_id?: string
  /** Queue behind the live run instead of steering it. */
  enqueue?: boolean
  /** The queued message this send steers with; its mentions were notified when it queued. */
  promoted_message_id?: string
}

export function useCancelAgentThread(threadId: string) {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: () => agentsApi.cancelThread(threadId),
    meta: { errorTitle: "Couldn't stop the run" },
    onSuccess: (thread) => {
      queryClient.setQueryData(agentThreadKeys.detail(threadId), thread)
      invalidateAgentThreadLists(queryClient)
    },
  })
}

export function useAdminCancelAgentThread() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: (threadId: string) => agentsApi.adminCancelThread(threadId),
    meta: { errorTitle: "Couldn't cancel thread" },
    onSuccess: (thread) => {
      queryClient.setQueryData(agentThreadKeys.detail(thread.id), thread)
      invalidateAgentThreadLists(queryClient)
    },
  })
}

export function useDeleteAgentThread() {
  const queryClient = useQueryClient()
  const navigate = useNavigate()

  return useMutation({
    mutationFn: (threadId: string) => agentsApi.deleteThread(threadId),
    meta: { errorTitle: "Couldn't delete thread" },
    onSuccess: (_, threadId) => {
      pendingThreadStarts.remove(threadId)
      queryClient.removeQueries({ queryKey: agentThreadKeys.detail(threadId) })
      invalidateAgentThreadLists(queryClient)
      const location = ThreadSplit.fromUrl(new URL(window.location.href))
      const focused = location?.threadId
      if (window.openSweDesktop?.onThreadFocus) {
        const user = queryClient.getQueryData(sessionQueryOptions.queryKey)
        if (user?.user_id) ThreadSplit.forget(user.user_id, threadId)
      }
      if (location && focused && window.openSweDesktop?.onThreadFocus) {
        const { ids, search } = location
        if (ids.length > 1 && ids.includes(threadId)) {
          const remaining = ids.filter((id) => id !== threadId)
          const next = focused === threadId ? remaining[0] : focused
          if (next) {
            void navigate(
              ThreadSplit.location(next, remaining, {
                ...search,
                widths: ThreadSplit.widthsWithout(
                  search,
                  ids.length + Number(Boolean(search.draft)),
                  ids.indexOf(threadId)
                ),
                subagent: next === focused ? search.subagent : undefined,
              })
            )
            return
          }
        }
      }
      if (focused === threadId) {
        navigate({ to: "/agents" })
      }
    },
  })
}

export function useShareThread() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: (threadId: string) => agentsApi.shareThread(threadId),
    meta: { errorTitle: "Couldn't share thread" },
    onSuccess: async (thread) => {
      await Promise.all([
        queryClient.cancelQueries({
          queryKey: agentThreadKeys.detail(thread.id),
          exact: true,
        }),
        queryClient.cancelQueries({
          queryKey: agentThreadKeys.sidebarActive(thread.id),
          exact: true,
        }),
      ])
      storeAgentThread(queryClient, thread)
      invalidateAgentThreadLists(queryClient)
    },
  })
}

export function useContinueThreadPrivately() {
  const queryClient = useQueryClient()
  const openAgentThread = useOpenAgentThread()

  return useMutation({
    mutationFn: (threadId: string) =>
      agentsApi.continueThreadPrivately(threadId),
    meta: { errorTitle: "Couldn't continue thread privately" },
    onSuccess: (thread) => {
      queryClient.setQueryData(agentThreadKeys.detail(thread.id), thread)
      invalidateAgentThreadLists(queryClient)
      openAgentThread(thread.id)
    },
  })
}

/**
 * Store a mutation's summary of a thread. Only a thread's own read attaches its
 * task (`attach_task_workers`), so a summary without one keeps the cached copy's.
 */
export function storeAgentThread(
  queryClient: QueryClient,
  thread: AgentThread
): void {
  const withCachedTask = (cached: AgentThread | undefined): AgentThread =>
    cached
      ? {
          taskMembership: cached.taskMembership,
          taskWorkers: cached.taskWorkers,
          waitingForDelegatedWork: cached.waitingForDelegatedWork,
          ...thread,
        }
      : thread
  queryClient.setQueryData(agentThreadKeys.detail(thread.id), withCachedTask)
  queryClient.setQueryData(
    agentThreadKeys.sidebarActive(thread.id),
    withCachedTask
  )
}

export function usePinAgentThread() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationKey: pinMutationKey,
    mutationFn: (vars: { threadId: string; pinned: boolean }) =>
      agentsApi.pinThread(vars.threadId, vars.pinned),
    meta: { errorTitle: "Couldn't pin or unpin thread" },
    onMutate: (vars) =>
      beginAgentThreadUpdate(queryClient, vars.threadId, () =>
        setAgentThreadPinned(queryClient, vars.threadId, vars.pinned)
      ),
    onError: (_error, _vars, context) => {
      if (context) restoreAgentThreadQueries(queryClient, context)
    },
    onSettled: () => {
      // A refetch while another pin is in flight would drop its optimistic row.
      if (queryClient.isMutating({ mutationKey: pinMutationKey }) === 1) {
        invalidateAgentThreadLists(queryClient)
      }
    },
  })
}

export function useReorderPinnedThreads() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: (threadIds: Array<string>) =>
      agentsApi.reorderPinnedThreads(threadIds),
    meta: { errorTitle: "Couldn't reorder pinned threads" },
    onMutate: async (threadIds) => ({
      undo: await optimisticUpdate<Array<AgentThread>>(
        queryClient,
        agentThreadKeys.pinned,
        (threads) => {
          const positions = new Map(threadIds.map((id, index) => [id, index]))
          return [...threads].sort(
            (left, right) =>
              (positions.get(left.id) ?? threadIds.length) -
              (positions.get(right.id) ?? threadIds.length)
          )
        }
      ),
    }),
    onError: (_error, _vars, context) => context?.undo(),
    onSettled: () =>
      queryClient.invalidateQueries({ queryKey: agentThreadKeys.pinned }),
  })
}

export function useReorderSidebarThreads(scope: {
  project?: string
  repo?: string
  ownerless?: boolean
}) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (threadIds: Array<string>) =>
      agentsApi.reorderSidebarThreads({ ...scope, thread_ids: threadIds }),
    meta: { errorTitle: "Couldn't reorder chats" },
    onMutate: async (threadIds) => {
      const undo = await Promise.all(
        queryClient
          .getQueriesData<InfiniteData<ThreadsPage>>({
            queryKey: ["agent-threads", "lists", "infinite-pages"],
            predicate: (query) => {
              const params = query.queryKey[3] as ThreadsPageParams | undefined
              return Boolean(
                params &&
                params.project === scope.project &&
                params.repo === scope.repo &&
                Boolean(params.ownerless) === Boolean(scope.ownerless)
              )
            },
          })
          .map(([key]) =>
            optimisticUpdate<InfiniteData<ThreadsPage>>(
              queryClient,
              key,
              (data) => {
                const positions = new Map(
                  threadIds.map((id, index) => [id, index])
                )
                const items = data.pages
                  .flatMap((page) => page.items)
                  .sort(
                    (a, b) =>
                      (positions.get(a.id) ?? threadIds.length) -
                      (positions.get(b.id) ?? threadIds.length)
                  )
                let offset = 0
                return {
                  ...data,
                  pages: data.pages.map((page) => {
                    const next = {
                      ...page,
                      items: items.slice(offset, offset + page.items.length),
                    }
                    offset += page.items.length
                    return next
                  }),
                }
              }
            )
          )
      )
      return { undo: () => undo.forEach((restore) => restore()) }
    },
    onError: (_error, _vars, context) => context?.undo(),
    onSettled: () => invalidateAgentThreadLists(queryClient),
  })
}

export function useRenameAgentThread() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: (vars: { threadId: string; title: string }) =>
      agentsApi.renameThread(vars.threadId, vars.title),
    meta: { errorTitle: "Couldn't rename thread" },
    onMutate: (vars) =>
      beginAgentThreadUpdate(queryClient, vars.threadId, () =>
        setAgentThreadTitle(queryClient, vars.threadId, vars.title)
      ),
    onError: (_error, _vars, context) => {
      if (context) restoreAgentThreadQueries(queryClient, context)
    },
    onSuccess: (thread) => storeAgentThread(queryClient, thread),
    onSettled: () => invalidateAgentThreadLists(queryClient),
  })
}

export function useResolveAgentThread() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationKey: agentMutationKeys.resolve,
    mutationFn: (vars: { threadId: string; resolved: boolean }) =>
      agentsApi.resolveThread(vars.threadId, vars.resolved),
    meta: { errorTitle: "Couldn't archive or restore thread" },
    onMutate: (vars) =>
      beginAgentThreadUpdate(queryClient, vars.threadId, () =>
        setAgentThreadResolved(queryClient, vars.threadId, vars.resolved)
      ),
    onError: (_error, _vars, context) => {
      if (context) restoreAgentThreadQueries(queryClient, context)
    },
    onSuccess: (thread) => storeAgentThread(queryClient, thread),
    onSettled: () => invalidateAgentThreadLists(queryClient),
  })
}

export function useInfiniteThreadsPages(
  params: Omit<ThreadsPageParams, "offset">,
  options: {
    enabled?: boolean
    staleWhileRevalidate?: boolean
    pollWhileRunning?: boolean
  } = {}
) {
  const queryClient = useQueryClient()
  const { data: user } = useSession()
  const pagesKey = agentThreadKeys.infinitePages(params)
  const pagesQuery = useInfiniteQuery({
    queryKey: pagesKey,
    queryFn: ({ pageParam, queryKey }) =>
      agentsApi.listThreadsPage(
        { ...params, offset: pageParam },
        !queryClient.getQueryState(queryKey)?.dataUpdatedAt
      ),
    meta: {
      invalidatedBy: (data) => [
        ...(user?.user_id ? [invalidationTopic("threads", user.user_id)] : []),
        ...(!params.owned && user && user.auth_provider !== "langsmith"
          ? [invalidationTopic("threads", "public")]
          : []),
        ...taskWorkerTopics(
          (data as InfiniteData<ThreadsPage> | undefined)?.pages.flatMap(
            (page) => page.items
          )
        ),
      ],
    },
    initialPageParam: 0,
    getNextPageParam: (page) =>
      page.hasMore ? page.offset + page.items.length : undefined,
    enabled: options.enabled,
    ...(options.staleWhileRevalidate
      ? {
          staleTime: 30_000,
          gcTime: Infinity,
          refetchOnWindowFocus: true,
        }
      : {}),
  })
  const refreshPages =
    pagesQuery.data?.pages.filter((page) =>
      sidebarRefreshInterval(page.items)
    ) ?? []
  const pollOffsets =
    refreshPages.length > 0
      ? [...new Set([0, ...refreshPages.map((page) => page.offset)])]
      : []
  const idleRefreshedAt = useRef(0)
  const discoverIdlePages = () => {
    if (Date.now() - idleRefreshedAt.current < 30_000) return false
    idleRefreshedAt.current = Date.now()
    return true
  }
  const refreshInterval = sidebarRefreshInterval(
    refreshPages.flatMap((page) => page.items)
  )
  useQuery({
    queryKey: ["agent-thread-page-poll", params, pollOffsets],
    queryFn: async () => {
      const offsets = discoverIdlePages()
        ? pollOffsets
        : [
            ...new Set([
              0,
              ...refreshPages
                .filter((page) => sidebarRefreshInterval(page.items) === 2000)
                .map((page) => page.offset),
            ]),
          ]
      const refreshed = await Promise.all(
        offsets.map((offset) =>
          agentsApi.listThreadsPage({ ...params, offset })
        )
      )
      queryClient.setQueryData<InfiniteData<ThreadsPage>>(
        agentThreadKeys.infinitePages(params),
        (current) => {
          if (!current) return current
          const refreshedByOffset = new Map(
            refreshed.map((page) => [page.offset, page])
          )
          const membershipChanged = refreshed.some((page) => {
            const previous = current.pages.find(
              (candidate) => candidate.offset === page.offset
            )
            return (
              !previous ||
              previous.items.map((thread) => thread.id).join("|") !==
                page.items.map((thread) => thread.id).join("|")
            )
          })
          if (membershipChanged) {
            const firstPage = refreshedByOffset.get(0)
            return firstPage
              ? {
                  ...current,
                  pages: [firstPage],
                  pageParams: current.pageParams.slice(0, 1),
                }
              : current
          }
          return {
            ...current,
            pages: current.pages.map(
              (page) => refreshedByOffset.get(page.offset) ?? page
            ),
          }
        }
      )
      return refreshed
    },
    enabled: Boolean(
      options.enabled !== false &&
      options.pollWhileRunning &&
      pollOffsets.length > 0
    ),
    refetchInterval: refreshInterval,
  })
  return pagesQuery
}

export function useThreadsPage(
  params: ThreadsPageParams,
  options: {
    enabled?: boolean
    staleWhileRevalidate?: boolean
    pollWhileRunning?: boolean
  } = {}
) {
  return useQuery({
    queryKey: agentThreadKeys.page(params),
    queryFn: () => agentsApi.listThreadsPage(params),
    enabled: options.enabled,
    meta: {
      invalidatedBy: (data) =>
        options.pollWhileRunning
          ? taskWorkerTopics((data as ThreadsPage | undefined)?.items)
          : [],
    },
    refetchInterval: (query) =>
      options.pollWhileRunning
        ? sidebarRefreshInterval(query.state.data?.items)
        : false,
    ...(options.staleWhileRevalidate
      ? {
          staleTime: 30_000,
          gcTime: Infinity,
          refetchOnWindowFocus: true,
        }
      : {}),
  })
}
