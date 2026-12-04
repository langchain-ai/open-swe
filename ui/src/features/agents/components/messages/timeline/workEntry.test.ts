import { describe, expect, it } from "vitest"

import { describeWorkEntry, liveActivityLabel } from "./workEntry"
import type {
  Chunk,
  DiffData,
  ToolExecutionChunk,
} from "@/features/agents/lib/types"

const repoPath = "/workspace/open-swe"

function chunk(
  overrides: Partial<ToolExecutionChunk> = {}
): ToolExecutionChunk {
  return {
    kind: "tool-execution",
    toolCallId: "call_1",
    title: "read_file",
    toolKind: "read",
    status: "completed",
    ...overrides,
  }
}

function diff(overrides: Partial<DiffData> = {}): DiffData {
  return {
    filePath: `${repoPath}/ui/src/app.tsx`,
    originalContent: "a\n",
    newContent: "b\n",
    isNewFile: false,
    isBinary: false,
    isTruncated: false,
    totalLines: 1,
    ...overrides,
  }
}

describe("describeWorkEntry", () => {
  it("links only successful cross-thread messages to their authorized recipient", () => {
    const recipient = "553f74de-534d-5377-815d-c14b58b21ea2"
    const sent = chunk({
      title: "message_task_thread",
      toolKind: "other",
      output: JSON.stringify({ success: true, recipient_thread_id: recipient }),
    })
    expect(describeWorkEntry(sent).destinationHref).toBe(`/agents/${recipient}`)
    expect(
      describeWorkEntry({ ...sent, output: "invalid" }).destinationHref
    ).toBeUndefined()
    expect(
      describeWorkEntry({ ...sent, status: "error" }).destinationHref
    ).toBeUndefined()
  })

  it("splits a read into a verb, file name, and full-path tooltip", () => {
    const fullPath = `${repoPath}/ui/src/AGENTS.md`
    const entry = describeWorkEntry(
      chunk({ input: { file_path: fullPath } }),
      repoPath
    )

    expect(entry.heading).toBe("Read")
    expect(entry.preview).toBe("AGENTS.md")
    expect(entry.previewTooltip).toBe(fullPath)
    expect(entry.icon).toBe("eye")
  })

  it("describes a completed edit from its diff rather than the raw tool title", () => {
    const entry = describeWorkEntry(
      chunk({ title: "edit_file", toolKind: "edit", diffData: diff() }),
      repoPath
    )

    expect(entry.heading).toBe("Edited")
    expect(entry.preview).toBe("app.tsx")
    expect(entry.previewTooltip).toBe(`${repoPath}/ui/src/app.tsx`)
    expect(entry.diffStats).toEqual({ additions: 1, deletions: 1 })
    expect(entry.icon).toBe("square-pen")
    // The diff is rendered as the row body, so there is no text fallback.
    expect(entry.expandedText).toBeNull()
  })

  it("distinguishes a created file from an edited one", () => {
    const entry = describeWorkEntry(
      chunk({ toolKind: "edit", diffData: diff({ isNewFile: true }) }),
      repoPath
    )

    expect(entry.heading).toBe("Created")
  })

  it("reports an in-flight edit in the present tense", () => {
    const entry = describeWorkEntry(
      chunk({ toolKind: "edit", status: "in_progress", diffData: diff() }),
      repoPath
    )

    expect(entry.heading).toBe("Editing")
    expect(entry.status).toBe("in_progress")
  })

  it("does not report an edit its run stopped as still editing", () => {
    const entry = describeWorkEntry(
      chunk({
        title: "edit_file",
        toolKind: "edit",
        status: "stopped",
        diffData: diff(),
      }),
      repoPath
    )

    expect(entry.heading).toBe("Edit")
    expect(entry.status).toBe("stopped")
    expect(entry.diffStats).toEqual({ additions: 1, deletions: 1 })
  })

  it("preserves failed call status", () => {
    const entry = describeWorkEntry(
      chunk({
        title: "shell",
        toolKind: "execute",
        status: "error",
        input: { command: "cd /workspace/open-swe && pnpm test" },
      }),
      repoPath
    )

    expect(entry.status).toBe("error")
    expect(entry.icon).toBe("terminal")
    expect(entry.heading).toBe("Shell")
    expect(entry.preview).toBe("pnpm test")
  })

  it("falls back to tool locations when the input carries no argument", () => {
    const entry = describeWorkEntry(
      chunk({
        title: "search",
        toolKind: "search",
        input: {},
        locations: [{ path: `${repoPath}/a.ts` }, { path: `${repoPath}/b.ts` }],
      }),
      repoPath
    )

    expect(entry.preview).toBe("a.ts +1 more")
  })

  it("shows important tool text in the preview", () => {
    const reason =
      "This is a conversation between people, not a request.".repeat(100)
    const entry = describeWorkEntry(
      chunk({
        title: "slack_no_reply_needed",
        toolKind: "other",
        input: { reason, confirmation: "Internal confirmation" },
        output: '{"ok":true}',
      })
    )

    expect(entry.preview).toBe(`${reason.slice(0, 80)}...`)
    expect(entry.previewTooltip).toBe(reason)

    const task = describeWorkEntry(
      chunk({
        title: "task",
        toolKind: "task",
        input: {
          description: "Investigate the failure",
          instructions: "Keep the report concise",
        },
      })
    )
    expect(task.preview).toBe("Investigate the failure")
  })

  it("keeps complete JSON tool output available for highlighted rendering", () => {
    const output = JSON.stringify({ value: "x".repeat(5000) })
    const entry = describeWorkEntry(chunk({ output }), repoPath)

    expect(entry.expandedText).toBe(JSON.stringify(JSON.parse(output), null, 2))
    expect(entry.expandedText).not.toContain("…")
  })
})

describe("liveActivityLabel", () => {
  it("describes only the latest tool activity", () => {
    const chunks: Array<Chunk> = [
      { kind: "reasoning", text: "Inspecting" },
      chunk({
        toolCallId: "call_read",
        input: { file_path: `${repoPath}/ui/src/AGENTS.md` },
        status: "in_progress",
      }),
    ]

    expect(liveActivityLabel(chunks, repoPath)).toBe("Reading · AGENTS.md")
  })

  it("keeps showing an active parallel tool until all tools finish", () => {
    const running = chunk({
      toolCallId: "running",
      toolKind: "execute",
      status: "in_progress",
      input: { command: "pnpm test" },
    })
    expect(
      liveActivityLabel([
        running,
        chunk(),
        { kind: "reasoning", text: "**Planning the next step**" },
      ])
    ).toBe("Running · pnpm test")
    expect(
      liveActivityLabel([{ ...running, status: "completed" }, chunk()])
    ).toBe("Thinking…")
  })

  it("does not present reasoning headings as actions", () => {
    expect(liveActivityLabel([])).toBe("Thinking…")
    expect(
      liveActivityLabel([
        { kind: "reasoning", text: "**Running the e2e test**\n\nStarting" },
      ])
    ).toBe("Thinking…")
  })

  it("switches to response status when final text starts streaming", () => {
    expect(
      liveActivityLabel([
        chunk({ toolKind: "execute", input: { command: "pnpm test" } }),
        { kind: "text", text: "The tests pass." },
      ])
    ).toBe("Writing response…")
  })

  it("surfaces approval without claiming an error is being recovered", () => {
    expect(liveActivityLabel([chunk({ status: "pending" })])).toBe(
      "Waiting for approval…"
    )
    expect(
      liveActivityLabel([
        chunk({ toolCallId: "approve", status: "pending" }),
        chunk({
          toolCallId: "running",
          toolKind: "execute",
          status: "in_progress",
          input: { command: "pnpm test" },
        }),
      ])
    ).toBe("Waiting for approval…")
    expect(liveActivityLabel([chunk({ status: "error" })])).toBe("Thinking…")
  })
})
