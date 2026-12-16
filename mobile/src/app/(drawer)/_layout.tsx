import { Drawer } from "expo-router/drawer"
import { useWindowDimensions } from "react-native"

import { Theme } from "@/design/theme"
import { Sidebar } from "@/features/Sidebar"

/**
 * The sidebar, pulled out from the left edge of a thread or opened from its
 * toolbar, over the thread stack, as the dashboard's sidebar sits beside its
 * threads.
 */
export default function DrawerLayout() {
  const { width } = useWindowDimensions()
  return (
    <Drawer
      drawerContent={({ navigation }) => <Sidebar navigation={navigation} />}
      screenOptions={{
        headerShown: false,
        // Over the thread, which stays where it is behind a dimmed overlay.
        drawerType: "front",
        drawerStyle: {
          width: Math.min(340, width * 0.85),
          backgroundColor: Theme.surface,
        },
        overlayColor: "rgba(0, 0, 0, 0.35)",
        // The whole thread can be pulled sideways, not just its edge.
        swipeEdgeWidth: width,
      }}
    >
      <Drawer.Screen name="(main)" />
    </Drawer>
  )
}
