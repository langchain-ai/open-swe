import { useEffect } from "react"

/** Less than this is browser chrome resizing, not an on-screen keyboard. */
const KEYBOARD_MIN_HEIGHT = 120

/**
 * Fits the app above an on-screen keyboard. Mobile browsers shrink only the
 * visual viewport for it, so an `svh` layout keeps its bottom, the composer's
 * controls included, behind the keys, and iOS pans the header off the top.
 */
export function ViewportSync() {
  useEffect(() => {
    const viewport = window.visualViewport
    if (!viewport) return
    const root = document.documentElement
    const sync = () => {
      const covered = root.clientHeight - viewport.height
      if (viewport.scale > 1 || covered < KEYBOARD_MIN_HEIGHT) {
        root.style.removeProperty("--app-height")
        root.style.removeProperty("--app-safe-bottom")
        return
      }
      root.style.setProperty("--app-height", `${viewport.height}px`)
      root.style.setProperty("--app-safe-bottom", "0px")
      if (window.scrollY || viewport.offsetTop) window.scrollTo(0, 0)
    }
    sync()
    viewport.addEventListener("resize", sync)
    viewport.addEventListener("scroll", sync)
    return () => {
      viewport.removeEventListener("resize", sync)
      viewport.removeEventListener("scroll", sync)
    }
  }, [])
  return null
}
