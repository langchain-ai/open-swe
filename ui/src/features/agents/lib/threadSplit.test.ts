// @vitest-environment jsdom
import { afterEach, describe, expect, it } from "vitest"

import { ThreadSplit } from "./threadSplit"

afterEach(() => window.localStorage.clear())

describe("desktop thread split layout", () => {
  it("keeps at most three unique threads and does not recover a layout without its focused thread", () => {
    const search = ThreadSplit.parse({ panes: "b,b,../bad,a,c,d", draft: true })
    expect(ThreadSplit.ids("a", search)).toEqual(["b", "a", "c"])
    expect(ThreadSplit.ids("d", search)).toEqual(["d"])
    expect(
      ThreadSplit.location("a", ThreadSplit.ids("a", search), search).search
        .draft
    ).toBeUndefined()
  })

  it("preserves draft focus parsed from a desktop URL and removes a deleted saved pane", () => {
    const location = ThreadSplit.fromUrl(
      new URL("robin://app/agents/a?panes=a,b&draft=true&draftFocused=true")
    )
    expect(location?.search.draftFocused).toBe(true)
    ThreadSplit.save("alice", "a", { panes: "a,b,c", widths: "200,300,500" })
    ThreadSplit.forget("alice", "a")
    expect(ThreadSplit.restore("alice")).toEqual(
      ThreadSplit.location("b", ["b", "c"], { widths: "300,500" })
    )
    ThreadSplit.forget("alice", "c")
    expect(ThreadSplit.restore("alice")).toBeUndefined()
  })

  it("restores the last real panes with their order and sizes, but not draft or zoom state", () => {
    ThreadSplit.save("alice", "a", {
      panes: "b,a",
      widths: "280,390,330",
      expanded: true,
      draft: true,
    })
    expect(ThreadSplit.restore("alice")).toEqual(
      ThreadSplit.location("a", ["b", "a"], { widths: "280,390" })
    )
    expect(ThreadSplit.restore("bob")).toBeUndefined()
  })
})
