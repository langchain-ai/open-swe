export interface ThreadSplitSearch {
  subagent?: string
  panes?: string
  widths?: string
  expanded?: true
  draft?: true
  draftFocused?: true
}

export class ThreadSplit {
  static readonly limit = 3
  static readonly minWidth = 360
  static readonly dragType = "application/x-robin-thread"
  static readonly draftPane = "new-thread-draft"

  static validId(id: string) {
    return /^[a-z\d_-]{1,256}$/i.test(id) && id !== ThreadSplit.draftPane
  }

  static ids(threadId: string, search: ThreadSplitSearch) {
    const ids = [
      ...new Set(search.panes?.split(",").filter(this.validId)),
    ].slice(0, this.limit)
    return ids.includes(threadId) ? ids : [threadId]
  }

  static columns(weights: number[]) {
    return weights
      .map((weight) => "minmax(" + this.minWidth + "px, " + weight + "fr)")
      .join(" ")
  }

  static weights(search: ThreadSplitSearch, count: number) {
    const values = search.widths?.split(",").map(Number)
    return values?.length === count &&
      values.every((n) => Number.isInteger(n) && n > 0 && n <= 1000)
      ? values
      : Array<number>(count).fill(1)
  }

  static widthsWithout(
    search: ThreadSplitSearch,
    count: number,
    index: number
  ) {
    if (!search.widths || count <= 2) return
    return this.weights(search, count)
      .filter((_, i) => i !== index)
      .join(",")
  }

  static parse(search: Record<string, unknown>): ThreadSplitSearch {
    const panes =
      typeof search.panes === "string" && search.panes.length <= 770
        ? [...new Set(search.panes.split(",").filter(this.validId))]
            .slice(0, this.limit)
            .join(",")
        : undefined
    return {
      subagent:
        typeof search.subagent === "string" && search.subagent
          ? search.subagent
          : undefined,
      panes: panes || undefined,
      widths:
        typeof search.widths === "string" &&
        /^\d{1,4}(,\d{1,4}){1,2}$/.test(search.widths)
          ? search.widths
          : undefined,
      expanded: search.expanded === true ? true : undefined,
      draft: search.draft === true ? true : undefined,
      draftFocused:
        search.draft === true && search.draftFocused === true
          ? true
          : undefined,
    }
  }

  static fromUrl(url: URL) {
    const threadId = /^\/agents\/([a-z\d_-]+)\/?$/i.exec(url.pathname)?.[1]
    if (!threadId || !this.validId(threadId)) return
    const params = url.searchParams
    const search = this.parse({
      ...Object.fromEntries(params),
      draft: params.get("draft") === "true",
      draftFocused: params.get("draftFocused") === "true",
      expanded: params.get("expanded") === "true",
    })
    return { threadId, search, ids: this.ids(threadId, search) }
  }

  static location(
    threadId: string,
    ids: string[],
    search: ThreadSplitSearch = {}
  ) {
    const withDraft = search.draft && ids.length < this.limit
    const split = ids.length > 1 || withDraft
    return {
      to: "/agents/$threadId" as const,
      params: { threadId },
      search: {
        subagent: search.subagent,
        panes: split ? ids.join(",") : undefined,
        widths: split ? search.widths : undefined,
        expanded: split ? search.expanded : undefined,
        draft: withDraft ? (true as const) : undefined,
        draftFocused: withDraft ? search.draftFocused : undefined,
      },
    }
  }

  static save(user: string, threadId: string, search: ThreadSplitSearch) {
    const ids = this.ids(threadId, search)
    if (ids.length < 2) return
    try {
      window.localStorage.setItem(
        "robin:last-thread-split:" + user,
        JSON.stringify({
          threadId,
          panes: search.panes,
          widths: search.draft
            ? this.widthsWithout(search, ids.length + 1, ids.length)
            : search.widths,
        })
      )
    } catch (error) {
      console.warn("Could not save the Robin split view", error)
    }
  }

  static forget(user: string, deleted: string) {
    const saved = this.restore(user)
    if (!saved) return
    const { threadId } = saved.params
    const ids = this.ids(threadId, saved.search)
    const index = ids.indexOf(deleted)
    if (index < 0) return
    const remaining = ids.filter((id) => id !== deleted)
    const next = threadId === deleted ? remaining[0] : threadId
    try {
      if (remaining.length < 2 || !next) {
        window.localStorage.removeItem("robin:last-thread-split:" + user)
      } else {
        this.save(user, next, {
          panes: remaining.join(","),
          widths: this.widthsWithout(saved.search, ids.length, index),
        })
      }
    } catch (error) {
      console.warn("Could not update the saved Robin split view", error)
    }
  }

  static restore(user: string) {
    try {
      const saved: unknown = JSON.parse(
        window.localStorage.getItem("robin:last-thread-split:" + user) ?? "null"
      )
      if (
        !saved ||
        typeof saved !== "object" ||
        !("threadId" in saved) ||
        typeof saved.threadId !== "string" ||
        !this.validId(saved.threadId)
      )
        return
      const search = this.parse({ ...saved })
      const ids = this.ids(saved.threadId, search)
      if (ids.length > 1) return this.location(saved.threadId, ids, search)
    } catch (error) {
      console.warn("Could not restore the Robin split view", error)
    }
  }
}
