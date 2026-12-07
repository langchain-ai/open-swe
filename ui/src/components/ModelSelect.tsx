import {
  ChatComposerModelSelect,
  type ChatComposerModelOption,
  type ChatComposerModelSelectProps,
} from "@langchain/macaw-components/ChatComposer"
import {
  AnthropicLogo,
  GeminiLogo,
  OpenAILogo,
} from "@langchain/macaw-components/ProviderLogo"
import { CpuIcon } from "@phosphor-icons/react/dist/ssr/Cpu"

import type { ModelOption } from "@/lib/api"
import { cn } from "@/lib/utils"

const PROVIDERS = new Map([
  [
    "anthropic",
    { name: "Anthropic", icon: <AnthropicLogo className="size-4" /> },
  ],
  ["openai", { name: "OpenAI", icon: <OpenAILogo className="size-4" /> }],
  ["google_genai", { name: "Google", icon: <GeminiLogo className="size-4" /> }],
  ["fireworks", { name: "Fireworks AI", icon: <CpuIcon size={16} /> }],
  ["xai", { name: "xAI", icon: <CpuIcon size={16} /> }],
])

/** A model provider's display name and mark, by its model-id prefix. */
export function modelProvider(provider: string) {
  return (
    PROVIDERS.get(provider) ?? { name: provider, icon: <CpuIcon size={16} /> }
  )
}

type ModelSelectProps = Omit<ChatComposerModelSelectProps, "options"> & {
  models: ModelOption[]
  /** Choices listed ahead of the models, such as Auto. */
  leadingOptions?: ChatComposerModelOption[]
  requireImageSupport?: boolean
}

export function ModelSelect({
  models,
  leadingOptions = [],
  requireImageSupport = false,
  contentClassName,
  ...props
}: ModelSelectProps) {
  const options = models
    .filter((model) => !model.hidden)
    .map((model): ChatComposerModelOption => {
      const provider = PROVIDERS.get(model.id.split(":", 1)[0] ?? "")
      const disabled = requireImageSupport && !model.supports_images
      return {
        value: model.id,
        label: model.label,
        group: provider?.name ?? "Other Models",
        icon: provider?.icon ?? <CpuIcon size={16} />,
        disabled,
      }
    })
  return (
    <ChatComposerModelSelect
      options={[...leadingOptions, ...options]}
      searchThreshold={0}
      contentClassName={cn(
        "[&_[cmdk-group-heading]]:normal-case",
        contentClassName
      )}
      {...props}
      placeholder={
        models.find((model) => model.id === props.value)?.label ??
        props.placeholder
      }
    />
  )
}
