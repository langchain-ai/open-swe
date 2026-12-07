import { describe, expect, it } from "vitest"

import { modelFallbackNote, safeModelLabel } from "./modelLabel"

describe("safeModelLabel", () => {
  it("keeps the provider prefix and final path component", () => {
    expect(
      safeModelLabel("fireworks:accounts/fireworks/models/glm-5p3 flash")
    ).toBe("fireworks:glm-5p3-flash")
    expect(safeModelLabel("openai:gpt-5.6-sol")).toBe("openai:gpt-5.6-sol")
  })

  it("limits labels to 48 characters and trims edge hyphens", () => {
    expect(safeModelLabel("///" + "a".repeat(60))).toBe("a".repeat(48))
    expect(safeModelLabel("///---model---")).toBe("model")
  })
})

describe("modelFallbackNote", () => {
  it("names both models by their catalog labels, else by their ids", () => {
    const models = [
      { id: "anthropic:claude-opus-5-5", label: "Opus 5.5" },
      { id: "google_genai:gemini-4-neon", label: "Gemini 4 Neon" },
    ]
    expect(
      modelFallbackNote(models, {
        planned: "google_genai:gemini-4-neon",
        answered: "anthropic:claude-opus-5-5",
      })
    ).toBe("Answered by Opus 5.5 instead of Gemini 4 Neon")
    expect(
      modelFallbackNote([], {
        planned: "openai:gpt-6.2-sol",
        answered: "anthropic:claude-opus-5-5",
      })
    ).toBe(
      "Answered by anthropic:claude-opus-5-5 instead of openai:gpt-6.2-sol"
    )
  })
})
