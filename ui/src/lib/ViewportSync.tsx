import { useEffect } from "react"

const KEYBOARD_MIN_HEIGHT = 120

export function ViewportSync() {
  useEffect(() => {
    const viewport = window.visualViewport
    if (!viewport) return
    const root = document.documentElement
    const sync = () => {
      const covered = window.innerHeight - viewport.height
      if (viewport.scale > 1 || covered < KEYBOARD_MIN_HEIGHT) {
        root.style.removeProperty("--app-height")
        root.style.removeProperty("--app-safe-bottom")
        if (viewport.scale <= 1 && (window.scrollY || viewport.offsetTop)) {
          window.scrollTo(0, 0)
        }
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
