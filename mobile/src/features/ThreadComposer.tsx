import { GlassView, isLiquidGlassAvailable } from "expo-glass-effect"
import { useState } from "react"
import {
  Pressable,
  StyleSheet,
  TextInput,
  View,
  type LayoutChangeEvent,
} from "react-native"
import { useSafeAreaInsets } from "react-native-safe-area-context"

import { Symbol } from "../design/components"
import { Theme } from "../design/theme"

const LIQUID_GLASS = isLiquidGlassAvailable()

/**
 * The follow-up field, floating over the bottom of the transcript in Liquid
 * Glass, which the transcript scrolls under. Before iOS 26 it is an opaque
 * raised field.
 *
 * Sending is optimistic: the field clears at once and gets its text back if
 * the send fails.
 */
export function ThreadComposer({
  placeholder,
  onSend,
  onLayout,
  onFocusChange,
}: {
  placeholder: string
  onSend: (text: string) => Promise<void>
  onLayout: (event: LayoutChangeEvent) => void
  onFocusChange: (focused: boolean) => void
}) {
  const insets = useSafeAreaInsets()
  const [draft, setDraft] = useState("")
  const [focused, setFocused] = useState(false)
  const canSend = draft.trim().length > 0

  const send = async () => {
    const text = draft.trim()
    if (!text) return
    setDraft("")
    try {
      await onSend(text)
    } catch {
      setDraft((current) => current || text)
    }
  }

  const focus = (next: boolean) => {
    setFocused(next)
    onFocusChange(next)
  }

  return (
    <View
      onLayout={onLayout}
      style={[
        styles.wrap,
        { paddingBottom: focused ? 8 : Math.max(8, insets.bottom) },
      ]}
    >
      <GlassView
        isInteractive
        glassEffectStyle="regular"
        style={[styles.field, !LIQUID_GLASS && styles.opaqueField]}
      >
        <TextInput
          value={draft}
          onChangeText={setDraft}
          placeholder={placeholder}
          placeholderTextColor={Theme.textTertiary}
          multiline
          onFocus={() => focus(true)}
          onBlur={() => focus(false)}
          style={styles.input}
        />
        <Pressable
          onPress={send}
          disabled={!canSend}
          hitSlop={6}
          style={({ pressed }) => [
            styles.send,
            {
              backgroundColor: canSend ? Theme.brand : Theme.surfaceRaised,
              opacity: pressed ? 0.7 : 1,
            },
          ]}
          accessibilityLabel="Send"
        >
          <Symbol
            name="arrow.up"
            size={16}
            weight="bold"
            color={canSend ? Theme.onBrand : Theme.textTertiary}
          />
        </Pressable>
      </GlassView>
    </View>
  )
}

const styles = StyleSheet.create({
  wrap: {
    position: "absolute",
    left: 0,
    right: 0,
    bottom: 0,
    paddingHorizontal: 12,
    paddingTop: 8,
  },
  field: {
    flexDirection: "row",
    alignItems: "flex-end",
    gap: 8,
    paddingLeft: 18,
    paddingRight: 6,
    borderRadius: 24,
    borderCurve: "continuous",
  },
  opaqueField: {
    backgroundColor: Theme.surface,
    borderColor: Theme.stroke,
    borderWidth: StyleSheet.hairlineWidth * 2,
  },
  input: {
    flex: 1,
    fontSize: 17,
    color: Theme.textPrimary,
    paddingTop: 13,
    paddingBottom: 13,
    maxHeight: 160,
  },
  send: {
    width: 34,
    height: 34,
    borderRadius: 17,
    alignItems: "center",
    justifyContent: "center",
    marginBottom: 6,
  },
})
