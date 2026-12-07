import { Button } from "@langchain/macaw-components/Button"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@langchain/macaw-components/Popover"
import { Select } from "@langchain/macaw-components/Select"
import { Text } from "@langchain/macaw-components/Text"
import { Tooltip } from "@langchain/macaw-components/Tooltip"
import { InfoIcon } from "@phosphor-icons/react/dist/ssr/Info"
import { SparkleIcon } from "@phosphor-icons/react/dist/ssr/Sparkle"
import { useState } from "react"

import { ModelSelect } from "@/components/ModelSelect"
import {
  formatEffort,
  formatRoute,
  type ModelSelection,
} from "@/features/agents/lib/provider/useModelOptions"
import type { ModelOption } from "@/lib/api"

interface ModelPickerProps {
  models: ModelOption[]
  selection: ModelSelection | null
  onSelectionChange?: (next: ModelSelection | null) => void
  disabled?: boolean
  requireImageSupport?: boolean
  open?: boolean
  onOpenChange?: (next: boolean) => void
  routed?: { route?: string; modelId?: string | null } | null
}

const AUTO_ID = "__auto__"

function RoutedModelDetails({
  tier,
  details,
}: {
  tier: string
  details: string
}) {
  const [overlay, setOverlay] = useState<"tooltip" | "popover" | null>(null)

  return (
    <Popover
      open={overlay === "popover"}
      onOpenChange={(open) => setOverlay(open ? "popover" : null)}
    >
      <Tooltip
        title={details}
        side="top"
        open={overlay === "tooltip"}
        onOpenChange={(open) =>
          setOverlay((current) =>
            current === "popover" ? current : open ? "tooltip" : null
          )
        }
      >
        <PopoverTrigger asChild>
          <Button
            variant="plain"
            color="secondary"
            size="sm"
            className="text-tertiary"
            rightDecorator={InfoIcon}
            aria-label={`${tier} model details`}
          >
            {tier}
          </Button>
        </PopoverTrigger>
      </Tooltip>
      <PopoverContent
        side="top"
        aria-label="Auto model details"
        className="w-max max-w-[calc(100vw-2rem)] p-space-2"
      >
        <Text variant="sm">{details}</Text>
      </PopoverContent>
    </Popover>
  )
}

export function ModelPicker({
  models,
  selection,
  onSelectionChange,
  disabled = false,
  requireImageSupport,
  open,
  onOpenChange,
  routed,
}: ModelPickerProps) {
  const selectedModel = models.find((model) => model.id === selection?.modelId)
  const selectedEffort =
    selection && selectedModel?.efforts.includes(selection.effort)
      ? selection.effort
      : selectedModel?.default_effort
  const pickerDisabled = disabled || models.length === 0 || !onSelectionChange
  const routedTier = selection ? null : formatRoute(routed?.route)
  const routedModel = models.find((model) => model.id === routed?.modelId)
  const routedDetails = routedModel
    ? `Auto picked ${routedTier}: ${routedModel.label}`
    : `Auto picked ${routedTier}`

  return (
    <div className="flex min-w-0 flex-wrap items-center gap-x-space-1">
      <ModelSelect
        models={models}
        leadingOptions={[
          {
            value: AUTO_ID,
            label: "Auto",
            icon: <SparkleIcon size={16} />,
          },
        ]}
        value={selection?.modelId ?? AUTO_ID}
        placeholder={selection?.modelId ?? "Select a model"}
        requireImageSupport={requireImageSupport}
        open={open}
        onOpenChange={onOpenChange}
        disabled={pickerDisabled}
        side="top"
        onChange={(value) => {
          if (value === AUTO_ID) {
            onSelectionChange?.(null)
            return
          }
          if (value === selectedModel?.id) return
          const next = models.find((model) => model.id === value)
          if (next) {
            onSelectionChange?.({
              modelId: next.id,
              effort: next.default_effort,
            })
          }
        }}
      />
      {routedTier && disabled && (
        <Text
          variant="sm"
          color="tertiary"
          className="min-w-0 px-space-2 break-words"
        >
          {routedDetails}
        </Text>
      )}
      {routedTier && !disabled && (
        <RoutedModelDetails tier={routedTier} details={routedDetails} />
      )}
      {selectedModel && selectedEffort && (
        <Select
          aria-label="Reasoning effort"
          variant="plain"
          size="sm"
          side="top"
          value={selectedEffort}
          options={selectedModel.efforts.map((effort) => ({
            value: effort,
            label: formatEffort(effort),
          }))}
          disabled={pickerDisabled}
          onChange={(effort) => {
            if (effort)
              onSelectionChange?.({ modelId: selectedModel.id, effort })
          }}
        />
      )}
    </div>
  )
}
