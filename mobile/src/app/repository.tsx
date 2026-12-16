import { useState } from "react"
import {
  ActivityIndicator,
  Pressable,
  ScrollView,
  StyleSheet,
  Text,
  TextInput,
  View,
} from "react-native"

import { Separator, Symbol } from "@/design/components"
import { Theme } from "@/design/theme"
import { closeScreen } from "@/navigation/routes"
import { useNewAgentDraft } from "@/features/newAgentDraft"

/**
 * The repository a new thread starts in, picked from the person's
 * repositories in a sheet over the composer.
 */
export default function RepositoryPicker() {
  const draft = useNewAgentDraft()
  const [query, setQuery] = useState("")
  const needle = query.trim().toLowerCase()
  const matches = (draft.repositories ?? []).filter(
    (name) => !needle || name.toLowerCase().includes(needle)
  )
  const choose = (repo: string | null) => {
    draft.set({ repo })
    closeScreen()
  }
  return (
    // The list comes first in the sheet, so dragging it can grow the sheet;
    // the title and search stay at its top as its sticky header.
    <ScrollView
      keyboardDismissMode="on-drag"
      keyboardShouldPersistTaps="handled"
      stickyHeaderIndices={[0]}
    >
      <View style={styles.header}>
        <Text style={styles.heading}>Repository</Text>
        <View style={styles.search}>
          <Symbol name="magnifyingglass" size={15} color={Theme.textTertiary} />
          <TextInput
            value={query}
            onChangeText={setQuery}
            placeholder="Search repositories"
            placeholderTextColor={Theme.textTertiary}
            autoCorrect={false}
            autoCapitalize="none"
            clearButtonMode="while-editing"
            returnKeyType="search"
            style={styles.searchInput}
          />
        </View>
      </View>
      {!needle ? (
        <Row
          title="No Repo"
          checked={draft.repo === null}
          onPress={() => choose(null)}
        />
      ) : null}
      {matches.map((name) => (
        <Row
          key={name}
          title={name}
          checked={draft.repo === name}
          onPress={() => choose(name)}
        />
      ))}
      {draft.repositories === null ? (
        <ActivityIndicator style={{ marginTop: 20 }} />
      ) : draft.repositoriesError ? (
        <Text style={styles.error}>{draft.repositoriesError}</Text>
      ) : null}
    </ScrollView>
  )
}

function Row({
  title,
  checked,
  onPress,
}: {
  title: string
  checked: boolean
  onPress: () => void
}) {
  return (
    <>
      <Pressable
        onPress={onPress}
        style={({ pressed }) => [
          styles.row,
          pressed && { backgroundColor: Theme.surfaceRaised },
        ]}
      >
        <Text style={styles.title} numberOfLines={1}>
          {title}
        </Text>
        {checked ? (
          <Symbol
            name="checkmark"
            size={15}
            color={Theme.brand}
            weight="semibold"
          />
        ) : null}
      </Pressable>
      <Separator inset={20} />
    </>
  )
}

const styles = StyleSheet.create({
  header: {
    gap: 12,
    paddingHorizontal: 20,
    paddingTop: 24,
    paddingBottom: 12,
    backgroundColor: Theme.surface,
  },
  heading: { fontSize: 20, fontWeight: "600", color: Theme.textPrimary },
  search: {
    flexDirection: "row",
    alignItems: "center",
    gap: 8,
    height: 40,
    paddingHorizontal: 12,
    borderRadius: 12,
    backgroundColor: Theme.surfaceRaised,
  },
  searchInput: { flex: 1, fontSize: 17, color: Theme.textPrimary },
  row: {
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "space-between",
    gap: 12,
    minHeight: 48,
    paddingHorizontal: 20,
  },
  title: { flex: 1, fontSize: 17, color: Theme.textPrimary },
  error: { fontSize: 13, color: Theme.textSecondary, padding: 20 },
})
