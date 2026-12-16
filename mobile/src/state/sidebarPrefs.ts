import AsyncStorage from "@react-native-async-storage/async-storage"

import type { SidebarOrganize } from "@/core/sidebarThreads"

/** How the sidebar is laid out, kept on this device as the dashboard keeps it in the browser. */
export interface SidebarPrefs {
  organize: SidebarOrganize
  /** Sections folded under their headers: "pinned", or a group's key. */
  collapsedSectionKeys: string[]
}

export const DEFAULT_SIDEBAR_PREFS: SidebarPrefs = {
  organize: "date",
  collapsedSectionKeys: [],
}

const KEY = "sidebarPrefs"

export async function loadSidebarPrefs(): Promise<SidebarPrefs> {
  try {
    const raw = await AsyncStorage.getItem(KEY)
    const stored: unknown = raw ? JSON.parse(raw) : null
    if (typeof stored !== "object" || stored === null)
      return DEFAULT_SIDEBAR_PREFS
    const { organize, collapsedSectionKeys } = stored as Record<string, unknown>
    return {
      organize: organize === "repo" ? "repo" : "date",
      collapsedSectionKeys: Array.isArray(collapsedSectionKeys)
        ? collapsedSectionKeys.filter((key) => typeof key === "string")
        : [],
    }
  } catch {
    return DEFAULT_SIDEBAR_PREFS
  }
}

export function saveSidebarPrefs(prefs: SidebarPrefs) {
  AsyncStorage.setItem(KEY, JSON.stringify(prefs)).catch(() => {})
}
