import * as Haptics from "expo-haptics"
import { Image } from "expo-image"
import { SymbolView, type SFSymbol } from "expo-symbols"
import { useEffect, useState } from "react"
import {
  ActivityIndicator,
  Animated,
  LayoutAnimation,
  Pressable,
  StyleSheet,
  Text,
  View,
} from "react-native"

import { fileName, type DiffFile } from "@/core/models"
import {
  activitySummary,
  activityVerb,
  type ActivityGroup,
  type TodoItem,
  type ToolActivity,
  type ToolKind,
  type TranscriptImage,
  type TranscriptItem,
} from "@/core/transcript"
import {
  Card,
  ChangeCounts,
  FileIcon,
  Separator,
  Symbol,
  usePulse,
} from "@/design/components"
import { MarkdownText } from "@/design/MarkdownText"
import { Theme } from "@/design/theme"
import { useAgentStore } from "@/state/appModel"

export function TranscriptItemView({ item }: { item: TranscriptItem }) {
  switch (item.kind) {
    case "user":
      return item.system ? (
        <SystemNote text={item.text} />
      ) : (
        <UserBubble
          text={item.text}
          images={item.images ?? []}
          queued={item.queued ?? false}
          failed={item.failed ?? false}
        />
      )
    case "assistant":
      return <MarkdownText source={item.text} />
    case "activity":
      return <ActivityRow group={item.group} />
    case "todos":
      return <TodoCard todos={item.todos} />
  }
}

/** A tap that folds or unfolds something: a tick under the finger, then the animated change. */
const snappy = () => {
  void Haptics.selectionAsync()
  LayoutAnimation.configureNext(
    LayoutAnimation.create(220, "easeInEaseOut", "opacity")
  )
}

/** A note from a system sender, such as an automation's prompt or a task's report. */
function SystemNote({ text }: { text: string }) {
  const [expanded, setExpanded] = useState(false)
  return (
    <Pressable
      onPress={() => {
        snappy()
        setExpanded(!expanded)
      }}
      style={{ flexDirection: "row", gap: 8 }}
    >
      <Symbol name="gearshape" size={13} color={Theme.textTertiary} />
      <Text
        style={{ flex: 1, fontSize: 14, color: Theme.textSecondary }}
        numberOfLines={expanded ? undefined : 3}
        selectable
      >
        {text}
      </Text>
    </Pressable>
  )
}

/**
 * What someone wrote; a follow-up still waiting for the run to end shows as
 * queued, and a message the server refused as not sent.
 */
function UserBubble({
  text,
  images,
  queued,
  failed,
}: {
  text: string
  images: TranscriptImage[]
  queued: boolean
  failed: boolean
}) {
  const [expanded, setExpanded] = useState(false)
  // A long message shows its first lines until tapped.
  const [overflows, setOverflows] = useState(false)
  return (
    <View
      style={{
        alignItems: "flex-end",
        gap: 4,
        paddingLeft: 40,
        opacity: queued ? 0.6 : 1,
      }}
    >
      {images.length ? (
        <View style={styles.userImages}>
          {images.map((image, index) => (
            <TranscriptImageView key={index} image={image} />
          ))}
        </View>
      ) : null}
      {text ? (
        <Pressable
          onPress={() => {
            if (!overflows) return
            snappy()
            setExpanded(!expanded)
          }}
          style={[
            styles.bubble,
            !expanded && {
              maxHeight: BUBBLE_COLLAPSED_HEIGHT,
              overflow: "hidden",
            },
          ]}
        >
          <View
            onLayout={({ nativeEvent }) =>
              setOverflows(
                nativeEvent.layout.height > BUBBLE_COLLAPSED_HEIGHT - 24
              )
            }
          >
            <MarkdownText source={text} trimEnd />
          </View>
        </Pressable>
      ) : null}
      {failed ? (
        <Text style={{ fontSize: 13, color: Theme.error }}>Not sent</Text>
      ) : queued ? (
        <Text style={{ fontSize: 13, color: Theme.textTertiary }}>Queued</Text>
      ) : null}
    </View>
  )
}

/** Eight lines of a person's message, and the bubble's padding. */
const BUBBLE_COLLAPSED_HEIGHT = 8 * 23 + 24

/**
 * An image in the transcript, fitted to its own shape. A stored one loads
 * through the session first.
 */
function TranscriptImageView({ image }: { image: TranscriptImage }) {
  const { service } = useAgentStore()
  // What the load of a stored image gave: its data URL, or null if it failed.
  const [loaded, setLoaded] = useState<{
    path: string
    uri: string | null
  } | null>(null)
  const [aspectRatio, setAspectRatio] = useState(1)
  const path = image.kind === "stored" ? image.path : null
  useEffect(() => {
    if (!path) return
    let current = true
    service.image(path).then(
      (uri) => {
        if (current) setLoaded({ path, uri })
      },
      () => {
        if (current) setLoaded({ path, uri: null })
      }
    )
    return () => {
      current = false
    }
  }, [service, path])
  const result = loaded?.path === path ? loaded : undefined
  const uri = image.kind === "inline" ? image.uri : result?.uri
  const failed = result?.uri === null
  return (
    <View style={[styles.image, { aspectRatio }]}>
      {uri ? (
        <Image
          source={{ uri }}
          contentFit="cover"
          style={StyleSheet.absoluteFill}
          onLoad={({ source }) =>
            source.width > 0 &&
            source.height > 0 &&
            setAspectRatio(
              Math.min(2, Math.max(0.5, source.width / source.height))
            )
          }
          accessibilityLabel="Image"
        />
      ) : failed ? (
        <Symbol name="photo" size={22} color={Theme.textTertiary} />
      ) : (
        <ActivityIndicator />
      )}
    </View>
  )
}

const TOOL_SYMBOLS: Record<ToolKind, SFSymbol> = {
  read: "doc.text",
  search: "magnifyingglass",
  edit: "pencil",
  command: "terminal",
  other: "wrench.and.screwdriver",
}

/** "Explored 6 files, 3 searches, 1 other tool", expandable to each call. */
function ActivityRow({ group }: { group: ActivityGroup }) {
  const [expanded, setExpanded] = useState(false)
  return (
    <View style={{ gap: 8 }}>
      <Pressable
        onPress={() => {
          snappy()
          setExpanded(!expanded)
        }}
        style={{ flexDirection: "row", alignItems: "center", gap: 6 }}
      >
        <Text style={[styles.activity, { color: Theme.textSecondary }]}>
          {activityVerb(group)}
        </Text>
        <Text
          style={[
            styles.activity,
            { color: Theme.textTertiary, flexShrink: 1 },
          ]}
          numberOfLines={1}
        >
          {activitySummary(group)}
        </Text>
        <View style={{ transform: [{ rotate: expanded ? "90deg" : "0deg" }] }}>
          <Symbol
            name="chevron.right"
            size={11}
            color={Theme.textTertiary}
            weight="semibold"
          />
        </View>
      </Pressable>
      {expanded ? (
        <View style={{ gap: 6, paddingLeft: 4 }}>
          {group.tools.map((tool, index) => (
            <ToolRow key={index} tool={tool} />
          ))}
        </View>
      ) : null}
    </View>
  )
}

/** Output lines a tool row shows until its output is opened in full. */
const OUTPUT_PREVIEW_LINES = 16

/** One tool call, expandable to what the tool answered once it has. */
function ToolRow({ tool }: { tool: ToolActivity }) {
  const [expanded, setExpanded] = useState(false)
  const [full, setFull] = useState(false)
  const output = tool.output
  const hasOutput = !!output && (!!output.text || output.images.length > 0)
  const lines = output?.text.split("\n") ?? []
  const truncated = !full && lines.length > OUTPUT_PREVIEW_LINES
  return (
    <View style={{ gap: 6 }}>
      <Pressable
        disabled={!hasOutput}
        onPress={() => {
          snappy()
          setExpanded(!expanded)
        }}
        style={{ flexDirection: "row", alignItems: "center", gap: 8 }}
      >
        <View style={{ width: 18, alignItems: "center" }}>
          <Symbol
            name={TOOL_SYMBOLS[tool.kind]}
            size={13}
            color={output?.failed ? Theme.error : Theme.textTertiary}
          />
        </View>
        <Text
          style={[
            styles.toolDetail,
            tool.detail ? { fontFamily: "Menlo" } : null,
          ]}
          numberOfLines={expanded ? undefined : 1}
          ellipsizeMode="middle"
        >
          {tool.detail ?? tool.name}
        </Text>
        {hasOutput ? (
          <View
            style={{ transform: [{ rotate: expanded ? "90deg" : "0deg" }] }}
          >
            <Symbol
              name="chevron.right"
              size={9}
              color={Theme.textTertiary}
              weight="semibold"
            />
          </View>
        ) : null}
      </Pressable>
      {expanded && output ? (
        <View style={styles.output}>
          {output.text ? (
            <Text style={styles.outputText} selectable>
              {truncated
                ? lines.slice(0, OUTPUT_PREVIEW_LINES).join("\n")
                : output.text}
            </Text>
          ) : null}
          {truncated ? (
            <Pressable onPress={() => setFull(true)} hitSlop={6}>
              <Text style={styles.outputMore}>
                {lines.length - OUTPUT_PREVIEW_LINES} more lines
              </Text>
            </Pressable>
          ) : null}
          {output.images.map((image, index) => (
            <TranscriptImageView key={index} image={image} />
          ))}
        </View>
      ) : null}
    </View>
  )
}

function TodoCard({ todos }: { todos: TodoItem[] }) {
  const done = todos.filter((todo) => todo.status === "completed").length
  return (
    <Card>
      <View
        style={{
          flexDirection: "row",
          gap: 6,
          paddingHorizontal: 18,
          paddingVertical: 16,
        }}
      >
        <Text style={{ fontSize: 17, color: Theme.textPrimary }}>To-dos</Text>
        <Text
          style={{
            fontSize: 17,
            color: Theme.textTertiary,
            fontVariant: ["tabular-nums"],
          }}
        >
          {done}/{todos.length}
        </Text>
      </View>
      <Separator />
      {todos.map((todo, index) => (
        <View key={index}>
          <View style={styles.todoRow}>
            <TodoMark status={todo.status} />
            <Text
              style={[
                styles.todoText,
                todo.status === "completed" && {
                  color: Theme.textTertiary,
                  textDecorationLine: "line-through",
                },
              ]}
            >
              {todo.content}
            </Text>
          </View>
          {index < todos.length - 1 ? (
            <View style={{ marginLeft: 56, marginRight: 18 }}>
              <Separator />
            </View>
          ) : null}
        </View>
      ))}
    </Card>
  )
}

function TodoMark({ status }: { status: TodoItem["status"] }) {
  switch (status) {
    case "completed":
      return (
        <SymbolView
          name="checkmark.circle.fill"
          type="palette"
          colors={[Theme.surface, Theme.muted]}
          size={22}
          style={{ width: 22, height: 22 }}
        />
      )
    case "in_progress":
      return (
        <View
          style={{
            width: 22,
            height: 22,
            alignItems: "center",
            justifyContent: "center",
          }}
        >
          <ActivityIndicator size="small" />
        </View>
      )
    case "pending":
      return <View style={styles.pendingMark} />
  }
}

export function WorkingIndicator() {
  const pulse = usePulse(900)
  return (
    <Animated.Text
      style={[
        styles.activity,
        {
          color: Theme.textPrimary,
          opacity: pulse.interpolate({
            inputRange: [0, 1],
            outputRange: [0.4, 1],
          }),
        },
      ]}
    >
      Working
    </Animated.Text>
  )
}

/** "Changes 2" with each file and its counts; opens the full diff. */
export function ChangesCard({
  files,
  onPress,
}: {
  files: DiffFile[]
  onPress: () => void
}) {
  return (
    <Pressable
      onPress={onPress}
      style={({ pressed }) => ({ opacity: pressed ? 0.7 : 1 })}
    >
      <Card>
        <View
          style={{
            flexDirection: "row",
            alignItems: "center",
            gap: 6,
            paddingHorizontal: 18,
            paddingVertical: 16,
          }}
        >
          <Text style={{ fontSize: 17, color: Theme.textPrimary }}>
            Changes
          </Text>
          <Text style={{ fontSize: 17, color: Theme.textTertiary, flex: 1 }}>
            {files.length}
          </Text>
          <Symbol
            name="chevron.right"
            size={13}
            color={Theme.textTertiary}
            weight="semibold"
          />
        </View>
        {files.slice(0, 8).map((file) => (
          <View key={file.path}>
            <Separator />
            <View
              style={{
                flexDirection: "row",
                alignItems: "center",
                gap: 12,
                paddingHorizontal: 18,
                paddingVertical: 14,
              }}
            >
              <FileIcon path={file.path} />
              <Text
                style={{ fontSize: 16, color: Theme.textPrimary, flex: 1 }}
                numberOfLines={1}
              >
                {fileName(file.path)}
              </Text>
              <ChangeCounts
                additions={file.additions}
                deletions={file.deletions}
                size={16}
              />
            </View>
          </View>
        ))}
        {files.length > 8 ? (
          <>
            <Separator />
            <Text
              style={{
                fontSize: 15,
                color: Theme.textTertiary,
                paddingHorizontal: 18,
                paddingVertical: 12,
              }}
            >
              {files.length - 8} more files
            </Text>
          </>
        ) : null}
      </Card>
    </Pressable>
  )
}

const styles = StyleSheet.create({
  bubble: {
    backgroundColor: Theme.surfaceRaised,
    borderRadius: 22,
    paddingHorizontal: 16,
    paddingVertical: 12,
  },
  userImages: { alignItems: "flex-end", gap: 6 },
  image: {
    width: 220,
    maxWidth: "100%",
    borderRadius: 16,
    borderCurve: "continuous",
    overflow: "hidden",
    backgroundColor: Theme.surface,
    alignItems: "center",
    justifyContent: "center",
  },
  output: {
    marginLeft: 26,
    gap: 8,
    padding: 10,
    borderRadius: 10,
    borderCurve: "continuous",
    backgroundColor: Theme.surface,
  },
  outputText: {
    fontFamily: "Menlo",
    fontSize: 12,
    lineHeight: 17,
    color: Theme.textSecondary,
  },
  outputMore: { fontSize: 13, color: Theme.link },
  activity: { fontSize: 17 },
  toolDetail: { fontSize: 14, color: Theme.textTertiary, flexShrink: 1 },
  todoRow: {
    flexDirection: "row",
    alignItems: "flex-start",
    gap: 14,
    paddingVertical: 13,
    paddingHorizontal: 18,
  },
  todoText: { flex: 1, fontSize: 16, lineHeight: 22, color: Theme.textPrimary },
  pendingMark: {
    width: 21,
    height: 21,
    borderRadius: 10.5,
    borderWidth: 1.5,
    borderColor: Theme.muted,
  },
})
