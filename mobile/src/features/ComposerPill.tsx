import {
  Button,
  HStack,
  Host,
  Image,
  Menu,
  Text as SwiftText,
} from "@expo/ui/swift-ui"
import {
  accessibilityLabel as labelled,
  background,
  buttonStyle,
  fixedSize,
  font,
  frame,
  foregroundStyle,
  lineLimit,
  menuIndicator,
  menuStyle,
  padding,
  renderingMode,
  shapes,
  tint,
} from "@expo/ui/swift-ui/modifiers"
import type { ReactNode } from "react"
import type { SFSymbol } from "expo-symbols"

import { useSchemeColors } from "@/design/theme"

/** What a pill shows before its choice: an SF Symbol or a template image from the asset catalog. */
export type PillIcon =
  | { systemImage: SFSymbol }
  | { assetName: string }
  | undefined

/**
 * The control under a composer's field: its icon, the current choice and a
 * chevron, in grey on a subtle capsule. A menu of choices, or a button for a
 * choice made elsewhere (`ComposerPillButton`).
 */
export function ComposerPillMenu({
  title,
  icon,
  accessibilityLabel,
  children,
}: {
  title: string
  icon?: PillIcon
  accessibilityLabel: string
  /** The menu's choices, such as an inline `Picker`. */
  children: ReactNode
}) {
  const colors = useSchemeColors()
  return (
    <Host matchContents>
      <Menu
        label={<PillLabel title={title} icon={icon} />}
        // The label is the whole trigger; the tint keeps the menu's checkmarks
        // grey like the pill, not the system blue.
        modifiers={[
          // Each pill hugs its label, so the gaps between pills are the row's alone.
          fixedSize(),
          menuStyle("button"),
          buttonStyle("plain"),
          menuIndicator("hidden"),
          tint(colors.textSecondary),
          labelled(accessibilityLabel),
        ]}
      >
        {children}
      </Menu>
    </Host>
  )
}

export function ComposerPillButton({
  title,
  icon,
  accessibilityLabel,
  onPress,
}: {
  title: string
  icon?: PillIcon
  accessibilityLabel: string
  onPress: () => void
}) {
  return (
    <Host matchContents>
      <Button
        onPress={onPress}
        modifiers={[
          fixedSize(),
          buttonStyle("plain"),
          labelled(accessibilityLabel),
        ]}
      >
        <PillLabel title={title} icon={icon} />
      </Button>
    </Host>
  )
}

function PillLabel({ title, icon }: { title: string; icon?: PillIcon }) {
  return (
    <HStack
      spacing={5}
      modifiers={[
        font({ size: 14, weight: "medium" }),
        foregroundStyle({ type: "hierarchical", style: "secondary" }),
        padding({ horizontal: 10 }),
        frame({ height: 28 }),
        background(
          { type: "hierarchical", style: "quinary" },
          shapes.capsule()
        ),
      ]}
    >
      {icon && "systemImage" in icon ? (
        <Image systemName={icon.systemImage} size={13} />
      ) : icon ? (
        <Image
          assetName={icon.assetName}
          modifiers={[renderingMode("template")]}
        />
      ) : null}
      <SwiftText modifiers={[lineLimit(1)]}>{title}</SwiftText>
      <Image
        systemName="chevron.down"
        size={10}
        modifiers={[font({ size: 10, weight: "semibold" })]}
      />
    </HStack>
  )
}
