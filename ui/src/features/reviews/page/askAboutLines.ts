import { useQueryClient } from "@tanstack/react-query"
import { useCallback } from "react"
import type { SelectedLineRange } from "@pierre/diffs"
import { toast } from "sonner"

import { selectionExcerpts } from "@/features/agents/utils/codeExcerpt"
import {
  normalizeSelection,
  passageAround,
  type PassageReply,
} from "@/features/agents/utils/passageReply"
import { productAnalytics } from "@/lib/analytics"
import { loadReviewFileContents } from "@/features/reviews/lib/fileContents"
import { commentRangeLabel } from "@/features/reviews/lib/lineRange"
import { reviewQueries, type PullRequestRef } from "./queries"
import { useReviewPage } from "./store"

/** Attaches the selected lines to the next chat message; a question sends it straight away. */
export function useAskAboutLines(pr: PullRequestRef) {
  const queryClient = useQueryClient()
  const askInChat = useReviewPage((state) => state.askInChat)
  const sendInChat = useReviewPage((state) => state.sendInChat)
  const focusChat = useReviewPage((state) => state.focusChat)
  const attachToChat = useReviewPage((state) => state.attachToChat)
  const replyInChat = useReviewPage((state) => state.replyInChat)
  return useCallback(
    async (
      path: string,
      range: SelectedLineRange,
      input: string | { selection: string } = ""
    ) => {
      const question = typeof input === "string" ? input : ""
      const selected = typeof input === "string" ? "" : input.selection.trim()
      productAnalytics.track("reviews_lines_asked", {
        kind: selected ? "reply" : question ? "question" : "attach",
      })
      const startSide = range.side ?? "additions"
      const endSide = range.endSide ?? startSide
      const location =
        startSide === endSide
          ? commentRangeLabel(range)
          : `${startSide === "deletions" ? "L" : "R"}${range.start}-${endSide === "deletions" ? "L" : "R"}${range.end}`
      const reply: PassageReply | null = selected
        ? {
            source: "pull_request",
            part: `diff on ${path}:${location}`,
            selection: normalizeSelection(selected),
            before: "",
            after: "",
            comment: "",
          }
        : null
      const byLocation = () => {
        if (reply) {
          replyInChat(reply)
          return
        }
        const text = [`\`${path}:${location}\``, question]
          .filter(Boolean)
          .join("\n\n")
        if (question) sendInChat(text)
        else askInChat(text)
      }
      const file = queryClient
        .getQueryData(reviewQueries.diff(pr).queryKey)
        ?.files.find((candidate) => candidate.path === path)
      if (!file) return byLocation()
      try {
        const contents = await loadReviewFileContents(
          pr.owner,
          pr.repo,
          pr.number,
          file
        )
        if (reply) {
          const source =
            startSide === "deletions"
              ? contents.originalContent
              : contents.modifiedContent
          if (source && startSide === endSide) {
            const lines = source.split("\n")
            const first = Math.min(range.start, range.end)
            const last = Math.max(range.start, range.end)
            const from =
              lines.slice(0, first - 1).join("\n").length + (first > 1 ? 1 : 0)
            const within = lines.slice(first - 1, last).join("\n")
            const at = within.indexOf(selected)
            if (at !== -1 && within.indexOf(selected, at + 1) === -1)
              Object.assign(
                reply,
                passageAround(source, from + at, from + at + selected.length)
              )
          }
          return byLocation()
        }
        attachToChat(selectionExcerpts(path, contents, range))
        if (question) sendInChat(question)
        else focusChat()
      } catch (error) {
        console.warn("Could not load the lines for the chat", error)
        toast.error(
          reply
            ? "Couldn't load context; the chat still has your selected text"
            : "Couldn't load those lines; the chat has their location instead"
        )
        byLocation()
      }
    },
    [
      askInChat,
      attachToChat,
      focusChat,
      pr,
      queryClient,
      replyInChat,
      sendInChat,
    ]
  )
}
