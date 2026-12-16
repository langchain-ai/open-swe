import { LegendList, type LegendListRef } from "@legendapp/list/react-native"
import { router, Stack, useLocalSearchParams, useNavigation } from "expo-router"
import { DrawerActions, useHeaderHeight } from "expo-router/react-navigation"
import { useRef, useState } from "react"
import {
  ActivityIndicator,
  KeyboardAvoidingView,
  StyleSheet,
  Text,
  View,
} from "react-native"

import type { LangGraphConnection } from "@/core/apiClient"
import { DemoAgentService } from "@/core/demoAgentService"
import { Symbol } from "@/design/components"
import { Theme } from "@/design/theme"
import {
  useSampleConversation,
  useStreamConversation,
  type ThreadConversation,
} from "@/features/threadConversation"
import { ThreadComposer } from "@/features/ThreadComposer"
import { newAgentDraft } from "@/features/newAgentDraft"
import { NewThreadControls } from "@/features/NewThreadControls"
import { ModelPicker } from "@/features/ModelPicker"
import { threadToolbarMenu } from "@/features/threadActions"
import { ThreadModelPick } from "@/features/threadModelPick"
import {
  ChangesCard,
  TranscriptItemView,
  WorkingIndicator,
} from "@/features/TranscriptItemView"
import {
  changesHref,
  detailsHref,
  NEW_THREAD_ID,
  showThread,
} from "@/navigation/routes"
import type { AgentStore } from "@/state/agentStore"
import { useAgentStore } from "@/state/appModel"
import { useObserve } from "@/state/observable"

/**
 * A thread, or with the id `new` a thread before its first message, as on the
 * dashboard: one screen either way, and the only screen of its stack. Showing
 * another thread (`showThread`) gives this screen the thread's id, and the
 * thread gets a view of its own. Sending a new thread's first message gives
 * the screen the thread's id too, but keeps its view, composer and keyboard
 * included, while it starts following the thread.
 */
export default function ThreadScreen() {
  const params = useLocalSearchParams<{ id: string }>()
  const id = params.id === NEW_THREAD_ID ? null : params.id
  const store = useAgentStore()
  const { service } = store
  const [started, setStarted] = useState<string | null>(null)
  const [view, setView] = useState({ id, key: 0 })
  if (view.id !== id) {
    const continues = view.id === null && id !== null && id === started
    setView({ id, key: continues ? view.key : view.key + 1 })
  }
  const start = (threadID: string) => {
    setStarted(threadID)
    router.setParams({ id: threadID })
  }
  // Each source is its own component, so neither runs the other's hooks.
  if (service.langGraph)
    return (
      <StreamThread
        key={view.key}
        store={store}
        connection={service.langGraph}
        id={id}
        start={start}
      />
    )
  if (service instanceof DemoAgentService)
    return (
      <SampleThread
        key={view.key}
        store={store}
        service={service}
        id={id}
        start={start}
      />
    )
  return null
}

function StreamThread({
  store,
  connection,
  id,
  start,
}: {
  store: AgentStore
  connection: LangGraphConnection
  id: string | null
  start: (threadID: string) => void
}) {
  const conversation = useStreamConversation(store, connection, id)
  return (
    <ThreadView
      store={store}
      id={id}
      conversation={conversation}
      start={start}
    />
  )
}

function SampleThread({
  store,
  service,
  id,
  start,
}: {
  store: AgentStore
  service: DemoAgentService
  id: string | null
  start: (threadID: string) => void
}) {
  const conversation = useSampleConversation(store, service, id)
  return (
    <ThreadView
      store={store}
      id={id}
      conversation={conversation}
      start={start}
    />
  )
}

function ThreadView({
  store,
  id,
  conversation,
  start,
}: {
  store: AgentStore
  id: string | null
  conversation: ThreadConversation
  /** Take the id of the thread this view just started. */
  start: (threadID: string) => void
}) {
  const thread = id ? store.thread(id) : undefined
  const { items, diff, isRunning, failure } = conversation
  const modelPick = useObserve(id ? ThreadModelPick.of(store, id) : null)
  const headerHeight = useHeaderHeight()
  const navigation = useNavigation()
  const list = useRef<LegendListRef>(null)
  const [composerHeight, setComposerHeight] = useState(0)
  // Scrolled back through the transcript, the composer shrinks out of the way;
  // it grows again near the end. The gap between the two distances keeps the
  // composer's own change of height from flipping it back.
  const [scrolledBack, setScrolledBack] = useState(false)

  const send = async (text: string) => {
    if (!id) {
      // The thread and its prompt show at once; the screen takes the new id
      // without navigating.
      start(newAgentDraft(store).start(text))
      return
    }
    // A reader scrolled up to quote something still lands on what they sent.
    list.current?.scrollToEnd({ animated: true })
    const model = modelPick?.claim() ?? null
    try {
      await conversation.send(text, model)
    } catch (error) {
      modelPick?.restore(model)
      store.report(error)
      throw error
    }
  }

  const footer = (
    <View style={{ gap: 18, paddingTop: 18 }}>
      {isRunning ? (
        <WorkingIndicator />
      ) : failure ? (
        <View style={{ flexDirection: "row", alignItems: "center", gap: 6 }}>
          <Symbol
            name="exclamationmark.triangle"
            size={15}
            color={Theme.error}
          />
          <Text style={{ fontSize: 15, color: Theme.error, flex: 1 }}>
            {failure}
          </Text>
        </View>
      ) : null}
      {id && diff && diff.files.length > 0 ? (
        <ChangesCard
          files={diff.files}
          onPress={() => router.push(changesHref(id))}
        />
      ) : null}
    </View>
  )

  return (
    <>
      <Stack.Screen
        options={{ title: thread?.title ?? (id ? "Agent" : "New Agent") }}
      />
      <Stack.Toolbar placement="left">
        <Stack.Toolbar.Button
          accessibilityLabel="Threads"
          onPress={() => navigation.dispatch(DrawerActions.openDrawer())}
        >
          {/* Two lines, the sidebar mark of chat apps; no SF Symbol draws it. */}
          <Stack.Toolbar.Icon xcasset="sidebar" renderingMode="template" />
        </Stack.Toolbar.Button>
      </Stack.Toolbar>
      {id && thread ? (
        <Stack.Toolbar placement="right">
          {threadToolbarMenu(store, thread, {
            newThread: () => showThread(null),
            showDetails: () => router.push(detailsHref(id)),
          })}
        </Stack.Toolbar>
      ) : null}
      <KeyboardAvoidingView
        behavior="padding"
        style={{ flex: 1, backgroundColor: Theme.background }}
      >
        {/* Shrinks with the keyboard, so the composer pinned to its bottom rides above it. */}
        <View style={{ flex: 1 }}>
          {items === null ? (
            <ActivityIndicator style={{ marginTop: 160 }} />
          ) : !id && items.length === 0 ? (
            <View style={[styles.empty, { paddingBottom: composerHeight }]}>
              <Text style={styles.heading}>What should Robin do?</Text>
            </View>
          ) : (
            <LegendList
              ref={list}
              data={items}
              keyExtractor={(item) => item.id}
              getItemType={(item) => item.kind}
              estimatedItemSize={72}
              // Rows hold their own state (expanded output, image sizes).
              recycleItems={false}
              // Opens at the latest message and follows what streams in at the
              // end, unless the reader scrolled up.
              initialScrollAtEnd
              maintainScrollAtEnd
              maintainVisibleContentPosition
              // The list is told the header's height instead of having iOS
              // adjust its insets: it learns an adjusted inset only from a
              // scroll event, so its first scroll to the end of a short
              // transcript would otherwise leave the top under the header.
              contentInsetAdjustmentBehavior="never"
              contentInset={{ top: headerHeight }}
              keyboardDismissMode="interactive"
              contentContainerStyle={{
                paddingHorizontal: 16,
                paddingTop: 8,
                paddingBottom: 24 + composerHeight,
              }}
              automaticallyAdjustsScrollIndicatorInsets={false}
              scrollIndicatorInsets={{
                top: headerHeight,
                bottom: composerHeight,
              }}
              scrollEventThrottle={32}
              onScroll={({ nativeEvent }) => {
                const fromEnd =
                  nativeEvent.contentSize.height -
                  nativeEvent.contentOffset.y -
                  nativeEvent.layoutMeasurement.height
                if (fromEnd > 120) setScrolledBack(true)
                else if (fromEnd < 40) setScrolledBack(false)
              }}
              ItemSeparatorComponent={Gap}
              renderItem={({ item }) => <TranscriptItemView item={item} />}
              ListFooterComponent={footer}
            />
          )}
          <ThreadComposer
            placeholder={
              !id
                ? "Describe a task"
                : isRunning
                  ? "Queue a follow-up"
                  : "Add a follow-up"
            }
            accessory={
              !id ? (
                <NewThreadControls />
              ) : modelPick?.choices ? (
                <ModelPicker
                  choices={modelPick.choices}
                  selected={modelPick.selected}
                  onPick={(model) => modelPick.pick(model)}
                />
              ) : undefined
            }
            autoFocus={!id}
            compact={scrolledBack}
            compactWhenEmpty={id !== null}
            onStop={id && isRunning ? conversation.stop : undefined}
            onSend={send}
            onLayout={({ nativeEvent }) =>
              setComposerHeight(nativeEvent.layout.height)
            }
          />
        </View>
      </KeyboardAvoidingView>
    </>
  )
}

function Gap() {
  return <View style={{ height: 18 }} />
}

const styles = StyleSheet.create({
  empty: {
    flex: 1,
    alignItems: "center",
    justifyContent: "center",
    paddingHorizontal: 24,
  },
  heading: { fontSize: 22, fontWeight: "600", color: Theme.textPrimary },
})
