import { Button, Host, Picker, Text as SwiftText } from "@expo/ui/swift-ui"
import {
  buttonBorderShape,
  buttonStyle,
  controlSize,
  labelStyle,
  tag,
  tint,
} from "@expo/ui/swift-ui/modifiers"
import { GlassView } from "expo-glass-effect"
import * as Haptics from "expo-haptics"
import { Link, useGlobalSearchParams, usePathname } from "expo-router"
import {
  useDrawerStatus,
  type DrawerContentComponentProps,
} from "expo-router/drawer"
import { memo, useState } from "react"
import {
  ActivityIndicator,
  DynamicColorIOS,
  Image,
  KeyboardAvoidingView,
  Pressable,
  RefreshControl,
  ScrollView,
  StyleSheet,
  Text,
  TextInput,
  View,
} from "react-native"
import Animated, {
  FadeIn,
  FadeOut,
  LayoutAnimationConfig,
  LinearTransition,
} from "react-native-reanimated"
import { useSafeAreaInsets } from "react-native-safe-area-context"

import { identityInitial, type AgentThread } from "@/core/models"
import {
  ORGANIZE_TITLES,
  recencyGroups,
  repoGroups,
  searchThreads,
  threadIndicator,
  type SidebarGroup,
  type SidebarOrganize,
} from "@/core/sidebarThreads"
import { spendMeter, type SpendMeter } from "@/core/usage"
import { Symbol } from "@/design/components"
import { Palette, Theme, useSchemeColors } from "@/design/theme"
import { showThread, threadHref } from "@/navigation/routes"
import type { AgentStore } from "@/state/agentStore"
import { useAgentStore, useAppModel } from "@/state/appModel"
import { COMPOSER_MENU } from "./ModelPicker"
import { threadContextMenu } from "./threadActions"

const PINNED = "pinned"
/** Sections below one that folds slide to their new place instead of jumping. */
const SECTION_MOTION = LinearTransition.duration(220)

/** The drawer's navigation, which keeps its identity across renders. */
type DrawerNavigation = DrawerContentComponentProps["navigation"]

/**
 * The dashboard's sidebar: Robin's name, the pinned threads, then recent ones
 * by day or by repository; settings, search and a new thread float over the
 * bottom in Liquid Glass. Picking a thread shows it in place of the one open.
 */
export function Sidebar({ navigation }: { navigation: DrawerNavigation }) {
  const store = useAgentStore()
  const insets = useSafeAreaInsets()
  const [searching, setSearching] = useState(false)
  const [query, setQuery] = useState("")
  const [barHeight, setBarHeight] = useState(0)
  const [settingsOpen, setSettingsOpen] = useState(false)
  // Settings close with the drawer, so it opens again on the threads.
  if (useDrawerStatus() === "closed" && settingsOpen) setSettingsOpen(false)
  const pathname = usePathname()
  const { id } = useGlobalSearchParams<{ id?: string }>()
  const activeID = pathname.startsWith("/thread/") ? id : undefined

  const filtering = searching && query.trim().length > 0
  const pinned = store.threads.filter((thread) => store.isPinned(thread.id))
  const recents = store.threads.filter((thread) => !store.isPinned(thread.id))
  const groups: SidebarGroup[] = filtering
    ? [
        {
          key: "results",
          label: "Results",
          threads: searchThreads(store.threads, query),
        },
      ]
    : [
        ...(pinned.length
          ? [{ key: PINNED, label: "Pinned", threads: pinned }]
          : []),
        ...(store.sidebarPrefs.organize === "repo"
          ? repoGroups(recents)
          : recencyGroups(recents)),
      ]

  const endSearch = () => {
    setSearching(false)
    setQuery("")
  }

  return (
    <KeyboardAvoidingView behavior="padding" style={styles.sidebar}>
      {/* Shrinks with the keyboard, so the bar pinned to its bottom rides above it. */}
      <View style={{ flex: 1 }}>
        <ScrollView
          style={{ flex: 1 }}
          contentContainerStyle={{
            paddingTop: insets.top + 8,
            paddingBottom: barHeight + 16,
          }}
          keyboardDismissMode="interactive"
          keyboardShouldPersistTaps="handled"
          refreshControl={
            <RefreshControl
              refreshing={false}
              onRefresh={() => store.refresh()}
            />
          }
        >
          <Text style={styles.brand} accessibilityRole="header">
            Robin
          </Text>
          {/* Rows animate in when a section unfolds, not when the sidebar first draws. */}
          <LayoutAnimationConfig skipEntering>
            {groups.map((group) => (
              <Section
                key={group.key}
                store={store}
                navigation={navigation}
                group={group}
                collapsible={!filtering}
                activeID={activeID}
              />
            ))}
          </LayoutAnimationConfig>
          {!store.hasLoaded ? (
            <ActivityIndicator style={{ marginTop: 40 }} />
          ) : groups.every((group) => group.threads.length === 0) ? (
            <Text style={styles.empty}>
              {filtering
                ? `Nothing matches “${query.trim()}”.`
                : "Threads you start will show up here."}
            </Text>
          ) : null}
        </ScrollView>
        <View
          style={[
            styles.bar,
            // Over the keyboard the home indicator's inset is already covered.
            { paddingBottom: searching ? 8 : Math.max(16, insets.bottom) },
          ]}
          onLayout={({ nativeEvent }) =>
            setBarHeight(nativeEvent.layout.height)
          }
          pointerEvents="box-none"
        >
          {searching ? (
            <SearchField
              query={query}
              onChangeQuery={setQuery}
              onEnd={endSearch}
            />
          ) : (
            <>
              <SettingsButton
                onPress={() => {
                  void Haptics.selectionAsync()
                  store.loadSpendLimits()
                  setSettingsOpen(true)
                }}
              />
              <View style={{ flex: 1 }} />
              <GlassButton
                icon="magnifyingglass"
                label="Search"
                onPress={() => setSearching(true)}
              />
              <GlassButton
                icon="square.and.pencil"
                label="New thread"
                prominent
                onPress={() => {
                  navigation.closeDrawer()
                  showThread(null)
                }}
              />
            </>
          )}
        </View>
        {settingsOpen ? (
          <>
            <Pressable
              style={StyleSheet.absoluteFill}
              onPress={() => setSettingsOpen(false)}
              accessibilityLabel="Close settings"
            />
            <SettingsPanel
              store={store}
              bottom={Math.max(16, insets.bottom)}
              onClose={() => setSettingsOpen(false)}
            />
          </>
        ) : null}
      </View>
    </KeyboardAvoidingView>
  )
}

function Section({
  store,
  navigation,
  group,
  collapsible,
  activeID,
}: {
  store: AgentStore
  navigation: DrawerNavigation
  group: SidebarGroup
  collapsible: boolean
  activeID: string | undefined
}) {
  const collapsed = collapsible && store.isSectionCollapsed(group.key)
  return (
    <Animated.View layout={SECTION_MOTION} style={{ marginBottom: 8 }}>
      <Pressable
        disabled={!collapsible}
        onPress={() => {
          void Haptics.selectionAsync()
          store.toggleSection(group.key)
        }}
        style={styles.sectionHeader}
        hitSlop={4}
      >
        <Text style={styles.sectionTitle} numberOfLines={1}>
          {group.label}
        </Text>
        {collapsible ? (
          <Animated.View
            style={{
              transform: [{ rotate: collapsed ? "-90deg" : "0deg" }],
              transitionProperty: "transform",
              transitionDuration: 220,
            }}
          >
            <Symbol
              name="chevron.down"
              size={11}
              color={Theme.textTertiary}
              weight="semibold"
            />
          </Animated.View>
        ) : null}
      </Pressable>
      {collapsed ? null : (
        <Animated.View
          entering={FadeIn.duration(220)}
          exiting={FadeOut.duration(150)}
        >
          {group.threads.map((thread) => (
            <ThreadRow
              key={thread.id}
              store={store}
              navigation={navigation}
              thread={thread}
              active={thread.id === activeID}
            />
          ))}
        </Animated.View>
      )}
    </Animated.View>
  )
}

/**
 * A thread's row: highlighted the moment a finger lands, in glass while it is
 * the open thread, with the thread's long-press menu. Rows redraw only when
 * their thread changes, not on every refresh of the list.
 */
const ThreadRow = memo(function ThreadRow({
  store,
  navigation,
  thread,
  active,
}: {
  store: AgentStore
  navigation: DrawerNavigation
  thread: AgentThread
  active: boolean
}) {
  const [pressed, setPressed] = useState(false)
  const unread = !thread.viewed && !active
  return (
    // A link for its long-press menu; the tap itself shows the thread in place.
    <Link
      href={threadHref(thread.id)}
      onPress={(event) => {
        event.preventDefault()
        void Haptics.selectionAsync()
        navigation.closeDrawer()
        showThread(thread.id)
      }}
      asChild
    >
      <Link.Trigger>
        {/* One flat style: the link's slot takes neither style functions nor arrays. */}
        <Pressable
          unstable_pressDelay={0}
          onPressIn={() => setPressed(true)}
          onPressOut={() => setPressed(false)}
          style={StyleSheet.flatten([
            styles.row,
            pressed && !active && styles.pressedRow,
          ])}
        >
          {active ? (
            <GlassView
              glassEffectStyle="regular"
              style={[StyleSheet.absoluteFill, styles.activeGlass]}
            />
          ) : null}
          <Text
            style={[styles.rowTitle, unread && styles.unreadTitle]}
            numberOfLines={1}
          >
            {thread.title}
          </Text>
          <Indicator thread={thread} />
        </Pressable>
      </Link.Trigger>
      {threadContextMenu(store, thread)}
    </Link>
  )
})

/** Running, failed or unread, after the title. */
function Indicator({ thread }: { thread: AgentThread }) {
  const indicator = threadIndicator(thread)
  if (!indicator) return null
  return (
    <View style={styles.indicator}>
      {indicator === "running" ? (
        <ActivityIndicator size="small" />
      ) : (
        <View
          style={[
            styles.dot,
            {
              backgroundColor:
                indicator === "error" ? Theme.error : Palette.unread,
            },
          ]}
        />
      )}
    </View>
  )
}

/** SwiftUI's own round glass control, which falls back to a bordered one before iOS 26. */
function glassControl(style: "glass" | "glassProminent") {
  return [
    buttonStyle(style),
    buttonBorderShape("circle"),
    controlSize("extraLarge"),
    labelStyle("iconOnly"),
  ]
}

function GlassButton({
  icon,
  label,
  prominent = false,
  onPress,
}: {
  icon: "magnifyingglass" | "square.and.pencil"
  label: string
  /** Tinted with the brand color, for the primary action. */
  prominent?: boolean
  onPress: () => void
}) {
  const colors = useSchemeColors()
  return (
    <Host matchContents>
      <Button
        label={label}
        systemImage={icon}
        onPress={onPress}
        modifiers={
          prominent
            ? [...glassControl("glassProminent"), tint(colors.brand)]
            : glassControl("glass")
        }
      />
    </Host>
  )
}

function SettingsButton({ onPress }: { onPress: () => void }) {
  return (
    <Host matchContents>
      <Button
        label="Settings"
        systemImage="gearshape"
        onPress={onPress}
        modifiers={glassControl("glass")}
      />
    </Host>
  )
}

/** Who is signed in, their usage, how recent threads are laid out, and signing out. */
function SettingsPanel({
  store,
  bottom,
  onClose,
}: {
  store: AgentStore
  /** Where the bar's buttons end, so the panel covers the button it grew from. */
  bottom: number
  onClose: () => void
}) {
  const model = useAppModel()
  const identity = store.identity
  const meter = spendMeter(store.spendLimits)
  return (
    <GlassView glassEffectStyle="regular" style={[styles.panel, { bottom }]}>
      {identity ? (
        <View style={styles.profile}>
          {identity.avatarURL ? (
            <Image source={{ uri: identity.avatarURL }} style={styles.avatar} />
          ) : (
            <View style={[styles.avatar, styles.avatarFallback]}>
              <Text style={styles.avatarInitial}>
                {identityInitial(identity)}
              </Text>
            </View>
          )}
          <View style={{ flexShrink: 1 }}>
            <Text style={styles.profileName} numberOfLines={1}>
              {identity.displayName ?? identity.login}
            </Text>
            <Text style={styles.profileDetail} numberOfLines={1}>
              {identity.email ?? identity.login}
            </Text>
          </View>
        </View>
      ) : null}
      {meter ? <UsageMeter meter={meter} /> : null}
      <View style={styles.panelDivider} />
      <View style={styles.panelRow}>
        <Symbol
          name="square.3.layers.3d"
          size={17}
          color={Theme.textSecondary}
        />
        <Text style={styles.panelRowTitle}>Organize Threads</Text>
        <Host matchContents>
          <Picker
            selection={store.sidebarPrefs.organize}
            onSelectionChange={(organize: SidebarOrganize) =>
              store.setSidebarPrefs({ organize })
            }
            modifiers={COMPOSER_MENU}
          >
            {(Object.keys(ORGANIZE_TITLES) as SidebarOrganize[]).map(
              (organize) => (
                <SwiftText key={organize} modifiers={[tag(organize)]}>
                  {`By ${ORGANIZE_TITLES[organize]}`}
                </SwiftText>
              )
            )}
          </Picker>
        </Host>
      </View>
      <Pressable
        unstable_pressDelay={0}
        onPress={() => {
          onClose()
          model.signOut()
        }}
        style={({ pressed }) => [
          styles.panelRow,
          pressed && { backgroundColor: Theme.surfaceRaised },
        ]}
      >
        <Symbol
          name="rectangle.portrait.and.arrow.right"
          size={17}
          color={model.isDemo ? Theme.textSecondary : Theme.error}
        />
        <Text
          style={[
            styles.panelRowTitle,
            !model.isDemo && { color: Theme.error },
          ]}
        >
          {model.isDemo ? "Leave Demo" : "Sign Out"}
        </Text>
      </Pressable>
    </GlassView>
  )
}

/** The dashboard's sidebar usage meter: the cap that stops work first, and when it resets. */
function UsageMeter({ meter }: { meter: SpendMeter }) {
  return (
    <View
      style={styles.usage}
      accessibilityLabel={`${meter.usedLabel} of ${meter.capLabel} ${meter.limit.window} spend limit${meter.reached ? ", limit reached" : ""}${meter.resetLabel ? `, resets ${meter.resetLabel}` : ""}`}
    >
      <View style={styles.usageLine}>
        <Text style={styles.usageAmount}>
          <Text style={meter.reached ? styles.usageReached : styles.usageUsed}>
            {meter.usedLabel}
          </Text>
          {` / ${meter.capLabel}`}
        </Text>
        {meter.resetLabel ? (
          <Text style={styles.usageReset}>
            {meter.reached ? "Limit reached · " : ""}Resets {meter.resetLabel}
          </Text>
        ) : null}
      </View>
      <View style={styles.usageTrack}>
        <View
          style={[
            styles.usageFill,
            {
              width: `${meter.share * 100}%`,
              backgroundColor: meter.reached ? Theme.error : Theme.brand,
            },
          ]}
        />
      </View>
    </View>
  )
}

/** The search field the search button opens, in the same glass as the buttons. */
function SearchField({
  query,
  onChangeQuery,
  onEnd,
}: {
  query: string
  onChangeQuery: (query: string) => void
  onEnd: () => void
}) {
  return (
    <GlassView glassEffectStyle="regular" isInteractive style={styles.search}>
      <Symbol name="magnifyingglass" size={16} color={Theme.textSecondary} />
      <TextInput
        value={query}
        onChangeText={onChangeQuery}
        placeholder="Search threads"
        placeholderTextColor={Theme.textTertiary}
        autoFocus
        autoCorrect={false}
        returnKeyType="search"
        style={styles.searchInput}
      />
      <Pressable onPress={onEnd} hitSlop={10} accessibilityLabel="End search">
        <Symbol name="xmark.circle.fill" size={18} color={Theme.textTertiary} />
      </Pressable>
    </GlassView>
  )
}

/** Group labels: `muted` in light mode, where `textSecondary` reads too heavy; `textSecondary` in dark. */
const SECTION_LABEL = DynamicColorIOS({ light: "#94A3B8", dark: "#CBD5E1" })

const styles = StyleSheet.create({
  sidebar: { flex: 1, backgroundColor: Theme.surface },
  brand: {
    fontSize: 28,
    fontWeight: "700",
    letterSpacing: -0.4,
    color: Theme.textPrimary,
    paddingHorizontal: 20,
    paddingTop: 4,
    paddingBottom: 8,
  },
  sectionHeader: {
    flexDirection: "row",
    alignItems: "center",
    gap: 6,
    paddingHorizontal: 20,
    paddingTop: 16,
    paddingBottom: 6,
  },
  sectionTitle: { fontSize: 15, fontWeight: "600", color: SECTION_LABEL },
  row: {
    flexDirection: "row",
    alignItems: "center",
    gap: 6,
    minHeight: 40,
    marginHorizontal: 10,
    paddingHorizontal: 10,
    borderRadius: 12,
    borderCurve: "continuous",
  },
  pressedRow: { backgroundColor: Theme.surfaceRaised },
  activeGlass: { borderRadius: 12, borderCurve: "continuous" },
  rowTitle: { flex: 1, fontSize: 17, color: Theme.textPrimary },
  unreadTitle: { fontWeight: "600" },
  indicator: { minWidth: 20, alignItems: "center", justifyContent: "center" },
  dot: { width: 8, height: 8, borderRadius: 4 },
  empty: {
    fontSize: 16,
    color: Theme.textSecondary,
    paddingHorizontal: 20,
    paddingTop: 24,
  },
  bar: {
    position: "absolute",
    left: 0,
    right: 0,
    bottom: 0,
    flexDirection: "row",
    alignItems: "center",
    gap: 12,
    paddingHorizontal: 16,
    paddingTop: 8,
  },
  search: {
    flex: 1,
    flexDirection: "row",
    alignItems: "center",
    gap: 8,
    height: 50,
    paddingHorizontal: 16,
    borderRadius: 25,
  },
  searchInput: { flex: 1, fontSize: 17, color: Theme.textPrimary },
  profile: { flexDirection: "row", alignItems: "center", gap: 12 },
  avatar: { width: 44, height: 44, borderRadius: 22 },
  avatarFallback: {
    alignItems: "center",
    justifyContent: "center",
    backgroundColor: Theme.surfaceRaised,
  },
  avatarInitial: {
    fontSize: 18,
    fontWeight: "600",
    color: Theme.textSecondary,
  },
  profileName: { fontSize: 17, fontWeight: "600", color: Theme.textPrimary },
  profileDetail: { fontSize: 14, color: Theme.textSecondary },
  usage: { gap: 6 },
  panel: {
    position: "absolute",
    left: 16,
    right: 16,
    gap: 12,
    padding: 16,
    borderRadius: 26,
    borderCurve: "continuous",
    overflow: "hidden",
  },
  panelDivider: {
    height: StyleSheet.hairlineWidth,
    backgroundColor: Theme.stroke,
  },
  panelRow: {
    flexDirection: "row",
    alignItems: "center",
    gap: 12,
    minHeight: 44,
    marginHorizontal: -8,
    paddingHorizontal: 8,
    borderRadius: 12,
  },
  panelRowTitle: { flex: 1, fontSize: 17, color: Theme.textPrimary },
  usageLine: {
    flexDirection: "row",
    alignItems: "baseline",
    justifyContent: "space-between",
    gap: 8,
  },
  usageAmount: {
    fontSize: 14,
    color: Theme.textSecondary,
    fontVariant: ["tabular-nums"],
  },
  usageUsed: { fontWeight: "600", color: Theme.textPrimary },
  usageReached: { fontWeight: "600", color: Theme.error },
  usageReset: { fontSize: 13, color: Theme.textTertiary },
  usageTrack: {
    height: 4,
    borderRadius: 2,
    overflow: "hidden",
    backgroundColor: Theme.surfaceRaised,
  },
  usageFill: { height: "100%", borderRadius: 2 },
})
