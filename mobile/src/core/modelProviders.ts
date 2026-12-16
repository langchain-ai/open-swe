import type { ModelOption } from "./agentService"

/** A provider's models, under its name and mark, as the dashboard's model menu groups them. */
export interface ProviderGroup {
  key: string
  name: string
  /** The provider's template image in the app's asset catalog (`assets/catalog`). */
  assetName?: string
  models: ModelOption[]
}

/** The dashboard's `PROVIDERS` (`ModelSelect.tsx`), by model-id prefix. */
const PROVIDERS: Record<string, string> = {
  anthropic: "Anthropic",
  openai: "OpenAI",
  google_genai: "Google",
  fireworks: "Fireworks AI",
  xai: "xAI",
}

const OTHER = "other"

/** Models grouped by provider, in the order their first model appears; unknown providers last. */
export function providerGroups(models: ModelOption[]): ProviderGroup[] {
  const groups = new Map<string, ProviderGroup>()
  for (const model of models) {
    const prefix = model.id.split(":", 1)[0]
    const key = prefix in PROVIDERS ? prefix : OTHER
    const group = groups.get(key) ?? {
      key,
      name: PROVIDERS[key] ?? "Other Models",
      assetName: providerAssetName(model.id),
      models: [],
    }
    group.models.push(model)
    groups.set(key, group)
  }
  const other = groups.get(OTHER)
  groups.delete(OTHER)
  return other ? [...groups.values(), other] : [...groups.values()]
}

/** The asset-catalog mark of the provider a model id names, when Robin knows it. */
export function providerAssetName(modelID: string): string | undefined {
  const prefix = modelID.split(":", 1)[0]
  return prefix in PROVIDERS ? `provider-${prefix}` : undefined
}
