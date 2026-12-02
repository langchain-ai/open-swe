import { useEffect, useRef, type ComponentProps } from "react"
import { useResolvedTheme } from "@/lib/theme"
import { useMediaQuery } from "@/lib/useIsMobile"
import { useQuery } from "@tanstack/react-query"
import { dashboardApiBase } from "@/lib/api-base"
import { useIsHydrated } from "@/lib/hydration"
import { expiresInBrowser } from "@/lib/query"
import { cn } from "@/lib/utils"

function useBranding() {
  const hydrated = useIsHydrated()
  const base = dashboardApiBase()
  const { data: environment } = useQuery({
    queryKey: ["branding", base],
    enabled: hydrated,
    ...expiresInBrowser,
    queryFn: async ({ signal }) => {
      const response = await fetch(`${base}/dashboard/api/analytics/config`, {
        cache: "no-store",
        signal: AbortSignal.any([signal, AbortSignal.timeout(5000)]),
      })
      if (!response.ok) {
        throw new Error(`Branding configuration: ${response.status}`)
      }
      const config: unknown = await response.json()
      return typeof config === "object" &&
        config !== null &&
        "environment" in config &&
        (config.environment === "preview" || config.environment === "staging")
        ? config.environment
        : null
    },
  })
  const suffix = environment ? `-${environment}` : ""
  return {
    logo: `${import.meta.env.BASE_URL}bird-mark.png`,
    coloredLogo: environment
      ? `${import.meta.env.BASE_URL}bird-mark${suffix}.png`
      : undefined,
    favicon: `${import.meta.env.BASE_URL}favicon${suffix}.png`,
  }
}

export function LogoMark({
  alt,
  className,
  style,
  ...props
}: Omit<ComponentProps<"span">, "children"> & { alt: string }) {
  const branding = useBranding()
  return (
    <span
      role={alt ? "img" : undefined}
      aria-label={alt || undefined}
      aria-hidden={alt ? undefined : true}
      {...props}
      className={cn(
        "inline-block text-icon-brand-fill dark:text-icon-brand-background",
        !branding.coloredLogo && "bg-current",
        className
      )}
      style={{
        backgroundImage: branding.coloredLogo
          ? `url("${branding.coloredLogo}")`
          : undefined,
        backgroundSize: "contain",
        backgroundRepeat: "no-repeat",
        backgroundPosition: "center",
        maskImage: branding.coloredLogo ? undefined : `url("${branding.logo}")`,
        maskSize: "contain",
        maskRepeat: "no-repeat",
        maskPosition: "center",
        ...style,
      }}
    />
  )
}

const FAVICON_BADGE_COLORS = {
  approval: "--icon-warning",
  running: "--icon-secondary",
  error: "--icon-error",
  unread: "--bg-brand",
} as const

export function Favicon({
  status,
}: { status?: keyof typeof FAVICON_BADGE_COLORS } = {}) {
  const { favicon } = useBranding()
  const icon = useRef<HTMLLinkElement>(null)
  const theme = useResolvedTheme()
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)")

  useEffect(() => {
    const link = icon.current
    if (!link) return
    link.type = "image/png"
    link.setAttribute("href", favicon)
    if (!status) return

    const image = new Image()
    let timer: number | undefined
    image.onload = () => {
      const canvas = document.createElement("canvas")
      canvas.width = canvas.height = 32
      const context = canvas.getContext("2d")
      if (!context) return
      context.drawImage(image, 0, 0, 32, 32)
      const bird = canvas.toDataURL()
      const styles = getComputedStyle(document.documentElement)
      const fill = styles.getPropertyValue(FAVICON_BADGE_COLORS[status]).trim()
      const stroke = styles.getPropertyValue("--bg-surface-level-1").trim()
      const frame = (opacity: number) =>
        `data:image/svg+xml,${encodeURIComponent(`<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><image href="${bird}" width="32" height="32"/><circle cx="24.5" cy="24.5" r="6" fill="${fill}" stroke="${stroke}" stroke-width="2" opacity="${opacity}"/></svg>`)}`
      const bright = frame(1)
      link.type = "image/svg+xml"
      link.href = bright
      if (status === "running" && !reduceMotion) {
        const dim = frame(0.25)
        let lit = true
        const blink = () => {
          lit = !lit
          link.href = lit ? bright : dim
          timer = window.setTimeout(blink, 1000)
        }
        timer = window.setTimeout(blink, 1000)
      }
    }
    image.src = favicon
    return () => {
      image.onload = null
      window.clearInterval(timer)
    }
  }, [favicon, reduceMotion, status, theme])

  return <link ref={icon} rel="icon" type="image/png" href={favicon} />
}
