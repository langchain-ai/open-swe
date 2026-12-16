import { Stack } from "expo-router"

import { useStackScreenOptions } from "@/navigation/stackOptions"

/**
 * The thread the sidebar shows. Picking another one replaces it rather than
 * stacking on it, so this stack holds one thread at a time.
 */
export default function ThreadStackLayout() {
  return (
    <Stack screenOptions={useStackScreenOptions()}>
      <Stack.Screen name="index" options={{ headerShown: false }} />
      <Stack.Screen name="thread/[id]" options={{ animation: "none" }} />
    </Stack>
  )
}
