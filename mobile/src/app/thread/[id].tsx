import { LegendList, type LegendListRef } from "@legendapp/list/react-native"
import { router, Stack, useLocalSearchParams } from "expo-router"
import { useRef, useState } from "react"
import {
  ActivityIndicator,
  KeyboardAvoidingView,
  Text,
  View,
} from "react-native"
import { useSafeAreaInsets } from "react-native-safe-area-context"

import type { LangGraphConnection } from "../../core/apiClient"
import { DemoAgentService } from "../../core/demoAgentService"
import { Symbol } from "../../design/components"
import { Theme } from "../../design/theme"
import {
  useSampleConversation,
  useStreamConversation,
  type ThreadConversation,
} from "../../features/threadConversation"
import { ThreadComposer } from "../../features/ThreadComposer"
import { ThreadToolbarMenu } from "../../features/threadActions"
import {
  ChangesCard,
  TranscriptItemView,
  WorkingIndicator,
} from "../../features/TranscriptItemView"
import { changesHref, detailsHref } from "../../navigation/routes"
import type { AgentStore } from "../../state/agentStore"
import { useAgentStore } from "../../state/appModel"

export default function ThreadScreen() {
  const { id } = useLocalSearchParams<{ id: string }>()
  const store = useAgentStore()
  const { service } = store
  // Each source is its own component, so neither runs the other's hooks.
  if (service.langGraph)
    return <StreamThread store={store} connection={service.langGraph} id={id} />
  if (service instanceof DemoAgentService)
    return <SampleThread store={store} service={service} id={id} />
  return null
}

function StreamThread({
  store,
  connection,
  id,
}: {
  store: AgentStore
  connection: LangGraphConnection
  id: string
}) {
  const conversation = useStreamConversation(store, connection, id)
  return <ThreadView store={store} id={id} conversation={conversation} />
}

function SampleThread({
  store,
  service,
  id,
}: {
  store: AgentStore
  service: DemoAgentService
  id: string
}) {
  const conversation = useSampleConversation(store, service, id)
  return <ThreadView store={store} id={id} conversation={conversation} />
}

function ThreadView({
  store,
  id,
  conversation,
}: {
  store: AgentStore
  id: string
  conversation: ThreadConversation
}) {
  const thread = store.thread(id)
  const { items, diff, isRunning, failure } = conversation
  const insets = useSafeAreaInsets()
  const list = useRef<LegendListRef>(null)
  const [composerHeight, setComposerHeight] = useState(0)
  const [composerFocused, setComposerFocused] = useState(false)
  // The list already insets for the home indicator, which the composer covers too.
  const underComposer = Math.max(
    0,
    composerHeight - (composerFocused ? 0 : insets.bottom)
  )

  const send = async (text: string) => {
    // A reader scrolled up to quote something still lands on what they sent.
    list.current?.scrollToEnd({ animated: true })
    try {
      await conversation.send(text)
    } catch (error) {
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
      {diff && diff.files.length > 0 ? (
        <ChangesCard
          files={diff.files}
          onPress={() => router.push(changesHref(id))}
        />
      ) : null}
    </View>
  )

  return (
    <>
      <Stack.Screen options={{ title: thread?.title ?? "Agent" }} />
      {thread ? (
        <ThreadToolbarMenu
          store={store}
          thread={thread}
          showDetails={() => router.push(detailsHref(id))}
        />
      ) : null}
      <KeyboardAvoidingView
        behavior="padding"
        style={{ flex: 1, backgroundColor: Theme.background }}
      >
        {/* Shrinks with the keyboard, so the composer pinned to its bottom rides above it. */}
        <View style={{ flex: 1 }}>
          {items === null ? (
            <ActivityIndicator style={{ marginTop: 160 }} />
          ) : (
            <LegendList
              ref={list}
              data={items}
              keyExtractor={(item) => item.id}
              getItemType={(item) => item.kind}
              estimatedItemSize={72}
              // Opens at the latest message and follows what streams in at the
              // end, unless the reader scrolled up.
              initialScrollAtEnd
              maintainScrollAtEnd
              maintainVisibleContentPosition
              contentInsetAdjustmentBehavior="automatic"
              keyboardDismissMode="interactive"
              contentContainerStyle={{
                paddingHorizontal: 16,
                paddingTop: 8,
                paddingBottom: 24 + underComposer,
              }}
              scrollIndicatorInsets={{ bottom: underComposer }}
              ItemSeparatorComponent={Gap}
              renderItem={({ item }) => <TranscriptItemView item={item} />}
              ListFooterComponent={footer}
            />
          )}
          <ThreadComposer
            placeholder={isRunning ? "Queue a follow-up" : "Add a follow-up"}
            onSend={send}
            onLayout={({ nativeEvent }) =>
              setComposerHeight(nativeEvent.layout.height)
            }
            onFocusChange={setComposerFocused}
          />
        </View>
      </KeyboardAvoidingView>
    </>
  )
}

function Gap() {
  return <View style={{ height: 18 }} />
}
