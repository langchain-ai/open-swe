import { BlurView } from "expo-blur"
import { StyleSheet, View, type ViewStyle } from "react-native"

import { MaskedView } from "./MaskedView"
import { useSchemeColors } from "./theme"

/**
 * Frosted glass that fades in from nothing at its top edge: content scrolling
 * under it blurs gradually instead of meeting a hard line. Two blur layers
 * fade in at different heights, which reads as one blur growing stronger.
 */
export function BottomFade({ style }: { style?: ViewStyle }) {
  const colors = useSchemeColors()
  return (
    <View pointerEvents="none" style={style}>
      <FadingBlur intensity={30} from="0%" to="45%" />
      <FadingBlur intensity={70} from="35%" to="80%" />
      <View
        style={[
          StyleSheet.absoluteFill,
          {
            // The frost: the page color, never fully opaque, over the blur.
            backgroundImage: `linear-gradient(to bottom, ${colors.background}00 0%, ${colors.background}99 55%, ${colors.background}CC 100%)`,
          },
        ]}
      />
    </View>
  )
}

function FadingBlur({
  intensity,
  from,
  to,
}: {
  intensity: number
  /** Where, from the top, the blur starts to show and where it is full. */
  from: string
  to: string
}) {
  return (
    <MaskedView
      style={StyleSheet.absoluteFill}
      maskElement={
        <View
          style={[
            StyleSheet.absoluteFill,
            {
              backgroundImage: `linear-gradient(to bottom, transparent ${from}, black ${to})`,
            },
          ]}
        />
      }
    >
      <BlurView
        intensity={intensity}
        tint="systemUltraThinMaterial"
        style={StyleSheet.absoluteFill}
      />
    </MaskedView>
  )
}
