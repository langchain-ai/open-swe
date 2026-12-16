import { useMemo } from "react"
import {
  Markdown,
  type PartialMarkdownTheme,
} from "react-native-nitro-markdown"

import { useSchemeColors } from "./theme"

/**
 * Agent markdown (CommonMark and GitHub tables, task lists and code), parsed
 * natively and drawn in the app's tokens. Remote images stay unloaded, as an
 * agent's reply can link anywhere; links open only when tapped, and only
 * web, mail and phone links.
 */
export function MarkdownText({
  source,
  trimEnd = false,
}: {
  source: string
  /** Drop the space the last block leaves under itself, as inside a bubble. */
  trimEnd?: boolean
}) {
  const colors = useSchemeColors()
  const theme = useMemo<PartialMarkdownTheme>(
    () => ({
      colors: {
        text: colors.textPrimary,
        textMuted: colors.textSecondary,
        heading: colors.textPrimary,
        link: colors.link,
        code: colors.textPrimary,
        codeBackground: colors.surface,
        codeLanguage: colors.textTertiary,
        blockquote: colors.textSecondary,
        border: colors.stroke,
        surface: colors.surface,
        surfaceLight: colors.surfaceRaised,
        // List bullets, numbers and task boxes, which read as part of the text.
        accent: colors.textSecondary,
        tableBorder: colors.stroke,
        tableHeader: colors.surface,
        tableHeaderText: colors.textPrimary,
        tableRowEven: colors.background,
        tableRowOdd: colors.surface,
      },
      fontSizes: {
        xs: 13,
        s: 15,
        m: 17,
        l: 18,
        xl: 20,
        h1: 22,
        h2: 20,
        h3: 18,
        h4: 17,
        h5: 17,
        h6: 17,
      },
      // The library's default theme sets Avenir Next on iOS; undefined
      // overrides it back to the system font.
      fontFamilies: { regular: undefined, heading: undefined, mono: "Menlo" },
      headingWeight: "600",
      borderRadius: { s: 6, m: 12, l: 16 },
      showCodeLanguage: false,
    }),
    [colors]
  )
  return (
    <Markdown
      theme={theme}
      styles={{ text: { lineHeight: 23 } }}
      // Every top-level block leaves the theme's large spacing (16) under it.
      style={trimEnd ? { marginBottom: -16 } : undefined}
      imageOptions={{ remoteImages: "deny" }}
      highlightCode
    >
      {source}
    </Markdown>
  )
}
