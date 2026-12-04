import { DynamicColorIOS, useColorScheme, type ColorValue } from "react-native"

import type { GitState, PullRequestState } from "../core/models"

/**
 * Robin's palette: the Macaw semantic tokens the web and desktop dashboard
 * uses (`@langchain/macaw-tokens`), each as its light and dark value, plus the
 * dashboard's own dark overrides. Comments name the token each color is.
 * Like the dashboard, the app follows the system appearance.
 */
const TOKENS = {
  /** `--bg-surface-level-1`: the page. */
  background: ["#FFFFFF", "#111521"],
  /** `--bg-surface-level-2`: cards, rails and sheets one step above the page. */
  surface: ["#F5F8FB", "#1B2030"],
  /**
   * User bubbles, selected tabs and raised controls. The dashboard sets
   * `--bg-user-message` and `--bg-elevated` to `--neutral-200` in dark mode.
   */
  surfaceRaised: ["#EDF2F7", "#282E42"],
  /** `--border-subtle`, lowered to `--neutral-200` in dark mode as the dashboard does. */
  stroke: ["#E2E8F0", "#282E42"],
  separator: ["#E2E8F0", "#282E42"],

  /** `--text-primary`. */
  textPrimary: ["#0F172A", "#F5F8FB"],
  /** `--text-tertiary`: supporting text and secondary icons. */
  textSecondary: ["#475569", "#CBD5E1"],
  /** `--text-placeholder`: metadata and quiet icons. */
  textTertiary: ["#64748B", "#8790AB"],

  /** `--bg-brand`: emphasized actions, toggles and selection. */
  brand: ["#006DDD", "#0078F1"],
  /** `--text-brand-tertiary`: links. */
  link: ["#1566B8", "#0078F1"],
  /** `--text-brand-primary`: the dashboard's tone for a merged pull request. */
  brandText: ["#0D3D77", "#5FBEF8"],

  /** `--icon-warning`. */
  attention: ["#CD6002", "#FEC84B"],
  /** `--purple-500`. */
  review: ["#6244A0", "#8B71CC"],
  /** `--neutral-400`: read rows and other settled markers. */
  muted: ["#94A3B8", "#555D78"],
  /** `--neutral-500`: neutral actions, such as archiving. */
  neutralAction: ["#64748B", "#8790AB"],

  /** `--text-success-secondary` on `--bg-success`. */
  success: ["#079455", "#75E0A7"],
  successBackground: ["#ECFDF3", "#053321"],
  /** `--text-error-secondary` on `--bg-error`. */
  error: ["#D92D20", "#FDA29B"],
  errorBackground: ["#FEF3F2", "#55160C"],
  /** `--text-purple` on `--bg-purple`: the merged badge. */
  purple: ["#3B2560", "#C5B4F0"],
  purpleBackground: ["#E3D9FF", "#190D38"],
} as const satisfies Record<string, readonly [light: string, dark: string]>

type Token = keyof typeof TOKENS

function tokenColors<T>(
  pick: (light: string, dark: string) => T
): Record<Token, T> {
  const colors: Partial<Record<Token, T>> = {}
  for (const token of Object.keys(TOKENS) as Token[]) {
    const [light, dark] = TOKENS[token]
    colors[token] = pick(light, dark)
  }
  return colors as Record<Token, T>
}

const LIGHT = tokenColors((light) => light)
const DARK = tokenColors((_, dark) => dark)

/** Every token as a color that follows the system appearance. */
export const Theme = {
  ...tokenColors((light, dark): ColorValue => DynamicColorIOS({ light, dark })),
  /** `--text-brand-on-fill`: text and icons on `brand`. */
  onBrand: "#FFFFFF" as ColorValue,
  cornerRadius: 22,
} as const

/**
 * Every token as a plain color for the current appearance, for APIs that take
 * strings: native header items resolve a dynamic color once, to its light
 * value, and the markdown renderer's theme is plain strings.
 */
export function useSchemeColors(): Record<Token, string> {
  return useColorScheme() === "dark" ? DARK : LIGHT
}

export const Palette = {
  ...Theme,
  unread: Theme.brand,
  working: Theme.brand,
  addition: Theme.success,
  deletion: Theme.error,
}

/** A pull request's tone in agent rows, as the dashboard draws it. */
export function gitStateColor(state: GitState): ColorValue {
  switch (state) {
    case "merged":
      return Theme.brandText
    case "open":
      return Theme.success
    case "closed":
      return Theme.error
    default:
      return Theme.textSecondary
  }
}

export function gitStateSymbol(
  state: GitState
): "arrow.triangle.merge" | "arrow.triangle.pull" | "plusminus" | null {
  switch (state) {
    case "merged":
      return "arrow.triangle.merge"
    case "open":
    case "draft":
    case "closed":
      return "arrow.triangle.pull"
    case "changes":
      return "plusminus"
    case "noChanges":
      return null
  }
}

/** The dashboard's `PR_STATE_STYLES`: badge text and background per state. */
export function pullRequestBadge(state: PullRequestState): {
  color: ColorValue
  background: ColorValue
} {
  switch (state) {
    case "draft":
      return { color: Theme.textSecondary, background: Theme.surface }
    case "open":
      return { color: Theme.success, background: Theme.successBackground }
    case "merged":
      return { color: Theme.purple, background: Theme.purpleBackground }
    case "closed":
      return { color: Theme.error, background: Theme.errorBackground }
  }
}

/** `--text-primary` as a plain color, for native header and toolbar tints. */
export function useHeaderTint(): string {
  return useSchemeColors().textPrimary
}
