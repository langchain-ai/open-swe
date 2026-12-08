import { useRef, type RefObject } from "react"

import { ThreadSplit } from "@/features/agents/lib/threadSplit"

export function ThreadPaneDivider({
  layout,
  index,
  weights,
  onResize,
}: {
  layout: RefObject<HTMLDivElement | null>
  index: number
  weights: number[]
  onResize: (widths: string) => void
}) {
  const drag = useRef<{
    start: number
    base: number[]
    current: number[]
  } | null>(null)
  const currentWidths = () =>
    Array.from(
      layout.current?.querySelectorAll(":scope > [data-thread-pane]") ?? [],
      (pane) => pane.getBoundingClientRect().width
    )
  const adjust = (widths: number[], delta: number) => {
    const before = widths[index - 1]
    const after = widths[index]
    if (before === undefined || after === undefined) return widths
    const change = Math.max(
      ThreadSplit.minWidth - before,
      Math.min(after - ThreadSplit.minWidth, delta)
    )
    return widths.map((width, i) =>
      i === index - 1 ? width + change : i === index ? width - change : width
    )
  }
  const save = (widths: number[]) => {
    const total = widths.reduce((sum, width) => sum + width, 0)
    if (total)
      onResize(
        widths.map((width) => Math.round((width * 1000) / total)).join(",")
      )
  }
  return (
    <div
      role="separator"
      aria-label={"Resize thread pane " + (index + 1)}
      aria-orientation="vertical"
      tabIndex={0}
      className="absolute inset-y-0 -left-1 z-resize-handle w-2 cursor-col-resize touch-none hover:border-l hover:border-brand focus-visible:border-l focus-visible:border-brand"
      onPointerDown={(event) => {
        if (event.button !== 0) return
        event.preventDefault()
        event.currentTarget.setPointerCapture(event.pointerId)
        const base = currentWidths()
        drag.current = { start: event.clientX, base, current: base }
      }}
      onPointerMove={(event) => {
        const active = drag.current
        const container = layout.current
        if (
          !active ||
          !container ||
          !event.currentTarget.hasPointerCapture(event.pointerId)
        )
          return
        active.current = adjust(active.base, event.clientX - active.start)
        container.style.setProperty(
          "grid-template-columns",
          ThreadSplit.columns(active.current)
        )
      }}
      onPointerUp={() => {
        const active = drag.current
        drag.current = null
        if (active) save(active.current)
      }}
      onLostPointerCapture={() => {
        if (!drag.current) return
        drag.current = null
        layout.current?.style.setProperty(
          "grid-template-columns",
          ThreadSplit.columns(weights)
        )
      }}
      onKeyDown={(event) => {
        if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return
        event.preventDefault()
        event.stopPropagation()
        save(adjust(currentWidths(), event.key === "ArrowLeft" ? -24 : 24))
      }}
    />
  )
}
