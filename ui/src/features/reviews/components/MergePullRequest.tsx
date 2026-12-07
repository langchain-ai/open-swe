import { Button } from "@langchain/macaw-components/Button"
import { CheckIcon } from "@langchain/macaw-components/icons"
import {
  DropdownMenuLabel,
  DropdownMenuSeparator,
} from "@langchain/macaw-components/DropdownMenu"
import { useIsMutating, useQuery, useQueryClient } from "@tanstack/react-query"
import { useContext, useEffect, useRef, useState } from "react"
import { toast } from "sonner"

import { ConfirmDialog } from "@/components/ConfirmDialog"
import { DropdownMenuItem } from "@/components/MenuItem"
import { api, type MergeMethod, type OpenPullRequest } from "@/lib/api"
import { expiresInBrowser } from "@/lib/query"
import { useSession } from "@/lib/session"
import { startSpan, type SpanHandle } from "@/lib/perf/trace"
import { SplitButton } from "@/components/SplitButton"
import { PullRequestCache, pullRequestStatusQuery } from "../lib/cache"
import { PullRequestListActive } from "../lib/listActive"
import {
  actionLabel,
  githubActions,
  type GithubActionInput,
} from "../lib/githubActions"
import {
  mergeMethodCopy,
  mergeMethods,
  readPreferredMergeMethod,
  writePreferredMergeMethod,
} from "../lib/mergeMethod"
import { mergesLater } from "../lib/status"
import { usePullRequestAction } from "../lib/usePullRequestAction"

/** GitHub's merge button: one click merges; the caret picks how. */
export function MergePullRequest({
  pr,
  apply,
  onMerged,
}: {
  pr: OpenPullRequest
  apply?: () => () => void
  onMerged?: () => void
}) {
  const queryClient = useQueryClient()
  const { data: session } = useSession()
  const cache = new PullRequestCache(queryClient, pr)
  const [choice, setChoice] = useState<MergeMethod | null>(null)
  const [preferred] = useState(readPreferredMergeMethod)
  const [menuOpen, setMenuOpen] = useState(false)
  const [bypassRules, setBypassRules] = useState(false)
  const [confirmation, setConfirmation] = useState<{
    reason: "label" | "unknown" | "conversations" | "bypass"
    blockingThreadIds: string[]
    rulesUnknown: boolean
    head: string
  } | null>(null)
  const [checkingRequirements, setCheckingRequirements] = useState(false)
  const activeSpan = useRef<SpanHandle | null>(null)
  useEffect(
    () => () => {
      activeSpan.current?.end({ outcome: "unmounted" })
      activeSpan.current = null
    },
    []
  )
  const enabled = useContext(PullRequestListActive)
  const allowed = useQuery({
    enabled,
    queryKey: ["repo-merge-methods", pr.repo],
    queryFn: () => api.repoMergeMethods(pr.repo),
    ...expiresInBrowser,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    retry: false,
  })
  // An unread settings list is an ambiguity, not a known impossibility, so the
  // attempt stands and GitHub's refusal is the answer.
  const options: readonly MergeMethod[] = allowed.isError
    ? mergeMethods
    : mergeMethods.filter((option) =>
        (allowed.data?.mergeMethods ?? []).includes(option)
      )
  const method =
    [
      choice,
      options.length === 1 ? options[0] : null,
      preferred,
      "squash" as const,
    ].find(
      (candidate): candidate is MergeMethod =>
        !!candidate && options.includes(candidate)
    ) ?? null
  const autoMerge = mergesLater(pr)
  const mutationKey = ["pull-request-merge", pr.repo.toLowerCase(), pr.number]
  const pending = useIsMutating({ mutationKey })
  const [mergeOverride, setMergeOverride] = useState<{
    autoMerge: boolean
    inMergeQueue: boolean
  } | null>(null)
  const merge = usePullRequestAction({
    pr,
    action: "merge",
    mutationKey,
    method: method ?? undefined,
    apply: autoMerge || bypassRules || pr.mergeQueueEnabled ? undefined : apply,
    onDone: (result) => {
      if (
        method &&
        !result.in_merge_queue &&
        (!result.auto_merge || !pr.mergeQueueEnabled)
      )
        writePreferredMergeMethod(method)
      if (result.auto_merge || result.in_merge_queue) {
        const inMergeQueue = result.in_merge_queue === true
        setMergeOverride({ autoMerge: !inMergeQueue, inMergeQueue })
        cache.setMergeState(!inMergeQueue, inMergeQueue)
      } else {
        if (bypassRules || pr.mergeQueueEnabled) apply?.()
        onMerged?.()
      }
    },
  })
  const autoMergeEnabled = mergeOverride?.autoMerge ?? pr.autoMerge === true
  const inMergeQueue = mergeOverride?.inMergeQueue ?? pr.inMergeQueue === true
  const disable = usePullRequestAction({
    pr,
    action: "disable-auto-merge",
    mutationKey,
    apply: () => {
      const previous = mergeOverride
      setMergeOverride({ autoMerge: false, inMergeQueue: false })
      return () => setMergeOverride(previous)
    },
    onDone: () => {
      cache.setMergeState(false)
      merge.reset()
    },
  })
  const [snapshot, setSnapshot] = useState({
    autoMerge: pr.autoMerge,
    inMergeQueue: pr.inMergeQueue,
    headSha: pr.headSha,
  })
  if (
    snapshot.autoMerge !== pr.autoMerge ||
    snapshot.inMergeQueue !== pr.inMergeQueue ||
    snapshot.headSha !== pr.headSha
  ) {
    setSnapshot({
      autoMerge: pr.autoMerge,
      inMergeQueue: pr.inMergeQueue,
      headSha: pr.headSha,
    })
    setMergeOverride(null)
  }
  const busy = pending > 0 || (merge.isSuccess && !merge.data?.auto_merge)
  const labels =
    autoMerge ||
    merge.variables?.autoMerge ||
    (merge.data?.auto_merge === true && autoMergeEnabled)
      ? {
          idle: "Enable auto-merge",
          pending: "Enabling auto-merge…",
          done: "Auto-merge enabled",
          retry: "Retry auto-merge",
        }
      : pr.mergeQueueEnabled
        ? {
            idle: "Add to merge queue",
            pending: "Adding to merge queue…",
            done: null,
            retry: "Retry adding to merge queue",
          }
        : githubActions.merge.labels
  const state = merge.isPending
    ? labels.pending
    : merge.data?.auto_merge === true && !autoMergeEnabled
      ? labels.idle
      : actionLabel(labels, merge)
  const rulesUnknown = confirmation?.rulesUnknown ?? false
  const blocking = confirmation?.blockingThreadIds.length ?? 0
  const [owner, repo] = pr.repo.split("/")
  const conversations = `${blocking} unresolved conversation${blocking === 1 ? "" : "s"}`
  const action = bypassRules
    ? "bypass rules and merge"
    : autoMerge
      ? "enable auto-merge"
      : pr.mergeQueueEnabled
        ? "add to merge queue"
        : "merge"
  const bypassWarning =
    "Merge immediately without waiting for required checks or approvals. Conversations will not be resolved. GitHub still requires your account to have permission to bypass the repository’s rules."
  const conversationWarning = `${rulesUnknown ? `Could not confirm whether ${pr.repo} requires conversations to be resolved before merging.` : `${pr.repo} requires every conversation to be resolved before merging.`} Resolve ${blocking === 1 ? "it" : `all ${blocking}`} and ${action}? You can also enable auto-merge without resolving; GitHub will wait for the repository’s requirements.`
  const confirmationLabel = bypassRules
    ? "Bypass rules and merge"
    : blocking > 0
      ? `Resolve and ${action}`
      : `${labels.idle} anyway`
  const submit = async (
    span: SpanHandle,
    input: Omit<GithubActionInput, "method">
  ) => {
    if (queryClient.isMutating({ mutationKey }) > 0) {
      span.end({ outcome: "already_pending" })
      return
    }
    span.mark("mutation_start", {
      path: input.bypassRules
        ? "bypass"
        : input.autoMerge
          ? "auto_only"
          : pr.mergeQueueEnabled
            ? "queue"
            : autoMerge
              ? "auto"
              : "direct",
      resolve_conversations: Boolean(input.resolveThreadIds),
    })
    try {
      const result = await merge.mutateAsync(input)
      span.end({
        outcome: result.in_merge_queue
          ? "queued"
          : result.auto_merge
            ? "auto_merge"
            : "merged",
      })
    } catch {
      span.end({ outcome: "mutation_error" })
    }
  }
  const rejectChangedPullRequest = (span: SpanHandle) => {
    span.end({ outcome: "pr_changed" })
    toast.error(
      "This pull request changed. Review its latest state before merging."
    )
    void queryClient
      .fetchQuery({
        ...pullRequestStatusQuery(session?.login ?? "", pr),
        queryFn: () => api.pullRequestStatus(pr.repo, pr.number, true),
        staleTime: 0,
        retry: false,
      })
      .catch(() => console.warn("Could not refresh the changed pull request"))
  }
  const confirm = (input: Omit<GithubActionInput, "method">) => {
    const span = activeSpan.current
    activeSpan.current = null
    setConfirmation(null)
    if (!span) return
    if (
      !confirmation ||
      confirmation.head !== pr.headSha ||
      pr.state !== "open"
    ) {
      rejectChangedPullRequest(span)
      return
    }
    span.mark("confirmed")
    void submit(span, { ...input, expectedHead: confirmation.head })
  }
  const start = async (bypass = false) => {
    if (
      (inMergeQueue && !bypass) ||
      activeSpan.current !== null ||
      queryClient.isMutating({ mutationKey }) > 0
    )
      return
    if (autoMergeEnabled && !bypass) {
      disable.mutate()
      return
    }
    if (!method || !pr.headSha) {
      setMenuOpen(true)
      return
    }
    const span = startSpan("pr_merge", { bypass_rules: bypass })
    activeSpan.current = span
    setBypassRules(bypass)
    setCheckingRequirements(true)
    span.mark("preflight_start")
    const [statusResult, labelsResult] = await Promise.allSettled([
      bypass
        ? Promise.resolve({
            state: pr.state,
            head_sha: pr.headSha,
            blocking_thread_ids: [],
            conversation_rule_unknown: false,
          })
        : api
            .mergePreflight(pr.repo, pr.number)
            .finally(() => span.mark("status_done")),
      api
        .getPullRequestLabels(owner!, repo!, pr.number, true)
        .finally(() => span.mark("labels_done")),
    ])
    if (activeSpan.current !== span) return
    activeSpan.current = null
    setCheckingRequirements(false)
    span.mark("preflight_done")
    const latest =
      statusResult.status === "fulfilled" ? statusResult.value : null
    if (!latest) {
      span.end({ outcome: "status_unavailable" })
      toast.error(
        "Could not check review conversations. Try again before merging."
      )
      return
    }
    if (latest.state !== "open" || latest.head_sha !== pr.headSha) {
      rejectChangedPullRequest(span)
      return
    }
    const blockingThreadIds = latest.blocking_thread_ids
    const reason =
      labelsResult.status === "rejected"
        ? "unknown"
        : labelsResult.value.selected.some(
              (label) => label.name.toLowerCase() === "do-not-merge"
            )
          ? "label"
          : null
    span.set({
      blocking_threads: blockingThreadIds.length,
      label_check: reason ?? "clear",
    })
    if (bypass || reason || blockingThreadIds.length > 0) {
      span.mark("confirmation_shown")
      activeSpan.current = span
      setConfirmation({
        reason: reason ?? (bypass ? "bypass" : "conversations"),
        blockingThreadIds,
        rulesUnknown: latest.conversation_rule_unknown,
        head: latest.head_sha,
      })
    } else {
      void submit(span, { expectedHead: latest.head_sha })
    }
  }
  return (
    <>
      <SplitButton
        disabled={
          inMergeQueue ||
          busy ||
          checkingRequirements ||
          (!autoMergeEnabled && (!pr.headSha || allowed.isPending))
        }
        onClick={() => void start()}
        menuLabel={`Merge method for PR #${pr.number}`}
        menuDisabled={busy || checkingRequirements}
        menuOpen={menuOpen}
        onMenuOpenChange={setMenuOpen}
        menu={
          <>
            {(pr.mergeQueueEnabled || inMergeQueue) && (
              <DropdownMenuLabel className="w-72 whitespace-normal">
                The queue sets the merge method. These choices apply to bypass
                only.
              </DropdownMenuLabel>
            )}
            {options.length > 1 &&
              options.map((option) => (
                <DropdownMenuItem
                  key={option}
                  role="menuitemradio"
                  aria-checked={option === method}
                  onSelect={() => setChoice(option)}
                  className="w-72 items-start"
                >
                  <CheckIcon
                    aria-hidden
                    size={14}
                    weight="bold"
                    className={
                      option === method ? "mt-0.5" : "invisible mt-0.5"
                    }
                  />
                  <span>
                    <span className="block font-medium">
                      {mergeMethodCopy[option].label}
                    </span>
                    <span className="block text-secondary">
                      {mergeMethodCopy[option].description}
                    </span>
                  </span>
                </DropdownMenuItem>
              ))}
            {options.length > 1 && <DropdownMenuSeparator />}
            <DropdownMenuItem
              disabled={!method || !pr.headSha || allowed.isPending}
              onSelect={() => void start(true)}
              className="w-72 whitespace-normal"
            >
              Merge without waiting for requirements to be met (bypass rules)
            </DropdownMenuItem>
          </>
        }
      >
        {inMergeQueue
          ? "Queued"
          : checkingRequirements
            ? "Checking requirements…"
            : bypassRules && merge.isPending
              ? "Merging…"
              : autoMergeEnabled
                ? "Disable auto-merge"
                : disable.isPending
                  ? "Disabling auto-merge…"
                  : allowed.isPending
                    ? "Merge"
                    : !method
                      ? "Choose how to merge"
                      : !pr.mergeQueueEnabled &&
                          !autoMerge &&
                          state === labels.idle
                        ? mergeMethodCopy[method].button
                        : state}
      </SplitButton>
      <ConfirmDialog
        open={confirmation !== null}
        onOpenChange={(open) => {
          if (!open) {
            activeSpan.current?.end({ outcome: "cancelled" })
            activeSpan.current = null
            setConfirmation(null)
            setBypassRules(false)
          }
        }}
        title={
          confirmation?.reason === "label"
            ? `PR #${pr.number} is labeled do-not-merge`
            : confirmation?.reason === "unknown"
              ? `Could not check labels on PR #${pr.number}`
              : bypassRules
                ? `Bypass rules for PR #${pr.number}?`
                : `${conversations} on PR #${pr.number}`
        }
        description={
          bypassRules
            ? `${confirmation?.reason === "label" ? "This PR is labeled do-not-merge. " : confirmation?.reason === "unknown" ? "Could not check whether this PR is labeled do-not-merge. " : ""}${bypassWarning}`
            : confirmation?.reason === "conversations"
              ? conversationWarning
              : `${confirmation?.reason === "label" ? "This PR is labeled do-not-merge." : "Could not check whether this PR is labeled do-not-merge."} ${blocking > 0 ? `${conversations}. ${conversationWarning}` : `Are you sure you want to ${action} anyway?`}`
        }
        confirmLabel={confirmationLabel}
        additionalActions={
          !bypassRules && blocking > 0 ? (
            <Button
              color="secondary"
              variant="outlined"
              onClick={() => confirm({ autoMerge: true })}
            >
              Enable auto-merge without resolving
            </Button>
          ) : undefined
        }
        destructive={confirmation?.reason !== "conversations"}
        onConfirm={() =>
          confirm({
            resolveThreadIds:
              !bypassRules && confirmation && blocking > 0
                ? confirmation.blockingThreadIds
                : false,
            bypassRules,
          })
        }
      />
    </>
  )
}
