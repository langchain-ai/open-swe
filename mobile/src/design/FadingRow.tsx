import { useState, type ReactNode } from "react"
import { ScrollView, StyleSheet, View, type ViewStyle } from "react-native"

import { MaskedView } from "./MaskedView"

/** How far the trailing fade reaches into the row. */
const FADE_WIDTH = 24

/**
 * A row that scrolls sideways when its items don't fit, fading out at its
 * trailing edge while more of them are hidden there, so the last visible one
 * dissolves instead of being cut off.
 */
export function FadingRow({
  contentContainerStyle,
  children,
}: {
  contentContainerStyle?: ViewStyle
  children: ReactNode
}) {
  const [width, setWidth] = useState(0)
  const [contentWidth, setContentWidth] = useState(0)
  const [offset, setOffset] = useState(0)
  const hiddenAfter = contentWidth - width - offset > 1
  return (
    <MaskedView
      style={{ flex: 1 }}
      maskElement={
        <View style={styles.mask}>
          <View style={styles.opaque} />
          {hiddenAfter ? (
            <View style={styles.fade} />
          ) : (
            <View style={[styles.fade, styles.opaque]} />
          )}
        </View>
      }
    >
      <ScrollView
        horizontal
        showsHorizontalScrollIndicator={false}
        keyboardShouldPersistTaps="handled"
        scrollEventThrottle={32}
        onLayout={({ nativeEvent }) => setWidth(nativeEvent.layout.width)}
        onContentSizeChange={(contentW) => setContentWidth(contentW)}
        onScroll={({ nativeEvent }) => setOffset(nativeEvent.contentOffset.x)}
        contentContainerStyle={contentContainerStyle}
      >
        {children}
      </ScrollView>
    </MaskedView>
  )
}

const styles = StyleSheet.create({
  mask: { ...StyleSheet.absoluteFill, flexDirection: "row" },
  opaque: { flex: 1, backgroundColor: "black" },
  fade: {
    width: FADE_WIDTH,
    backgroundImage: "linear-gradient(to right, black, transparent)",
  },
})
