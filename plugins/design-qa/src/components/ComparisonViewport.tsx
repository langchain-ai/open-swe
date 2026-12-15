import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
} from "@langchain/macaw-components/Dialog"
import { GroupedTabs } from "@langchain/macaw-components/GroupedTabs"
import { IconButton } from "@langchain/macaw-components/IconButton"
import { Text } from "@langchain/macaw-components/Text"
import { cn } from "@langchain/macaw-components/utils/cn"
import { ArrowsOutIcon } from "@phosphor-icons/react/dist/ssr/ArrowsOut"
import { FrameCornersIcon } from "@phosphor-icons/react/dist/ssr/FrameCorners"
import { MagnifyingGlassMinusIcon } from "@phosphor-icons/react/dist/ssr/MagnifyingGlassMinus"
import { MagnifyingGlassPlusIcon } from "@phosphor-icons/react/dist/ssr/MagnifyingGlassPlus"
import { XIcon } from "@phosphor-icons/react/dist/ssr/X"
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type MouseEvent,
  type PointerEvent,
  type ReactNode,
} from "react"

type Zoom = "fit" | number
interface Point {
  x: number
  y: number
}
interface Gesture {
  pointerId: number
  element: HTMLDivElement
  client: Point
  scroll: Point
}

export function usePanGesture(
  canPan: boolean,
  onPan?: (viewport: HTMLDivElement) => void
) {
  const gesture = useRef<Gesture | null>(null)
  const dragged = useRef(false)
  const [dragging, setDragging] = useState(false)

  function cancelPan() {
    const current = gesture.current
    if (!current) return
    gesture.current = null
    setDragging(false)
    if (current.element.hasPointerCapture(current.pointerId))
      current.element.releasePointerCapture(current.pointerId)
  }

  function finish(event: PointerEvent<HTMLDivElement>) {
    if (gesture.current?.pointerId === event.pointerId) cancelPan()
  }

  return {
    dragging,
    cancelPan,
    handlers: {
      onClickCapture(event: MouseEvent<HTMLDivElement>) {
        if (
          !dragged.current ||
          event.detail === 0 ||
          !(event.target instanceof Node) ||
          !event.currentTarget.contains(event.target)
        )
          return
        event.preventDefault()
        event.stopPropagation()
        dragged.current = false
      },
      onPointerDown(event: PointerEvent<HTMLDivElement>) {
        if (
          event.button !== 0 ||
          gesture.current ||
          !(event.target instanceof Element) ||
          !event.currentTarget.contains(event.target)
        )
          return
        dragged.current = false
        if (!canPan) return
        if (
          event.target.closest(
            "button, a, input, select, textarea, [role=slider]"
          ) &&
          !event.target.closest("[data-screenshot]")
        )
          return
        gesture.current = {
          pointerId: event.pointerId,
          element: event.currentTarget,
          client: { x: event.clientX, y: event.clientY },
          scroll: {
            x: event.currentTarget.scrollLeft,
            y: event.currentTarget.scrollTop,
          },
        }
      },
      onPointerMove(event: PointerEvent<HTMLDivElement>) {
        const current = gesture.current
        if (!current || current.pointerId !== event.pointerId) return
        if (!dragged.current) {
          if (
            Math.hypot(
              current.client.x - event.clientX,
              current.client.y - event.clientY
            ) <= 4
          )
            return
          dragged.current = true
          event.currentTarget.focus({ preventScroll: true })
          event.currentTarget.setPointerCapture(event.pointerId)
          setDragging(true)
        }
        event.preventDefault()
        event.currentTarget.scrollLeft =
          current.scroll.x + current.client.x - event.clientX
        event.currentTarget.scrollTop =
          current.scroll.y + current.client.y - event.clientY
        onPan?.(event.currentTarget)
      },
      onPointerUp: finish,
      onPointerCancel: finish,
      onPointerLeave(event: PointerEvent<HTMLDivElement>) {
        if (!event.currentTarget.hasPointerCapture(event.pointerId))
          finish(event)
      },
      onLostPointerCapture: finish,
    },
  }
}

type Side = "before" | "after"
type Preview = "comparison" | Side
interface Pane {
  id: string
  label: string
  content: (onClose?: () => void) => ReactNode
}

interface ComparisonViewportProps {
  width: number
  height: number
  panes: Pane[]
  sides: Record<Side, Pane["content"]>
  layoutControls: ReactNode
  modeControls?: ReactNode
}

/** Screenshot panes that zoom and pan together. */
export function ComparisonViewport({
  width,
  height,
  panes,
  sides,
  layoutControls,
  modeControls,
}: ComparisonViewportProps) {
  const viewports = useRef(new Map<string, HTMLDivElement>())
  const gestureScale = useRef(1)
  const scroll = useRef<Point>({ x: 0, y: 0 })
  const pendingAnchor = useRef<(Point & { offset: Point }) | null>(null)
  const requestedScale = useRef<number | null>(null)
  const opener = useRef<HTMLButtonElement>(null)
  const [expanded, setExpanded] = useState(false)
  const [preview, setPreview] = useState<Preview>("comparison")
  const shownPanes =
    expanded && preview !== "comparison"
      ? [
          {
            id: panes[0]?.id ?? "comparison",
            label: preview === "before" ? "Before" : "After",
            content: sides[preview],
          },
        ]
      : panes
  const [firstViewport, setFirstViewport] = useState<HTMLDivElement | null>(
    null
  )
  const [zoom, setZoom] = useState<Zoom>("fit")
  const [viewport, setViewport] = useState({
    width: 0,
    height: 0,
    paneWidth: 0,
  })
  const paneIds = shownPanes.map((pane) => pane.id).join(":")
  const fitScale = Math.min(
    1,
    (viewport.width || width) / width,
    (viewport.height || height) / height
  )
  const scale = zoom === "fit" ? fitScale : Math.max(fitScale, zoom)
  const canPan =
    width * scale > viewport.width + 1 || height * scale > viewport.height + 1
  const minimumScale = fitScale
  const maximumScale = 4
  const firstPaneId = shownPanes[0]?.id
  const {
    dragging,
    cancelPan,
    handlers: panHandlers,
  } = usePanGesture(canPan, synchronize)
  const registerViewport = useCallback(
    (element: HTMLDivElement | null) => {
      if (firstPaneId !== undefined) {
        if (element) viewports.current.set(firstPaneId, element)
        else viewports.current.delete(firstPaneId)
      }
      setFirstViewport(element)
    },
    [firstPaneId]
  )

  useLayoutEffect(() => {
    const first = firstViewport
    if (!first) return
    const elements = [...viewports.current.values()]
    if (elements.length === 0) return
    const measure = () => {
      const bounds = elements.map((element) => element.getBoundingClientRect())
      const next = {
        width: Math.min(...bounds.map((pane) => pane.width)),
        height: Math.min(...bounds.map((pane) => pane.height)),
        paneWidth: first.getBoundingClientRect().width,
      }
      setViewport((previous) =>
        previous.width === next.width &&
        previous.height === next.height &&
        previous.paneWidth === next.paneWidth
          ? previous
          : next
      )
    }
    measure()
    const observer = new ResizeObserver(measure)
    for (const element of elements)
      observer.observe(element, { box: "border-box" })
    return () => observer.disconnect()
  }, [firstViewport, paneIds])

  useLayoutEffect(() => {
    const anchor = pendingAnchor.current
    for (const element of viewports.current.values()) {
      element.scrollLeft = anchor
        ? anchor.x * scale +
          Math.max(0, (element.clientWidth - width * scale) / 2) -
          anchor.offset.x * element.clientWidth
        : scroll.current.x * scale
      element.scrollTop = anchor
        ? anchor.y * scale +
          Math.max(0, (element.clientHeight - height * scale) / 2) -
          anchor.offset.y * element.clientHeight
        : scroll.current.y * scale
    }
    pendingAnchor.current = null
    requestedScale.current = null
    const first = viewports.current.values().next().value
    if (first)
      scroll.current = {
        x: first.scrollLeft / scale,
        y: first.scrollTop / scale,
      }
  }, [zoom, scale, paneIds, firstViewport, width, height])

  function synchronize(element: HTMLDivElement) {
    scroll.current = {
      x: element.scrollLeft / scale,
      y: element.scrollTop / scale,
    }
    for (const other of viewports.current.values()) {
      if (other === element) continue
      if (Math.abs(other.scrollLeft - element.scrollLeft) > 1)
        other.scrollLeft = element.scrollLeft
      if (Math.abs(other.scrollTop - element.scrollTop) > 1)
        other.scrollTop = element.scrollTop
    }
  }

  const changeZoom = useCallback(
    (next: Zoom, element?: HTMLDivElement, point?: Point) => {
      const target = element ?? viewports.current.values().next().value
      if (next === "fit" || next <= fitScale) {
        pendingAnchor.current = null
        requestedScale.current = null
        scroll.current = { x: 0, y: 0 }
        setZoom("fit")
        return
      }
      const nextScale = Math.min(maximumScale, next)
      if (!Number.isFinite(nextScale) || nextScale === scale) return
      if (target) {
        const source = target.firstElementChild?.firstElementChild
        if (source) {
          const bounds = source.getBoundingClientRect()
          const view = target.getBoundingClientRect()
          const offset = point
            ? {
                x: point.x - view.left - target.clientLeft,
                y: point.y - view.top - target.clientTop,
              }
            : { x: target.clientWidth / 2, y: target.clientHeight / 2 }
          pendingAnchor.current = {
            x: (view.left + target.clientLeft + offset.x - bounds.left) / scale,
            y: (view.top + target.clientTop + offset.y - bounds.top) / scale,
            offset: {
              x: offset.x / target.clientWidth,
              y: offset.y / target.clientHeight,
            },
          }
        }
      }
      requestedScale.current = nextScale
      setZoom(nextScale)
    },
    [fitScale, maximumScale, scale]
  )

  useEffect(() => {
    const elements = [...viewports.current.values()]
    const wheel = (event: WheelEvent) => {
      if (!event.ctrlKey || !(event.currentTarget instanceof HTMLDivElement))
        return
      event.preventDefault()
      const delta =
        event.deltaY *
        (event.deltaMode === 1
          ? 16
          : event.deltaMode === 2
            ? event.currentTarget.clientHeight
            : 1)
      changeZoom(
        (requestedScale.current ?? scale) *
          Math.exp(-Math.max(-100, Math.min(100, delta)) * 0.01),
        event.currentTarget,
        { x: event.clientX, y: event.clientY }
      )
    }
    const start = (event: Event) => {
      event.preventDefault()
      gestureScale.current = 1
    }
    const pinch = (event: Event) => {
      if (
        !(event.currentTarget instanceof HTMLDivElement) ||
        !("scale" in event) ||
        typeof event.scale !== "number" ||
        !(event.scale > 0)
      )
        return
      event.preventDefault()
      const point =
        "clientX" in event &&
        typeof event.clientX === "number" &&
        "clientY" in event &&
        typeof event.clientY === "number"
          ? { x: event.clientX, y: event.clientY }
          : undefined
      changeZoom(
        ((requestedScale.current ?? scale) * event.scale) /
          gestureScale.current,
        event.currentTarget,
        point
      )
      gestureScale.current = event.scale
    }
    for (const element of elements) {
      element.addEventListener("wheel", wheel, { passive: false })
      element.addEventListener("gesturestart", start, { passive: false })
      element.addEventListener("gesturechange", pinch, { passive: false })
    }
    return () => {
      for (const element of elements) {
        element.removeEventListener("wheel", wheel)
        element.removeEventListener("gesturestart", start)
        element.removeEventListener("gesturechange", pinch)
      }
    }
  }, [changeZoom, scale, paneIds, firstViewport])

  function closeComparison() {
    cancelPan()
    setExpanded(false)
    setPreview("comparison")
  }

  const comparison = (
    <div
      className={cn(
        "min-w-0 overflow-hidden border-y border-default bg-surface-level-2",
        expanded && "flex min-h-0 flex-1 flex-col"
      )}
    >
      <div className="flex items-start justify-between gap-space-2 border-b border-default p-space-2">
        <div className="flex min-w-0 flex-wrap items-center gap-x-space-4 gap-y-space-2">
          <div
            role="group"
            aria-label="Zoom"
            className="flex items-center gap-space-1"
          >
            <IconButton
              size="sm"
              color="secondary"
              variant="plain"
              icon={FrameCornersIcon}
              label="Fit to view"
              onClick={() => changeZoom("fit")}
            />
            <IconButton
              size="sm"
              color="secondary"
              variant="plain"
              icon={MagnifyingGlassMinusIcon}
              label="Zoom out"
              disabled={scale <= minimumScale}
              onClick={() => changeZoom(scale / 1.25)}
            />
            <Text
              as="span"
              variant="xs"
              className="min-w-10 text-center text-secondary tabular-nums"
              role="status"
              aria-label="Comparison zoom level"
            >
              {Math.round(scale * 100)}%
            </Text>
            <IconButton
              size="sm"
              color="secondary"
              variant="plain"
              icon={MagnifyingGlassPlusIcon}
              label="Zoom in"
              disabled={scale >= maximumScale}
              onClick={() => changeZoom(scale * 1.25)}
            />
          </div>
          {(!expanded || preview === "comparison") && layoutControls}
          {expanded && (
            <GroupedTabs<Preview>
              size="sm"
              value={preview}
              onChange={setPreview}
              options={[
                { value: "comparison", display: "Compare" },
                { value: "before", display: "Before" },
                { value: "after", display: "After" },
              ]}
            />
          )}
          {(!expanded || preview === "comparison") && modeControls}
        </div>
        <IconButton
          ref={expanded ? undefined : opener}
          size="sm"
          color="secondary"
          variant="plain"
          icon={expanded ? XIcon : ArrowsOutIcon}
          label={expanded ? "Close expanded comparison" : "Expand comparison"}
          onClick={expanded ? closeComparison : () => setExpanded(true)}
        />
      </div>
      <div
        className={cn(
          "grid min-w-0 divide-y divide-default sm:divide-y-0",
          expanded && "min-h-0 flex-1 auto-rows-fr",
          shownPanes.length > 1 && "sm:grid-cols-2 sm:divide-x"
        )}
      >
        {shownPanes.map((pane, index) => (
          <div
            key={pane.id}
            className={cn("min-w-0", expanded && "flex min-h-0 flex-col")}
          >
            <div className="border-b border-default px-space-3 py-space-2 text-xs font-medium text-secondary">
              {pane.label}
            </div>
            <div
              ref={
                index === 0
                  ? registerViewport
                  : (element) => {
                      if (element) viewports.current.set(pane.id, element)
                      else viewports.current.delete(pane.id)
                    }
              }
              role="region"
              aria-label={`${pane.label} screenshot viewport`}
              aria-description={`${canPan ? (expanded ? "Drag to pan, or use Up, Down and Shift + Left/Right. " : "Drag to pan or use the arrow keys to scroll. ") : ""}Pinch or use plus and minus to zoom. Zero fits the screenshot.`}
              tabIndex={0}
              data-pannable={canPan || undefined}
              className={cn(
                expanded && "min-h-0 flex-1",
                "bg-surface-level-3 outline-offset-2 focus-visible:outline-2 focus-visible:outline-[var(--border-focus)]",
                canPan
                  ? cn(
                      "overflow-auto",
                      dragging ? "cursor-grabbing" : "cursor-grab"
                    )
                  : cn("overflow-hidden", expanded && "cursor-zoom-out")
              )}
              style={{
                height: expanded
                  ? undefined
                  : `clamp(180px, ${((viewport.paneWidth || width) * height) / width}px, min(60vh, 560px))`,
                touchAction: canPan ? "none" : "auto",
              }}
              onScroll={(event) => synchronize(event.currentTarget)}
              onKeyDown={(event) => {
                if (
                  event.defaultPrevented ||
                  event.target !== event.currentTarget ||
                  event.ctrlKey ||
                  event.metaKey ||
                  event.altKey
                )
                  return
                if (
                  expanded &&
                  event.shiftKey &&
                  (event.key === "ArrowLeft" || event.key === "ArrowRight")
                ) {
                  event.preventDefault()
                  event.currentTarget.scrollLeft +=
                    event.key === "ArrowLeft" ? -80 : 80
                } else if (event.key === "Escape") {
                  cancelPan()
                } else if (event.key === "0") {
                  event.preventDefault()
                  changeZoom("fit")
                } else if (event.key === "+" || event.key === "=") {
                  event.preventDefault()
                  changeZoom(scale * 1.25)
                } else if (event.key === "-") {
                  event.preventDefault()
                  changeZoom(scale / 1.25)
                }
              }}
              {...panHandlers}
            >
              <div className="grid min-h-full w-max min-w-full place-items-center">
                <div
                  className="relative select-none"
                  style={{ width: width * scale, height: height * scale }}
                >
                  {pane.content(expanded ? closeComparison : undefined)}
                </div>
              </div>
            </div>
          </div>
        ))}
      </div>
    </div>
  )

  return (
    <>
      {!expanded && comparison}
      <Dialog
        open={expanded}
        onOpenChange={(open) => {
          if (!open) closeComparison()
        }}
      >
        <DialogContent
          showClose={false}
          className="h-[calc(100dvh-32px)] max-h-none w-[calc(100vw-32px)]"
          childrenClassName="min-h-0 flex-1 gap-space-3 overflow-hidden p-space-3"
          onOpenAutoFocus={(event) => {
            const first = viewports.current.values().next().value
            if (!first) return
            event.preventDefault()
            first.focus({ preventScroll: true })
          }}
          onCloseAutoFocus={(event) => {
            event.preventDefault()
            opener.current?.focus({ preventScroll: true })
          }}
          onKeyDown={(event) => {
            if (
              event.defaultPrevented ||
              event.shiftKey ||
              event.altKey ||
              event.ctrlKey ||
              event.metaKey ||
              !(event.target instanceof Element) ||
              event.target.closest("[role=slider], input, select, textarea")
            )
              return
            if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return
            event.preventDefault()
            setPreview(event.key === "ArrowLeft" ? "before" : "after")
            viewports.current
              .values()
              .next()
              .value?.focus({ preventScroll: true })
          }}
        >
          <DialogTitle className="sr-only">Screenshot comparison</DialogTitle>
          <DialogDescription className="sr-only">
            Use Left and Right to show Before or After. Drag or use Shift +
            Left/Right in the screenshot pane to pan horizontally. Press Escape
            or click a screenshot to close.
          </DialogDescription>
          {expanded && comparison}
        </DialogContent>
      </Dialog>
    </>
  )
}
