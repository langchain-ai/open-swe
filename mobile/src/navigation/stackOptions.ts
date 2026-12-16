import type { NativeStackNavigationOptions } from "expo-router/native-stack"

import { Theme, useHeaderTint } from "@/design/theme"

/** The native header every stack shares: transparent, so content scrolls under its glass. */
export function useStackScreenOptions(): NativeStackNavigationOptions {
  const headerTint = useHeaderTint()
  return {
    headerTintColor: headerTint,
    headerTransparent: true,
    headerShadowVisible: false,
    headerLargeTitleShadowVisible: false,
    headerLargeTitleStyle: { fontWeight: "500", color: headerTint },
    headerTitleStyle: { color: headerTint },
    headerBackButtonDisplayMode: "minimal",
    // iOS 26 blurs content into the header with a soft edge, as Apple's own apps do.
    scrollEdgeEffects: { top: "soft" },
    contentStyle: { backgroundColor: Theme.background },
  }
}
