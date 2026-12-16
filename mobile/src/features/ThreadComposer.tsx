import { GlassView, isLiquidGlassAvailable } from "expo-glass-effect"
import * as Haptics from "expo-haptics"
import { useState, type ReactNode } from "react"
import { GestureDetector, usePanGesture } from "react-native-gesture-handler"
import {
  Keyboard,
  Pressable,
  StyleSheet,
  TextInput,
  View,
  type LayoutChangeEvent,
} from "react-native"
import { useSafeAreaInsets } from "react-native-safe-area-context"

import { BottomFade } from "@/design/BottomFade"
import { Symbol } from "@/design/components"
import { FadingRow } from "@/design/FadingRow"
import { Theme } from "@/design/theme"

const LIQUID_GLASS = isLiquidGlassAvailable()
const INPUT_MAX_HEIGHT = 160
/** One line of text with the field's insets. */
const INPUT_LINE_HEIGHT = 48

/**
 * The thread's composer, floating over the bottom of the transcript in Liquid
 * Glass over a frosted fade, which the transcript scrolls under. Before iOS 26 it is an opaque
 * raised field. A new thread puts its repository, visibility and model
 * controls in `accessory`, under the field, as the dashboard's composer does.
 *
 * While `compact` and not being typed in, it shrinks to one line, with the
 * send button only when there is a draft to send; `compactWhenEmpty` shrinks
 * it too whenever it is empty and not focused. Focusing it brings back every
 * control. While a run works and there is no draft, the send button
 * stops it, as on the dashboard; a draft queues behind it instead.
 *
 * Sending is optimistic: the field clears at once and gets its text back if
 * the send fails.
 */
export function ThreadComposer({
  placeholder,
  onSend,
  onLayout,
  accessory,
  autoFocus = false,
  compact = false,
  compactWhenEmpty = false,
  onStop,
}: {
  placeholder: string
  onSend: (text: string) => Promise<void>
  onLayout: (event: LayoutChangeEvent) => void
  accessory?: ReactNode
  autoFocus?: boolean
  /** Shrink to one line while not focused, as when the transcript is scrolled back. */
  compact?: boolean
  /** Also shrink while empty and not focused, wherever the transcript is. */
  compactWhenEmpty?: boolean
  /**
   * Stops the live run; set only while one is running. Resolves with text to
   * put back in the field, such as follow-ups that were waiting on the run.
   */
  onStop?: () => Promise<string | null>
}) {
  const insets = useSafeAreaInsets()
  const [draft, setDraft] = useState("")
  const [focused, setFocused] = useState(false)
  // The field grows with its text up to its cap. Below the cap the whole text
  // shows, so the field doesn't scroll; otherwise UIKit scrolls it by the few
  // points its insets add when keeping the caret in view, and shows a scroll bar.
  const [atMaxHeight, setAtMaxHeight] = useState(false)
  const canSend = draft.trim().length > 0
  const collapsed = !focused && (compact || (compactWhenEmpty && !canSend))
  const stacked = accessory !== undefined && !collapsed
  // Swiping the composer down puts the keyboard away, as dragging the
  // transcript does; sideways drags and a drag back up leave it open. A draft
  // long enough to scroll keeps vertical drags for scrolling it.
  const dismiss = usePanGesture({
    enabled: focused && !atMaxHeight,
    activeOffsetY: 12,
    failOffsetX: [-20, 20],
    runOnJS: true,
    onDeactivate: (event) => {
      if (event.canceled) return
      if (event.translationY > 24 || event.velocityY > 500) Keyboard.dismiss()
    },
  })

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

  const [stopping, setStopping] = useState(false)
  const stop = async () => {
    if (!onStop || stopping) return
    void Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Medium)
    setStopping(true)
    try {
      const restored = await onStop()
      if (restored)
        setDraft((current) =>
          current ? `${current}\n\n${restored}` : restored
        )
    } finally {
      setStopping(false)
    }
  }

  const sendButton =
    onStop && !canSend ? (
      <Pressable
        onPress={stop}
        disabled={stopping}
        hitSlop={6}
        style={({ pressed }) => [
          styles.send,
          {
            backgroundColor: Theme.textPrimary,
            opacity: pressed || stopping ? 0.6 : 1,
          },
        ]}
        accessibilityLabel="Stop"
      >
        <Symbol name="stop.fill" size={13} color={Theme.background} />
      </Pressable>
    ) : collapsed && !canSend ? null : (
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
    )

  return (
    <GestureDetector gesture={dismiss}>
      <View
        onLayout={onLayout}
        style={[
          styles.wrap,
          { paddingBottom: focused ? 8 : Math.max(8, insets.bottom) },
        ]}
      >
        <BottomFade style={styles.fade} />
        <GlassView
          isInteractive
          glassEffectStyle="regular"
          style={[
            styles.field,
            stacked ? styles.stackedField : null,
            // Alone in the field, the text centers between equal sides.
            collapsed && sendButton === null ? { paddingRight: 18 } : null,
            !LIQUID_GLASS && styles.opaqueField,
          ]}
        >
          <TextInput
            value={draft}
            onChangeText={setDraft}
            placeholder={placeholder}
            placeholderTextColor={Theme.textTertiary}
            multiline
            autoFocus={autoFocus}
            onFocus={() => setFocused(true)}
            onBlur={() => setFocused(false)}
            scrollEnabled={atMaxHeight && !collapsed}
            onLayout={({ nativeEvent }) =>
              setAtMaxHeight(nativeEvent.layout.height >= INPUT_MAX_HEIGHT - 1)
            }
            style={[
              styles.input,
              stacked ? styles.stackedInput : null,
              collapsed
                ? { maxHeight: INPUT_LINE_HEIGHT, textAlign: "center" }
                : null,
            ]}
          />
          {stacked ? (
            <View style={styles.controls}>
              <FadingRow contentContainerStyle={styles.accessory}>
                {accessory}
              </FadingRow>
              {sendButton}
            </View>
          ) : (
            sendButton
          )}
        </GlassView>
      </View>
    </GestureDetector>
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
  // Starts above the composer so the transcript fades out before reaching it.
  fade: { ...StyleSheet.absoluteFill, top: -32 },
  field: {
    flexDirection: "row",
    alignItems: "flex-end",
    gap: 8,
    paddingLeft: 18,
    paddingRight: 6,
    borderRadius: 24,
    borderCurve: "continuous",
    // Keeps the rest of a long draft inside the field while it shows one line.
    overflow: "hidden",
  },
  stackedField: {
    flexDirection: "column",
    alignItems: "stretch",
    gap: 0,
    // The controls sit 10pt from the left, the right and, with the send
    // button's own 6pt bottom margin, the bottom.
    paddingLeft: 10,
    paddingRight: 10,
    paddingBottom: 4,
  },
  // Keeps the text 18pt from the field's edge, as in the one-row layout.
  stackedInput: { flex: 0, paddingHorizontal: 8, paddingBottom: 6 },
  controls: { flexDirection: "row", alignItems: "center", gap: 6 },
  accessory: { flexDirection: "row", alignItems: "center", gap: 6 },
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
    maxHeight: INPUT_MAX_HEIGHT,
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
