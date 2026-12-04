import {
  useMutation,
  useMutationState,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query"

import { ApiError, api } from "./api"
import { invalidationTopic } from "./invalidations/topics"
import { hasLinkedGitHub } from "./linkedGitHub"
import {
  REPOS_CACHE_MAX_AGE_MS,
  readCachedRepos,
  writeCachedRepos,
} from "./repoCache"
import { useSession } from "./session"
import type {
  AgentPreferencesPatch,
  Profile,
  ProfileUpdate,
  ReposPayload,
} from "./api"

const profileQueryKey = (login: string | undefined) => [
  "profile",
  login ?? null,
]

const saveProfileMutationKey = (login: string | undefined) => [
  "saveProfile",
  login ?? null,
]

const saveAgentPreferencesMutationKey = (login: string | undefined) => [
  ...saveProfileMutationKey(login),
  "agentPreferences",
]

interface ProfilePatch {
  login: string | undefined
  patch: Partial<ProfileUpdate>
}

function applyProfileWrite(profile: Profile, write: ProfilePatch): Profile {
  return { ...profile, ...write.patch }
}

/** The profile, with saves still in flight, preference saves included, already applied. */
export function useProfile() {
  const session = useSession()
  const login = session.data?.login
  const pending = useMutationState({
    filters: {
      mutationKey: saveProfileMutationKey(login),
      status: "pending",
    },
    select: (m) => m.state.variables as ProfilePatch,
  })
  return useQuery({
    queryKey: profileQueryKey(login),
    queryFn: api.profile,
    enabled: !!session.data,
    staleTime: 60_000,
    select: (profile) => pending.reduce(applyProfileWrite, profile),
  })
}

export function useOptions() {
  return useQuery({
    queryKey: ["options"],
    queryFn: api.options,
    staleTime: 60_000,
    meta: { invalidatedBy: [invalidationTopic("settings")] },
  })
}

/** Keyed by login so a cached list never bleeds across accounts in one SPA session. */
export const reposQueryKey = (login: string | null) => ["repos", login] as const

/** Repos change rarely; revalidate in the background rather than on every mount. */
export const REPOS_STALE_TIME_MS = 10 * 60 * 1000

/**
 * Accessible repos, seeded from localStorage so the picker populates instantly
 * instead of waiting on the multi-second GitHub installation fan-out.
 */
export function useRepos() {
  const session = useSession()
  const login = session.data?.login ?? null
  const cached = login ? readCachedRepos(login) : null

  return useQuery({
    queryKey: reposQueryKey(login),
    queryFn: async () => {
      try {
        const payload = await api.repos()
        if (login) writeCachedRepos(login, payload)
        return payload
      } catch (e) {
        if (e instanceof ApiError && e.status === 401)
          return { installations: [], repositories: [] }
        throw e
      }
    },
    enabled: !!session.data && hasLinkedGitHub(session.data),
    initialData: cached?.payload,
    initialDataUpdatedAt: cached?.updatedAt,
    staleTime: REPOS_STALE_TIME_MS,
    gcTime: REPOS_CACHE_MAX_AGE_MS,
  })
}

/** Force a fresh GitHub fan-out, e.g. after installing the App on new repos. */
export function useRefreshRepos() {
  const session = useSession()
  const login = session.data?.login ?? null
  const qc = useQueryClient()
  return useMutation({
    meta: { errorTitle: "Couldn't refresh repositories" },
    mutationFn: () => api.repos({ refresh: true }),
    onSuccess: (payload) => {
      qc.setQueryData<ReposPayload>(reposQueryKey(login), payload)
      if (login) writeCachedRepos(login, payload)
    },
  })
}

/**
 * Saves `patch` over the profile the server last confirmed. Saves run one at
 * a time per account, so each request carries every earlier one's result and
 * a failed save drops only its own patch.
 */
export function usePatchProfile() {
  const qc = useQueryClient()
  const session = useSession()
  const login = session.data?.login
  const mutationKey = saveProfileMutationKey(login)
  const mutation = useMutation({
    mutationKey,
    scope: { id: JSON.stringify(mutationKey) },
    meta: { errorTitle: "Couldn't save preferences" },
    mutationFn: (write: ProfilePatch) =>
      api.saveProfile(
        buildProfileUpdate(
          qc.getQueryData<Profile>(profileQueryKey(write.login)),
          write.patch
        )
      ),
    onMutate: async (write) => {
      await qc.cancelQueries({ queryKey: profileQueryKey(write.login) })
    },
    onSuccess: (saved, write) => {
      qc.setQueryData(profileQueryKey(write.login), saved)
    },
    onSettled: async (_saved, _error, write) => {
      if (
        qc.isMutating({ mutationKey: saveProfileMutationKey(write.login) }) > 1
      )
        return
      await qc.invalidateQueries({ queryKey: profileQueryKey(write.login) })
    },
  })
  return {
    patch: (patch: Partial<ProfileUpdate>) => mutation.mutate({ login, patch }),
    isPending: mutation.isPending,
  }
}

/**
 * Saves only the given preferences, so a stale cached profile can't revert
 * other settings, queued behind the account's other profile saves so they
 * land in the order they were made.
 */
export function usePatchAgentPreferences() {
  const qc = useQueryClient()
  const session = useSession()
  const login = session.data?.login
  const mutation = useMutation({
    mutationKey: saveAgentPreferencesMutationKey(login),
    scope: { id: JSON.stringify(saveProfileMutationKey(login)) },
    meta: { errorTitle: "Couldn't save preferences" },
    mutationFn: (write: ProfilePatch) => api.saveAgentPreferences(write.patch),
    onMutate: async (write) => {
      await qc.cancelQueries({ queryKey: profileQueryKey(write.login) })
    },
    onSuccess: (saved, write) => {
      qc.setQueryData<Profile>(profileQueryKey(write.login), (profile) =>
        profile ? { ...profile, ...saved } : profile
      )
    },
    onSettled: async (_saved, _error, write) => {
      if (
        qc.isMutating({ mutationKey: saveProfileMutationKey(write.login) }) > 1
      )
        return
      await qc.invalidateQueries({ queryKey: profileQueryKey(write.login) })
    },
  })
  return (patch: AgentPreferencesPatch) => mutation.mutate({ login, patch })
}

/**
 * Build a ProfileUpdate body from the current cached profile plus a patch,
 * so individual pages can mutate one field without losing values managed by
 * other pages.
 */
export function buildProfileUpdate(
  current: Profile | undefined,
  patch: Partial<ProfileUpdate>
): ProfileUpdate {
  return {
    default_repo: current?.default_repo ?? null,
    base_branch: current?.base_branch ?? null,
    branch_prefix: current?.branch_prefix ?? null,
    auto_fix_ci: current?.auto_fix_ci ?? true,
    auto_human_review_enabled: current?.auto_human_review_enabled ?? true,
    review_request_dms_enabled: current?.review_request_dms_enabled ?? true,
    draft_prs: current?.draft_prs ?? true,
    review_draft_prs: current?.review_draft_prs ?? null,
    experimental_background_callbacks:
      current?.experimental_background_callbacks ?? null,
    ...patch,
  }
}

export function useDismissSlackOnboarding() {
  const qc = useQueryClient()
  const session = useSession()
  const queryKey = profileQueryKey(session.data?.login)
  return useMutation({
    meta: { errorTitle: "Couldn't dismiss Slack onboarding" },
    mutationFn: api.dismissSlackOnboarding,
    onMutate: async () => {
      await qc.cancelQueries({ queryKey })
      const previous = qc.getQueryData<Profile>(queryKey)
      qc.setQueryData<Profile>(queryKey, (profile) =>
        profile ? { ...profile, slack_onboarding_dismissed: true } : profile
      )
      return previous
    },
    onError: (_error, _variables, previous) => {
      if (previous) qc.setQueryData(queryKey, previous)
    },
    onSuccess: (profile) => {
      qc.setQueryData(queryKey, profile)
    },
    onSettled: () => qc.invalidateQueries({ queryKey }),
  })
}
