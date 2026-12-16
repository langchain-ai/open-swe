import {
  Button,
  Host,
  Menu,
  Picker,
  Text as SwiftText,
} from "@expo/ui/swift-ui"
import {
  buttonStyle,
  contentShape,
  controlSize,
  disabled,
  frame,
  labelStyle,
  pickerStyle,
  shapes,
  tag,
  tint,
} from "@expo/ui/swift-ui/modifiers"
import * as Clipboard from "expo-clipboard"
import * as Haptics from "expo-haptics"
import { Stack, useLocalSearchParams } from "expo-router"
import type { SFSymbol } from "expo-symbols"
import { useEffect, useMemo, useState, type ReactNode } from "react"
import {
  GestureDetector,
  ScrollView as GestureScrollView,
  usePanGesture,
} from "react-native-gesture-handler"
import {
  ActivityIndicator,
  Alert,
  LayoutAnimation,
  Linking,
  Pressable,
  ScrollView,
  Share,
  StyleSheet,
  Text,
  View,
  type ColorValue,
} from "react-native"

import { APIError } from "@/core/apiClient"
import {
  diffLines,
  gapRows,
  headLines,
  withTrailingGap,
  type DiffLine,
} from "@/core/diffLines"
import {
  diffTotals,
  fileDirectory,
  fileName,
  type BranchDiff,
  type DiffFile,
  type PullRequestHealth,
  type PullRequestState,
} from "@/core/models"
import {
  pullRequestRef,
  stepGroups,
  type PullRequestRef,
  type ReviewDetail,
  type ReviewEvent,
  type StepGroup,
} from "@/core/review"
import { Card, ChangeCounts, FileIcon, Symbol } from "@/design/components"
import { MarkdownText } from "@/design/MarkdownText"
import { PullRequestDiscussion } from "@/features/PullRequestDiscussion"
import { pullRequestBadge, Theme, useSchemeColors } from "@/design/theme"
import { showThread } from "@/navigation/routes"
import { useAgentStore } from "@/state/appModel"

type Tab = "Overview" | "Discussion"
const TABS: Tab[] = ["Overview", "Discussion"]

/** How the files read: the walkthrough's steps, as the dashboard opens a review, or every file in turn. */
type Order = "steps" | "files"

/** A thread's pull request, or its branch changes when it has none. */
export default function ChangesScreen() {
  const { id } = useLocalSearchParams<{ id: string }>()
  const store = useAgentStore()
  const thread = store.thread(id)
  const pr = thread?.pr
  const [diff, setDiff] = useState<BranchDiff | null>(null)
  const [failed, setFailed] = useState<string | null>(null)
  const [health, setHealth] = useState<PullRequestHealth | null>(null)
  const [healthLoaded, setHealthLoaded] = useState(false)
  const [tab, setTab] = useState<Tab>("Overview")
  const [expanded, setExpanded] = useState<Set<string>>(new Set())
  const [order, setOrder] = useState<Order>("steps")
  const ref = pr ? pullRequestRef(pr.url) : null
  const review = useReview(ref)

  const prURL = pr?.url
  useEffect(() => {
    let cancelled = false
    const branchDiff = store.service.branchDiff(id)
    const tracked = store.thread(id)?.pr
    ;(async () => {
      if (tracked) {
        const value = await store.service
          .pullRequestHealth(id, tracked)
          .catch(() => null)
        if (!cancelled) setHealth(value)
      }
      if (!cancelled) setHealthLoaded(true)
      try {
        const value = await branchDiff
        if (cancelled) return
        setDiff(value)
        if (value.files.length === 1)
          setExpanded(new Set([value.files[0].path]))
      } catch (error) {
        if (!cancelled) setFailed(APIError.describe(error))
      }
    })()
    return () => {
      cancelled = true
    }
  }, [store, id, prURL])

  const showTab = (next: Tab) => {
    if (next === tab) return
    LayoutAnimation.configureNext(LayoutAnimation.Presets.easeInEaseOut)
    setTab(next)
  }
  // A sideways swipe moves between the tabs; vertical scrolling and the diff's
  // own sideways scrolling win over it.
  const swipe = usePanGesture({
    enabled: !!ref,
    activeOffsetX: [-24, 24],
    failOffsetY: [-14, 14],
    runOnJS: true,
    onDeactivate: (event) => {
      if (event.canceled) return
      const index = TABS.indexOf(tab)
      if (event.translationX < -60 || event.velocityX < -600)
        showTab(TABS[Math.min(TABS.length - 1, index + 1)])
      else if (event.translationX > 60 || event.velocityX > 600)
        showTab(TABS[Math.max(0, index - 1)])
    },
  })

  const toggle = (path: string) => {
    void Haptics.selectionAsync()
    LayoutAnimation.configureNext(LayoutAnimation.Presets.easeInEaseOut)
    setExpanded((current) => {
      const next = new Set(current)
      if (next.has(path)) next.delete(path)
      else next.add(path)
      return next
    })
  }

  const groups = useMemo(
    () =>
      diff && review?.steps.length
        ? stepGroups(review.steps, diff.files, diffLines)
        : [],
    [diff, review]
  )
  const byPath = useMemo(
    () => new Map((diff?.files ?? []).map((file) => [file.path, file])),
    [diff]
  )
  const showSteps = order === "steps" && groups.length > 0
  const entryKeys = showSteps
    ? groups.flatMap((group) =>
        group.files.map((file) => stepEntryKey(group.index, file.path))
      )
    : (diff?.files.map((file) => file.path) ?? [])

  const totals = diff ? diffTotals(diff) : null
  const head = pr?.headRef || diff?.headRef || thread?.branch
  return (
    <>
      <Stack.Screen options={{ title: "" }} />
      {pr ? (
        <Stack.Toolbar placement="right">
          <Stack.Toolbar.Button
            icon="link"
            accessibilityLabel="Open on GitHub"
            onPress={() => Linking.openURL(pr.url)}
          />
          <Stack.Toolbar.Menu icon="ellipsis" accessibilityLabel="More">
            <Stack.Toolbar.MenuAction
              icon="safari"
              onPress={() => Linking.openURL(pr.url)}
            >
              Open on GitHub
            </Stack.Toolbar.MenuAction>
            <Stack.Toolbar.MenuAction
              icon="doc.on.doc"
              onPress={() => Clipboard.setStringAsync(pr.url)}
            >
              Copy URL
            </Stack.Toolbar.MenuAction>
            <Stack.Toolbar.MenuAction
              icon="arrow.triangle.branch"
              onPress={() => Clipboard.setStringAsync(pr.headRef)}
            >
              Copy Branch Name
            </Stack.Toolbar.MenuAction>
            <Stack.Toolbar.MenuAction
              icon="square.and.arrow.up"
              onPress={() => Share.share({ url: pr.url })}
            >
              Share
            </Stack.Toolbar.MenuAction>
          </Stack.Toolbar.Menu>
        </Stack.Toolbar>
      ) : null}
      <GestureDetector gesture={swipe}>
        <ScrollView
          contentInsetAdjustmentBehavior="automatic"
          keyboardDismissMode="interactive"
          style={{ backgroundColor: Theme.background }}
          contentContainerStyle={{ paddingTop: 8, paddingBottom: 40 }}
        >
          <View style={{ paddingHorizontal: 20, gap: 14 }}>
            <View
              style={{ flexDirection: "row", alignItems: "center", gap: 10 }}
            >
              {pr ? <StateBadge state={pr.state} /> : null}
              {diff && totals ? (
                <View
                  style={{ flexDirection: "row", alignItems: "center", gap: 6 }}
                >
                  <ChangeCounts
                    additions={totals.additions}
                    deletions={totals.deletions}
                    size={17}
                  />
                  <Text style={{ fontSize: 17, color: Theme.textTertiary }}>
                    ·
                  </Text>
                  <Text style={{ fontSize: 17, color: Theme.textSecondary }}>
                    {diff.files.length}{" "}
                    {diff.files.length === 1 ? "File" : "Files"}
                  </Text>
                </View>
              ) : null}
            </View>
            <Text style={styles.prTitle}>
              {pr?.title ?? thread?.title ?? "Changes"}
              {pr ? (
                <Text style={{ color: Theme.textTertiary }}> #{pr.number}</Text>
              ) : null}
            </Text>
            {head ? (
              <View
                style={{ flexDirection: "row", alignItems: "center", gap: 10 }}
              >
                <Text
                  style={[styles.branch, { flexShrink: 1 }]}
                  numberOfLines={1}
                  ellipsizeMode="middle"
                >
                  {head}
                </Text>
                <Symbol
                  name="arrow.right"
                  size={13}
                  color={Theme.textSecondary}
                />
                <Text style={styles.branch} numberOfLines={1}>
                  {pr?.baseRef || diff?.baseRef || "main"}
                </Text>
              </View>
            ) : null}
          </View>
          {ref && pr?.state === "open" ? (
            <PullRequestActions
              pr={ref}
              onReviewed={() => showTab("Discussion")}
            />
          ) : null}
          {ref ? (
            <View style={styles.tabs}>
              <Host matchContents={{ vertical: true }} style={{ flex: 1 }}>
                <Picker
                  selection={tab}
                  onSelectionChange={(next: Tab) => showTab(next)}
                  modifiers={[pickerStyle("segmented"), controlSize("large")]}
                >
                  {TABS.map((option) => (
                    <SwiftText key={option} modifiers={[tag(option)]}>
                      {option}
                    </SwiftText>
                  ))}
                </Picker>
              </Host>
            </View>
          ) : null}
          <View style={{ paddingTop: 18 }}>
            {tab === "Overview" ? (
              <>
                {pr ? (
                  <View style={{ paddingHorizontal: 16, paddingBottom: 30 }}>
                    <ChecksCard
                      health={health}
                      loaded={healthLoaded}
                      baseRef={pr.baseRef}
                    />
                    {review?.body?.trim() ? (
                      <Description body={review.body} />
                    ) : null}
                  </View>
                ) : null}
                {failed ? (
                  <Text style={styles.note}>{failed}</Text>
                ) : diff ? (
                  diff.files.length === 0 ? (
                    <Text style={styles.note}>
                      No changes on this branch yet.
                    </Text>
                  ) : (
                    <>
                      {review?.walkthroughRunning && groups.length === 0 ? (
                        <Text style={[styles.note, { paddingBottom: 14 }]}>
                          Robin is ordering the changes into narrated steps.
                        </Text>
                      ) : null}
                      <View style={styles.filesHeader}>
                        {groups.length > 0 ? (
                          <View style={styles.orderTabs}>
                            {(["steps", "files"] as const).map((option) => (
                              <Pressable
                                key={option}
                                onPress={() => setOrder(option)}
                                style={[
                                  styles.orderTab,
                                  order === option && {
                                    backgroundColor: Theme.surfaceRaised,
                                  },
                                ]}
                              >
                                <Text
                                  style={{
                                    fontSize: 15,
                                    color:
                                      order === option
                                        ? Theme.textPrimary
                                        : Theme.textSecondary,
                                  }}
                                >
                                  {option === "steps"
                                    ? `${groups.length} ${groups.length === 1 ? "Step" : "Steps"}`
                                    : `${diff.files.length} ${diff.files.length === 1 ? "File" : "Files"}`}
                                </Text>
                              </Pressable>
                            ))}
                          </View>
                        ) : (
                          <Text
                            style={{ fontSize: 17, color: Theme.textSecondary }}
                          >
                            {diff.files.length}{" "}
                            {diff.files.length === 1 ? "File" : "Files"}
                          </Text>
                        )}
                        <Pressable
                          onPress={() => {
                            LayoutAnimation.configureNext(
                              LayoutAnimation.Presets.easeInEaseOut
                            )
                            setExpanded(
                              entryKeys.every((key) => expanded.has(key))
                                ? new Set()
                                : new Set(entryKeys)
                            )
                          }}
                        >
                          <Text
                            style={{ fontSize: 17, color: Theme.textSecondary }}
                          >
                            {entryKeys.every((key) => expanded.has(key))
                              ? "Collapse All"
                              : "Expand All"}
                          </Text>
                        </Pressable>
                      </View>
                      {showSteps
                        ? groups.map((group) => (
                            <View key={group.index}>
                              <StepIntro group={group} />
                              {group.files.map((entry) => {
                                const file = byPath.get(entry.path)
                                if (!file) return null
                                const key = stepEntryKey(
                                  group.index,
                                  entry.path
                                )
                                return (
                                  <FileDiffSection
                                    key={key}
                                    file={file}
                                    lines={entry.lines ?? undefined}
                                    additions={entry.additions}
                                    deletions={entry.deletions}
                                    expanded={expanded.has(key)}
                                    onToggle={() => toggle(key)}
                                    pullRequestURL={pr?.url}
                                  />
                                )
                              })}
                            </View>
                          ))
                        : diff.files.map((file) => (
                            <FileDiffSection
                              key={file.path}
                              file={file}
                              expanded={expanded.has(file.path)}
                              onToggle={() => toggle(file.path)}
                              pullRequestURL={pr?.url}
                            />
                          ))}
                      {diff.truncated ? (
                        <Text
                          style={[styles.note, { padding: 20, fontSize: 13 }]}
                        >
                          Some files are not shown.
                        </Text>
                      ) : null}
                    </>
                  )
                ) : (
                  <ActivityIndicator style={{ marginTop: 30 }} />
                )}
              </>
            ) : ref ? (
              <View style={{ paddingHorizontal: 16 }}>
                <PullRequestDiscussion pr={ref} review={review} />
              </View>
            ) : null}
          </View>
        </ScrollView>
      </GestureDetector>
    </>
  )
}

function StateBadge({ state }: { state: PullRequestState }) {
  const { color, background } = pullRequestBadge(state)
  return (
    <View style={[styles.badge, { backgroundColor: background }]}>
      <Text style={{ fontSize: 16, fontWeight: "500", color }}>
        {state.charAt(0).toUpperCase() + state.slice(1)}
      </Text>
    </View>
  )
}

function ChecksCard({
  health,
  loaded,
  baseRef,
}: {
  health: PullRequestHealth | null
  loaded: boolean
  baseRef: string
}) {
  const [title, detail, symbol, color] = checksSummary(health, loaded, baseRef)
  return (
    <Card
      style={{
        flexDirection: "row",
        alignItems: "flex-start",
        gap: 14,
        paddingHorizontal: 18,
        paddingVertical: 16,
      }}
    >
      {symbol ? (
        <View style={{ paddingTop: 2 }}>
          <Symbol name={symbol} size={20} color={color} />
        </View>
      ) : null}
      <View style={{ flex: 1, gap: 4 }}>
        <Text style={{ fontSize: 18, color: Theme.textPrimary }}>{title}</Text>
        <Text style={{ fontSize: 16, color: Theme.textSecondary }}>
          {detail}
        </Text>
      </View>
    </Card>
  )
}

function checksSummary(
  health: PullRequestHealth | null,
  loaded: boolean,
  baseRef: string
): [string, string, SFSymbol | null, ColorValue] {
  if (!loaded)
    return [
      "Loading",
      "Fetching checks, reviews, and deployments",
      null,
      Theme.textSecondary,
    ]
  if (!health || !health.checksAvailable) {
    return [
      "Checks unavailable",
      "GitHub did not report checks for this pull request.",
      "questionmark.circle",
      Theme.textSecondary,
    ]
  }
  if (health.mergeConflictState === "conflicting") {
    return [
      "Merge conflicts",
      `This branch conflicts with ${baseRef || "the base branch"}.`,
      "exclamationmark.triangle.fill",
      Theme.attention,
    ]
  }
  if (health.failingChecks.length > 0) {
    const count = health.failingChecks.length
    return [
      `${count} failing ${count === 1 ? "check" : "checks"}`,
      health.failingChecks
        .slice(0, 3)
        .map((check) => check.name)
        .join(", "),
      "xmark.circle.fill",
      Theme.error,
    ]
  }
  const pending = health.pendingCheckCount ?? 0
  if (pending > 0)
    return [
      "Checks running",
      `${pending} ${pending === 1 ? "check is" : "checks are"} still in progress.`,
      "clock",
      Theme.attention,
    ]
  const comments = health.unresolvedReviewThreadCount ?? 0
  return [
    "All checks passed",
    comments > 0
      ? `${comments} unresolved review ${comments === 1 ? "thread" : "threads"}`
      : "No unresolved review threads",
    "checkmark.circle.fill",
    Theme.success,
  ]
}

/** The key of a file's entry under a step; a file can appear in several steps. */
const stepEntryKey = (step: number, path: string) => `${step}:${path}`

/** The pull request's review on the dashboard, for its walkthrough and findings. */
function useReview(ref: PullRequestRef | null): ReviewDetail | null {
  const store = useAgentStore()
  const [review, setReview] = useState<ReviewDetail | null>(null)
  const key = ref ? `${ref.owner}/${ref.repo}#${ref.number}` : null
  useEffect(() => {
    if (!ref) return
    let cancelled = false
    let timer: ReturnType<typeof setTimeout> | undefined
    const load = () =>
      store.service.review(ref).then(
        (value) => {
          if (cancelled) return
          setReview(value)
          // The walkthrough arrives on its own while Robin writes it.
          if (value.walkthroughRunning) timer = setTimeout(load, 15_000)
        },
        (error: unknown) => console.debug("Review unavailable", error)
      )
    load()
    return () => {
      cancelled = true
      clearTimeout(timer)
    }
    // The ref is rebuilt each render; its key is what changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [store, key])
  return ref ? review : null
}

/** A step's bar and what it is about, above its files, as on the dashboard. */
function StepIntro({ group }: { group: StepGroup }) {
  const additions = group.files.reduce((sum, file) => sum + file.additions, 0)
  const deletions = group.files.reduce((sum, file) => sum + file.deletions, 0)
  return (
    <View style={styles.step}>
      <View style={{ flexDirection: "row", alignItems: "center", gap: 8 }}>
        <View style={styles.stepBadge}>
          <Text style={styles.stepBadgeText}>{group.index}</Text>
        </View>
        <Text
          style={{ fontSize: 14, fontWeight: "500", color: Theme.brandText }}
        >
          Step {group.index} of {group.count}
        </Text>
        <Text style={{ fontSize: 14, color: Theme.textTertiary }}>·</Text>
        <Text style={{ fontSize: 14, color: Theme.textSecondary }}>
          {group.files.length} {group.files.length === 1 ? "file" : "files"}
        </Text>
        <ChangeCounts additions={additions} deletions={deletions} size={14} />
      </View>
      <Text style={styles.stepTitle}>{group.title}</Text>
      {group.summary ? <MarkdownText source={group.summary} /> : null}
    </View>
  )
}

/**
 * One file's header and, expanded, its diff. Under a walkthrough step, `lines`
 * and the counts are the step's part of the file.
 */
function FileDiffSection({
  file,
  lines,
  additions = file.additions,
  deletions = file.deletions,
  expanded,
  onToggle,
  pullRequestURL,
}: {
  file: DiffFile
  lines?: DiffLine[]
  additions?: number
  deletions?: number
  expanded: boolean
  onToggle: () => void
  pullRequestURL?: string
}) {
  return (
    <View>
      <View style={styles.hairline} />
      <View style={styles.fileHeader}>
        <Pressable onPress={onToggle} style={styles.fileToggle}>
          <View
            style={{
              width: 16,
              transform: [{ rotate: expanded ? "90deg" : "0deg" }],
            }}
          >
            <Symbol name="chevron.right" size={14} weight="semibold" />
          </View>
          <FileIcon path={file.path} />
          <View
            style={{
              flex: 1,
              flexDirection: "row",
              alignItems: "baseline",
              gap: 8,
            }}
          >
            <Text
              style={{ fontSize: 17, color: Theme.textPrimary }}
              numberOfLines={1}
            >
              {fileName(file.path)}
            </Text>
            <Text
              style={{ fontSize: 17, color: Theme.textTertiary, flexShrink: 1 }}
              numberOfLines={1}
              ellipsizeMode="head"
            >
              {fileDirectory(file.path)}
            </Text>
          </View>
          <ChangeCounts additions={additions} deletions={deletions} size={16} />
        </Pressable>
        {/* A sibling of the toggle, so opening the menu leaves the file as it is. */}
        <FileMenu path={file.path} pullRequestURL={pullRequestURL} />
      </View>
      {expanded ? (
        <>
          <View style={styles.hairline} />
          <DiffBody file={file} lines={lines} />
        </>
      ) : null}
    </View>
  )
}

/** The row's `•••` menu: copy the path, or open the file on GitHub. */
function FileMenu({
  path,
  pullRequestURL,
}: {
  path: string
  pullRequestURL?: string
}) {
  return (
    <Host matchContents>
      <Menu
        label="More"
        systemImage="ellipsis"
        modifiers={[
          labelStyle("iconOnly"),
          tint({ type: "hierarchical", style: "secondary" }),
          // The whole 44pt square opens the menu, not just the glyph.
          frame({ width: 44, height: 44 }),
          contentShape(shapes.rectangle()),
        ]}
      >
        <Button
          label="Copy Path"
          systemImage="doc.on.doc"
          onPress={() => Clipboard.setStringAsync(path)}
        />
        {pullRequestURL ? (
          <Button
            label="View on GitHub"
            systemImage="safari"
            onPress={() => Linking.openURL(`${pullRequestURL}/files`)}
          />
        ) : null}
      </Menu>
    </Host>
  )
}

/** Unmodified lines a tap on a gap reveals; a shorter gap opens whole. */
const REVEAL_STEP = 20

/**
 * The diff rows of one file, or of a step's part of it, scrolling sideways as
 * one block. Gaps of unmodified lines open and close when the diff sent the
 * file's head contents.
 */
function DiffBody({
  file,
  lines: part,
}: {
  file: DiffFile
  lines?: DiffLine[]
}) {
  const head = useMemo(() => headLines(file), [file])
  // After a step's part of a file come other steps' changes, so only the
  // whole file gets a gap for the lines after its last change.
  const lines = useMemo(
    () => (part ? part : withTrailingGap(diffLines(file), head)),
    [part, file, head]
  )
  // How many of each gap's lines are showing, by the gap's index in `lines`.
  const [revealed, setRevealed] = useState<ReadonlyMap<number, number>>(
    new Map()
  )
  if (file.unrenderable || lines.length === 0) {
    return (
      <Text style={[styles.note, { padding: 16 }]}>
        {file.unrenderable ? "This file can't be shown." : "No line changes."}
      </Text>
    )
  }
  const reveal = (index: number, count: number) => {
    LayoutAnimation.configureNext(LayoutAnimation.Presets.easeInEaseOut)
    setRevealed((current) => new Map(current).set(index, count))
  }

  const rows: { key: string; node: ReactNode }[] = []
  lines.forEach((line, index) => {
    if (line.kind !== "gap" || line.start === undefined || !head) {
      rows.push({ key: `${index}`, node: <DiffLineRow line={line} /> })
      return
    }
    const start = line.start
    const shown = revealed.get(index) ?? 0
    const hidden = line.count - shown
    // Lines above the first change open upward from it; the rest open down.
    const upward = index === 0
    const opened = upward
      ? gapRows(lines, index, head, start + hidden, start + line.count - 1)
      : gapRows(lines, index, head, start, start + shown - 1)
    const gap = (
      <GapRow
        hidden={hidden}
        shown={shown}
        onReveal={() =>
          reveal(
            index,
            hidden <= REVEAL_STEP * 2 ? line.count : shown + REVEAL_STEP
          )
        }
        onRevealAll={() => reveal(index, line.count)}
        onHide={() => reveal(index, 0)}
      />
    )
    const openedRows = opened.map((row, offset) => ({
      key: `${index}:${offset}`,
      node: <DiffLineRow line={row} />,
    }))
    if (upward) rows.push({ key: `${index}`, node: gap }, ...openedRows)
    else rows.push(...openedRows, { key: `${index}`, node: gap })
  })

  return (
    <GestureScrollView
      horizontal
      showsHorizontalScrollIndicator={false}
      style={{ backgroundColor: Theme.background }}
      contentContainerStyle={{ minWidth: "100%", paddingVertical: 4 }}
    >
      <View style={{ minWidth: "100%" }}>
        {rows.map((row) => (
          <View key={row.key}>{row.node}</View>
        ))}
      </View>
    </GestureScrollView>
  )
}

/** A run of unmodified lines: tap to show more of them, or hide the ones showing. */
function GapRow({
  hidden,
  shown,
  onReveal,
  onRevealAll,
  onHide,
}: {
  hidden: number
  shown: number
  onReveal: () => void
  onRevealAll: () => void
  onHide: () => void
}) {
  return (
    <View style={[styles.gap, { flexDirection: "row", alignItems: "center" }]}>
      {hidden > 0 ? (
        <Pressable
          onPress={onReveal}
          onLongPress={onRevealAll}
          style={styles.gapAction}
          accessibilityRole="button"
          accessibilityHint="Long press to show all of them"
        >
          <Symbol
            name="arrow.up.and.down"
            size={12}
            color={Theme.textSecondary}
          />
          <Text style={[styles.mono, { color: Theme.textSecondary }]}>
            {hidden > REVEAL_STEP * 2
              ? `Show ${REVEAL_STEP} of ${hidden} unmodified lines`
              : `${hidden} unmodified ${hidden === 1 ? "line" : "lines"}`}
          </Text>
        </Pressable>
      ) : null}
      {shown > 0 ? (
        <Pressable
          onPress={onHide}
          style={styles.gapAction}
          accessibilityRole="button"
        >
          <Symbol
            name="arrow.down.and.line.horizontal.and.arrow.up"
            size={12}
            color={Theme.textSecondary}
          />
          <Text style={[styles.mono, { color: Theme.textSecondary }]}>
            Hide {shown} {shown === 1 ? "line" : "lines"}
          </Text>
        </Pressable>
      ) : null}
    </View>
  )
}

/** The pull request's description, folded under a fade until opened. */
function Description({ body }: { body: string }) {
  const colors = useSchemeColors()
  const [open, setOpen] = useState(false)
  const [tall, setTall] = useState(false)
  const folded = tall && !open
  return (
    <View style={{ marginTop: 20, paddingHorizontal: 4 }}>
      <View
        style={[
          { overflow: "hidden" },
          folded && { maxHeight: DESCRIPTION_FOLD },
        ]}
      >
        <View
          onLayout={(event) =>
            setTall(event.nativeEvent.layout.height > DESCRIPTION_FOLD)
          }
        >
          <MarkdownText source={body} />
        </View>
        {folded ? (
          <View
            pointerEvents="none"
            style={[
              styles.fade,
              {
                backgroundImage: `linear-gradient(to bottom, ${colors.background}00, ${colors.background})`,
              },
            ]}
          />
        ) : null}
      </View>
      {tall ? (
        <Pressable
          onPress={() => {
            LayoutAnimation.configureNext(LayoutAnimation.Presets.easeInEaseOut)
            setOpen((value) => !value)
          }}
          hitSlop={10}
          style={{ paddingTop: 8 }}
        >
          <Text style={{ fontSize: 16, color: Theme.link }}>
            {open ? "Show less" : "Show more"}
          </Text>
        </Pressable>
      ) : null}
    </View>
  )
}

const DESCRIPTION_FOLD = 220

const REVIEW_PROMPTS: Record<
  ReviewEvent,
  { title: string; message: string; action: string; needsBody: boolean }
> = {
  APPROVE: {
    title: "Approve",
    message: "Add a comment to your approval, if you like.",
    action: "Approve",
    needsBody: false,
  },
  REQUEST_CHANGES: {
    title: "Request Changes",
    message: "Say what needs to change.",
    action: "Request Changes",
    needsBody: true,
  },
  COMMENT: {
    title: "Comment",
    message: "Leave a review comment on the pull request.",
    action: "Comment",
    needsBody: true,
  },
}

/** Fix up and Review, as on the dashboard's pull request page. */
function PullRequestActions({
  pr,
  onReviewed,
}: {
  pr: PullRequestRef
  onReviewed: () => void
}) {
  const store = useAgentStore()
  const [busy, setBusy] = useState<"fix-up" | "review" | null>(null)

  const fixUp = async () => {
    setBusy("fix-up")
    try {
      const { threadID, alreadyRunning } = await store.service.fixUp(pr)
      void store.refresh()
      Alert.alert(
        alreadyRunning ? "Already fixing up" : "Fix up queued",
        alreadyRunning
          ? "Robin is already working on this pull request."
          : "Robin will look the pull request over and fix what is clearly broken.",
        threadID
          ? [
              { text: "OK", style: "cancel" },
              {
                text: "Open",
                onPress: () => showThread(threadID),
              },
            ]
          : undefined
      )
    } catch (error) {
      Alert.alert("Couldn't queue a fix up", APIError.describe(error))
    } finally {
      setBusy(null)
    }
  }

  const submit = async (event: ReviewEvent, body: string) => {
    setBusy("review")
    try {
      await store.service.submitReview(pr, event, body.trim())
      onReviewed()
    } catch (error) {
      Alert.alert("Couldn't submit the review", APIError.describe(error))
    } finally {
      setBusy(null)
    }
  }

  const review = (event: ReviewEvent) => {
    const prompt = REVIEW_PROMPTS[event]
    Alert.prompt(
      prompt.title,
      prompt.message,
      [
        { text: "Cancel", style: "cancel" },
        {
          text: prompt.action,
          onPress: (body?: string) => {
            if (prompt.needsBody && !body?.trim()) {
              Alert.alert(prompt.title, "Write something first.")
              return
            }
            void submit(event, body ?? "")
          },
        },
      ],
      "plain-text"
    )
  }

  return (
    <View style={styles.actions}>
      <Host matchContents>
        <Button
          label={busy === "fix-up" ? "Fixing up…" : "Fix up"}
          systemImage="wand.and.stars"
          onPress={fixUp}
          modifiers={[
            buttonStyle("glass"),
            controlSize("large"),
            disabled(busy !== null),
          ]}
        />
      </Host>
      <Host matchContents>
        <Menu
          label={busy === "review" ? "Submitting…" : "Review"}
          systemImage="checkmark.bubble"
          modifiers={[
            buttonStyle("glassProminent"),
            controlSize("large"),
            disabled(busy !== null),
          ]}
        >
          <Button
            label="Approve"
            systemImage="checkmark.circle"
            onPress={() => review("APPROVE")}
          />
          <Button
            label="Request Changes"
            systemImage="exclamationmark.bubble"
            onPress={() => review("REQUEST_CHANGES")}
          />
          <Button
            label="Comment"
            systemImage="text.bubble"
            onPress={() => review("COMMENT")}
          />
        </Menu>
      </Host>
    </View>
  )
}

function DiffLineRow({ line }: { line: DiffLine }) {
  if (line.kind === "gap") {
    return (
      <View style={styles.gap}>
        <Text style={[styles.mono, { color: Theme.textSecondary }]}>
          {line.count === 0
            ? "⋯"
            : `${line.count} unmodified ${line.count === 1 ? "line" : "lines"}`}
        </Text>
      </View>
    )
  }
  const [number, color, background] =
    line.kind === "added"
      ? [line.new, Theme.success, Theme.successBackground]
      : line.kind === "removed"
        ? [line.old, Theme.error, Theme.errorBackground]
        : [line.new, null, "transparent"]
  return (
    <View style={[styles.line, { backgroundColor: background as ColorValue }]}>
      <View
        style={{
          width: 3,
          alignSelf: "stretch",
          backgroundColor: color ?? "transparent",
        }}
      />
      <Text
        style={[
          styles.mono,
          styles.lineNumber,
          { color: color ?? Theme.textTertiary },
        ]}
      >
        {number}
      </Text>
      <Text
        style={[styles.mono, { color: Theme.textPrimary, paddingRight: 20 }]}
      >
        {line.text || " "}
      </Text>
    </View>
  )
}

const styles = StyleSheet.create({
  prTitle: { fontSize: 26, fontWeight: "600", color: Theme.textPrimary },
  branch: { fontSize: 15, color: Theme.textSecondary },
  tabs: { flexDirection: "row", marginHorizontal: 16, marginTop: 22 },
  fade: { position: "absolute", left: 0, right: 0, bottom: 0, height: 72 },
  actions: {
    flexDirection: "row",
    gap: 10,
    paddingHorizontal: 16,
    marginTop: 20,
  },
  gapAction: {
    flexDirection: "row",
    alignItems: "center",
    gap: 6,
    minHeight: 32,
    paddingRight: 20,
  },
  badge: {
    paddingHorizontal: 14,
    height: 34,
    borderRadius: 17,
    justifyContent: "center",
  },
  note: { fontSize: 17, color: Theme.textSecondary, paddingHorizontal: 20 },
  filesHeader: {
    flexDirection: "row",
    justifyContent: "space-between",
    paddingHorizontal: 20,
    paddingBottom: 14,
  },
  hairline: {
    height: StyleSheet.hairlineWidth,
    backgroundColor: Theme.separator,
  },
  fileHeader: {
    flexDirection: "row",
    alignItems: "center",
    gap: 12,
    height: 60,
    paddingLeft: 20,
    paddingRight: 4,
    backgroundColor: Theme.surface,
  },
  fileToggle: {
    flex: 1,
    flexDirection: "row",
    alignItems: "center",
    gap: 12,
    alignSelf: "stretch",
  },
  orderTabs: { flexDirection: "row", gap: 4 },
  orderTab: {
    height: 32,
    paddingHorizontal: 12,
    borderRadius: 16,
    justifyContent: "center",
  },
  step: {
    gap: 8,
    paddingHorizontal: 20,
    paddingTop: 22,
    paddingBottom: 14,
  },
  stepBadge: {
    width: 22,
    height: 22,
    borderRadius: 11,
    alignItems: "center",
    justifyContent: "center",
    backgroundColor: Theme.surfaceRaised,
  },
  stepBadgeText: {
    fontSize: 12,
    fontWeight: "600",
    color: Theme.textSecondary,
  },
  stepTitle: { fontSize: 18, fontWeight: "600", color: Theme.textPrimary },
  mono: { fontFamily: "Menlo", fontSize: 14 },
  gap: {
    minHeight: 32,
    justifyContent: "center",
    paddingLeft: 20,
    backgroundColor: Theme.surface,
  },
  line: { flexDirection: "row", alignItems: "center", minHeight: 22 },
  lineNumber: { width: 40, textAlign: "right", marginRight: 12 },
})
