import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
  useSyncExternalStore,
} from "react"
import { createPortal } from "react-dom"
import { Kbd } from "@langchain/macaw-components/Kbd"
import { ArrowLeftIcon } from "@phosphor-icons/react/dist/ssr/ArrowLeft"
import { ArrowRightIcon } from "@phosphor-icons/react/dist/ssr/ArrowRight"
import { IconButton } from "@langchain/macaw-components/IconButton"
import { SidebarSimpleIcon } from "@phosphor-icons/react/dist/ssr/SidebarSimple"

import {
  DesktopShortcutKey,
  isHotkeySuppressed,
  isTypingContext,
  isTypingSafeShortcut,
  shortcutPlatform,
  useShortcutLabel,
} from "@/lib/hotkeys"
import { useDesktopShortcutOverride } from "@/lib/desktopShortcuts"
import { cn } from "@/lib/utils"

const STORAGE_WIDTH = "open-swe.sidebar.width"
const STORAGE_COLLAPSED = "open-swe.sidebar.collapsed"

export const SIDEBAR_DEFAULT_WIDTH = 260
export const SIDEBAR_MIN_WIDTH = 200
export const SIDEBAR_MAX_WIDTH = 420
const SIDEBAR_AUTO_COLLAPSE_WIDTH = 1050

function readStoredWidth(): number {
  if (typeof window === "undefined") return SIDEBAR_DEFAULT_WIDTH
  const raw = window.localStorage.getItem(STORAGE_WIDTH)
  const parsed = raw ? Number(raw) : NaN
  if (!Number.isFinite(parsed)) return SIDEBAR_DEFAULT_WIDTH
  return Math.min(SIDEBAR_MAX_WIDTH, Math.max(SIDEBAR_MIN_WIDTH, parsed))
}

function readStoredCollapsed(): boolean {
  if (typeof window === "undefined") return false
  return window.localStorage.getItem(STORAGE_COLLAPSED) === "1"
}

export function useSidebarLayout() {
  const [width, setWidthState] = useState<number>(() => readStoredWidth())
  const [desktopCollapsed, setDesktopCollapsed] = useState<boolean>(() =>
    readStoredCollapsed()
  )
  const [viewport, setViewport] = useState(() => ({
    narrow:
      typeof window !== "undefined" &&
      window.innerWidth < SIDEBAR_AUTO_COLLAPSE_WIDTH,
    collapsed: true,
  }))
  const collapsed = viewport.narrow ? viewport.collapsed : desktopCollapsed

  useEffect(() => {
    const abort = new AbortController()
    window.addEventListener(
      "resize",
      () => {
        const narrow = window.innerWidth < SIDEBAR_AUTO_COLLAPSE_WIDTH
        setViewport((current) =>
          current.narrow === narrow ? current : { narrow, collapsed: true }
        )
      },
      { signal: abort.signal }
    )
    return () => abort.abort()
  }, [])

  const setWidth = useCallback((next: number) => {
    const clamped = Math.min(
      SIDEBAR_MAX_WIDTH,
      Math.max(SIDEBAR_MIN_WIDTH, next)
    )
    setWidthState(clamped)
    window.localStorage.setItem(STORAGE_WIDTH, String(clamped))
  }, [])

  const setCollapsedForPage = useCallback(
    (next: boolean) => {
      if (viewport.narrow) {
        setViewport((current) => ({ ...current, collapsed: next }))
      } else {
        setDesktopCollapsed(next)
      }
    },
    [viewport.narrow]
  )

  const setCollapsed = useCallback(
    (next: boolean) => {
      setCollapsedForPage(next)
      if (!viewport.narrow) {
        window.localStorage.setItem(STORAGE_COLLAPSED, next ? "1" : "0")
      }
    },
    [setCollapsedForPage, viewport.narrow]
  )

  const toggle = useCallback(
    () => setCollapsed(!collapsed),
    [collapsed, setCollapsed]
  )

  const [peeking, setPeeking] = useState(false)

  const closeOnMobile = useCallback(() => {
    if (typeof window === "undefined") return
    setPeeking(false)
    // State-only: don't persist, so the desktop collapsed preference is preserved.
    if (window.matchMedia("(max-width: 767px)").matches) {
      setViewport((current) => ({ ...current, collapsed: true }))
    }
  }, [])

  return {
    width,
    collapsed,
    setWidth,
    setCollapsed,
    /** For a page that wants the room while it is open; the stored preference is untouched. */
    setCollapsedForPage,
    toggle,
    /** Whether the collapsed sidebar is shown over the page from the window edge. */
    peeking,
    setPeeking,
    /** After navigating from a sidebar that covers the page, uncovers it. */
    closeOnMobile,
  }
}

export type SidebarLayout = ReturnType<typeof useSidebarLayout>

// Shares the single sidebar-layout instance with page content so it can react
// to the collapsed state (e.g. clear room for the fixed collapse toggle).
const SidebarLayoutContext = createContext<SidebarLayout | null>(null)

export function SidebarLayoutProvider({
  value,
  children,
}: {
  value: SidebarLayout
  children: React.ReactNode
}) {
  return (
    <SidebarLayoutContext.Provider value={value}>
      {children}
    </SidebarLayoutContext.Provider>
  )
}

export function useSidebarCollapsed(): boolean {
  return useContext(SidebarLayoutContext)?.collapsed ?? false
}

// Full sidebar controls (collapse/expand) for pages that want to drive the nav,
// e.g. the review detail page collapsing it by default. Null outside the provider.
export function useSidebarControls(): SidebarLayout | null {
  return useContext(SidebarLayoutContext)
}

/**
 * Shows the collapsed sidebar over the page while a mouse rests
 * on the window's left edge, and hides it once the pointer has been away for a
 * moment. A menu, dialog or text field in use inside it, or a drag that started
 * in it, keeps it open.
 */
class SidebarPeek {
  static readonly OPEN_DELAY_MS = 200
  static readonly CLOSE_DELAY_MS = 250
  static readonly HOLDS =
    'input, textarea, [contenteditable="true"], [role="menu"], [role="dialog"], [role="alertdialog"], [role="listbox"]'

  private panel: HTMLElement | null = null
  private open = false
  private timer: ReturnType<typeof setTimeout> | undefined
  private pointerInside = false
  private focusInside = false
  private pressing = false
  private dragging = false
  private pressedInside = false

  constructor(private readonly onOpenChange: (open: boolean) => void) {}

  enterEdge(event: React.PointerEvent) {
    if (this.open || event.pointerType !== "mouse" || event.buttons !== 0) {
      return
    }
    this.schedule(SidebarPeek.OPEN_DELAY_MS, () => {
      this.open = true
      this.pointerInside = true
      this.onOpenChange(true)
    })
  }

  leaveEdge() {
    if (!this.open) this.cancel()
  }

  attach(panel: HTMLElement | null) {
    this.panel = panel
  }

  enterPanel() {
    this.pointerInside = true
    this.pressing = false
    this.settle()
  }

  leavePanel(event: React.PointerEvent) {
    this.pointerInside = false
    this.pressing = event.buttons !== 0
    this.settle()
  }

  /** A native drag sends no pointer events until it ends, so it is held separately. */
  dragFromPanel(event: React.DragEvent) {
    if (event.defaultPrevented) return
    this.dragging = true
    this.settle()
  }

  focusPanel(focused: boolean) {
    this.focusInside = focused
    this.settle()
  }

  pressPanel() {
    this.pressedInside = true
  }

  /** Window listeners for an open peek; returns their removal, which also resets it. */
  listen(): () => void {
    const abort = new AbortController()
    const { signal } = abort
    window.addEventListener(
      "pointerdown",
      () => {
        const inside = this.pressedInside
        this.pressedInside = false
        if (!inside && !this.held()) this.close()
      },
      { signal }
    )
    window.addEventListener(
      "pointerup",
      () => {
        if (!this.pressing) return
        this.pressing = false
        this.settle()
      },
      { signal }
    )
    window.addEventListener(
      "dragend",
      (event) => {
        if (!this.dragging) return
        this.dragging = false
        this.pressing = false
        this.pointerInside = this.covers(event.clientX, event.clientY)
        this.settle()
      },
      { capture: true, signal }
    )
    // Capture runs before an open menu's own Escape handling closes it.
    window.addEventListener(
      "keydown",
      (event) => {
        if (event.key === "Escape" && !this.held()) this.close()
      },
      { capture: true, signal }
    )
    return () => {
      abort.abort()
      this.reset()
    }
  }

  reset() {
    this.pointerInside = false
    this.focusInside = false
    this.pressing = false
    this.dragging = false
    this.pressedInside = false
    this.close()
  }

  private close() {
    this.cancel()
    if (!this.open) return
    this.open = false
    this.onOpenChange(false)
  }

  private settle() {
    if (!this.open) return
    if (this.kept()) this.cancel()
    else if (this.timer === undefined) {
      this.schedule(SidebarPeek.CLOSE_DELAY_MS, () => {
        if (!this.kept()) this.close()
      })
    }
  }

  private kept() {
    return this.pointerInside || this.pressing || this.dragging || this.held()
  }

  private covers(x: number, y: number) {
    const rect = this.panel?.getBoundingClientRect()
    return (
      rect !== undefined &&
      x >= rect.left &&
      x < rect.right &&
      y >= rect.top &&
      y < rect.bottom
    )
  }

  private held() {
    return (
      this.focusInside &&
      document.activeElement?.closest(SidebarPeek.HOLDS) != null
    )
  }

  private schedule(delay: number, run: () => void) {
    this.cancel()
    this.timer = setTimeout(() => {
      this.timer = undefined
      run()
    }, delay)
  }

  private cancel() {
    clearTimeout(this.timer)
    this.timer = undefined
  }
}

interface SidebarFrameProps {
  width: number
  setWidth: (next: number) => void
  collapsed: boolean
  toggle: () => void
  peeking: boolean
  setPeeking: (next: boolean) => void
  className?: string
  historyControls?: boolean
  hidden?: boolean
  renderHeader?: (controls: React.ReactNode) => React.ReactNode
  children: React.ReactNode
}

export function SidebarFrame({
  width,
  setWidth,
  collapsed,
  toggle,
  peeking,
  setPeeking,
  className,
  historyControls = true,
  hidden = false,
  renderHeader,
  children,
}: SidebarFrameProps) {
  const isDesktop =
    typeof window !== "undefined" && Boolean(window.openSweDesktop)
  // Only the desktop app: in a browser the viewport's left edge often belongs
  // to the browser's own hover-revealed tab sidebar.
  const peekable = isDesktop && collapsed && !hidden
  const [peek] = useState(() => new SidebarPeek(setPeeking))
  const overlaid = peekable && peeking
  useEffect(() => {
    if (!peekable) return
    return () => peek.reset()
  }, [peek, peekable])
  useEffect(() => {
    if (!overlaid) return
    return peek.listen()
  }, [peek, overlaid])
  // Rendered by the root layout in the same commit, so it exists once mounted.
  const [controlsHost, setControlsHost] = useState<Element | null>(null)
  useEffect(() => {
    if (!isDesktop) return
    // oxlint-disable-next-line react/set-state-in-effect
    setControlsHost(document.querySelector("[data-desktop-window-controls]"))
  }, [isDesktop])
  const inlineControls = Boolean(renderHeader && !hidden && !collapsed)
  const controls = isDesktop && (
    <WindowControls
      collapsed={collapsed}
      toggle={hidden ? undefined : toggle}
      historyControls={historyControls}
      raised={overlaid}
      inline={inlineControls}
      alignWithHeader={Boolean(renderHeader && !hidden)}
    />
  )
  const windowControls =
    !inlineControls && controlsHost && createPortal(controls, controlsHost)

  if (hidden) return windowControls

  if (collapsed && !overlaid) {
    if (isDesktop) {
      return (
        <>
          {peekable && (
            <div
              aria-hidden
              data-sidebar-peek-edge=""
              onPointerEnter={(event) => peek.enterEdge(event)}
              onPointerLeave={() => peek.leaveEdge()}
              onPointerDown={() => peek.leaveEdge()}
              className="group fixed top-11 bottom-0 left-0 z-sidebar w-4"
            >
              <div className="pointer-events-none absolute inset-y-0 left-0 border-l-2 border-transparent transition-colors duration-normal group-hover:border-default" />
            </div>
          )}
          {windowControls}
        </>
      )
    }
    return createPortal(
      <IconButton
        icon={SidebarSimpleIcon}
        label="Expand sidebar"
        color="secondary"
        variant="plain"
        size="sm"
        onClick={toggle}
        className="fixed top-2 left-[calc(env(safe-area-inset-left)+0.5rem)] z-sidebar size-7"
      />,
      document.body
    )
  }

  // A peek floats over the page without a title-bar drag region, so the
  // pointer stays inside it on its way to the header's controls. It is the
  // same element as the docked sidebar, so pinning it keeps its state.
  return (
    <aside
      data-sidebar-frame={overlaid ? undefined : ""}
      data-sidebar-peek={overlaid ? "" : undefined}
      data-no-drag={overlaid ? "" : undefined}
      ref={overlaid ? (node) => peek.attach(node) : undefined}
      style={{ width }}
      onPointerEnter={overlaid ? () => peek.enterPanel() : undefined}
      onPointerLeave={overlaid ? (event) => peek.leavePanel(event) : undefined}
      onPointerDown={overlaid ? () => peek.pressPanel() : undefined}
      onDragStart={overlaid ? (event) => peek.dragFromPanel(event) : undefined}
      onFocus={overlaid ? () => peek.focusPanel(true) : undefined}
      onBlur={overlaid ? () => peek.focusPanel(false) : undefined}
      className={cn(
        // Navigation chrome: rows and labels are clicked, never selected.
        "flex h-app flex-col pb-safe select-none",
        overlaid
          ? [
              "fixed top-0 left-0 z-pane shadow-lg",
              "motion-safe:duration-normal motion-safe:ease-out motion-safe:animate-in motion-safe:fade-in-0 motion-safe:slide-in-from-left-4",
            ]
          : [
              "relative shrink-0",
              // On a phone it takes the screen; in a narrow desktop window it
              // keeps its width over the page, like a peek.
              isDesktop
                ? "max-md:fixed max-md:top-0 max-md:left-0 max-md:z-pane max-md:shadow-lg"
                : "max-md:fixed max-md:inset-0 max-md:z-pane max-md:!w-full",
              "max-md:duration-normal max-md:ease-out max-md:animate-in max-md:fade-in-0 max-md:slide-in-from-left-4",
            ],
        className
      )}
    >
      {renderHeader?.(inlineControls ? controls : null)}
      {children}
      {!overlaid && (
        <div className="max-md:hidden">
          <ResizeHandle width={width} onResize={setWidth} />
        </div>
      )}
      {windowControls}
    </aside>
  )
}

type KeyboardWithLayout = {
  getLayoutMap: () => Promise<ReadonlyMap<string, string>>
}

/** The desktop sidebar toggle and optional history controls. */
function WindowControls({
  collapsed,
  toggle,
  historyControls,
  raised = false,
  inline,
  alignWithHeader,
}: {
  collapsed: boolean
  toggle?: () => void
  historyControls: boolean
  inline: boolean
  alignWithHeader: boolean
  /** Above a peek; an open sidebar over a narrow window raises them too. */
  raised?: boolean
}) {
  const subscribe = (onChange: () => void) => {
    window.navigation?.addEventListener("currententrychange", onChange)
    return () =>
      window.navigation?.removeEventListener("currententrychange", onChange)
  }
  const canGoBack = useSyncExternalStore(
    subscribe,
    () => window.navigation?.canGoBack ?? true,
    () => false
  )
  const canGoForward = useSyncExternalStore(
    subscribe,
    () => window.navigation?.canGoForward ?? true,
    () => false
  )
  const backOverride = useDesktopShortcutOverride("history-back")
  const forwardOverride = useDesktopShortcutOverride("history-forward")
  const backShortcut = useShortcutLabel(backOverride ?? "mod+[")
  const forwardShortcut = useShortcutLabel(forwardOverride ?? "mod+]")

  useEffect(() => {
    const keyboard = (
      navigator as Navigator & { keyboard?: KeyboardWithLayout }
    ).keyboard
    // Layouts with no unshifted `[` (e.g. Czech, German) match the physical
    // bracket keys. Re-read on every key so a layout switch is picked up.
    let physical: boolean | undefined
    const readLayout = () =>
      keyboard?.getLayoutMap().then(
        (map) => (physical = ![...map.values()].includes("[")),
        () => (physical = undefined)
      )
    void readLayout()
    const onKeyDown = (event: KeyboardEvent) => {
      void readLayout()
      if (
        event.defaultPrevented ||
        event.isComposing ||
        isHotkeySuppressed(event.target)
      )
        return
      const allows = (shortcut: string | undefined) =>
        shortcut &&
        (!isTypingContext(event.target) || isTypingSafeShortcut(shortcut)) &&
        DesktopShortcutKey.matches(event, shortcut)
      if (allows(backOverride)) {
        event.preventDefault()
        window.history.back()
        return
      }
      if (allows(forwardOverride)) {
        event.preventDefault()
        window.history.forward()
        return
      }
      const mod = shortcutPlatform() === "mac" ? event.metaKey : event.ctrlKey
      if (!mod || event.altKey || event.shiftKey) return
      const byCode = physical ?? /[^\x20-\x7e]/.test(event.key)
      const key = byCode ? event.code : event.key
      if (!backOverride && (key === "[" || key === "BracketLeft"))
        window.history.back()
      else if (!forwardOverride && (key === "]" || key === "BracketRight"))
        window.history.forward()
      else return
      event.preventDefault()
    }
    window.addEventListener("keydown", onKeyDown)
    return () => window.removeEventListener("keydown", onKeyDown)
  }, [backOverride, forwardOverride])

  if (!toggle && !historyControls) return null

  return (
    <div
      data-no-drag=""
      data-desktop-header-controls={!inline && alignWithHeader ? "" : undefined}
      className={cn(
        "flex shrink-0 items-center gap-0.5",
        !inline &&
          (alignWithHeader
            ? "fixed top-10 left-17 [.desktop-tabbed_&]:top-[max(0px,2.5rem-var(--desktop-tab-strip-height,40px))]"
            : "fixed top-2 left-[90px] [.desktop-fullscreen_&]:left-[12px]"),
        !inline &&
          (raised
            ? "z-pane"
            : collapsed
              ? "z-sidebar"
              : "z-sidebar max-md:z-pane")
      )}
    >
      {toggle && (
        <IconButton
          icon={SidebarSimpleIcon}
          label={collapsed ? "Expand sidebar" : "Collapse sidebar"}
          color="secondary"
          variant="plain"
          size="sm"
          onClick={toggle}
          className="size-7"
        />
      )}
      {historyControls && (
        <>
          <IconButton
            icon={ArrowLeftIcon}
            label="Back"
            tooltipProps={{
              title: (
                <span className="flex items-center gap-space-2">
                  Back <Kbd>{backShortcut}</Kbd>
                </span>
              ),
            }}
            color="secondary"
            variant="plain"
            size="sm"
            disabled={!canGoBack}
            onClick={() => window.history.back()}
            className="size-7 disabled:bg-transparent"
          />
          <IconButton
            icon={ArrowRightIcon}
            label="Forward"
            tooltipProps={{
              title: (
                <span className="flex items-center gap-space-2">
                  Forward <Kbd>{forwardShortcut}</Kbd>
                </span>
              ),
            }}
            color="secondary"
            variant="plain"
            size="sm"
            disabled={!canGoForward}
            onClick={() => window.history.forward()}
            className="size-7 disabled:bg-transparent"
          />
        </>
      )}
    </div>
  )
}

function ResizeHandle({
  width,
  onResize,
}: {
  width: number
  onResize: (next: number) => void
}) {
  const startRef = useRef<{ x: number; width: number } | null>(null)
  const [dragging, setDragging] = useState(false)

  const onPointerDown = (e: React.PointerEvent<HTMLDivElement>) => {
    e.preventDefault()
    startRef.current = { x: e.clientX, width }
    setDragging(true)
    e.currentTarget.setPointerCapture(e.pointerId)
  }

  const onPointerMove = (e: React.PointerEvent<HTMLDivElement>) => {
    if (!startRef.current) return
    const next = startRef.current.width + (e.clientX - startRef.current.x)
    onResize(next)
  }

  const onPointerUp = (e: React.PointerEvent<HTMLDivElement>) => {
    startRef.current = null
    setDragging(false)
    if (e.currentTarget.hasPointerCapture(e.pointerId)) {
      e.currentTarget.releasePointerCapture(e.pointerId)
    }
  }

  useEffect(() => {
    if (!dragging) return
    const prev = document.body.style.cursor
    document.body.style.cursor = "col-resize"
    return () => {
      document.body.style.cursor = prev
    }
  }, [dragging])

  return (
    <div
      role="separator"
      aria-orientation="vertical"
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={onPointerUp}
      onPointerCancel={onPointerUp}
      className="group absolute top-0 -right-1.5 z-resize-handle h-full w-3 cursor-col-resize touch-none select-none"
    >
      <div
        className={cn(
          "pointer-events-none absolute inset-y-0 right-1/2 border-r border-transparent transition-colors",
          "group-hover:border-default",
          dragging && "border-default"
        )}
      />
    </div>
  )
}

interface SidebarCollapseButtonProps {
  onToggle: () => void
  className?: string
}

export function SidebarCollapseButton({
  onToggle,
  className,
}: SidebarCollapseButtonProps) {
  // On desktop the title bar's WindowControls own the toggle.
  if (typeof window !== "undefined" && window.openSweDesktop) return null
  return (
    <IconButton
      icon={SidebarSimpleIcon}
      label="Collapse sidebar"
      color="secondary"
      variant="plain"
      size="sm"
      onClick={onToggle}
      className={cn("shrink-0", className)}
    />
  )
}
