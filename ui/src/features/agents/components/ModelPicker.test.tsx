/** @vitest-environment jsdom */

import { TooltipProvider } from "@langchain/macaw-components/Tooltip"
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"

import { ModelPicker } from "./ModelPicker"
import type { ModelOption } from "@/lib/api"

afterEach(() => cleanup())

const MODELS: ModelOption[] = [
  {
    id: "openai:gpt-6.1-sol",
    label: "GPT-6.1 Sol",
    efforts: ["low", "high"],
    default_effort: "high",
    supports_images: true,
    context_window: 272_000,
  },
  {
    id: "google_genai:gemini-4-carbon",
    label: "Gemini 4 Carbon",
    efforts: ["low", "medium"],
    default_effort: "medium",
    supports_images: true,
  },
  {
    id: "google_genai:gemini-4-neon",
    label: "Gemini 4 Neon",
    efforts: ["low", "high"],
    default_effort: "high",
    supports_images: true,
    hidden: true,
  },
  {
    id: "fireworks:accounts/fireworks/models/kimi-k3",
    label: "Kimi K3",
    efforts: ["high"],
    default_effort: "high",
    supports_images: false,
  },
]

function renderPicker(
  props: Partial<React.ComponentProps<typeof ModelPicker>> = {}
) {
  const onSelectionChange = vi.fn()
  render(
    <TooltipProvider>
      <ModelPicker
        models={MODELS}
        selection={{ modelId: "openai:gpt-6.1-sol", effort: "high" }}
        onSelectionChange={onSelectionChange}
        {...props}
      />
    </TooltipProvider>
  )
  const trigger = screen.getByRole("combobox", { name: /^Model$/ })
  return { onSelectionChange, trigger }
}

describe("ModelPicker", () => {
  it("uses the new model’s default effort when switching models", async () => {
    const { onSelectionChange, trigger } = renderPicker()
    fireEvent.click(trigger)
    fireEvent.click(
      await screen.findByRole("option", { name: "Gemini 4 Carbon" })
    )

    expect(onSelectionChange).toHaveBeenCalledWith({
      modelId: "google_genai:gemini-4-carbon",
      effort: "medium",
    })
  })

  it("shows the routed tier beside Auto and leaves reasoning to Auto", async () => {
    const { trigger } = renderPicker({
      selection: null,
      routed: { route: "balanced", modelId: "openai:gpt-6.1-sol" },
    })
    expect(trigger.textContent).toBe("Auto")
    expect(
      screen.queryByRole("combobox", { name: "Reasoning effort" })
    ).toBeNull()

    fireEvent.click(trigger)
    expect(
      (await screen.findByRole("option", { name: "Auto" })).textContent
    ).toBe("Auto")
    expect(
      screen.getByRole("option", { name: "GPT-6.1 Sol" }).textContent
    ).toBe("GPT-6.1 Sol")
    fireEvent.keyDown(screen.getByPlaceholderText("Search models…"), {
      key: "Escape",
    })

    const tier = screen.getByText("Balanced")
    fireEvent.pointerDown(tier, { pointerType: "touch" })
    fireEvent.pointerUp(tier, { pointerType: "touch" })
    fireEvent.click(tier)
    const details = await screen.findByRole("dialog", {
      name: "Auto model details",
    })
    expect(
      within(details).getByText("Auto picked Balanced: GPT-6.1 Sol")
    ).toBeTruthy()
  })

  it("keeps the hover tooltip out of the open Auto details popover", () => {
    vi.useFakeTimers()
    try {
      renderPicker({
        selection: null,
        routed: { route: "balanced", modelId: "openai:gpt-6.1-sol" },
      })
      const tier = screen.getByRole("button", {
        name: "Balanced model details",
      })
      fireEvent.pointerMove(tier, { pointerType: "mouse" })
      act(() => vi.advanceTimersByTime(500))
      expect(screen.getByRole("tooltip").textContent).toBe(
        "Auto picked Balanced: GPT-6.1 Sol"
      )

      fireEvent.pointerDown(tier, { pointerType: "mouse" })
      fireEvent.pointerUp(tier, { pointerType: "mouse" })
      fireEvent.click(tier)
      fireEvent.pointerLeave(tier, { pointerType: "mouse" })
      fireEvent.pointerMove(tier, { pointerType: "mouse" })
      act(() => vi.advanceTimersByTime(500))
      expect(
        screen.getByRole("dialog", { name: "Auto model details" })
      ).toBeTruthy()
      expect(screen.queryByRole("tooltip")).toBeNull()
    } finally {
      vi.useRealTimers()
    }
  })

  it("clears the explicit selection when choosing Auto", async () => {
    const { onSelectionChange, trigger } = renderPicker()
    fireEvent.click(trigger)
    fireEvent.click(await screen.findByRole("option", { name: /^Auto/ }))

    expect(onSelectionChange).toHaveBeenCalledWith(null)
  })

  it("changes reasoning without changing a hidden selected model or offering it", async () => {
    const { onSelectionChange, trigger } = renderPicker({
      selection: { modelId: "google_genai:gemini-4-neon", effort: "high" },
    })
    expect(trigger.textContent).toContain("Gemini 4 Neon")
    fireEvent.click(trigger)
    await screen.findByRole("option", { name: "GPT-6.1 Sol" })
    expect(screen.queryByRole("option", { name: "Gemini 4 Neon" })).toBeNull()
    fireEvent.keyDown(screen.getByPlaceholderText("Search models…"), {
      key: "Escape",
    })
    fireEvent.click(screen.getByRole("combobox", { name: "Reasoning effort" }))
    fireEvent.click(await screen.findByRole("option", { name: "Low" }))

    expect(onSelectionChange).toHaveBeenCalledWith({
      modelId: "google_genai:gemini-4-neon",
      effort: "low",
    })
  })

  it("keeps models that cannot accept an attached image unavailable", async () => {
    const { onSelectionChange, trigger } = renderPicker({
      requireImageSupport: true,
    })
    fireEvent.click(trigger)
    const kimi = await screen.findByRole("option", { name: /Kimi K3/ })
    expect(kimi.getAttribute("aria-disabled")).toBe("true")

    fireEvent.click(kimi)
    expect(onSelectionChange).not.toHaveBeenCalled()
  })
})
