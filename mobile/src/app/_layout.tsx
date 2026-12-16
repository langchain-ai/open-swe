// Installs the TextDecoder the LangGraph SDK streams through, before anything streams.
import "@/core/textDecoder"

import { DarkTheme, DefaultTheme, Stack, ThemeProvider } from "expo-router"
import { StatusBar } from "expo-status-bar"
import { useEffect, useState } from "react"
import { Alert, AppState, useColorScheme } from "react-native"
import { GestureHandlerRootView } from "react-native-gesture-handler"

import { Theme } from "@/design/theme"
import { useStackScreenOptions } from "@/navigation/stackOptions"
import { AppModel, AppModelContext, useAppModel } from "@/state/appModel"
import { useObserve } from "@/state/observable"

export default function RootLayout() {
  const [model] = useState(() => new AppModel())
  const scheme = useColorScheme()
  useEffect(() => {
    model.restore()
  }, [model])
  return (
    <GestureHandlerRootView
      style={{ flex: 1, backgroundColor: Theme.background }}
    >
      <AppModelContext.Provider value={model}>
        {/* Native headers take their light or dark style from the navigation theme. */}
        <ThemeProvider value={scheme === "dark" ? DarkTheme : DefaultTheme}>
          <StatusBar style="auto" />
          <Navigator />
        </ThemeProvider>
      </AppModelContext.Provider>
    </GestureHandlerRootView>
  )
}

function Navigator() {
  const model = useAppModel()
  const store = useObserve(model.store)
  useThreadsRefresh()
  useErrorAlert()
  const screenOptions = useStackScreenOptions()
  if (model.isRestoring) return null
  const signedIn = store !== null
  return (
    <Stack screenOptions={screenOptions}>
      <Stack.Protected guard={!signedIn}>
        <Stack.Screen name="sign-in" options={{ headerShown: false }} />
      </Stack.Protected>
      <Stack.Protected guard={signedIn}>
        {/* Threads, under the sidebar; what opens from a thread covers both. */}
        <Stack.Screen name="(drawer)" options={{ headerShown: false }} />
        <Stack.Screen
          name="repository"
          options={{
            presentation: "formSheet",
            sheetAllowedDetents: [0.6, 1],
            sheetGrabberVisible: true,
            headerShown: false,
            contentStyle: { backgroundColor: Theme.surface },
          }}
        />
        <Stack.Screen name="changes/[id]" options={{ title: "" }} />
        <Stack.Screen
          name="details/[id]"
          options={{
            presentation: "formSheet",
            sheetAllowedDetents: [0.5, 1],
            sheetGrabberVisible: false,
            headerShown: false,
            contentStyle: { backgroundColor: Theme.surface },
          }}
        />
      </Stack.Protected>
    </Stack>
  )
}

/** Keep the sidebar current while the app is open, as the dashboard does. */
function useThreadsRefresh() {
  const store = useAppModel().store
  useEffect(() => {
    if (!store) return
    let timer: ReturnType<typeof setInterval> | null = null
    const start = () => {
      store.refresh()
      timer ??= setInterval(() => store.refresh(), 20_000)
    }
    const stop = () => {
      if (timer) clearInterval(timer)
      timer = null
    }
    start()
    const subscription = AppState.addEventListener("change", (state) =>
      state === "active" ? start() : stop()
    )
    return () => {
      stop()
      subscription.remove()
    }
  }, [store])
}

function useErrorAlert() {
  const store = useObserve(useAppModel().store)
  const message = store?.errorMessage
  useEffect(() => {
    if (!store || !message) return
    Alert.alert("Something went wrong", message, [
      { text: "OK", onPress: () => store.dismissError() },
    ])
  }, [store, message])
}
