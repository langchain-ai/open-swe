import { parseDiffFromFile, type FileDiffMetadata } from "@pierre/diffs"

class DiffWhitespace {
  private readonly cache = new WeakMap<FileDiffMetadata, FileDiffMetadata>()

  hide(diff: FileDiffMetadata): FileDiffMetadata {
    const cached = this.cache.get(diff)
    if (cached) return cached
    let splitLineCount = 0
    let unifiedLineCount = 0
    const hunks = diff.hunks.map((hunk) => {
      const parsed = parseDiffFromFile(
        {
          name: diff.prevName ?? diff.name,
          contents: diff.deletionLines
            .slice(
              hunk.deletionLineIndex,
              hunk.deletionLineIndex + hunk.deletionCount
            )
            .join("")
            .replace(/[^\n]+/g, (line) => line.replace(/\s/g, "") || " "),
        },
        {
          name: diff.name,
          contents: diff.additionLines
            .slice(
              hunk.additionLineIndex,
              hunk.additionLineIndex + hunk.additionCount
            )
            .join("")
            .replace(/[^\n]+/g, (line) => line.replace(/\s/g, "") || " "),
        },
        { ignoreWhitespace: true, context: Infinity }
      ).hunks[0]
      const hunkContent = parsed
        ? parsed.hunkContent.map((content) => ({
            ...content,
            additionLineIndex:
              content.additionLineIndex + hunk.additionLineIndex,
            deletionLineIndex:
              content.deletionLineIndex + hunk.deletionLineIndex,
          }))
        : [
            {
              type: "context" as const,
              lines: hunk.additionCount,
              additionLineIndex: hunk.additionLineIndex,
              deletionLineIndex: hunk.deletionLineIndex,
            },
          ]
      const next = {
        ...hunk,
        hunkContent,
        additionLines: parsed?.additionLines ?? 0,
        deletionLines: parsed?.deletionLines ?? 0,
        splitLineCount: parsed?.splitLineCount ?? hunk.additionCount,
        unifiedLineCount: parsed?.unifiedLineCount ?? hunk.additionCount,
        splitLineStart: hunk.splitLineStart + splitLineCount,
        unifiedLineStart: hunk.unifiedLineStart + unifiedLineCount,
      }
      splitLineCount += next.splitLineCount - hunk.splitLineCount
      unifiedLineCount += next.unifiedLineCount - hunk.unifiedLineCount
      return next
    })
    const filtered = {
      ...diff,
      hunks,
      splitLineCount: diff.splitLineCount + splitLineCount,
      unifiedLineCount: diff.unifiedLineCount + unifiedLineCount,
      cacheKey: `${diff.cacheKey ?? diff.name}:hide-whitespace`,
    }
    this.cache.set(diff, filtered)
    return filtered
  }
}

export const diffWhitespace = new DiffWhitespace()
