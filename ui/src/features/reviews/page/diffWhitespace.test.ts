import { getSingularPatch, hydratePartialDiff } from "@pierre/diffs"
import { describe, expect, it } from "vitest"

import { diffWhitespace } from "./diffWhitespace"

const patch = [
  "diff --git a/src/a.ts b/src/a.ts",
  "--- a/src/a.ts",
  "+++ b/src/a.ts",
  "@@ -10,3 +12,3 @@",
  "-const a = 1",
  "+  const a=1  ",
  "-old()",
  "+newCall()",
  " end()",
  "@@ -30,1 +32,1 @@",
  "-last()",
  "+  last()",
  "",
].join("\n")

describe("hiding whitespace changes", () => {
  it("keeps real edits and original line coordinates without mutating the normal diff", () => {
    const original = getSingularPatch(patch)
    const normal = structuredClone(original)
    const filtered = diffWhitespace.hide(original)

    expect(filtered.hunks[0]).toMatchObject({
      deletionStart: 10,
      additionStart: 12,
      additionLines: 1,
      deletionLines: 1,
      unifiedLineCount: 4,
      hunkContent: [
        {
          type: "context",
          lines: 1,
          additionLineIndex: 0,
          deletionLineIndex: 0,
        },
        {
          type: "change",
          additions: 1,
          deletions: 1,
          additionLineIndex: 1,
          deletionLineIndex: 1,
        },
        {
          type: "context",
          lines: 1,
          additionLineIndex: 2,
          deletionLineIndex: 2,
        },
      ],
    })
    expect(filtered.hunks[1]).toMatchObject({
      deletionStart: 30,
      additionStart: 32,
      unifiedLineStart: normal.hunks[1]!.unifiedLineStart - 1,
      additionLines: 0,
      deletionLines: 0,
      hunkContent: [
        {
          type: "context",
          lines: 1,
          additionLineIndex: 3,
          deletionLineIndex: 3,
        },
      ],
    })
    expect(filtered.unifiedLineCount).toBe(original.unifiedLineCount - 2)
    expect(filtered.additionLines).toEqual(original.additionLines)
    expect(filtered.deletionLines).toEqual(original.deletionLines)
    expect(original).toEqual(normal)
    expect(filtered.cacheKey).not.toBe(original.cacheKey)
  })

  it("keeps filtered hunks when full contents hydrate a patch or a walkthrough slice", () => {
    const original = getSingularPatch(patch)
    const filtered = diffWhitespace.hide(original)
    const contents = {
      oldFile: {
        name: "src/a.ts",
        contents: Array(35).fill("old()\n").join(""),
      },
      newFile: {
        name: "src/a.ts",
        contents: Array(37).fill("newCall()\n").join(""),
      },
    }
    hydratePartialDiff("merge", filtered, contents)

    expect(filtered.isPartial).toBe(false)
    expect(filtered.hunks[0]!.hunkContent[1]).toMatchObject({
      type: "change",
      additionLineIndex: 12,
      deletionLineIndex: 10,
    })
    expect(filtered.hunks[1]!.additionLines).toBe(0)
    expect(original.isPartial).toBe(true)
    expect(diffWhitespace.hide(original)).toBe(filtered)
  })

  it("does not hide blank-line additions or real additions and deletions", () => {
    const original = getSingularPatch(
      patch.replace("+newCall()", "+newCall()\n+").replace("+12,3", "+12,4")
    )
    const filtered = diffWhitespace.hide(original)
    expect(filtered.hunks[0]).toMatchObject({
      additionLines: 2,
      deletionLines: 1,
    })
  })
})
