/** @vitest-environment jsdom */
import { TooltipProvider } from "@langchain/macaw-components/Tooltip"
import { QueryClientProvider, useQuery } from "@tanstack/react-query"
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { useState } from "react"
import { toast } from "sonner"

vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }))
vi.mock("@/lib/errorReporting", () => ({ reportError: vi.fn() }))
import {
  api,
  type OpenPullRequest,
  type OpenPullRequestsPayload,
  type PullRequestActionResult,
  type PullRequestThreadResult,
} from "@/lib/api"
import { reportError } from "@/lib/errorReporting"
import { makeQueryClient } from "@/lib/query"
import { OpenPullRequests } from "./OpenPullRequests"
import { MergePullRequest } from "./components/MergePullRequest"
import { pullRequestStatusQuery } from "./lib/cache"
import { PullRequestListActive } from "./lib/listActive"
import type { ReviewsSearch } from "./search"

vi.mock("@/lib/api", () => ({
  api: {
    openPullRequests: vi.fn(),
    searchPullRequests: vi.fn(),
    pullRequestStatus: vi.fn(),
    repos: vi.fn(),
    reviewSummaries: vi.fn(),
    fixUpPullRequest: vi.fn(),
    pullRequestThreadStatus: vi.fn(),
    mergePullRequest: vi.fn(),
    mergePreflight: vi.fn(),
    disablePullRequestAutoMerge: vi.fn(),
    closePullRequest: vi.fn(),
    markPullRequestReady: vi.fn(),
    repoMergeMethods: vi.fn(),
    getPullRequestLabels: vi.fn(),
    humanReviewAvailability: vi.fn(),
    openPullRequestThread: vi.fn(),
  },
}))
vi.mock("@/lib/session", () => ({
  useSession: () => ({ data: { login: "octocat" } }),
}))
const navigate = vi.hoisted(() => vi.fn())
vi.mock("@tanstack/react-router", () => ({
  useNavigate: () => navigate,
  useElementScrollRestoration: () => undefined,
  Link: ({
    params,
    children,
    className,
  }: {
    params: { owner: string; repo: string; number: string }
    children: React.ReactNode
    className?: string
  }) => (
    <a
      className={className}
      href={`/agents/reviews/${params.owner}/${params.repo}/${params.number}`}
    >
      {children}
    </a>
  ),
}))

const pull = (
  number: number,
  fields: Partial<OpenPullRequest> = {}
): OpenPullRequest => ({
  repo: "acme/app",
  number,
  title: `Change ${number}`,
  state: "open",
  draft: false,
  additions: number,
  deletions: 3,
  mergeable: true,
  mergeState: "blocked",
  headSha: "a".repeat(40),
  headRef: "feature/example",
  reviewDecision: "none",
  reviewers: [],
  reviewRequired: false,
  statusAvailable: true,
  createdAt: `2026-09-0${number}T00:00:00Z`,
  updatedAt: `2026-09-0${4 - number}T00:00:00Z`,
  ci: "passing",
  failingChecks: [],
  pendingChecks: [],
  requiredChecksPassing: true,
  missingChecks: [],
  unresolvedThreads: 0,
  conversationResolutionRequired: false,
  ...fields,
})
const payload = {
  pullRequests: [
    pull(2, {
      repo: "acme/other",
      ci: "failing",
      failingChecks: ["Browser E2E"],
      mergeable: false,
      mergeState: "dirty",
    }),
    pull(1),
  ],
  nextPage: null,
  incomplete: false,
  updatedAt: "2026-09-12T12:00:00Z",
}
function mount(client = makeQueryClient()) {
  function Harness() {
    const [filters, setFilters] = useState<ReviewsSearch>({})
    return (
      <OpenPullRequests
        login="octocat"
        scope="mine"
        filters={filters}
        onSelect={() => {}}
        onFiltersChange={(changes) =>
          setFilters((previous) => ({ ...previous, ...changes }))
        }
      />
    )
  }
  client.setDefaultOptions({ queries: { retry: false } })
  return render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <Harness />
      </TooltipProvider>
    </QueryClientProvider>
  )
}
const expectReported = (title: string, message: string) =>
  waitFor(() =>
    expect(reportError).toHaveBeenCalledWith(
      expect.objectContaining({
        title,
        error: expect.objectContaining({
          message: expect.stringContaining(message),
        }),
      })
    )
  )
const section = () =>
  screen.getByRole("region", { name: "My open pull requests" })
// Anchored on the title heading: a card's own failing-check list also contains
// list items, and the empty state is a list item too.
const cards = () =>
  within(section())
    .queryAllByRole("heading", { level: 3 })
    .map((title) => title.closest("li")!)
const statusNames = [
  "Loading…",
  "Could not load status",
  "Draft",
  "Conflicted",
  "Failing",
  "Pending",
  "Status unavailable",
  "Changes Requested",
  "Blocked",
  "Approved",
  "Reviewable",
] as const
const statuses = (card: HTMLElement) =>
  statusNames.filter((status) => within(card).queryAllByText(status).length > 0)
const titles = () =>
  cards().map((card) => within(card).getByText(/^Change/).textContent)
// The merge button's face: a method once one is known, else a prompt to pick one.
const MERGE = /^(Squash and merge|Merge|Rebase and merge|Choose how to merge)$/
const openMergeMethods = async (number: number) => {
  const trigger = (await screen.findByRole("button", {
    name: `Merge method for PR #${number}`,
  })) as HTMLButtonElement
  await waitFor(() => expect(trigger.disabled).toBe(false))
  // Radix opens its menus on pointer-down or a key, never on a bare click.
  fireEvent.keyDown(trigger, { key: "Enter" })
  return screen.findAllByRole("menuitemradio")
}
const mergeOptions = async (number: number) => {
  const items = await openMergeMethods(number)
  const labels = items.map(
    (item) => item.querySelector(".font-medium")?.textContent
  )
  fireEvent.keyDown(items[0]!, { key: "Escape" })
  await waitFor(() =>
    expect(screen.queryAllByRole("menuitemradio")).toEqual([])
  )
  return labels
}
const chooseMergeMethod = async (number: number, label: string) => {
  await openMergeMethods(number)
  fireEvent.click(
    await screen.findByRole("menuitemradio", { name: new RegExp(`^${label}`) })
  )
}

beforeEach(() => {
  vi.mocked(api.getPullRequestLabels).mockResolvedValue({
    selected: [],
    available: [],
  })
  vi.mocked(api.repoMergeMethods).mockResolvedValue({
    mergeMethods: ["squash", "merge", "rebase"],
  })
  vi.mocked(api.humanReviewAvailability).mockResolvedValue({
    available: true,
    active: false,
    permalink: "",
    blockers: [],
  })
  vi.mocked(api.pullRequestThreadStatus).mockResolvedValue({ running: false })
  vi.mocked(api.reviewSummaries).mockResolvedValue({})
  vi.mocked(api.openPullRequests).mockResolvedValue(payload)
  vi.mocked(api.pullRequestStatus).mockImplementation(async (repo, number) => {
    const listing: OpenPullRequestsPayload | undefined = await vi
      .mocked(api.openPullRequests)
      .mock.results.at(-1)?.value
    return (
      listing?.pullRequests.find(
        (pr) => pr.repo === repo && pr.number === number
      ) ?? pull(number, { repo })
    )
  })
  vi.mocked(api.mergePreflight).mockImplementation(async (repo, number) => {
    const listing: OpenPullRequestsPayload | undefined = await vi
      .mocked(api.openPullRequests)
      .mock.results.at(-1)?.value
    const pr =
      listing?.pullRequests.find(
        (candidate) =>
          candidate.repo.toLowerCase() === repo.toLowerCase() &&
          candidate.number === number
      ) ?? pull(number, { repo })
    return {
      state: pr.state,
      head_sha: pr.headSha ?? "",
      blocking_thread_ids:
        pr.conversationResolutionRequired === false ||
        (pr.conversationResolutionRequired == null && pr.mergeState === "clean")
          ? []
          : Array.from(
              { length: pr.unresolvedThreads ?? 0 },
              (_, i) => `PRRT_${i}`
            ),
      conversation_rule_unknown: pr.conversationResolutionRequired == null,
    }
  })
  vi.mocked(api.searchPullRequests).mockResolvedValue({
    pull_requests: [],
    has_more: false,
  })
  vi.mocked(api.repos).mockResolvedValue({
    installations: [],
    repositories: [],
  })
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.resetAllMocks()
  // useRepos seeds its query from localStorage, so leftovers would otherwise
  // supply repository options to the next test.
  window.localStorage.clear()
})

const openFilter = (name: string) =>
  act(() => screen.getByRole("combobox", { name }).focus())
const repoListOptions = () =>
  within(screen.getByRole("listbox", { name: /Filter by repository/ }))
    .getAllByRole("option")
    .map((option) =>
      option.querySelector("[aria-label]")?.getAttribute("aria-label")
    )
const repoOptions = async () => {
  openFilter("Filter by repository")
  await screen.findByRole("listbox", { name: /Filter by repository/ })
  return repoListOptions()
}
const searchRepos = (text: string) =>
  fireEvent.change(
    screen.getByRole("combobox", { name: "Filter by repository" }),
    { target: { value: text } }
  )

const chooseSort = async (choice: string) => {
  fireEvent.keyDown(screen.getByRole("button", { name: /^Sort by/ }), {
    key: "Enter",
  })
  fireEvent.click(await screen.findByRole("menuitemradio", { name: choice }))
  fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" })
  await waitFor(() => expect(screen.queryByRole("menu")).toBeNull())
}

describe("My PRs", () => {
  it("does not offer a fix while the associated thread is running", async () => {
    vi.mocked(api.pullRequestThreadStatus).mockResolvedValue({ running: true })
    mount()
    const button = await screen.findByRole("button", {
      name: "Fixing up",
    })
    expect((button as HTMLButtonElement).disabled).toBe(true)
    expect(screen.queryByRole("button", { name: "Fix up" })).toBeNull()
    fireEvent.click(button)
    expect(api.fixUpPullRequest).not.toHaveBeenCalled()
  })

  it("opens the associated coding thread with immediate loading feedback", async () => {
    let finish!: (result: PullRequestThreadResult) => void
    vi.mocked(api.openPullRequestThread).mockImplementation(
      () =>
        new Promise((resolve) => {
          finish = resolve
        })
    )
    mount()
    const card = (await screen.findByText("Change 1")).closest("li")!
    fireEvent.click(within(card).getByRole("button", { name: "Agent" }))
    const opening = await within(card).findByRole("button", {
      name: "Opening thread…",
    })
    expect((opening as HTMLButtonElement).disabled).toBe(true)
    expect(api.openPullRequestThread).toHaveBeenCalledWith(
      "acme/app",
      1,
      "Change 1"
    )
    expect(navigate).not.toHaveBeenCalled()
    finish({ thread_id: "coding-thread", already_running: false })
    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith({
        to: "/agents/$threadId",
        params: { threadId: "coding-thread" },
      })
    )
  })

  it("keeps the PR page open and allows retry when opening a thread fails", async () => {
    vi.mocked(api.openPullRequestThread).mockRejectedValue(
      new Error("Thread backend unavailable")
    )
    mount()
    const card = (await screen.findByText("Change 1")).closest("li")!
    fireEvent.click(within(card).getByRole("button", { name: "Agent" }))
    await expectReported(
      "Couldn't open agent thread",
      "Thread backend unavailable"
    )
    expect(
      (
        within(card).getByRole("button", {
          name: "Agent",
        }) as HTMLButtonElement
      ).disabled
    ).toBe(false)
    expect(navigate).not.toHaveBeenCalled()
  })

  it.each([null, pull(1, { state: "closed" })])(
    "keeps a locally merged card after its live status becomes %j",
    async (status) => {
      vi.mocked(api.openPullRequests).mockResolvedValue({
        ...payload,
        pullRequests: [pull(1, { reviewDecision: "approved" }), pull(2)],
      })
      let finish!: (result: PullRequestActionResult) => void
      vi.mocked(api.mergePullRequest).mockImplementation(
        () =>
          new Promise((resolve) => {
            finish = resolve
          })
      )
      const client = makeQueryClient()
      mount(client)
      const card = (await screen.findByText("Change 1")).closest("li")!
      await chooseMergeMethod(1, "Squash merge")
      fireEvent.click(
        within(card).getByRole("button", {
          name: "Squash and merge",
        })
      )
      expect(await within(card).findByText(/^Merged ·/)).toBeTruthy()
      expect(screen.getByText("Change 1")).toBeTruthy()
      expect(api.mergePullRequest).toHaveBeenCalledWith(
        expect.objectContaining({ number: 1, headSha: "a".repeat(40) }),
        "squash",
        false,
        false,
        false
      )
      finish({ action: "merge", done: true })
      await act(async () => {
        client.setQueryData(
          pullRequestStatusQuery("octocat", pull(1)).queryKey,
          status
        )
      })
      await waitFor(() =>
        expect(within(card).getByText(/^Merged ·/)).toBeTruthy()
      )
      expect(titles()).toEqual(["Change 1", "Change 2"])
      expect(within(card).queryByRole("button", { name: MERGE })).toBeNull()
      expect(toast.success).toHaveBeenCalledWith("Merged acme/app#1")
      expect(navigate).not.toHaveBeenCalled()
    }
  )

  it.each(["clean", "blocked"] as const)(
    "keeps merging available with unknown conversation rules (%s)",
    async (mergeState) => {
      vi.mocked(api.openPullRequests).mockResolvedValue({
        ...payload,
        pullRequests: [
          pull(1, {
            unresolvedThreads: 2,
            conversationResolutionRequired: null,
            mergeState,
          }),
        ],
      })
      vi.mocked(api.mergePullRequest).mockResolvedValue({
        action: "merge",
        done: true,
      })
      mount()
      await screen.findByText("Change 1")
      await chooseMergeMethod(1, "Squash merge")
      const button = screen.getByRole("button", { name: "Squash and merge" })
      expect((button as HTMLButtonElement).disabled).toBe(false)
      fireEvent.click(button)
      await waitFor(() => expect(api.getPullRequestLabels).toHaveBeenCalled())
      if (mergeState === "blocked") {
        const dialog = await screen.findByRole("dialog")
        within(dialog).getByText(/Could not confirm whether/)
        fireEvent.click(
          within(dialog).getByRole("button", { name: "Resolve and merge" })
        )
      }
      await waitFor(() =>
        expect(api.mergePullRequest).toHaveBeenCalledWith(
          expect.objectContaining({ number: 1 }),
          "squash",
          mergeState === "blocked" ? ["PRRT_0", "PRRT_1"] : false,
          false,
          false
        )
      )
    }
  )

  it("confirms bypassing rules without enabling auto-merge or resolving conversations", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [
        pull(1, {
          ci: "pending",
          requiredChecksPassing: false,
          inMergeQueue: true,
          mergeQueueEnabled: true,
          unresolvedThreads: 2,
          conversationResolutionRequired: true,
        }),
      ],
    })
    vi.mocked(api.getPullRequestLabels).mockResolvedValue({
      selected: [{ name: "do-not-merge", color: "ff0000", description: null }],
      available: [],
    })
    let finish!: (result: PullRequestActionResult) => void
    vi.mocked(api.mergePullRequest).mockImplementation(
      () =>
        new Promise((resolve) => {
          finish = resolve
        })
    )
    const client = makeQueryClient()
    mount(client)
    const card = (await screen.findByText("Change 1")).closest("li")!
    await chooseMergeMethod(1, "Squash merge")
    fireEvent.keyDown(
      screen.getByRole("button", { name: "Merge method for PR #1" }),
      { key: "Enter", code: "Enter" }
    )
    fireEvent.click(
      await screen.findByRole("menuitem", { name: /Merge without waiting/ })
    )
    const dialog = await screen.findByRole("dialog")
    expect(
      within(dialog).getByText(/This PR is labeled do-not-merge/)
    ).toBeTruthy()
    expect(
      within(dialog).getByText(/Conversations will not be resolved/)
    ).toBeTruthy()
    expect(api.mergePullRequest).not.toHaveBeenCalled()
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }))
    expect(api.mergePullRequest).not.toHaveBeenCalled()
    fireEvent.keyDown(
      screen.getByRole("button", { name: "Merge method for PR #1" }),
      { key: "Enter", code: "Enter" }
    )
    fireEvent.click(
      await screen.findByRole("menuitem", { name: /Merge without waiting/ })
    )
    fireEvent.click(
      within(await screen.findByRole("dialog")).getByRole("button", {
        name: "Bypass rules and merge",
      })
    )
    await waitFor(() =>
      expect(api.mergePullRequest).toHaveBeenCalledWith(
        expect.objectContaining({ number: 1, headSha: "a".repeat(40) }),
        "squash",
        false,
        false,
        true
      )
    )
    expect(within(card).queryByText(/^Merged ·/)).toBeNull()
    finish({ action: "merge", done: true })
    expect(await within(card).findByText(/^Merged ·/)).toBeTruthy()
    await act(async () => {
      client.setQueryData(
        pullRequestStatusQuery("octocat", pull(1)).queryKey,
        pull(1, { state: "closed" })
      )
    })
    expect(within(card).getByText(/^Merged ·/)).toBeTruthy()
    expect(api.disablePullRequestAutoMerge).not.toHaveBeenCalled()
  })

  it.each([false, true])(
    "asks to resolve required conversations before merging (auto-merge: %s)",
    async (autoMerge) => {
      vi.mocked(api.openPullRequests).mockResolvedValue({
        ...payload,
        pullRequests: [
          pull(1, {
            unresolvedThreads: 2,
            conversationResolutionRequired: true,
            ci: autoMerge ? "pending" : "passing",
          }),
        ],
      })
      vi.mocked(api.mergePullRequest).mockResolvedValue({
        action: "merge",
        done: true,
      })
      const client = makeQueryClient()
      mount(client)
      const card = (await screen.findByText("Change 1")).closest("li")!
      await chooseMergeMethod(1, "Squash merge")
      fireEvent.click(
        within(card).getByRole("button", {
          name: autoMerge ? "Enable auto-merge" : "Squash and merge",
        })
      )
      const dialog = await screen.findByRole("dialog")
      expect(
        within(dialog).getByText(/2 unresolved conversations/)
      ).toBeTruthy()
      expect(api.mergePullRequest).not.toHaveBeenCalled()
      fireEvent.click(
        within(dialog).getByRole("button", {
          name: autoMerge
            ? "Resolve and enable auto-merge"
            : "Resolve and merge",
        })
      )
      await waitFor(() =>
        expect(api.mergePullRequest).toHaveBeenCalledWith(
          expect.objectContaining({ number: 1 }),
          "squash",
          ["PRRT_0", "PRRT_1"],
          autoMerge,
          false
        )
      )
    }
  )

  it.each([0, 2])(
    "rechecks conversations before enabling auto-merge (previously %s unresolved)",
    async (unresolvedThreads) => {
      const initial = pull(1, {
        ci: "pending",
        unresolvedThreads,
        conversationResolutionRequired: true,
      })
      vi.mocked(api.openPullRequests).mockResolvedValue({
        ...payload,
        pullRequests: [initial],
      })
      let finish!: (
        status: Awaited<ReturnType<typeof api.mergePreflight>>
      ) => void
      vi.mocked(api.mergePreflight).mockImplementation(
        () =>
          new Promise((resolve) => {
            finish = resolve
          })
      )
      vi.mocked(api.mergePullRequest).mockResolvedValue({
        action: "enable-auto-merge",
        done: true,
        auto_merge: true,
      })
      const client = makeQueryClient()
      client.setQueryData(pullRequestStatusQuery("octocat", initial).queryKey, {
        ...initial,
        repo: "Acme/App",
      })
      mount(client)
      await screen.findByText("Change 1")
      await chooseMergeMethod(1, "Squash merge")
      const button = screen.getByRole("button", { name: "Enable auto-merge" })
      fireEvent.click(button)
      fireEvent.click(button)
      await screen.findByRole("button", { name: "Checking requirements…" })
      expect(api.mergePullRequest).not.toHaveBeenCalled()
      const latest = {
        state: "open" as const,
        head_sha: initial.headSha!,
        blocking_thread_ids: unresolvedThreads
          ? []
          : ["PRRT_0", "PRRT_1", "PRRT_2"],
        conversation_rule_unknown: false,
      }
      await act(async () => finish(latest))
      expect(api.mergePreflight).toHaveBeenCalledExactlyOnceWith("Acme/App", 1)
      if (latest.blocking_thread_ids.length) {
        const dialog = await screen.findByRole("dialog")
        within(dialog).getByText(/3 unresolved conversations/)
        fireEvent.click(
          within(dialog).getByRole("button", {
            name: "Enable auto-merge without resolving",
          })
        )
      } else {
        await screen.findByRole("button", { name: "Disable auto-merge" })
      }
      await waitFor(() =>
        expect(api.mergePullRequest).toHaveBeenCalledWith(
          expect.objectContaining({ number: 1 }),
          "squash",
          false,
          latest.blocking_thread_ids.length ? "only" : true,
          false
        )
      )
    }
  )

  it.each(["failed", "changed head"] as const)(
    "does not enable auto-merge when conversation refresh is %s",
    async (result) => {
      const initial = pull(1, { ci: "pending" })
      const newHead = "b".repeat(40)
      vi.mocked(api.openPullRequests).mockResolvedValue({
        ...payload,
        pullRequests: [initial],
      })
      if (result === "failed")
        vi.mocked(api.mergePreflight).mockRejectedValue(
          new Error("Unavailable")
        )
      else {
        vi.mocked(api.pullRequestStatus).mockResolvedValue({
          ...initial,
          headSha: newHead,
          title: "Updated PR",
        })
        vi.mocked(api.mergePullRequest).mockResolvedValue({
          action: "enable-auto-merge",
          done: true,
          auto_merge: true,
        })
        vi.mocked(api.mergePreflight).mockResolvedValue({
          state: "open",
          head_sha: newHead,
          blocking_thread_ids: [],
          conversation_rule_unknown: false,
        })
      }
      mount()
      await screen.findByText("Change 1")
      await chooseMergeMethod(1, "Squash merge")
      fireEvent.click(screen.getByRole("button", { name: "Enable auto-merge" }))
      await waitFor(() =>
        expect(toast.error).toHaveBeenCalledWith(
          result === "failed"
            ? "Could not check review conversations. Try again before merging."
            : "This pull request changed. Review its latest state before merging."
        )
      )
      expect(api.mergePullRequest).not.toHaveBeenCalled()
      expect(screen.queryByRole("dialog")).toBeNull()
      expect(
        (
          screen.getByRole("button", {
            name: "Enable auto-merge",
          }) as HTMLButtonElement
        ).disabled
      ).toBe(false)
      if (result === "changed head") {
        await screen.findByText("Updated PR")
        fireEvent.click(
          screen.getByRole("button", { name: "Enable auto-merge" })
        )
        await screen.findByRole("button", { name: "Disable auto-merge" })
      }
      expect(
        vi.mocked(api.mergePullRequest).mock.calls.map(([pr]) => pr.headSha)
      ).toEqual(result === "changed head" ? [newHead] : [])
    }
  )

  it("enables auto-merge without resolving conversations even when checks pass", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [
        pull(1, {
          unresolvedThreads: 2,
          conversationResolutionRequired: true,
        }),
      ],
    })
    const actual =
      await vi.importActual<typeof import("@/lib/api")>("@/lib/api")
    let finish!: (result: Response) => void
    const fetch = vi.fn<typeof globalThis.fetch>(
      () =>
        new Promise((resolve) => {
          finish = resolve
        })
    )
    vi.stubGlobal("fetch", fetch)
    vi.mocked(api.mergePullRequest).mockImplementation(
      actual.api.mergePullRequest
    )
    mount()
    const card = (await screen.findByText("Change 1")).closest("li")!
    await chooseMergeMethod(1, "Squash merge")
    fireEvent.click(
      within(card).getByRole("button", { name: "Squash and merge" })
    )
    const dialog = await screen.findByRole("dialog")
    fireEvent.click(
      within(dialog).getByRole("button", {
        name: "Enable auto-merge without resolving",
      })
    )
    await waitFor(() =>
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining("/repos/acme/app/pulls/1/action"),
        expect.objectContaining({
          method: "POST",
          body: JSON.stringify({
            action: "enable-auto-merge",
            sha: "a".repeat(40),
            merge_method: "squash",
          }),
        })
      )
    )
    expect(within(card).queryByText(/^Merged ·/)).toBeNull()
    expect(
      within(card).getByRole("button", { name: "Enabling auto-merge…" })
    ).toBeTruthy()
    finish(
      Response.json({
        action: "enable-auto-merge",
        done: true,
        auto_merge: true,
      })
    )
    expect(
      await within(card).findByRole("button", { name: "Disable auto-merge" })
    ).toBeTruthy()
    expect(within(card).queryByText(/^Merged ·/)).toBeNull()
    expect(within(card).getByText("2 unresolved conversations")).toBeTruthy()
  })

  it.each([
    ["Squash merge", "Squash and merge", "squash", false, 0],
    ["Merge commit", "Merge", "merge", false, 0],
    ["Rebase merge", "Rebase and merge", "rebase", false, 0],
    ["Squash merge", "Enable auto-merge", "squash", true, 0],
    ["Squash merge", "Squash and merge", "squash", false, 2],
  ] as const)(
    "confirms do-not-merge before %s (%s, auto-merge: %s, conversations: %s)",
    async (choice, button, method, autoMerge, unresolvedThreads) => {
      vi.mocked(api.getPullRequestLabels).mockResolvedValue({
        selected: [
          { name: "do-not-merge", color: "ff0000", description: null },
        ],
        available: [],
      })
      vi.mocked(api.openPullRequests).mockResolvedValue({
        ...payload,
        pullRequests: [
          pull(1, {
            ci: autoMerge ? "pending" : "passing",
            unresolvedThreads,
            conversationResolutionRequired: true,
          }),
        ],
      })
      vi.mocked(api.mergePullRequest).mockResolvedValue({
        action: "merge",
        done: true,
      })
      mount()
      await screen.findByText("Change 1")
      await chooseMergeMethod(1, choice)
      fireEvent.click(screen.getByRole("button", { name: button }))
      let dialog = await screen.findByRole("dialog")
      expect(
        within(dialog).getByText("PR #1 is labeled do-not-merge")
      ).toBeTruthy()
      expect(api.mergePullRequest).not.toHaveBeenCalled()
      fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }))
      expect(api.mergePullRequest).not.toHaveBeenCalled()
      fireEvent.click(screen.getByRole("button", { name: button }))
      dialog = await screen.findByRole("dialog")
      fireEvent.click(
        within(dialog).getByRole("button", {
          name:
            unresolvedThreads > 0
              ? "Resolve and merge"
              : autoMerge
                ? "Enable auto-merge anyway"
                : "Merge anyway",
        })
      )
      await waitFor(() =>
        expect(api.mergePullRequest).toHaveBeenCalledWith(
          expect.objectContaining({ number: 1 }),
          method,
          unresolvedThreads > 0 ? ["PRRT_0", "PRRT_1"] : false,
          autoMerge,
          false
        )
      )
    }
  )

  it.each([false, true])(
    "confirms when labels cannot be checked (auto-merge: %s)",
    async (autoMerge) => {
      vi.mocked(api.getPullRequestLabels).mockRejectedValue(
        new Error("Unavailable")
      )
      vi.mocked(api.openPullRequests).mockResolvedValue({
        ...payload,
        pullRequests: [pull(1, { ci: autoMerge ? "pending" : "passing" })],
      })
      vi.mocked(api.mergePullRequest).mockResolvedValue({
        action: "merge",
        done: true,
      })
      const client = makeQueryClient()
      client.setQueryData(["pullRequestLabels", "acme", "app", 1], {
        selected: [],
        available: [],
      })
      mount(client)
      await screen.findByText("Change 1")
      await chooseMergeMethod(1, "Squash merge")
      expect(api.getPullRequestLabels).not.toHaveBeenCalled()
      fireEvent.click(
        screen.getByRole("button", {
          name: autoMerge ? "Enable auto-merge" : "Squash and merge",
        })
      )
      const dialog = await screen.findByRole("dialog")
      expect(
        within(dialog).getByText("Could not check labels on PR #1")
      ).toBeTruthy()
      expect(api.mergePullRequest).not.toHaveBeenCalled()
      fireEvent.click(
        within(dialog).getByRole("button", {
          name: autoMerge ? "Enable auto-merge anyway" : "Merge anyway",
        })
      )
      await waitFor(() =>
        expect(api.mergePullRequest).toHaveBeenCalledWith(
          expect.objectContaining({ number: 1 }),
          "squash",
          false,
          autoMerge,
          false
        )
      )
    }
  )

  it("enables auto-merge for pending checks without marking the PR merged", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [
        pull(1, {
          ci: "pending",
          pendingChecks: ["Tests"],
          requiredChecksPassing: false,
        }),
      ],
    })
    vi.mocked(api.mergePullRequest).mockResolvedValue({
      action: "merge",
      done: true,
      auto_merge: true,
    })
    mount()
    await screen.findByText("Change 1")
    await chooseMergeMethod(1, "Squash merge")
    fireEvent.click(screen.getByRole("button", { name: "Enable auto-merge" }))
    expect(
      await screen.findByRole("button", { name: "Disable auto-merge" })
    ).toBeTruthy()
    expect(screen.queryByText(/^Merged ·/)).toBeNull()
    expect(toast.success).toHaveBeenCalledWith(
      "Auto-merge enabled for acme/app#1"
    )
    vi.mocked(api.disablePullRequestAutoMerge).mockResolvedValue({
      action: "disable-auto-merge",
      done: true,
    })
    fireEvent.click(screen.getByRole("button", { name: "Disable auto-merge" }))
    expect(
      await screen.findByRole("button", { name: "Enable auto-merge" })
    ).toBeTruthy()
    expect(api.disablePullRequestAutoMerge).toHaveBeenCalledWith(
      expect.objectContaining({ number: 1 })
    )
    fireEvent.click(screen.getByRole("button", { name: "Enable auto-merge" }))
    expect(
      await screen.findByRole("button", { name: "Disable auto-merge" })
    ).toBeTruthy()
    expect(api.mergePullRequest).toHaveBeenCalledTimes(2)
  })

  it("shares auto-merge changes between controls and after remounting", async () => {
    const initial = pull(1, {
      autoMerge: true,
      ci: "pending",
      requiredChecksPassing: false,
    })
    const client = makeQueryClient()
    client.setQueryData(
      pullRequestStatusQuery("octocat", initial).queryKey,
      initial
    )
    vi.mocked(api.pullRequestStatus).mockResolvedValue(initial)
    let finishDisable!: (result: PullRequestActionResult) => void
    vi.mocked(api.disablePullRequestAutoMerge)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finishDisable = resolve
          })
      )
      .mockResolvedValue({ action: "disable-auto-merge", done: true })
    vi.mocked(api.mergePullRequest).mockResolvedValue({
      action: "merge",
      done: true,
      auto_merge: true,
    })
    function Controls() {
      const { data } = useQuery({
        ...pullRequestStatusQuery("octocat", initial),
        staleTime: Infinity,
      })
      return data ? (
        <>
          <MergePullRequest pr={data} />
          <MergePullRequest pr={data} />
        </>
      ) : null
    }
    const view = (
      <QueryClientProvider client={client}>
        <TooltipProvider>
          <Controls />
        </TooltipProvider>
      </QueryClientProvider>
    )
    const rendered = render(view)
    let finishStatus!: (status: OpenPullRequest) => void
    vi.mocked(api.pullRequestStatus).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishStatus = resolve
        })
    )
    void client.refetchQueries({
      queryKey: pullRequestStatusQuery("octocat", initial).queryKey,
    })
    await waitFor(() => expect(api.pullRequestStatus).toHaveBeenCalled())
    fireEvent.click(
      screen.getAllByRole("button", { name: "Disable auto-merge" })[0]!
    )
    await waitFor(() =>
      expect(api.disablePullRequestAutoMerge).toHaveBeenCalled()
    )
    expect(
      (
        screen.getByRole("button", {
          name: "Disable auto-merge",
        }) as HTMLButtonElement
      ).disabled
    ).toBe(true)
    await act(async () => {
      finishDisable({ action: "disable-auto-merge", done: true })
    })
    await waitFor(() =>
      expect(
        screen.getAllByRole("button", { name: "Enable auto-merge" })
      ).toHaveLength(2)
    )
    await act(async () => {
      finishStatus(initial)
    })
    expect(
      screen.getAllByRole("button", { name: "Enable auto-merge" })
    ).toHaveLength(2)
    fireEvent.click(
      screen.getAllByRole("button", { name: "Enable auto-merge" })[1]!
    )
    await waitFor(() =>
      expect(
        screen.getAllByRole("button", { name: "Disable auto-merge" })
      ).toHaveLength(2)
    )
    fireEvent.click(
      screen.getAllByRole("button", { name: "Disable auto-merge" })[0]!
    )
    await waitFor(() =>
      expect(
        screen.getAllByRole("button", { name: "Enable auto-merge" })
      ).toHaveLength(2)
    )
    rendered.unmount()
    render(view)
    expect(
      screen.getAllByRole("button", { name: "Enable auto-merge" })
    ).toHaveLength(2)
  })

  it("keeps the list's cached state after disabling and remounting", async () => {
    const initial = pull(1, {
      autoMerge: true,
      ci: "pending",
      requiredChecksPassing: false,
    })
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [initial],
    })
    vi.mocked(api.disablePullRequestAutoMerge).mockResolvedValue({
      action: "disable-auto-merge",
      done: true,
    })
    window.localStorage.setItem("open-swe.reviews.mergeMethod", "squash")
    const client = makeQueryClient()
    const rendered = mount(client)
    await waitFor(() => expect(api.repoMergeMethods).toHaveBeenCalled())
    await act(async () => {})
    let finishList!: (result: typeof payload) => void
    vi.mocked(api.openPullRequests).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishList = resolve
        })
    )
    void client.refetchQueries({ queryKey: ["open-pull-requests"] })
    await waitFor(() => expect(api.openPullRequests).toHaveBeenCalledTimes(2))
    const disable = await screen.findByRole("button", {
      name: "Disable auto-merge",
    })
    await waitFor(() =>
      expect((disable as HTMLButtonElement).disabled).toBe(false)
    )
    fireEvent.click(disable)
    await waitFor(() =>
      expect(api.disablePullRequestAutoMerge).toHaveBeenCalled()
    )
    await screen.findByRole("button", { name: "Enable auto-merge" })
    await act(async () => {
      finishList({ ...payload, pullRequests: [initial] })
    })
    expect(
      screen.getByRole("button", { name: "Enable auto-merge" })
    ).toBeTruthy()
    rendered.unmount()
    mount(client)
    expect(
      await screen.findByRole("button", { name: "Enable auto-merge" })
    ).toBeTruthy()
    expect(
      screen.queryByRole("button", { name: "Disable auto-merge" })
    ).toBeNull()
  })

  it("shares queue entry across controls, remounts and status refreshes", async () => {
    const initial = pull(1, {
      ci: "pending",
      requiredChecksPassing: false,
      mergeQueueEnabled: true,
    })
    const client = makeQueryClient()
    const query = pullRequestStatusQuery("octocat", initial)
    client.setQueryData(query.queryKey, initial)
    vi.mocked(api.mergePullRequest).mockResolvedValue({
      action: "merge",
      done: true,
      auto_merge: true,
      in_merge_queue: true,
    })
    function Controls() {
      const { data } = useQuery({ ...query, staleTime: Infinity })
      return data && data.state === "open" ? (
        <>
          <MergePullRequest pr={data} />
          <MergePullRequest pr={data} />
        </>
      ) : null
    }
    const view = (
      <QueryClientProvider client={client}>
        <TooltipProvider>
          <Controls />
        </TooltipProvider>
      </QueryClientProvider>
    )
    const rendered = render(view)
    const buttons = await screen.findAllByRole("button", {
      name: "Enable auto-merge",
    })
    fireEvent.click(buttons[0]!)
    await waitFor(() =>
      expect(screen.getAllByRole("button", { name: "Queued" })).toHaveLength(2)
    )
    rendered.unmount()
    render(view)
    expect(screen.getAllByRole("button", { name: "Queued" })).toHaveLength(2)
    await act(async () => {
      client.setQueryData(query.queryKey, initial)
    })
    await screen.findAllByRole("button", { name: "Enable auto-merge" })
    await act(async () => {
      client.setQueryData(query.queryKey, { ...initial, state: "merged" })
    })
    await waitFor(() => expect(screen.queryByRole("button")).toBeNull())
  })

  it.each([
    [false, false],
    [false, true],
    [true, false],
    [true, true],
  ])(
    "keeps the PR open while waiting (queue enabled: %s, in queue: %s)",
    async (queueEnabled, inQueue) => {
      window.localStorage.setItem("open-swe.reviews.mergeMethod", "merge")
      vi.mocked(api.openPullRequests).mockResolvedValue({
        ...payload,
        pullRequests: [
          pull(1, {
            reviewDecision: "approved",
            mergeQueueEnabled: queueEnabled,
          }),
        ],
      })
      let finish!: (result: PullRequestActionResult) => void
      vi.mocked(api.mergePullRequest).mockImplementation(
        () =>
          new Promise((resolve) => {
            finish = resolve
          })
      )
      mount()
      await screen.findByText("Change 1")
      await chooseMergeMethod(1, "Squash merge")
      fireEvent.click(
        screen.getByRole("button", {
          name: queueEnabled ? "Add to merge queue" : "Squash and merge",
        })
      )
      await waitFor(() => expect(api.mergePullRequest).toHaveBeenCalled())
      await screen.findByText(
        queueEnabled ? "Adding to merge queue…" : /^Merged ·/
      )
      expect(screen.queryAllByText(/^Merged ·/)).toHaveLength(
        queueEnabled ? 0 : 1
      )
      finish({
        action: "merge",
        done: true,
        auto_merge: true,
        in_merge_queue: inQueue,
      })
      expect(
        await screen.findByRole("button", {
          name: inQueue ? "Queued" : "Disable auto-merge",
        })
      ).toBeTruthy()
      expect(screen.queryByText(/^Merged ·/)).toBeNull()
      const saved = window.localStorage.getItem("open-swe.reviews.mergeMethod")
      expect(saved).toBe(queueEnabled || inQueue ? "merge" : "squash")
      expect(toast.success).toHaveBeenCalledWith(
        inQueue ? "Queued acme/app#1" : "Auto-merge enabled for acme/app#1"
      )
    }
  )

  it("restores enabled auto-merge when disabling an existing request fails", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [pull(1, { autoMerge: true })],
    })
    vi.mocked(api.disablePullRequestAutoMerge).mockRejectedValue(
      new Error("Permission denied")
    )
    mount()
    await screen.findByRole("button", { name: "Disable auto-merge" })
    await act(async () => {})
    fireEvent.click(screen.getByRole("button", { name: "Disable auto-merge" }))
    await waitFor(() =>
      expect(api.disablePullRequestAutoMerge).toHaveBeenCalled()
    )
    await expectReported(
      "Could not disable auto-merge for acme/app#1",
      "Permission denied"
    )
    expect(
      screen.getByRole("button", { name: "Disable auto-merge" })
    ).toBeTruthy()
    expect(api.mergePullRequest).not.toHaveBeenCalled()
  })

  it("rolls a rejected merge back to a retry action", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [pull(1, { reviewDecision: "approved" })],
    })
    vi.mocked(api.mergePullRequest).mockRejectedValue(
      new Error("Required checks have not passed")
    )
    mount()
    await screen.findByText("Change 1")
    await chooseMergeMethod(1, "Merge commit")
    fireEvent.click(screen.getByRole("button", { name: "Merge" }))
    await expectReported(
      "Could not merge acme/app#1",
      "Required checks have not passed"
    )
    expect(screen.getByText("Change 1")).toBeTruthy()
    expect(screen.queryByText(/^Merged ·/)).toBeNull()
    expect(
      (
        (await screen.findByRole("button", {
          name: "Retry merge",
        })) as HTMLButtonElement
      ).disabled
    ).toBe(false)
  })

  it("opens the selected PR from the title without a separate reviewer destination", async () => {
    mount()
    const title = await screen.findByText("Change 1")
    const card = title.closest("li")!
    // The title opens the preview beside the list; GitHub stays an explicit link.
    expect(title.closest("a")).toBeNull()
    expect(title.closest("button")).toBeTruthy()
    expect(title.closest("h3")).toBeTruthy()
    expect(within(card).getByText("acme/app")).toBeTruthy()
    expect(screen.queryByText("feature/example")).toBeNull()
    expect(within(card).getByText("#1").closest("a")).toBeNull()
    expect(
      within(card).getByRole("link", { name: "GitHub" }).getAttribute("href")
    ).toBe("https://github.com/acme/app/pull/1")
    expect(within(card).queryByRole("link", { name: "Reviewer" })).toBeNull()
  })
  it("shows pending checks as Pending alongside the PR's other conditions", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [
        pull(1, { ci: "pending", pendingChecks: ["build"] }),
        pull(2, { ci: "pending", reviewDecision: "approved" }),
        pull(3, { ci: "pending", draft: true }),
        pull(4, { ci: "pending", mergeable: false }),
      ],
    })
    mount()
    await screen.findByText("Change 4")
    expect(cards().map(statuses)).toEqual([
      ["Pending", "Blocked"],
      ["Pending", "Blocked", "Approved"],
      ["Draft", "Pending"],
      ["Conflicted", "Pending"],
    ])
    openFilter("Filter by status")
    fireEvent.click(await screen.findByRole("option", { name: "Conflicted" }))
    expect(titles()).toEqual(["Change 4"])
  })
  it("shows fix actions on conflicted or failing drafts but not healthy drafts", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [
        pull(1, { draft: true, mergeable: false }),
        pull(2, { draft: true, ci: "failing" }),
        pull(3, { draft: true }),
      ],
    })
    mount()
    await screen.findByText("Change 3")
    const shown = cards()
    for (const card of shown)
      expect(within(card).getByText("Draft")).toBeTruthy()
    expect(within(shown[0]!).getByText("Conflicted")).toBeTruthy()
    expect(within(shown[1]!).getByText("Failing")).toBeTruthy()
    expect(within(shown[2]!).queryByText("Conflicted")).toBeNull()
    const fixes = (card: HTMLElement) =>
      within(card)
        .queryAllByRole("button", { name: "Fix up" })
        .map((button) => button.textContent)
    expect(fixes(shown[0]!)).toEqual(["Fix up"])
    expect(fixes(shown[1]!)).toEqual(["Fix up"])
    expect(fixes(shown[2]!)).toEqual([])
  })

  it("hides the review node and banner when the review backend is unavailable", async () => {
    vi.mocked(api.reviewSummaries).mockRejectedValue(
      new Error("Review records require the backend")
    )
    mount()
    await screen.findByText("Change 1")
    await waitFor(() =>
      expect(screen.queryByText("Loading review…")).toBeNull()
    )
    expect(screen.queryByText(/Review records require/)).toBeNull()
    expect(cards()).toHaveLength(2)
    for (const card of cards()) {
      expect(within(card).queryByText("Review unavailable")).toBeNull()
      expect(within(card).queryByText("Not reviewed")).toBeNull()
      expect(
        within(card).queryByRole("link", { name: /Open review/ })
      ).toBeNull()
    }
  })
  it("offers only global date sorting and passes it to the server", async () => {
    mount()
    await screen.findByText("Change 1")
    expect(api.openPullRequests).toHaveBeenCalledWith(
      "",
      "createdAt",
      "desc",
      1,
      "mine"
    )
    for (const name of ["PR", "Pull request", "Diffstat"]) {
      expect(screen.queryByRole("button", { name })).toBeNull()
    }
    await chooseSort("Oldest first")
    await waitFor(() =>
      expect(api.openPullRequests).toHaveBeenCalledWith(
        "",
        "createdAt",
        "asc",
        1,
        "mine"
      )
    )
    await chooseSort("Newest first")
    await waitFor(() =>
      expect(api.openPullRequests).toHaveBeenCalledWith(
        "",
        "createdAt",
        "desc",
        1,
        "mine"
      )
    )
    await chooseSort("Last updated")
    await waitFor(() =>
      expect(api.openPullRequests).toHaveBeenCalledWith(
        "",
        "updatedAt",
        "desc",
        1,
        "mine"
      )
    )
  })

  it("restores the user's last sort when returning without URL filters", async () => {
    const first = mount()
    await screen.findByText("Change 1")
    await chooseSort("Last updated")
    await chooseSort("Oldest first")
    await waitFor(() =>
      expect(api.openPullRequests).toHaveBeenLastCalledWith(
        "",
        "updatedAt",
        "asc",
        1,
        "mine"
      )
    )
    first.unmount()
    vi.mocked(api.openPullRequests).mockClear()
    mount()
    await screen.findByText("Change 1")
    expect(api.openPullRequests).toHaveBeenLastCalledWith(
      "",
      "updatedAt",
      "asc",
      1,
      "mine"
    )
  })

  it("reads details for the first rows only, leaving the rest to scrolling", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: Array.from({ length: 12 }, (_, index) =>
        pull(index + 1, { detailsLoading: true, additions: null })
      ),
    })
    let resolve!: (value: OpenPullRequest) => void
    vi.mocked(api.pullRequestStatus).mockImplementation(
      () =>
        new Promise((done) => {
          resolve = done
        })
    )
    mount()
    await screen.findByText("Change 10")
    expect(screen.queryByText("Change 11")).toBeNull()
    expect(cards()).toHaveLength(10)
    await waitFor(() => expect(api.pullRequestStatus).toHaveBeenCalledTimes(10))
    resolve(pull(10))
    await waitFor(() =>
      expect(
        screen.getByLabelText("10 lines added, 3 lines deleted")
      ).toBeTruthy()
    )
  })

  it("renders the list's rows but reads no per-PR details until active", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: payload.pullRequests.map((pr) => ({
        ...pr,
        detailsLoading: true,
      })),
    })
    const client = makeQueryClient()
    client.setDefaultOptions({ queries: { retry: false } })
    const list = (active: boolean) => (
      <QueryClientProvider client={client}>
        <TooltipProvider>
          <PullRequestListActive value={active}>
            <OpenPullRequests
              login="octocat"
              scope="mine"
              filters={{}}
              onSelect={() => {}}
              onFiltersChange={() => {}}
            />
          </PullRequestListActive>
        </TooltipProvider>
      </QueryClientProvider>
    )
    const { rerender } = render(list(false))
    await screen.findByText("Change 1")
    expect(api.openPullRequests).toHaveBeenCalled()
    expect(api.pullRequestStatus).not.toHaveBeenCalled()
    expect(api.reviewSummaries).not.toHaveBeenCalled()
    expect(api.pullRequestThreadStatus).not.toHaveBeenCalled()

    rerender(list(true))
    await waitFor(() => expect(api.pullRequestStatus).toHaveBeenCalledTimes(2))
    expect(api.reviewSummaries).toHaveBeenCalled()
  })

  it("loads the next GitHub page as soon as the loaded rows run out", async () => {
    vi.mocked(api.openPullRequests).mockImplementation(
      async (_repo, _sort, _direction, page = 1) => ({
        ...payload,
        pullRequests: Array.from({ length: 10 }, (_, index) =>
          pull((page - 1) * 10 + index + 1)
        ),
        nextPage: page === 1 ? 2 : null,
      })
    )
    mount()
    await screen.findByText("Change 10")
    await waitFor(() =>
      expect(api.openPullRequests).toHaveBeenLastCalledWith(
        "",
        "createdAt",
        "desc",
        2,
        "mine"
      )
    )
    await screen.findByText(/10 of 20 PRs/)
    expect(titles()).toEqual(
      Array.from({ length: 10 }, (_, index) => `Change ${index + 1}`)
    )
    expect(api.openPullRequests).toHaveBeenCalledTimes(2)
  })

  it("finds a pull request by its combined repository and number", async () => {
    mount()
    await screen.findByText("Change 1")
    fireEvent.change(
      screen.getByPlaceholderText("Search title, description, or PR number…"),
      {
        target: { value: "acme/app #1" },
      }
    )
    await waitFor(() => expect(titles()).toEqual(["Change 1"]))
  })

  it("finds short typoed titles without a stored search result", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [
        pull(2, { repo: "langchain-ai/langchainplus", title: "Fix typo" }),
      ],
    })
    mount()
    await screen.findByText("Fix typo")
    fireEvent.change(
      screen.getByPlaceholderText("Search title, description, or PR number…"),
      { target: { value: "fiz typo" } }
    )
    await waitFor(() => {
      const rows = within(section()).getAllByRole("listitem")
      expect(rows).toHaveLength(1)
      expect(within(rows[0]!).getByText("Fix typo")).toBeTruthy()
    })
  })

  it("shows no PRs and offers a repository filter when the search times out", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [],
      incomplete: true,
    })
    vi.mocked(api.repos).mockResolvedValue({
      installations: [],
      repositories: [
        { full_name: "acme/app", private: false, archived: false },
        { full_name: "acme/other", private: true, archived: false },
      ],
    })
    mount()
    // The loading placeholder is a named status; the timeout notice is not.
    expect(await screen.findByRole("status", { name: "" })).toHaveProperty(
      "textContent",
      expect.stringContaining("Filter by repository")
    )
    expect(within(section()).queryAllByRole("listitem")).toHaveLength(0)
    expect(await repoOptions()).toEqual(["app", "other"])
    searchRepos("ACME OTHER")
    expect(repoListOptions()).toEqual(["other"])
  })

  it("keeps the review verdict while GitHub decides whether the branch merges", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [
        pull(1, {
          reviewDecision: "approved",
          mergeable: null,
          mergeState: "unknown",
        }),
      ],
    })
    mount()
    const card = (await screen.findByText("Change 1")).closest("li")!
    expect(within(card).getByText("Approved")).toBeTruthy()
    expect(within(card).queryByText("Status unavailable")).toBeNull()
    // The card offers the merge and lets GitHub reject it.
    expect(within(card).getByRole("button", { name: MERGE })).toBeTruthy()
  })

  it("shows review required instead of approved when approvals are still missing", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [
        pull(1, { reviewDecision: "approved", reviewRequired: true }),
      ],
    })
    mount()
    const card = (await screen.findByText("Change 1")).closest("li")!
    expect(within(card).getByText("Approval required")).toBeTruthy()
    expect(within(card).queryByText("Approved")).toBeNull()
    expect(within(card).queryByRole("button", { name: MERGE })).toBeNull()
  })

  it("offers auto-merge and names a required check that never reported", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [
        pull(1, {
          reviewDecision: "approved",
          missingChecks: ["Lint Final Results"],
          requiredChecksPassing: false,
        }),
      ],
    })
    mount()
    const card = (await screen.findByText("Change 1")).closest("li")!
    expect(
      within(card).getByText("Merge blocked: Lint Final Results never reported")
    ).toBeTruthy()
    expect(
      within(card).getByRole("button", { name: "Enable auto-merge" })
    ).toHaveProperty("disabled", false)
    expect(
      within(card).getByRole("button", { name: "Update branch" })
    ).toBeTruthy()
  })

  it("shows a required review without enabling Fix up", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [
        pull(1, {
          reviewRequired: true,
          reviewDecision: "approved",
          requiredChecksPassing: false,
        }),
      ],
    })
    mount()
    expect(await screen.findByText("Approval required")).toBeTruthy()
    expect(screen.queryByText("Approved")).toBeNull()
    expect(screen.queryByText("Failing")).toBeNull()
    expect(screen.queryByRole("button", { name: "Fix up" })).toBeNull()
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Enable auto-merge" })
      ).toHaveProperty("disabled", false)
    )
    expect(
      screen.getByRole("button", { name: "Request review in Slack" })
    ).toHaveProperty("disabled", false)
  })

  it("offers both a fix and a merge when only optional checks fail", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [
        pull(1, {
          reviewDecision: "approved",
          mergeState: "unstable",
          ci: "failing",
          failingChecks: ["Browser E2E"],
        }),
      ],
    })
    mount()
    const card = (await screen.findByText("Change 1")).closest("li")!
    expect(within(card).getByText("Failing")).toBeTruthy()
    expect(within(card).getByText("Browser E2E")).toBeTruthy()
    expect(within(card).getByRole("button", { name: "Fix up" })).toBeTruthy()
    expect(within(card).getByRole("button", { name: MERGE })).toBeTruthy()
  })

  it("shows a draft's conflicts and failing checks alongside Draft", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [
        pull(1, { draft: true, mergeable: false, mergeState: "dirty" }),
        pull(2, {
          repo: "acme/other",
          draft: true,
          ci: "failing",
          failingChecks: ["Browser E2E"],
        }),
        pull(3, { repo: "acme/third", draft: true }),
      ],
    })
    mount()
    const card = async (title: string) =>
      within((await screen.findByText(title)).closest("li")!)
    expect((await card("Change 1")).getByText("Conflicted")).toBeTruthy()
    expect((await card("Change 2")).getByText("Failing")).toBeTruthy()
    for (const title of ["Change 1", "Change 2", "Change 3"]) {
      expect((await card(title)).getByText("Draft")).toBeTruthy()
    }
    // Filtering by Conflicted has to reach the conflicted draft.
    openFilter("Filter by status")
    fireEvent.click(await screen.findByRole("option", { name: "Conflicted" }))
    expect(titles()).toEqual(["Change 1"])
  })

  it.each([
    ["pending", false],
    ["failing", false],
    ["unknown", null],
    ["passing", true],
    ["failing", true],
    ["pending", true],
    ["none", true],
  ] as const)(
    "waits for required checks (%s, %s), not optional CI, before merging",
    async (ci, requiredChecksPassing) => {
      vi.mocked(api.openPullRequests).mockResolvedValue({
        ...payload,
        pullRequests: [
          pull(1, { ci, requiredChecksPassing, mergeState: "unstable" }),
        ],
      })
      mount()
      await screen.findByText("Change 1")
      const button = await screen.findByRole("button", {
        name:
          requiredChecksPassing === true
            ? "Squash and merge"
            : "Enable auto-merge",
      })
      await waitFor(() => expect(button).toHaveProperty("disabled", false))
    }
  )

  it("withholds the merge only where GitHub has already refused it", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [
        pull(1, { mergeable: false, mergeState: "dirty" }),
        pull(2, { repo: "acme/other", draft: true }),
        pull(3, { repo: "acme/third", ci: "failing", failingChecks: ["E2E"] }),
      ],
    })
    mount()
    const card = async (title: string) =>
      within((await screen.findByText(title)).closest("li")!)
    const merge = { name: MERGE }
    expect((await card("Change 1")).queryByRole("button", merge)).toBeNull()
    expect((await card("Change 2")).queryByRole("button", merge)).toBeNull()
    // A failing check may be one GitHub does not require, so the attempt stands.
    expect((await card("Change 3")).getByRole("button", merge)).toBeTruthy()
  })

  it("offers the merge method used last time", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [pull(1, { reviewDecision: "approved" })],
    })
    vi.mocked(api.mergePullRequest).mockResolvedValue({
      action: "merge",
      done: true,
    })
    mount()
    await screen.findByText("Change 1")
    expect(
      await screen.findByRole("button", { name: "Squash and merge" })
    ).toBeTruthy()
    await chooseMergeMethod(1, "Rebase merge")
    fireEvent.click(screen.getByRole("button", { name: "Rebase and merge" }))
    await waitFor(() =>
      expect(window.localStorage.getItem("open-swe.reviews.mergeMethod")).toBe(
        "rebase"
      )
    )
    cleanup()
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [pull(2, { reviewDecision: "approved" })],
    })
    mount()
    await screen.findByText("Change 2")
    expect(
      await screen.findByRole("button", { name: "Rebase and merge" })
    ).toBeTruthy()
  })

  it("offers only the merge methods the repository allows", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [
        pull(1, { reviewDecision: "approved" }),
        pull(2, { repo: "acme/other", reviewDecision: "approved" }),
      ],
    })
    vi.mocked(api.repoMergeMethods).mockImplementation(async (repo) => ({
      mergeMethods: repo === "acme/app" ? ["squash"] : ["squash", "merge"],
    }))
    vi.mocked(api.mergePullRequest).mockResolvedValue({
      action: "merge",
      done: true,
    })
    mount()
    await screen.findByText("Change 2")
    const card = screen.getByText("Change 1").closest("li")!
    const only = await within(card).findByRole("button", {
      name: "Squash and merge",
    })
    fireEvent.keyDown(
      within(card).getByRole("button", { name: "Merge method for PR #1" }),
      { key: "Enter", code: "Enter" }
    )
    const menu = await screen.findByRole("menu")
    expect(within(menu).queryAllByRole("menuitemradio")).toHaveLength(0)
    expect(
      within(menu).getByRole("menuitem", { name: /Merge without waiting/ })
    ).toBeTruthy()
    fireEvent.keyDown(menu, { key: "Escape", code: "Escape" })
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull())
    expect(await mergeOptions(2)).toEqual(["Squash merge", "Merge commit"])
    const pair = screen.getByText("Change 2").closest("li")!
    expect(
      within(pair).getByRole("button", { name: "Squash and merge" })
    ).toBeTruthy()
    fireEvent.click(only)
    await waitFor(() =>
      expect(api.mergePullRequest).toHaveBeenCalledWith(
        expect.objectContaining({ number: 1 }),
        "squash",
        false,
        false,
        false
      )
    )
  })

  it("offers every merge method when the repository settings cannot be read", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [pull(1, { reviewDecision: "approved" })],
    })
    vi.mocked(api.repoMergeMethods).mockRejectedValue(
      new Error("Repository settings unavailable")
    )
    vi.mocked(api.mergePullRequest).mockResolvedValue({
      action: "merge",
      done: true,
    })
    mount()
    await screen.findByText("Change 1")
    expect(await mergeOptions(1)).toEqual([
      "Squash merge",
      "Merge commit",
      "Rebase merge",
    ])
    expect(screen.queryByRole("alert")).toBeNull()
    await chooseMergeMethod(1, "Rebase merge")
    fireEvent.click(screen.getByRole("button", { name: "Rebase and merge" }))
    await waitFor(() =>
      expect(api.mergePullRequest).toHaveBeenCalledWith(
        expect.objectContaining({ number: 1 }),
        "rebase",
        false,
        false,
        false
      )
    )
  })

  it("rediscovers a reopened PR on manual refresh", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [pull(1, { detailsLoading: true })],
    })
    vi.mocked(api.pullRequestStatus)
      .mockResolvedValueOnce(null)
      .mockResolvedValue(pull(1))
    mount()
    await waitFor(() => expect(api.pullRequestStatus).toHaveBeenCalledOnce())
    await waitFor(() => expect(screen.queryByText("Change 1")).toBeNull())
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }))
    expect(await screen.findByText("Change 1")).toBeTruthy()
    await waitFor(() => expect(api.pullRequestStatus).toHaveBeenCalledTimes(2))
  })

  it("filters conflicts and sends the applied repository to the server", async () => {
    vi.mocked(api.openPullRequests).mockImplementation(async (repo) => ({
      ...payload,
      pullRequests: payload.pullRequests.filter(
        (pr) => !repo || repo.split(",").includes(pr.repo)
      ),
    }))
    vi.mocked(api.repos).mockResolvedValue({
      installations: [],
      repositories: [
        { full_name: "globex/quiet", private: false, archived: false },
        { full_name: "acme/other", private: true, archived: false },
        { full_name: "acme/app", private: false, archived: false },
      ],
    })
    mount()
    await screen.findByText("Change 1")
    openFilter("Filter by status")
    fireEvent.click(await screen.findByRole("option", { name: "Conflicted" }))
    expect(titles()).toEqual(["Change 2"])
    fireEvent.click(screen.getByRole("option", { name: "Blocked" }))
    expect(titles()).toEqual(["Change 2", "Change 1"])
    // Picking an option refocuses the filter on the next frame.
    await act(() => new Promise(requestAnimationFrame))
    fireEvent.keyDown(
      screen.getByRole("combobox", { name: "Filter by status" }),
      { key: "Escape" }
    )
    // Options come from the accessible repository list, so globex/quiet is
    // offered even though no PR names it.
    expect(await repoOptions()).toEqual([
      "acme/app",
      "acme/other",
      "globex/quiet",
    ])
    searchRepos("ACME/OT")
    expect(repoListOptions()).toEqual(["acme/other"])
    fireEvent.click(await screen.findByRole("option", { name: "acme/other" }))
    await waitFor(() =>
      expect(api.openPullRequests).toHaveBeenLastCalledWith(
        "acme/other",
        "createdAt",
        "desc",
        1,
        "mine"
      )
    )
    searchRepos("app")
    fireEvent.click(await screen.findByRole("option", { name: "acme/app" }))
    await waitFor(() =>
      expect(api.openPullRequests).toHaveBeenLastCalledWith(
        "acme/other,acme/app",
        "createdAt",
        "desc",
        1,
        "mine"
      )
    )
  })

  it("shows refresh progress immediately and retains a labeled stale snapshot on failure", async () => {
    mount()
    await screen.findByText("Change 1")
    let reject!: (error: Error) => void
    vi.mocked(api.openPullRequests).mockImplementationOnce(
      () =>
        new Promise((_resolve, fail) => {
          reject = fail
        })
    )
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }))
    await screen.findByText("Refreshing from GitHub…")
    expect(
      (screen.getByRole("button", { name: "Refresh" }) as HTMLButtonElement)
        .disabled
    ).toBe(true)
    reject(new Error("GitHub unavailable"))
    await screen.findByRole("alert")
    expect(screen.getByRole("alert").textContent).toContain("previous snapshot")
    expect(screen.getByText("Change 1")).toBeTruthy()
  })

  it("limits inline failures to three", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [
        pull(1, { deletions: 100 }),
        pull(2, {
          ci: "failing",
          failingChecks: ["one", "two", "three", "four", "five"],
        }),
      ],
    })
    mount()
    await screen.findByText("Change 1")
    const more = screen.getByText("+2 more").closest("details")!
    expect(more.open).toBe(false)
    expect(within(more).getByText("four")).toBeTruthy()
    expect(screen.queryByText("Lines added")).toBeNull()
    expect(
      screen.getByLabelText("1 lines added, 100 lines deleted")
    ).toBeTruthy()
  })

  it("restores linked bug and flag counts with review progress", async () => {
    vi.mocked(api.reviewSummaries).mockResolvedValue({
      "acme/other#2": null,
      "acme/app#1": {
        thread_id: "review-1",
        owner: "acme",
        repo: "app",
        number: 1,
        title: "Change 1",
        url: "",
        author: "octocat",
        head_ref: "feature/example",
        base_ref: "main",
        head_sha: "",
        watch: false,
        status: "running",
        updated_at: null,
        counts: { open: 5, resolved: 0, dismissed: 0, bugs: 2, flags: 3 },
      },
    })
    mount()
    const link = await screen.findByRole("link", {
      name: "Open review: 2 bugs, 3 flags",
    })
    expect(link.getAttribute("href")).toBe("/reviews/acme/app/pull/1")
    expect(within(link).getByText("Reviewing…")).toBeTruthy()
    expect(screen.getByText("Not reviewed")).toBeTruthy()
  })

  it("shows a pill for every condition a PR is in", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [
        pull(1, { draft: true, mergeable: false, ci: "failing" }),
        pull(2, { mergeable: false, ci: "failing" }),
        pull(3, { ci: "failing", reviewDecision: "approved" }),
        pull(4, { reviewDecision: "changes_requested" }),
        pull(5, { reviewDecision: "approved" }),
        pull(6, { mergeState: "clean" }),
      ],
    })
    mount()
    await screen.findByText("Change 6")
    expect(cards().map(statuses)).toEqual([
      ["Draft", "Conflicted", "Failing"],
      ["Conflicted", "Failing"],
      ["Failing", "Blocked", "Approved"],
      ["Changes Requested"],
      ["Blocked", "Approved"],
      ["Reviewable"],
    ])
  })

  it("queues the fix in the background and keeps the button disabled after success", async () => {
    let resolve!: (value: PullRequestThreadResult) => void
    vi.mocked(api.fixUpPullRequest).mockImplementation(
      () =>
        new Promise((done) => {
          resolve = done
        })
    )
    mount()
    fireEvent.click(await screen.findByRole("button", { name: "Fix up" }))
    expect(
      (
        (await screen.findByRole("button", {
          name: "Fix up queued",
        })) as HTMLButtonElement
      ).disabled
    ).toBe(true)
    expect(api.fixUpPullRequest).toHaveBeenCalledWith(
      expect.objectContaining(payload.pullRequests[0]!)
    )
    resolve({ thread_id: "fix-thread", already_running: false })
    const queued = await screen.findByRole("button", {
      name: "Fix up queued",
    })
    expect((queued as HTMLButtonElement).disabled).toBe(true)
    fireEvent.click(queued)
    expect(api.fixUpPullRequest).toHaveBeenCalledTimes(1)
    expect(navigate).not.toHaveBeenCalled()
    expect(cards()).toHaveLength(2)
  })

  it("closes a single pull request only after confirmation", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [pull(1)],
    })
    vi.mocked(api.closePullRequest).mockResolvedValue({
      action: "close",
      done: true,
    })
    mount()
    const card = (await screen.findByText("Change 1")).closest("li")!
    fireEvent.click(within(card).getByRole("button", { name: "Close" }))
    const dialog = await screen.findByRole("dialog")
    expect(within(dialog).getByText("Close acme/app#1?")).toBeTruthy()
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }))
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
    expect(api.closePullRequest).not.toHaveBeenCalled()
    expect(screen.getByText("Change 1")).toBeTruthy()
    fireEvent.click(within(card).getByRole("button", { name: "Close" }))
    const reopened = await screen.findByRole("dialog")
    fireEvent.change(within(reopened).getByRole("textbox"), {
      target: { value: "  Superseded by #2  " },
    })
    fireEvent.click(
      within(reopened).getByRole("button", { name: "Close pull request" })
    )
    await waitFor(() =>
      expect(within(card).getByText(/^Closed ·/)).toBeTruthy()
    )
    expect(within(card).queryByRole("button", { name: "Close" })).toBeNull()
    expect(api.closePullRequest).toHaveBeenCalledWith(
      expect.objectContaining({ number: 1 }),
      "Superseded by #2"
    )
    expect(toast.success).toHaveBeenCalledWith("Closed acme/app#1")
  })

  it("marks a draft ready for review from its own card", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [pull(1, { draft: true }), pull(2, { repo: "acme/other" })],
    })
    vi.mocked(api.markPullRequestReady).mockResolvedValue({
      action: "mark-ready",
      done: true,
    })
    mount()
    await screen.findByText("Change 2")
    const shown = cards()
    expect(statuses(shown[0]!)).toEqual(["Draft"])
    expect(
      within(shown[1]!).queryByRole("button", { name: "Mark ready" })
    ).toBeNull()
    fireEvent.click(
      within(shown[0]!).getByRole("button", { name: "Mark ready" })
    )
    await waitFor(() =>
      expect(api.markPullRequestReady).toHaveBeenCalledWith(
        expect.objectContaining({ number: 1, draft: true })
      )
    )
    const marked = await within(shown[0]!).findByRole("button", {
      name: "Marked ready",
    })
    expect((marked as HTMLButtonElement).disabled).toBe(true)
    expect(toast.success).toHaveBeenCalledWith(
      "Marked acme/app#1 ready for review"
    )
  })

  it("surfaces a repository rule violation from a merge the dashboard could not predict", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [pull(1)],
    })
    vi.mocked(api.mergePullRequest).mockRejectedValue(
      new Error(
        "Repository rule violations found — A conversation must be resolved before this pull request can be merged"
      )
    )
    mount()
    const card = (await screen.findByText("Change 1")).closest("li")!
    await chooseMergeMethod(1, "Squash merge")
    fireEvent.click(
      within(card).getByRole("button", { name: "Squash and merge" })
    )
    await expectReported(
      "Could not merge acme/app#1",
      "A conversation must be resolved"
    )
    expect(within(card).getByText("Change 1")).toBeTruthy()
  })

  it("offers addressing comments only when conversations are left to address", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [
        pull(1, { unresolvedThreads: 3 }),
        pull(2, { repo: "acme/other", unresolvedThreads: 0 }),
        pull(3, { repo: "acme/third", unresolvedThreads: null }),
        pull(4, { repo: "acme/fourth", unresolvedThreads: 1 }),
      ],
    })
    mount()
    await screen.findByText("Change 4")
    const shown = cards()
    expect(
      within(shown[0]!).getByText("3 unresolved conversations")
    ).toBeTruthy()
    expect(within(shown[1]!).queryByText(/unresolved conversation/)).toBeNull()
    expect(
      within(shown[2]!).getByText("Conversations unavailable")
    ).toBeTruthy()
    expect(
      within(shown[3]!).getByText("1 unresolved conversation")
    ).toBeTruthy()
    const address = "Fix up"
    expect(
      await within(shown[0]!).findByRole("button", { name: address })
    ).toBeTruthy()
    expect(
      within(shown[1]!).queryByRole("button", { name: address })
    ).toBeNull()
    // An unreadable count cannot hide a real action.
    expect(
      within(shown[2]!).getByRole("button", { name: address })
    ).toBeTruthy()
    expect(
      within(shown[3]!).getByRole("button", { name: address })
    ).toBeTruthy()
  })

  it("queues the comment fixes in the background and keeps the button disabled after success", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [pull(1, { unresolvedThreads: 2 })],
    })
    let resolve!: (value: PullRequestThreadResult) => void
    vi.mocked(api.fixUpPullRequest).mockImplementation(
      () =>
        new Promise((done) => {
          resolve = done
        })
    )
    mount()
    const card = (await screen.findByText("Change 1")).closest("li")!
    fireEvent.click(await within(card).findByRole("button", { name: "Fix up" }))
    expect(
      (
        (await within(card).findByRole("button", {
          name: "Fix up queued",
        })) as HTMLButtonElement
      ).disabled
    ).toBe(true)
    expect(api.fixUpPullRequest).toHaveBeenCalledWith(
      expect.objectContaining({ number: 1, unresolvedThreads: 2 })
    )
    resolve({ thread_id: "comments-thread", already_running: false })
    const queued = await within(card).findByRole("button", {
      name: "Fix up queued",
    })
    expect((queued as HTMLButtonElement).disabled).toBe(true)
    fireEvent.click(queued)
    expect(api.fixUpPullRequest).toHaveBeenCalledTimes(1)
    expect(toast.success).toHaveBeenCalledWith("Fix up queued for acme/app#1")
    expect(navigate).not.toHaveBeenCalled()
  })

  it("reports a run that is already addressing the comments", async () => {
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [pull(1, { unresolvedThreads: 1 })],
    })
    vi.mocked(api.fixUpPullRequest).mockResolvedValue({
      thread_id: "comments-thread",
      already_running: true,
    })
    mount()
    const card = (await screen.findByText("Change 1")).closest("li")!
    fireEvent.click(await within(card).findByRole("button", { name: "Fix up" }))
    expect(
      await within(card).findByRole("button", { name: "Fixing up" })
    ).toBeTruthy()
    expect(toast.success).toHaveBeenCalledWith("Already fixing up acme/app#1")
  })

  it("does not address comments while the associated thread is running", async () => {
    vi.mocked(api.pullRequestThreadStatus).mockResolvedValue({ running: true })
    vi.mocked(api.openPullRequests).mockResolvedValue({
      ...payload,
      pullRequests: [pull(1, { unresolvedThreads: 4 })],
    })
    mount()
    const button = await screen.findByRole("button", {
      name: "Fixing up",
    })
    expect((button as HTMLButtonElement).disabled).toBe(true)
    expect(screen.queryByRole("button", { name: "Fix up" })).toBeNull()
    fireEvent.click(button)
    expect(api.fixUpPullRequest).not.toHaveBeenCalled()
  })
})
