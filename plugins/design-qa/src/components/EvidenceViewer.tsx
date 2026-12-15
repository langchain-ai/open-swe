import { Button } from "@langchain/macaw-components/Button"
import { Card } from "@langchain/macaw-components/Card"
import { Dialog, DialogContent } from "@langchain/macaw-components/Dialog"
import { Text } from "@langchain/macaw-components/Text"
import { GroupedTabs } from "@langchain/macaw-components/GroupedTabs"
import { Slider } from "@langchain/macaw-components/Slider"
import { cn } from "@langchain/macaw-components/utils/cn"
import {
  CaretDownIcon,
  CaretRightIcon,
} from "@langchain/macaw-components/icons"
import { useEffect, useId, useRef, useState, type PointerEvent } from "react"

import {
  StoredCapture,
  type FrontendAnnotation,
  type FrontendScenario,
  type ScenarioShots,
} from "../lib/capture"
import { useImage, useNearViewport, type LoadedImage } from "../lib/media"
import {
  errorMessage,
  isForbidden,
  useMedia,
  useComparisonMode,
  type ComparisonMode,
  type RunMedia,
} from "../lib/queries"
import { ComparisonViewport, usePanGesture } from "./ComparisonViewport"
import { useUsage } from "../lib/usage"

type Side = "before" | "after"

/** Past this many pixels a pair is too heavy to inspect interactively. */
const MAX_PIXELS = 16_000_000

function Screenshot({
  image,
  label,
  annotations = [],
  side,
  pair,
  onClose,
  overlay = false,
}: {
  image: LoadedImage
  label: string
  annotations?: FrontendAnnotation[]
  side?: Side
  pair?: Record<Side, LoadedImage>
  onClose?: () => void
  overlay?: boolean
}) {
  const [original, setOriginal] = useState(false)
  const [preview, setPreview] = useState(side)
  const opener = useRef<HTMLButtonElement>(null)
  const originalViewport = useRef<HTMLDivElement>(null)
  const { dragging, cancelPan, handlers: panHandlers } = usePanGesture(original)

  function closeOriginal() {
    cancelPan()
    setOriginal(false)
  }
  const natural = pair && preview ? pair[preview] : image
  const naturalLabel =
    pair && preview
      ? preview === "before"
        ? "Before screenshot"
        : "After screenshot"
      : label
  const shot = (
    <img
      src={image.url}
      alt={label}
      draggable={false}
      className="block h-auto w-full"
    />
  )
  return (
    <div className="relative">
      {overlay ? (
        shot
      ) : (
        <Button
          ref={opener}
          data-screenshot
          size="sm"
          color="secondary"
          variant="plain"
          aria-label={
            onClose
              ? `Close ${label.toLowerCase()}`
              : `Open ${label.toLowerCase()} at natural size`
          }
          className={cn(
            "block h-auto w-full rounded-none border-0 p-0",
            onClose
              ? "cursor-inherit"
              : "cursor-zoom-in in-[[data-pannable]]:cursor-inherit"
          )}
          onClick={
            onClose ??
            (() => {
              setPreview(side)
              setOriginal(true)
            })
          }
        >
          {shot}
        </Button>
      )}
      {annotations.map((annotation, index) => (
        <div
          key={index}
          role="img"
          aria-label={`${label}: ${annotation.title}`}
          className={cn(
            "pointer-events-none absolute border-2",
            annotation.severity === "error" ? "border-error" : "border-warning"
          )}
          style={{
            left: `${(annotation.x / image.width) * 100}%`,
            top: `${(annotation.y / image.height) * 100}%`,
            width: `${(annotation.width / image.width) * 100}%`,
            height: `${(annotation.height / image.height) * 100}%`,
          }}
        />
      ))}
      {!overlay && !onClose && original && (
        <Dialog
          open
          onOpenChange={(open) => {
            if (!open) closeOriginal()
          }}
        >
          <DialogContent
            title={`${naturalLabel} · ${natural.width} × ${natural.height}`}
            description={`${pair ? "Use Left and Right to switch screenshots, or Shift + Left/Right to pan horizontally. " : ""}Scroll or drag to pan at natural size. Press Escape or click the image to close.`}
            className="max-h-[calc(100dvh-32px)] w-[calc(100vw-32px)]"
            childrenClassName="min-h-0 gap-space-2 overflow-hidden p-space-3"
            onOpenAutoFocus={(event) => {
              event.preventDefault()
              originalViewport.current?.focus({ preventScroll: true })
            }}
            onCloseAutoFocus={(event) => {
              event.preventDefault()
              opener.current?.focus({ preventScroll: true })
            }}
            onKeyDown={(event) => {
              if (
                !pair ||
                event.defaultPrevented ||
                event.shiftKey ||
                event.altKey ||
                event.ctrlKey ||
                event.metaKey
              )
                return
              if (event.key !== "ArrowLeft" && event.key !== "ArrowRight")
                return
              event.preventDefault()
              setPreview(event.key === "ArrowLeft" ? "before" : "after")
            }}
          >
            {pair && preview && (
              <GroupedTabs<Side>
                size="sm"
                value={preview}
                onChange={setPreview}
                options={[
                  { value: "before", display: "Before" },
                  { value: "after", display: "After" },
                ]}
              />
            )}
            <div
              ref={originalViewport}
              role="region"
              aria-label="Screenshot at natural size"
              tabIndex={0}
              className={cn(
                "min-h-0 overflow-auto bg-surface-level-3 focus-visible:outline-2 focus-visible:outline-[var(--border-focus)]",
                dragging && "cursor-grabbing"
              )}
              onKeyDown={(event) => {
                if (
                  !pair ||
                  event.target !== event.currentTarget ||
                  !event.shiftKey ||
                  event.altKey ||
                  event.ctrlKey ||
                  event.metaKey
                )
                  return
                if (event.key !== "ArrowLeft" && event.key !== "ArrowRight")
                  return
                event.preventDefault()
                event.currentTarget.scrollLeft +=
                  event.key === "ArrowLeft" ? -80 : 80
              }}
              {...panHandlers}
            >
              <Button
                data-screenshot
                size="sm"
                color="secondary"
                variant="plain"
                aria-label={`Close ${naturalLabel.toLowerCase()}`}
                className={cn(
                  "block h-auto rounded-none border-0 p-0 select-none",
                  dragging ? "cursor-grabbing" : "cursor-zoom-out"
                )}
                style={{ width: natural.width }}
                onClick={closeOriginal}
              >
                <img
                  src={natural.url}
                  alt={`${naturalLabel} at natural size`}
                  width={natural.width}
                  height={natural.height}
                  draggable={false}
                  className="block max-w-none"
                />
              </Button>
            </div>
          </DialogContent>
        </Dialog>
      )}
    </div>
  )
}

interface EvidenceViewerProps {
  media: RunMedia
  scenario: FrontendScenario
  /** The pair to compare: the scenario's light or dark screenshots. */
  shots: ScenarioShots
  annotation?: FrontendAnnotation
  onClearAnnotation?: () => void
}

/** A scenario's screenshots, read once the card comes near the screen. */
export function EvidenceViewer(props: EvidenceViewerProps) {
  const { scenario } = props
  const [container, near] = useNearViewport<HTMLDivElement>()
  return (
    <div ref={container} className="min-w-0">
      {near ? (
        <LoadedEvidence {...props} />
      ) : (
        <div
          className="flex min-h-[180px] items-center justify-center text-sm text-secondary"
          style={{
            aspectRatio: `${scenario.width ?? 900} / ${scenario.height ?? 560}`,
            maxHeight: "min(60vh, 560px)",
          }}
        >
          Loading screenshots…
        </div>
      )}
    </div>
  )
}

function pairError(before: LoadedImage, after: LoadedImage): string | null {
  if (before.width !== after.width || before.height !== after.height)
    return "Screenshots have different dimensions. Capture both at the same viewport."
  if (before.width * before.height > MAX_PIXELS)
    return "Screenshots are too large for interactive inspection."
  return null
}

function LoadedEvidence({
  media,
  scenario,
  shots,
  annotation,
  onClearAnnotation,
}: EvidenceViewerProps) {
  const { mode, setMode } = useComparisonMode()
  const [hintsOpen, setHintsOpen] = useState(false)
  const hintsId = useId()
  const [showHints, setShowHints] = useState(true)
  const annotationKey = annotation ? JSON.stringify(annotation) : null
  const [hiddenAnnotation, setHiddenAnnotation] = useState<string | null>(null)
  const selectedAnnotation =
    hiddenAnnotation === annotationKey ? undefined : annotation
  const notes = annotation ? [annotation] : scenario.annotations
  const annotations = annotation
    ? selectedAnnotation
      ? [selectedAnnotation]
      : []
    : showHints
      ? scenario.annotations
      : []
  const hintsVisible = annotations.length > 0
  const record = useUsage()
  const [swipe, setSwipe] = useState(50)
  const [opacity, setOpacity] = useState(50)
  const beforeFile = useMedia(media, shots.before)
  const afterFile = useMedia(media, shots.after)
  const before = useImage(beforeFile.data)
  const after = useImage(afterFile.data)
  const failed = beforeFile.error ?? afterFile.error
  const other = StoredCapture.shots(
    scenario,
    shots.theme === "dark" ? "light" : "dark"
  )
  const shown = Boolean(before.image && after.image)
  useMedia(media, other.before, shown)
  useMedia(media, other.after, shown)

  function moveDivider(event: PointerEvent<HTMLDivElement>) {
    const bounds = event.currentTarget.parentElement?.getBoundingClientRect()
    if (bounds?.width)
      setSwipe(
        Math.round(
          Math.max(
            0,
            Math.min(100, ((event.clientX - bounds.left) / bounds.width) * 100)
          )
        )
      )
  }

  if (failed)
    return (
      <div className="flex flex-col gap-space-2 p-space-4">
        <p role="alert" className="text-sm text-error-secondary">
          {isForbidden(failed)
            ? "Screenshots are unavailable. Check your GitHub access to langchainplus and the app’s repository grant."
            : "Could not load screenshots: " + errorMessage(failed)}
        </p>
      </div>
    )
  if (!shots.before || !shots.after) {
    const single = shots.after ? after : before
    return (
      <div className="flex flex-col gap-space-3 p-space-4 text-sm text-secondary">
        <p>
          {scenario.error ??
            "No paired screenshots. This state has not been visually compared."}
        </p>
        {(shots.before || shots.after) && (
          <figure>
            <figcaption className="mb-space-2 text-xs">
              {shots.after ? "PR state only" : "Base state only"}. No pixel
              comparison available.
            </figcaption>
            {single.image ? (
              <Screenshot
                image={single.image}
                label={
                  shots.after
                    ? "PR interaction state"
                    : "Base interaction state"
                }
              />
            ) : (
              <p role="status" className="text-xs">
                {single.error ?? "Loading screenshot…"}
              </p>
            )}
          </figure>
        )}
      </div>
    )
  }
  const decodeError = before.error ?? after.error
  const mismatch =
    before.image && after.image ? pairError(before.image, after.image) : null
  if (decodeError || mismatch)
    return (
      <p role="alert" className="p-space-4 text-sm text-error-secondary">
        {decodeError ?? mismatch}
      </p>
    )
  if (!before.image || !after.image)
    return (
      <p role="status" className="p-space-4 text-sm text-secondary">
        Loading screenshots…
      </p>
    )

  const pair = { before: before.image, after: after.image }
  const screenshot = (side: Side, onClose?: () => void) => (
    <Screenshot
      image={pair[side]}
      label={side === "before" ? "Before screenshot" : "After screenshot"}
      annotations={annotations}
      side={side}
      pair={pair}
      onClose={onClose}
    />
  )
  const combined = (onClose?: () => void) => (
    <div className="relative isolate">
      {screenshot("after", onClose)}
      <div
        inert
        className="pointer-events-none absolute inset-0"
        style={
          mode === "swipe"
            ? { clipPath: `inset(0 ${100 - swipe}% 0 0)` }
            : { opacity: 1 - opacity / 100 }
        }
      >
        <Screenshot
          image={pair.before}
          label="Before screenshot"
          annotations={annotations}
          overlay
        />
      </div>
      {mode === "swipe" && (
        <div
          role="slider"
          aria-label="Before after divider"
          aria-orientation="horizontal"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={swipe}
          aria-valuetext={`${swipe}% before, ${100 - swipe}% after`}
          tabIndex={0}
          aria-description="Use arrow keys to move the divider, Shift for larger steps, and Home or End to reveal one screenshot."
          className="group absolute inset-y-0 w-6 -translate-x-1/2 cursor-col-resize touch-none outline-none before:absolute before:inset-y-0 before:left-1/2 before:-translate-x-1/2 before:border-l-2 before:border-brand hover:before:border-l-4"
          style={{ left: `${swipe}%` }}
          onPointerDown={(event) => {
            if (event.button !== 0) return
            event.preventDefault()
            event.stopPropagation()
            event.currentTarget.focus({ preventScroll: true })
            event.currentTarget.setPointerCapture(event.pointerId)
            moveDivider(event)
          }}
          onPointerMove={(event) => {
            if (!event.currentTarget.hasPointerCapture(event.pointerId)) return
            event.stopPropagation()
            moveDivider(event)
          }}
          onPointerUp={(event) => {
            event.stopPropagation()
            if (event.currentTarget.hasPointerCapture(event.pointerId))
              event.currentTarget.releasePointerCapture(event.pointerId)
          }}
          onPointerCancel={(event) => {
            if (event.currentTarget.hasPointerCapture(event.pointerId))
              event.currentTarget.releasePointerCapture(event.pointerId)
          }}
          onKeyDown={(event) => {
            if (event.ctrlKey || event.metaKey || event.altKey) return
            const step = event.shiftKey ? 10 : 1
            let next: number
            if (event.key === "ArrowLeft" || event.key === "ArrowDown")
              next = swipe - step
            else if (event.key === "ArrowRight" || event.key === "ArrowUp")
              next = swipe + step
            else if (event.key === "Home") next = 0
            else if (event.key === "End") next = 100
            else return
            event.preventDefault()
            event.stopPropagation()
            setSwipe(Math.max(0, Math.min(100, next)))
          }}
        >
          <span
            aria-hidden="true"
            className="absolute top-1/2 left-1/2 flex h-8 w-6 -translate-x-1/2 -translate-y-1/2 items-center justify-center rounded-sm border border-brand bg-surface-level-2 text-primary group-focus-visible:outline-2 group-focus-visible:outline-offset-2 group-focus-visible:outline-[var(--border-focus)]"
          >
            ↔
          </span>
        </div>
      )}
    </div>
  )

  return (
    <div role="region" aria-label="Visual comparison" className="min-w-0">
      <ComparisonViewport
        width={pair.before.width}
        height={pair.before.height}
        panes={
          mode === "split"
            ? [
                {
                  id: "before",
                  label: "Before",
                  content: (close) => screenshot("before", close),
                },
                {
                  id: "after",
                  label: "After",
                  content: (close) => screenshot("after", close),
                },
              ]
            : [
                {
                  id: "comparison",
                  label: mode === "swipe" ? "Before / After" : "Before + After",
                  content: combined,
                },
              ]
        }
        sides={{
          before: (close) => screenshot("before", close),
          after: (close) => screenshot("after", close),
        }}
        layoutControls={
          <GroupedTabs<ComparisonMode>
            size="sm"
            value={mode}
            onChange={(next) => {
              if (next === mode) return
              record(`compare_${next}`)
              setMode(next)
            }}
            options={[
              { value: "split", display: "2-up" },
              { value: "swipe", display: "Swipe" },
              { value: "onion", display: "Onion Skin" },
            ]}
          />
        }
        modeControls={
          mode === "onion" && (
            <div className="flex w-48 max-w-full items-center gap-space-2 text-xs text-secondary">
              <span className="shrink-0">After opacity</span>
              <Slider
                aria-label="After opacity"
                className="flex-1"
                min={0}
                max={100}
                value={opacity}
                onChange={(next) =>
                  setOpacity(Array.isArray(next) ? (next[0] ?? 50) : next)
                }
              />
              <span className="w-8 text-right tabular-nums">{opacity}%</span>
            </div>
          )
        }
      />
      {notes.length > 0 && (
        <div className="px-space-3 py-space-2">
          <div className="flex flex-wrap items-center justify-between gap-space-2">
            <Button
              size="sm"
              color="secondary"
              variant="plain"
              leftDecorator={hintsOpen ? CaretDownIcon : CaretRightIcon}
              aria-label={`Review hints (${notes.length})`}
              aria-expanded={hintsOpen}
              aria-controls={hintsId}
              onClick={() => setHintsOpen(!hintsOpen)}
            >
              Review hints ({notes.length})
            </Button>
            <Button
              size="sm"
              color="secondary"
              variant="plain"
              onClick={() => {
                setShowHints(!hintsVisible)
                setHiddenAnnotation(hintsVisible ? annotationKey : null)
                if (hintsVisible) onClearAnnotation?.()
              }}
            >
              {hintsVisible ? "Hide highlights" : "Show highlights"}
            </Button>
          </div>
          <div id={hintsId} hidden={!hintsOpen}>
            <ul className="flex flex-col gap-space-1 px-space-2 pt-space-2">
              {notes.map((note, index) => (
                <li key={index}>
                  <Text variant="xs" className="text-secondary">
                    <span className="font-medium text-primary">
                      {note.title}
                    </span>
                    {note.body && ": " + note.body}
                  </Text>
                </li>
              ))}
            </ul>
          </div>
        </div>
      )}
      {(scenario.before_video_url || scenario.after_video_url) && (
        <Card className="m-space-3 grid gap-space-3 p-space-3 sm:grid-cols-2">
          {scenario.before_video_url && (
            <Recording
              media={media}
              label="Before"
              name={scenario.before_video_url}
            />
          )}
          {scenario.after_video_url && (
            <Recording
              media={media}
              label="After"
              name={scenario.after_video_url}
            />
          )}
        </Card>
      )}
    </div>
  )
}

function Recording({
  media,
  label,
  name,
}: {
  media: RunMedia
  label: string
  name: string
}) {
  const file = useMedia(media, name)
  const video = useRef<HTMLVideoElement>(null)
  const blob = file.data
  useEffect(() => {
    const element = video.current
    if (!blob || !element) return
    const url = URL.createObjectURL(blob)
    element.src = url
    return () => {
      element.removeAttribute("src")
      URL.revokeObjectURL(url)
    }
  }, [blob])
  return (
    <figure>
      <figcaption className="mb-space-2 text-xs text-secondary">
        {label} recording
      </figcaption>
      <video
        ref={video}
        controls
        preload="metadata"
        hidden={!blob}
        className="w-full rounded-sm"
      />
      {!blob && (
        <p role="status" className="text-xs text-secondary">
          {file.error
            ? `Could not load the recording: ${errorMessage(file.error)}`
            : "Loading recording…"}
        </p>
      )}
    </figure>
  )
}
