import { FuzzySearch } from "./fuzzySearch"
import { describe, expect, it } from "vitest"

import { RepositoryLabels, normalizeRepoFullName } from "./repo"

describe("normalizeRepoFullName", () => {
  it("accepts owner/repo", () => {
    expect(normalizeRepoFullName("langchain-ai/langgraph")).toBe(
      "langchain-ai/langgraph"
    )
  })

  it("accepts github URLs", () => {
    expect(
      normalizeRepoFullName(
        "https://github.com/withmartian/code-review-benchmark"
      )
    ).toBe("withmartian/code-review-benchmark")
  })

  it("rejects invalid input", () => {
    expect(normalizeRepoFullName("not-a-repo")).toBeNull()
  })
})

describe("RepositoryLabels search", () => {
  it("finds typoed repository names without matching unrelated repos", () => {
    const labels = new RepositoryLabels(["langchain-ai/langchainplus"])
    expect(labels.matches("langchain-ai/langchainplus", "langchanplus")).toBe(
      true
    )
    expect(labels.matches("langchain-ai/langchainplus", "zzzzzz")).toBe(false)
  })

  it("ranks literal name matches above owner and typo matches", () => {
    const repos = [
      "langchain-ai/react-agent",
      "langchain-ai/context_engineering",
      "content-org/docs",
      "langchain-ai/studio-content",
      "langchain-ai/content-studio",
    ]
    const labels = new RepositoryLabels(repos)
    expect(labels.rank(repos, "content", (name) => name).slice(0, 3)).toEqual([
      "langchain-ai/content-studio",
      "langchain-ai/studio-content",
      "content-org/docs",
    ])
  })

  it.each([
    [
      "openai-python",
      ["openai/python-sdk", "openai/openai-python"],
      ["openai/openai-python", "openai/python-sdk"],
    ],
    [
      "go-client",
      ["tools/go-client-example", "go/go-client"],
      ["go/go-client", "tools/go-client-example"],
    ],
    ["acme/c", ["acme/tools", "acme/client"], ["acme/client"]],
    [
      "deep",
      [
        "acme/deep-agents-subagent-evals",
        "acme/deepagents-example",
        "acme/deepagents",
      ],
      [
        "acme/deepagents",
        "acme/deepagents-example",
        "acme/deep-agents-subagent-evals",
      ],
    ],
  ])("ranks %s by repository name", (query, repos, expected) => {
    expect(
      new RepositoryLabels(repos).rank(repos, query, (name) => name)
    ).toEqual(expected)
  })
})

it("ranks file name matches above directory matches", () => {
  expect(
    new FuzzySearch("content").rank(
      ["src/content/index.ts", "lib/my-content.ts", "docs/content-studio.md"],
      (path) => path
    )
  ).toEqual([
    "docs/content-studio.md",
    "lib/my-content.ts",
    "src/content/index.ts",
  ])
})

it("keeps numeric and identifier searches literal", () => {
  const search = new FuzzySearch("59163")
  expect(search.matches("59163")).toBe(true)
  expect(search.matches("59136", "59164", "1234")).toBe(false)
  expect(new FuzzySearch("U123ABC").matches("U123ACB")).toBe(false)
})

it("matches nested filename typos and keeps literal path prefixes", () => {
  expect(new FuzzySearch("widgte").matches("src/components/Widget.tsx")).toBe(
    true
  )
  expect(
    new FuzzySearch("src/components").matches("src/components/Widget.tsx")
  ).toBe(true)
  expect(new FuzzySearch("zzzz").matches("src/components/Widget.tsx")).toBe(
    false
  )
})

it("uses only literal matches for short queries", () => {
  expect(new FuzzySearch("ab").matches("ac")).toBe(false)
  expect(new FuzzySearch("a").matches("cat")).toBe(true)
  expect(new FuzzySearch("ab").matches("cabinet")).toBe(true)
})
