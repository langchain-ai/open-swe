import { useRouter } from "@tanstack/react-router"

const STORAGE_KEY = "open-swe:last-app-location"
const SECTION_STORAGE_PREFIX = "open-swe:last-section-location:"
const FALLBACK_LOCATION = "/agents"
const REVIEW_SELECTION_PARAMS = ["pr", "queue", "files", "at"]

export const SECTION_ROOTS = [
  "/agents/chat",
  "/agents/skills",
  "/agents/automations",
  "/agents/reviews",
  "/agents/connections",
] as const

/** A built-in section, or one installed plugin's page. */
export type SectionRoot =
  | (typeof SECTION_ROOTS)[number]
  | `/agents/plugins/${string}`

const PLUGIN_SECTION = /^\/agents\/plugins\/[^/]+/

function isUnder(root: string, pathname: string | undefined): boolean {
  return pathname === root || Boolean(pathname?.startsWith(`${root}/`))
}

function pathnameOf(href: string): string | undefined {
  return href.split(/[?#]/, 1)[0]
}

function isAppLocation(value: string): boolean {
  const pathname = pathnameOf(value)
  return [FALLBACK_LOCATION, "/assistant"].some((root) =>
    isUnder(root, pathname)
  )
}

export function sectionOf(pathname: string): SectionRoot | undefined {
  const plugin = PLUGIN_SECTION.exec(pathname)?.[0]
  if (plugin) return plugin as SectionRoot
  return SECTION_ROOTS.find((root) => isUnder(root, pathname))
}

export function rememberAppLocation(href: string): void {
  if (typeof window === "undefined" || !isAppLocation(href)) return
  const section = sectionOf(pathnameOf(href) ?? "")
  const savedHref = section === "/agents/connections" ? section : href
  window.sessionStorage.setItem(STORAGE_KEY, savedHref)
  if (!section) return
  const sectionHref = new URL(savedHref, "http://localhost")
  if (section === "/agents/reviews") {
    // The sidebar reopens the pull request list with its filters, never the last pull request.
    sectionHref.pathname = section
    sectionHref.hash = ""
    for (const param of REVIEW_SELECTION_PARAMS)
      sectionHref.searchParams.delete(param)
  }
  window.sessionStorage.setItem(
    `${SECTION_STORAGE_PREFIX}${section}`,
    `${sectionHref.pathname}${sectionHref.search}${sectionHref.hash}`
  )
}

export function getLastAppLocation(): string {
  if (typeof window === "undefined") return FALLBACK_LOCATION
  const href = window.sessionStorage.getItem(STORAGE_KEY)
  return href && isAppLocation(href) ? href : FALLBACK_LOCATION
}

export function getLastSectionLocation(section: SectionRoot): string {
  if (typeof window === "undefined") return section
  const href = window.sessionStorage.getItem(
    `${SECTION_STORAGE_PREFIX}${section}`
  )
  return href && sectionOf(pathnameOf(href) ?? "") === section ? href : section
}

/** Link `to` is a pathname only, so a saved href must be split into its parts. */
export function useHrefLinkOptions(): (href: string) => {
  to: string
  search: Record<string, unknown>
  hash: string | undefined
} {
  const router = useRouter()
  return (href) => {
    const url = new URL(href, "http://localhost")
    return {
      to: url.pathname,
      search: router.options.parseSearch(url.search),
      hash: url.hash.slice(1) || undefined,
    }
  }
}
