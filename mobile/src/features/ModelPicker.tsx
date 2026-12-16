import {
  Image,
  Label,
  Picker,
  Section,
  Text as SwiftText,
} from "@expo/ui/swift-ui"
import {
  labelsHidden,
  pickerStyle,
  renderingMode,
  tag,
  tint,
} from "@expo/ui/swift-ui/modifiers"

import type { ModelChoices } from "@/core/agentService"
import { providerAssetName, providerGroups } from "@/core/modelProviders"
import { ComposerPillMenu } from "./ComposerPill"

const AUTO = "__auto__"
const INLINE = [pickerStyle("inline"), labelsHidden()]

/** The look of a plain native menu picker: its label, in grey, opens the menu. */
export const COMPOSER_MENU = [
  pickerStyle("menu"),
  labelsHidden(),
  tint({ type: "hierarchical", style: "secondary" }),
]

/**
 * A composer's model menu: Auto, then the workspace's models under their
 * providers' names and marks, as the dashboard groups them.
 */
export function ModelPicker({
  choices,
  selected,
  onPick,
}: {
  choices: ModelChoices
  /** Null for Auto. */
  selected: string | null
  onPick: (id: string | null) => void
}) {
  const model = choices.models.find((candidate) => candidate.id === selected)
  const assetName = model ? providerAssetName(model.id) : undefined
  const pick = (id: string) => onPick(id === AUTO ? null : id)
  return (
    <ComposerPillMenu
      title={model?.label ?? "Auto"}
      icon={
        !model
          ? { systemImage: "sparkles" }
          : assetName
            ? { assetName }
            : { systemImage: "cpu" }
      }
      accessibilityLabel="Model"
    >
      {/* One inline picker per section, all on the same selection: a single
          inline picker would flatten its sections into one list. */}
      <Picker
        selection={selected ?? AUTO}
        onSelectionChange={pick}
        modifiers={INLINE}
      >
        <Label title="Auto" systemImage="sparkles" modifiers={[tag(AUTO)]} />
      </Picker>
      {providerGroups(choices.models).map((group) => (
        <Section
          key={group.key}
          header={
            <Label
              title={group.name}
              systemImage={group.assetName ? undefined : "cpu"}
              icon={
                group.assetName ? (
                  <Image
                    assetName={group.assetName}
                    modifiers={[renderingMode("template")]}
                  />
                ) : undefined
              }
            />
          }
        >
          <Picker
            selection={selected ?? AUTO}
            onSelectionChange={pick}
            modifiers={INLINE}
          >
            {group.models.map((option) => (
              <SwiftText key={option.id} modifiers={[tag(option.id)]}>
                {option.label}
              </SwiftText>
            ))}
          </Picker>
        </Section>
      ))}
    </ComposerPillMenu>
  )
}
