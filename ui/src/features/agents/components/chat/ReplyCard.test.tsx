/** @vitest-environment jsdom */

import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { cleanup, render, screen } from "@testing-library/react"
import { afterEach, describe, expect, it } from "vitest"

import { ReplyCard } from "./ReplyCard"

afterEach(() => cleanup())

describe("ReplyCard", () => {
  it.each([false, true])(
    "links the delivered message (content blocks: %s)",
    (blocks) => {
      const result = JSON.stringify({
        success: true,
        message_url:
          "https://langchain.slack.com/archives/C123/p1793303440018049?thread_ts=1793303400.000001&cid=C123",
      })
      render(
        <QueryClientProvider client={new QueryClient()}>
          <ReplyCard
            chunk={{
              kind: "tool-execution",
              toolCallId: "reply-link",
              title: "Reply",
              toolKind: "slack",
              status: "completed",
              input: { message: "Fixed" },
              output: blocks
                ? JSON.stringify([{ type: "text", text: result }])
                : result,
            }}
          />
        </QueryClientProvider>
      )
      expect(
        screen.getByRole("link", { name: "Sent to Slack" }).getAttribute("href")
      ).toBe(
        "https://langchain.slack.com/archives/C123/p1793303440018049?thread_ts=1793303400.000001&cid=C123"
      )
    }
  )

  it("repairs historical workspace-ambiguous receipt links", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ReplyCard
          chunk={{
            kind: "tool-execution",
            toolCallId: "old-reply",
            title: "Reply",
            toolKind: "slack",
            status: "completed",
            input: { message: "Fixed" },
            output: JSON.stringify({
              message_url:
                "https://slack.com/archives/C123/p1793303440018049?thread_ts=1793303400.000001&cid=C123",
            }),
          }}
        />
      </QueryClientProvider>
    )
    expect(
      screen.getByRole("link", { name: "Sent to Slack" }).getAttribute("href")
    ).toBe(
      "/dashboard/api/slack/open?channel=C123&message_ts=1793303440.018049&thread_ts=1793303400.000001"
    )
  })

  it.each([
    { status: "pending", output: undefined },
    { status: "error", output: undefined },
    { status: "completed", output: undefined },
    { status: "completed", output: JSON.stringify({ success: false }) },
    {
      status: "completed",
      output: JSON.stringify({
        message_url: "https://slack.com.evil.example/archives/C123/p123",
      }),
    },
    {
      status: "completed",
      output: JSON.stringify({ message_url: "not a URL" }),
    },
    {
      status: "completed",
      output: JSON.stringify({ message_url: "javascript:alert(1)" }),
    },
  ] as const)(
    "does not link an unavailable destination: %j",
    ({ status, output }) => {
      render(
        <QueryClientProvider client={new QueryClient()}>
          <ReplyCard
            chunk={{
              kind: "tool-execution",
              toolCallId: "reply-unavailable",
              title: "Reply",
              toolKind: "slack",
              status,
              input: { message: "Update" },
              output,
            }}
          />
        </QueryClientProvider>
      )
      expect(screen.queryByRole("link")).toBeNull()
    }
  )

  it.each([
    {
      toolKind: "slack",
      stopped: "Run stopped, Slack delivery not confirmed",
      delivered: "Sent to Slack",
    },
    {
      toolKind: "linear",
      stopped: "Run stopped, Linear comment not confirmed",
      delivered: "Commented on Linear",
    },
  ] as const)(
    "does not show a $toolKind reply its run stopped as delivered",
    ({ toolKind, stopped, delivered }) => {
      render(
        <QueryClientProvider client={new QueryClient()}>
          <ReplyCard
            chunk={{
              kind: "tool-execution",
              toolCallId: "reply-stopped",
              title: "Reply",
              toolKind,
              status: "stopped",
              input: { message: "Fixed", body: "Fixed" },
            }}
          />
        </QueryClientProvider>
      )

      expect(screen.getByText(stopped)).toBeTruthy()
      expect(screen.queryByText(delivered)).toBeNull()
    }
  )

  it("shows a rejected reply that carried images as not sent", () => {
    const rejection = JSON.stringify({
      success: false,
      error: "new_slack_messages",
    })
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ReplyCard
          chunk={{
            kind: "tool-execution",
            toolCallId: "reply-1",
            title: "Reply",
            toolKind: "slack",
            status: "completed",
            input: { message: "Fixed in the draft PR" },
            output: JSON.stringify([
              { type: "text", text: rejection },
              { type: "image", base64: "aGk=", mime_type: "image/png" },
            ]),
          }}
        />
      </QueryClientProvider>
    )

    expect(screen.getByText("Failed to send to Slack")).toBeTruthy()
  })
})
