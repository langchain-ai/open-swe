import {
  HostError,
  type PluginHost,
  type PullRequestSummary,
} from "@openswe/plugin-sdk"
import { describe, expect, it } from "vitest"

import { StoredCapture } from "./capture"
import { InboxSnapshot } from "./inboxSnapshot"
import { Limiter } from "./limiter"
import { PixelChange } from "./pixelChange"
import { DESIGN_QA_REPOSITORY } from "./pullRequest"
import { DesignQa } from "./queries"

const REPOSITORY = "acme/web"

/** A capture key whose time-ordered id sorts by `order`. */
const key = (pull: number, order: number) =>
  `pulls/${pull}/0190${String(order).padStart(4, "0")}-0000-7000-8000-000000000000`

/** A host whose storage holds `documents` by collection, and refuses an empty prefix as the web UI does. */
function host(documents: Record<string, Record<string, object>>): PluginHost {
  return {
    storage: {
      collection: (collection: string) => ({
        get: async (name: string) => {
          const document = documents[collection]?.[name]
          return document ? { key: name, document, updatedAt: null } : null
        },
        put: async (name: string, document: object) => {
          const stored = (documents[collection] ??= {})
          stored[name] = document
          return { key: name, document, updatedAt: null }
        },
        delete: async (name: string) => {
          const stored = documents[collection]
          if (!stored || !(name in stored))
            throw new HostError("document not found", 404)
          delete stored[name]
        },
        query: async ({
          prefix,
          startAfter,
          limit,
        }: {
          prefix?: string
          startAfter?: string
          limit: number
        }) => {
          if (prefix === "")
            throw new Error("prefix must be a non-empty string")
          return Object.entries(documents[collection] ?? {})
            .sort(([a], [b]) => (a < b ? -1 : 1))
            .filter(
              ([name]) =>
                name.startsWith(prefix ?? "") &&
                (startAfter === undefined || name > startAfter)
            )
            .slice(0, limit)
            .map(([name, document]) => ({
              key: name,
              document,
              updatedAt: null,
            }))
        },
      }),
    },
  } as unknown as PluginHost
}

describe("DesignQa", () => {
  it("remembers the comparison mode without overwriting inbox preferences", async () => {
    const inbox = { pageSize: 50, sort: "risk-high", layout: "list" } as const
    const documents = { preferences: { inbox } }
    const qa = DesignQa.of(host(documents))

    expect(await qa.comparisonMode()).toBe("split")
    await qa.saveComparisonMode("onion")

    const reopened = DesignQa.of(host(documents))
    expect(await reopened.comparisonMode()).toBe("onion")
    expect(await reopened.preferences()).toEqual(inbox)
    await reopened.savePreferences({ ...inbox, pageSize: 100 })
    expect(await qa.comparisonMode()).toBe("onion")
  })

  it("selects each pull request's newest capture, and newest pair, across pages", async () => {
    const paired = {
      status: "complete",
      report: { scenarios: [{ before_url: "base.png", after_url: "pr.png" }] },
    }
    // Enough captures of other pull requests to fill more than one page.
    const captures = Object.fromEntries([
      [key(7, 1), paired],
      [key(7, 2), { status: "failed" }],
      [key(9, 1), { status: "complete" }],
      ...Array.from({ length: 600 }, (_, index) => [
        key(1000 + index, 1),
        paired,
      ]),
    ])
    const qa = DesignQa.of(host({ captures }))

    const { runs, latest } = await qa.latestRunByPull(REPOSITORY)

    expect(latest.get(7)?.id).toBe(key(7, 2).split("/")[2])
    expect(runs.get(7)?.id).toBe(key(7, 1).split("/")[2])
    expect(latest.get(9)?.id).toBe(key(9, 1).split("/")[2])
    expect(runs.has(9)).toBe(false)
    expect(runs.get(1599)?.id).toBe(key(1599, 1).split("/")[2])
    expect(latest.has(8)).toBe(false)
  })

  it("lists only saved pairs, keeping one through a later attempt", async () => {
    const created = new Date(Date.now() - 60_000).toISOString()
    const requested = new Date().toISOString()
    const paired = {
      status: "complete",
      created_at: created,
      report: {
        scenarios: [{ before_url: "base.png", after_url: "pr.png" }],
      },
    }
    const qa = DesignQa.of(
      host({
        captures: {
          [key(11, 1)]: {
            status: "failed",
            error: "Browser unavailable",
            created_at: created,
          },
          [key(12, 1)]: { status: "complete", created_at: created },
          [key(15, 1)]: { status: "failed", created_at: requested },
          [key(16, 1)]: {
            status: "running",
            created_at: requested,
            updated_at: requested,
          },
          [key(17, 1)]: paired,
          [key(14, 1)]: paired,
          [key(18, 1)]: paired,
          [key(18, 2)]: {
            status: "failed",
            error: "Browser unavailable",
            created_at: requested,
          },
        },
        review_outcomes: Object.fromEntries(
          [
            [7, "failed", "Browser unavailable", requested],
            [9, "skipped", "No visual changes", requested],
            [10, "blocked", "Browser unavailable", requested],
            [11, "queued", "Capture requested", requested],
            [12, "blocked", "Preview pending: preview is deploying", requested],
            [13, "queued", "Capture requested", requested],
            [14, "failed", "Browser unavailable", requested],
            [15, "queued", "Capture requested", created],
            [16, "skipped", "No visual changes", created],
            [17, "skipped", "No visual changes", requested],
          ].map(([number, status, reason, createdAt]) => [
            `pulls/${number}/attempt`,
            {
              id: `attempt-${number}`,
              status,
              reason,
              head_sha: "head",
              created_at: createdAt,
            },
          ])
        ),
      })
    )
    const found = await qa.latestRunByPull(REPOSITORY)
    const pull: PullRequestSummary = {
      repository: REPOSITORY,
      number: 7,
      title: "Update navigation",
      url: "https://github.com/acme/web/pull/7",
      draft: false,
      author: "alice",
      createdAt: null,
      updatedAt: null,
    }
    const numbers = [7, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19]
    const outcomes = await Promise.all(
      numbers.map((number) => qa.reviewOutcomes(REPOSITORY, number))
    )
    for (const pinned of [false, true]) {
      const listed = numbers.flatMap((number, index) => {
        const item = DesignQa.item(
          { ...pull, number },
          found,
          null,
          pinned,
          outcomes[index] ?? []
        )
        return item ? [item] : []
      })
      expect(listed.map((item) => item.pull.number)).toEqual([14, 17, 18])
      expect(listed[2]?.run?.report?.scenarios[0]?.before_url).toBe("base.png")
      expect(listed[2]?.attempt?.reason).toBe("Browser unavailable")
    }
    expect(
      DesignQa.item({ ...pull, number: 18 }, found, undefined, false, [])
        ?.attempt
    ).toBeNull()
    expect(DesignQa.attempt(found, 18, [], "new-head")).toBeNull()
  })

  it("only lists pins from langchainplus without deleting older pins", async () => {
    const oldPin = {
      repository: "acme/web",
      number: 7,
      title: "Old pin",
      pinnedAt: "2026-11-19T10:00:00Z",
    }
    const pins = {
      "acme/web/7": oldPin,
      "langchain-ai/langchainplus/8": {
        ...oldPin,
        repository: DESIGN_QA_REPOSITORY,
        number: 8,
      },
    }
    const qa = DesignQa.of(host({ pins }))

    expect((await qa.pins()).map(({ number }) => number)).toEqual([8])
    expect(pins["acme/web/7"]).toEqual(oldPin)
  })

  it("filters live and remembered search results to langchainplus without losing pagination", async () => {
    const pull = {
      repository: DESIGN_QA_REPOSITORY,
      number: 8,
      title: "In scope",
      author: "ada",
      url: "https://github.com/langchain-ai/langchainplus/pull/8",
      draft: false,
      createdAt: "2026-11-19T10:00:00Z",
      updatedAt: "2026-11-19T10:00:00Z",
    } satisfies PullRequestSummary
    const pulls = [{ ...pull, repository: "acme/web", number: 7 }, pull]
    const search = { pulls, nextPage: 2, incomplete: false }
    const qa = DesignQa.of({
      ...host({ inbox: { mine: InboxSnapshot.document(pulls) } }),
      pulls: { search: async () => search },
    } as unknown as PluginHost)

    expect(await qa.searchPage("mine", 1)).toEqual({ ...search, pulls: [pull] })
    expect(await qa.snapshot("mine")).toEqual([pull])
  })

  it("unpins the normalized key and treats an already removed pin as unpinned", async () => {
    const qa = DesignQa.of(
      host({
        pins: {
          "langchain-ai/langchainplus/7": {
            repository: "langchain-ai/langchainplus",
            number: 7,
            title: "Fix",
            pinnedAt: "2026-11-19T10:00:00Z",
          },
        },
      })
    )
    const pr = { owner: "LangChain-AI", repo: "LangChainPlus", number: 7 }

    await qa.unpin(pr)
    expect(await qa.pins()).toEqual([])
    await expect(qa.unpin(pr)).resolves.toBeUndefined()
  })

  it.each([
    new HostError("installation not found", 404),
    new HostError("document not found", 403),
    new HostError("Storage unavailable", 503),
    new Error("Network unavailable"),
  ])("does not hide an unpin failure: %s", async (error) => {
    const qa = DesignQa.of({
      storage: {
        collection: () => ({
          delete: async () => {
            throw error
          },
        }),
      },
    } as unknown as PluginHost)

    await expect(
      qa.unpin({ owner: "acme", repo: "web", number: 7 })
    ).rejects.toBe(error)
  })

  it("reads hundreds of pull requests a few at a time, and lets a rate limit be retried", async () => {
    let running = 0
    let most = 0
    const qa = DesignQa.of({
      github: () => ({
        pull: async (number: number) => {
          running += 1
          most = Math.max(most, running)
          await new Promise((done) => setTimeout(done, 1))
          running -= 1
          if (number === 429) throw new HostError("Too many requests", 429)
          if (number === 404) throw new HostError("Not found", 404)
          return { number }
        },
      }),
    } as unknown as PluginHost)

    const read = await Promise.all(
      Array.from({ length: 300 }, (_, index) =>
        qa.currentPull("acme/web", index + 1000)
      )
    )

    expect(read.every((pull) => pull !== null)).toBe(true)
    expect(most).toBeLessThanOrEqual(6)
    await expect(qa.currentPull("acme/web", 429)).rejects.toThrow(HostError)
    expect(await qa.currentPull("acme/web", 404)).toBeNull()
  })

  it("keeps the newest outcome for the current commit even if an older commit reports later", async () => {
    const queryCalls: Array<{ prefix?: string }> = []
    const baseHost = host({
      captures: {
        [key(14, 1)]: {
          status: "complete",
          created_at: "2026-12-01T10:00:00Z",
          report: {
            scenarios: [{ before_url: "base.png", after_url: "pr.png" }],
          },
        },
      },
      review_outcomes: {
        "pulls/14/a1": {
          id: "a1",
          status: "failed",
          reason: "Older failure",
          head_sha: "h1",
          created_at: "2026-12-01T11:00:00Z",
        },
        "pulls/14/a2": {
          id: "a2",
          status: "blocked",
          reason: "Preview pending: building",
          head_sha: "h2",
          created_at: "2026-12-01T12:00:00Z",
        },
        "pulls/99/other": {
          id: "other",
          status: "skipped",
          reason: "No visual changes",
          head_sha: "h9",
          created_at: "2026-12-01T13:00:00Z",
        },
      },
    })
    const wrappedHost = {
      storage: {
        collection: (collection: string) => {
          const col = baseHost.storage.collection(collection)
          return {
            ...col,
            query: async (opts: {
              prefix?: string
              startAfter?: string
              limit?: number
            }) => {
              if (collection === "review_outcomes") queryCalls.push(opts)
              return col.query(opts)
            },
          }
        },
      },
    } as unknown as PluginHost
    const qa = DesignQa.of(wrappedHost)
    const found = await qa.latestRunByPull(REPOSITORY)
    const outcomes = await qa.reviewOutcomes(REPOSITORY, 14)
    expect(queryCalls).toEqual([
      expect.objectContaining({ prefix: "pulls/14/" }),
    ])
    expect(DesignQa.attempt(found, 14, outcomes)?.id).toBe("a2")
    expect(DesignQa.attempt(found, 14, outcomes, "h1")?.reason).toBe(
      "Older failure"
    )
    expect(DesignQa.attempt(found, 14, outcomes, "h2")?.reason).toBe(
      "Preview pending: building"
    )
    expect(DesignQa.attempt(found, 14, outcomes, "h3")).toBeNull()
  })

  it("does not let an unpaired scenario stop inbox comparisons of later paired scenarios", () => {
    const run = StoredCapture.read({
      key: "pulls/20/run-1",
      updatedAt: "2026-12-01T10:00:00Z",
      document: {
        status: "complete",
        report: {
          scenarios: [
            { id: "unpaired", before_url: "only-before.png" },
            { id: "same", before_url: "b1.png", after_url: "a1.png" },
            { id: "later", before_url: "b2.png", after_url: "a2.png" },
          ],
        },
      },
    })

    const initial = DesignQa.planComparisons(run, () => ({ settled: false }), {
      firstVisibleOnly: true,
    })
    expect(
      initial.map(({ scenario, enabled }) => ({ id: scenario.id, enabled }))
    ).toEqual([
      { id: "same", enabled: true },
      { id: "later", enabled: false },
    ])

    const identical = PixelChange.of(
      { width: 10, height: 10, data: new Uint8ClampedArray(400) },
      { width: 10, height: 10, data: new Uint8ClampedArray(400) }
    )
    const afterUnchanged = DesignQa.planComparisons(
      run,
      (shots) =>
        shots.before === "b1.png"
          ? { settled: true, value: identical }
          : { settled: false },
      { firstVisibleOnly: true }
    )
    expect(
      afterUnchanged.map(({ scenario, enabled }) => ({
        id: scenario.id,
        enabled,
      }))
    ).toEqual([
      { id: "same", enabled: true },
      { id: "later", enabled: true },
    ])

    const changedBytes = new Uint8ClampedArray(400)
    changedBytes.fill(255)
    const visible = PixelChange.of(
      { width: 10, height: 10, data: new Uint8ClampedArray(400) },
      { width: 10, height: 10, data: changedBytes }
    )
    const afterVisible = DesignQa.planComparisons(
      run,
      (shots) =>
        shots.before === "b1.png"
          ? { settled: true, value: visible }
          : { settled: false },
      { firstVisibleOnly: true }
    )
    expect(
      afterVisible.map(({ scenario, enabled }) => ({
        id: scenario.id,
        enabled,
      }))
    ).toEqual([
      { id: "same", enabled: true },
      { id: "later", enabled: false },
    ])
  })

  it("frees a limiter slot when a task throws before returning its promise", async () => {
    const limiter = new Limiter(1)
    const failing = () =>
      limiter.run<number>(() => {
        throw new Error("boom")
      })

    await expect(failing()).rejects.toThrow("boom")
    await expect(failing()).rejects.toThrow("boom")
    await expect(limiter.run(async () => 1)).resolves.toBe(1)
  })
})
