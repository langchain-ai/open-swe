/** @vitest-environment jsdom */
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { afterEach, describe, expect, it, vi } from "vitest"

import { api, type RobinSettings } from "@/lib/api"
import {
  BackupModelsSection,
  ModelPairControl,
} from "./DefaultsSettingsSections"

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe("ModelPairControl", () => {
  it("preserves saved effort while a subagent uses the parent model", () => {
    const onChange = vi.fn()
    const props = {
      label: "Robin Agent subagents",
      models: [
        {
          id: "openai:gpt-6.1-sol",
          label: "GPT-6.1 Sol",
          supports_images: true,
          efforts: ["medium", "high"],
          default_effort: "medium",
        },
      ],
      model: "openai:gpt-6.1-sol",
      effort: "high",
      onChange,
      disabled: false,
    }
    const { rerender } = render(
      <ModelPairControl {...props} parentModel={props.model} />
    )
    const effort = () =>
      screen.getByRole("combobox", {
        name: "Robin Agent subagents reasoning effort",
      }) as HTMLButtonElement
    expect(effort().disabled).toBe(true)
    expect(effort().textContent).toContain("Parent run")
    rerender(<ModelPairControl {...props} parentModel="another-model" />)
    expect(effort().disabled).toBe(false)
    expect(effort().textContent).toContain("high")
    expect(onChange).not.toHaveBeenCalled()
  })
})

it("keeps the saved model label visible after opening and dismissing its dropdown", async () => {
  render(
    <ModelPairControl
      label="Robin Agent"
      models={[
        {
          id: "openai:gpt-6.1-sol",
          label: "GPT-6.1 Sol",
          supports_images: true,
          efforts: ["medium"],
          default_effort: "medium",
        },
      ]}
      model="openai:gpt-6.1-sol"
      effort="medium"
      onChange={vi.fn()}
      disabled={false}
    />
  )
  const trigger = screen.getByRole("combobox", { name: "Robin Agent model" })
  expect(trigger.textContent).toContain("GPT-6.1 Sol")
  fireEvent.click(trigger)
  expect(
    await screen.findByRole("option", { name: "GPT-6.1 Sol" })
  ).toBeTruthy()
  fireEvent.keyDown(trigger, { key: "Escape" })
  await waitFor(() => expect(screen.queryByRole("listbox")).toBeNull())
  expect(trigger.textContent).toContain("GPT-6.1 Sol")
})

it("saves each provider's backup as its default, none, or a model", async () => {
  let stored: RobinSettings = {
    review_draft_prs: false,
    pr_summaries: true,
    review_trace_links: true,
    fallback_models: { google_genai: "openai:gpt-6.2-sol" },
    fallback_model_defaults: {
      anthropic: "openai:gpt-6.2-sol",
      google_genai: null,
    },
  }
  vi.spyOn(api, "getInstanceSettings").mockImplementation(async () => stored)
  const save = vi
    .spyOn(api, "saveInstanceSettings")
    .mockImplementation(async (value) => {
      stored = value
      return value
    })
  const option = (id: string, label: string) => ({
    id,
    label,
    supports_images: true,
    efforts: ["medium"],
    default_effort: "medium",
  })
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <BackupModelsSection
        models={[
          option("anthropic:claude-opus-5-5", "Opus 5.5"),
          option("openai:gpt-6.2-sol", "GPT-6.2 Sol"),
        ]}
      />
    </QueryClientProvider>
  )
  // Rows appear once the settings name the providers.
  const anthropic = await screen.findByRole("combobox", {
    name: "Anthropic backup model",
  })
  const google = screen.getByRole("combobox", { name: "Google backup model" })
  expect(anthropic.textContent).toContain("Default (GPT-6.2 Sol)")
  expect(google.textContent).toContain("GPT-6.2 Sol")

  const pick = async (trigger: HTMLElement, name: string) => {
    fireEvent.click(trigger)
    const choice = await screen.findByRole("option", { name })
    fireEvent.pointerDown(choice)
    fireEvent.click(choice)
  }
  fireEvent.click(anthropic)
  // A provider's own models can't back it up.
  expect(screen.queryByRole("option", { name: "Opus 5.5" })).toBeNull()
  fireEvent.keyDown(anthropic, { key: "Escape" })
  await pick(anthropic, "No backup")
  await waitFor(() =>
    expect(save.mock.lastCall?.[0].fallback_models).toEqual({
      google_genai: "openai:gpt-6.2-sol",
      anthropic: null,
    })
  )
  await pick(google, "Default (no backup)")
  await waitFor(() =>
    expect(save.mock.lastCall?.[0].fallback_models).toEqual({ anthropic: null })
  )
})
