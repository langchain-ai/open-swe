import { useQuery } from "@tanstack/react-query"
import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react"
import { CodeView, WorkerPoolContextProvider } from "@pierre/diffs/react"
import type {
  CodeViewHandle,
  CodeViewItem,
  CodeViewReactOptions,
  DiffLineAnnotation,
  LineAnnotation,
  FileDiffLoadedFiles,
  FileDiffMetadata,
  SelectedLineRange,
} from "@pierre/diffs/react"
import type { CodeView as CoreCodeView } from "@pierre/diffs"

import { useResolvedTheme } from "@/lib/theme"
import {
  buildDiffOptions,
  DIFF_VIRTUAL_METRICS,
  DIFF_WORKER_HIGHLIGHTER_OPTIONS,
  DIFF_WORKER_POOL_OPTIONS,
  fileContentsCacheKey,
  hashText,
  useDiffOverflow,
} from "@/features/agents/utils/diffUtils"
import {
  readDiffSelection,
  selectedRangeFromDiff,
} from "@/features/agents/utils/diffSelection"
import { useChatDrafts } from "@/features/reviews/lib/chatDrafts"
import { loadReviewFileContents } from "@/features/reviews/lib/fileContents"
import { toPierreSide } from "@/features/reviews/lib/lineRange"
import { usePendingReview } from "@/features/reviews/lib/usePendingReview"
import {
  SelectionReply,
  pullRequestPassage,
} from "@/features/agents/components/SelectionReply"
import { useAskAboutLines } from "./askAboutLines"
import { ChangesToolbar } from "./ChangesToolbar"
import { DiffScrollbar } from "./DiffScrollbar"
import {
  buildEntries,
  entryNotes,
  filterEntries,
  findEntry,
  groupSteps,
  isRenderable,
  notesSignature,
  type DiffEntry,
  type Note,
  type NoteSources,
  type StepGroup,
} from "./diffEntries"
import { EntriesContext, MarkersContext, StepsContext } from "./entries"
import { FILE_HEADER_HEIGHT, FileHeader } from "./FileHeader"
import { renderNote } from "./notes/NoteView"
import { Overview } from "./Overview"
import { reviewQueries, useFileMarkers, type PullRequestRef } from "./queries"
import { isCollapsed, useReviewPage, type DiffTarget } from "./store"
import { SelectionBar, type TextSelection } from "./SelectionBar"
import {
  StepHeader,
  StepIntro,
  stepItemId,
  WalkthroughEnd,
} from "./StepSection"
import { diffWhitespace } from "./diffWhitespace"
import { FindBar } from "./FindBar"
import { FIND_HIGHLIGHT_CSS, useFindHighlights } from "./findHighlights"
import { useDiffKeys } from "./useDiffKeys"

type Item = CodeViewItem<Note>

/** Pierre's protected hook that hydrates a patch diff with full file contents. */
type LoadsFiles = { loadFilesIfNecessary(): void }

/** Expanded diff instances that already asked for full contents since mounting. */
const hydrating = new WeakSet<object>()

const NO_ITEMS: Array<Item> = []

// A diff row as painted: the line-number gutter sets the grid track, not the 18px code line.
const DIFF_ROW_HEIGHT = 20

// A step's own item is a one-line file whose file-level note is the intro; CSS hides the line.
function stepItem(group: StepGroup): Item {
  const id = stepItemId(group.step.index)
  return {
    id,
    type: "file",
    file: { name: id, contents: " ", cacheKey: id },
    annotations: [{ lineNumber: 0, metadata: { kind: "step" } }],
    version: hashText(`${group.step.title}|${group.step.summary}`),
  }
}

/** An item's version hashes everything it shows, so CodeView repaints only files that changed. */
function useCodeViewItems(
  entries: ReadonlyArray<DiffEntry>,
  steps: ReadonlyMap<number, StepGroup>,
  sources: NoteSources,
  viewed: ReadonlySet<string>,
  flipped: ReadonlySet<string>
): Array<Item> {
  return useMemo(
    () =>
      entries.flatMap((entry, i): Array<Item> => {
        const opens =
          entry.step && entries[i - 1]?.step?.index !== entry.step.index
            ? steps.get(entry.step.index)
            : undefined
        const annotations = entryNotes(entry, sources)
        const collapsed =
          !isRenderable(entry.file) ||
          isCollapsed({ viewed, collapsed: flipped }, entry)
        const hunks = entry.fileDiff.hunks
          .map(
            (hunk) =>
              `${hunk.additionStart},${hunk.additionCount},${hunk.deletionStart},${hunk.deletionCount}`
          )
          .join(";")
        const item: Item = {
          id: entry.id,
          type: "diff",
          fileDiff: entry.fileDiff,
          annotations,
          collapsed,
          version: hashText(
            `${notesSignature(annotations)}|${collapsed}|${entry.file.headSha}|${entry.file.patch?.length ?? 0}|${entry.fileDiff.cacheKey}|${hunks}`
          ),
        }
        return opens ? [stepItem(opens), item] : [item]
      }),
    [entries, steps, sources, viewed, flipped]
  )
}

/** The centre column: the overview, then every file, in one virtualized scroll. */
export const Changes = memo(function Changes({ pr }: { pr: PullRequestRef }) {
  const diff = useQuery(reviewQueries.diff(pr))
  const detailQuery = useQuery(reviewQueries.detail(pr))
  const detail = detailQuery.data
  const conversation = useQuery(reviewQueries.conversation(pr)).data
  const pending = usePendingReview(pr.owner, pr.repo, pr.number)
  const drafts = useChatDrafts()
  const order = useReviewPage((state) => state.order)
  const diffStyle = useReviewPage((state) => state.diffStyle)
  const hideWhitespace = useReviewPage((state) => state.hideWhitespace)
  const viewed = useReviewPage((state) => state.viewed)
  const flipped = useReviewPage((state) => state.collapsed)
  const composer = useReviewPage((state) => state.composer)
  const fileFilter = useReviewPage((state) => state.fileFilter)
  const setComposer = useReviewPage((state) => state.setComposer)
  const setActive = useReviewPage((state) => state.setActive)
  const setWalkthroughToolbar = useReviewPage(
    (state) => state.setWalkthroughToolbar
  )
  const setEntryOrder = useReviewPage((state) => state.setEntryOrder)
  const replyInChat = useReviewPage((state) => state.replyInChat)
  const theme = useResolvedTheme()
  const [storedOverflow] = useDiffOverflow()
  const files = diff.data?.files ?? []
  const overflow =
    files.length > 0 &&
    files.every((file) =>
      /\.(md|markdown|mdown|mkdn|mkd|mdx)$/i.test(file.path)
    )
      ? "wrap"
      : storedOverflow
  const handle = useRef<CodeViewHandle<Note>>(null)
  const containerRef = useRef<HTMLDivElement | null>(null)
  const scrollRef = useRef<HTMLDivElement>(null)
  const [changesToolbar, setChangesToolbar] = useState<HTMLDivElement | null>(
    null
  )
  const changesToolbarHeight = useRef(0)
  const paintFind = useFindHighlights(containerRef)
  const askAboutLines = useAskAboutLines(pr)
  const markers = useFileMarkers(pr)

  const walkthrough = detail?.walkthrough ?? null
  const allEntries = useMemo(() => {
    const built = diff.data
      ? buildEntries(diff.data.files, walkthrough, order)
      : []
    return hideWhitespace
      ? built.map((entry) => ({
          ...entry,
          fileDiff: diffWhitespace.hide(entry.fileDiff),
        }))
      : built
  }, [diff.data, walkthrough, order, hideWhitespace])
  const entries = useMemo(
    () => filterEntries(allEntries, fileFilter),
    [allEntries, fileFilter]
  )
  const entryMap = useMemo(
    () => new Map(entries.map((entry) => [entry.id, entry])),
    [entries]
  )
  const stepGroups = useMemo(() => groupSteps(entries), [entries])
  const stepsByIndex = useMemo(
    () => new Map(stepGroups.map((group) => [group.step.index, group])),
    [stepGroups]
  )
  const stepItems = useMemo(
    () =>
      new Map(stepGroups.map((group) => [stepItemId(group.step.index), group])),
    [stepGroups]
  )
  useEffect(() => setEntryOrder(entries), [entries, setEntryOrder])
  const draftComments = drafts?.comments
  const agentNotes = drafts?.notes
  const sources = useMemo<NoteSources>(
    () => ({
      findings: detail?.findings ?? [],
      threads: conversation?.threads ?? [],
      pending: pending.comments,
      drafts: (draftComments ?? [])
        .filter((draft) => !draft.outcome)
        .map((draft) => draft.proposal),
      agentNotes: (agentNotes ?? [])
        .filter((draft) => !draft.outcome)
        .map((draft) => draft.note),
      composer,
    }),
    [
      detail?.findings,
      conversation?.threads,
      pending.comments,
      draftComments,
      agentNotes,
      composer,
    ]
  )
  const items = useCodeViewItems(
    entries,
    stepsByIndex,
    sources,
    viewed,
    flipped
  )

  const filesByPath = useMemo(
    () => new Map((diff.data?.files ?? []).map((file) => [file.path, file])),
    [diff.data]
  )
  const commentOn = useCallback(
    (id: string, range: SelectedLineRange) => {
      const path = entryMap.get(id)?.file.path
      if (path) setComposer({ path, range })
    },
    [entryMap, setComposer]
  )

  const loadDiffFiles = useCallback(
    async (fileDiff: FileDiffMetadata): Promise<FileDiffLoadedFiles> => {
      const file = filesByPath.get(fileDiff.name)
      if (!file)
        throw new Error(`No file named ${fileDiff.name} in this pull request`)
      const contents = await loadReviewFileContents(
        pr.owner,
        pr.repo,
        pr.number,
        file
      )
      const original = contents.originalContent ?? ""
      const modified = contents.modifiedContent ?? ""
      return {
        oldFile: {
          name: file.previousPath ?? file.path,
          contents: original,
          cacheKey: fileContentsCacheKey(file.path, "old", original),
        },
        newFile: {
          name: file.path,
          contents: modified,
          cacheKey: fileContentsCacheKey(file.path, "new", modified),
        },
      }
    },
    [filesByPath, pr]
  )

  const options = useMemo<CodeViewReactOptions<Note>>(() => {
    const base = buildDiffOptions(diffStyle, overflow, theme)
    return {
      ...base,
      // FileHeader draws its own rule; rows are pinned to the gutter's height so measured = laid out.
      // Step items are the only plain files. Hide their gutter and placeholder line.
      unsafeCSS: `${base.unsafeCSS}${FIND_HIGHLIGHT_CSS}
        [data-diffs-header]{border-bottom:0 !important}
        [data-diffs-header][data-change-type][data-sticky]{top:var(--review-changes-toolbar-height,0px)}
        [data-diffs-header]:not([data-change-type]){position:static !important}
        pre[data-file]{background:var(--bg-surface-level-1) !important}
        pre[data-file] :is([data-gutter],[data-content],[data-line-annotation],[data-line]){--diffs-line-bg:transparent;background:transparent !important}
        pre[data-file] [data-code]{grid-template-columns:0 minmax(0,1fr)}pre[data-file] [data-gutter]{visibility:hidden;overflow:hidden}pre[data-file] [data-line]{visibility:hidden}
        pre[data-file] [data-annotation-content]{position:relative;left:0;width:auto}
        [data-line-annotation],[data-gutter-buffer="annotation"]{--diffs-annotation-bg:var(--diffs-surface)}[data-gutter-buffer="annotation"]{border-right-color:transparent}
        [data-code],[data-diff-type=split]:is([data-overflow=wrap],[data-dehydrated]){padding-block:0}${
          overflow === "scroll"
            ? `[data-line]{height:${DIFF_ROW_HEIGHT}px !important;min-height:${DIFF_ROW_HEIGHT}px !important;max-height:${DIFF_ROW_HEIGHT}px !important;line-height:${DIFF_ROW_HEIGHT}px !important}`
            : ""
        }`,
      disableFileHeader: false,
      stickyHeaders: true,
      // Exact heights: CodeView positions every file from them, so an estimate
      // that is off by a few pixels per file lands jumps short.
      itemMetrics: {
        lineHeight: DIFF_ROW_HEIGHT,
        spacing: DIFF_VIRTUAL_METRICS.spacing,
        paddingTop: 0,
        paddingBottom: 0,
        diffHeaderHeight: FILE_HEADER_HEIGHT,
      },
      layout: { paddingTop: 0, paddingBottom: 0, gap: 0 },
      __devOnlyValidateItemHeights: import.meta.env.DEV,
      loadDiffFiles,
      // Hunks highlighted alone lose multi-line string state; hydrate once shown.
      onPostRender: (_node, instance, phase) => {
        paintFind()
        if (phase === "unmount") return void hydrating.delete(instance)
        if (instance.options.collapsed || hydrating.has(instance)) return
        const loads = instance as unknown as Partial<LoadsFiles>
        if (typeof loads.loadFilesIfNecessary !== "function") return
        hydrating.add(instance)
        loads.loadFilesIfNecessary()
      },
      enableLineSelection: true,
      enableGutterUtility: true,
      lineHoverHighlight: "number",
      onGutterUtilityClick: (range, context) =>
        commentOn(context.item.id, range),
      onLineSelectionEnd: (range, context) => {
        if (range && range.start !== range.end)
          commentOn(context.item.id, range)
      },
    }
  }, [diffStyle, overflow, theme, loadDiffFiles, commentOn, paintFind])

  const renderHeader = useCallback(
    () => (
      <>
        <Overview pr={pr} />
        <ChangesToolbar pr={pr} rowRef={setChangesToolbar} />
      </>
    ),
    [pr]
  )
  // Room below the last file so it can scroll to the top; the walkthrough ends right under it.
  const renderFooter = useCallback(
    () => (
      <div style={{ paddingBottom: 160 }}>
        <WalkthroughEnd groups={stepGroups} />
      </div>
    ),
    [stepGroups]
  )
  const renderCustomHeader = useCallback(
    (item: Item) => {
      const group = stepItems.get(item.id)
      return group ? (
        <StepHeader group={group} />
      ) : (
        <FileHeader pr={pr} id={item.id} />
      )
    },
    [pr, stepItems]
  )
  const renderAnnotation = useCallback(
    (
      annotation: DiffLineAnnotation<Note> | LineAnnotation<Note>,
      item: Item
    ) =>
      annotation.metadata.kind === "step" ? (
        <StepIntro id={item.id} />
      ) : (
        renderNote(pr, annotation.metadata)
      ),
    [pr]
  )

  const highlightTimer = useRef(0)
  const scrollTo = useCallback(
    (target: DiffTarget) => {
      const view = handle.current
      if (!view) return
      if (target.kind === "top") {
        view.scrollTo({ type: "position", position: 0, behavior: "smooth" })
        return
      }
      const entry = findEntry(entries, target)
      if (!entry) return
      // Arriving at a step's first file shows the step from its header.
      const opensStep =
        entry.step && stepsByIndex.get(entry.step.index)?.entries[0] === entry
      requestAnimationFrame(() => {
        const toolbarHeight = changesToolbarHeight.current
        if (target.kind !== "line") {
          view.scrollTo({
            type: "item",
            id:
              opensStep && entry.step ? stepItemId(entry.step.index) : entry.id,
            align: "start",
            offset: toolbarHeight,
            behavior: "instant",
          })
          return
        }
        const side = toPierreSide(target.side)
        view.scrollTo({
          type: "line",
          id: entry.id,
          lineNumber: target.line,
          side,
          align: "center",
          offset: -toolbarHeight / 2,
          behavior: "smooth",
        })
        view.setSelectedLines({
          id: entry.id,
          range: {
            start: Math.min(target.start ?? target.line, target.line),
            end: target.line,
            side,
          },
        })
        window.clearTimeout(highlightTimer.current)
        highlightTimer.current = window.setTimeout(() => {
          const current = view.getSelectedLines()
          if (current?.id === entry.id && current.range.end === target.line)
            view.clearSelectedLines()
        }, 2400)
      })
    },
    [entries, stepsByIndex]
  )

  useEffect(
    () =>
      useReviewPage.subscribe((state, previous) => {
        if (previous.composer && !state.composer)
          handle.current?.clearSelectedLines()
        if (state.jump && state.jump !== previous.jump)
          scrollTo(state.jump.target)
      }),
    [scrollTo]
  )

  // Switching reading order goes where the switch asked to, else stays on the file you were reading.
  // This runs after the effects above, so the store's entries and the scroll subscription show the new order.
  const shownOrder = useRef(order)
  useEffect(() => {
    if (shownOrder.current === order) return
    shownOrder.current = order
    if (useReviewPage.getState().takePendingJump()) return
    const path = useReviewPage.getState().activePath
    if (path) scrollTo({ kind: "file", path })
  }, [order, scrollTo])

  // The file under the top edge, read from what is actually painted, so it
  // stays right while items above are still being measured. A step's own item
  // stands for the step's first file.
  const spyFrame = useRef(0)
  const onScroll = useCallback(
    (scrollTop: number, viewer: CoreCodeView<Note>) => {
      const container = viewer.getContainerElement()
      if (!container) return

      const viewport =
        stepItems.size > 0 ? container.getBoundingClientRect() : null
      const toolbar = viewport && changesToolbar?.getBoundingClientRect()

      let walkthroughStep: StepGroup | null = null
      // Switch in the scroll event using the sticky toolbar's current geometry.
      if (
        viewport &&
        toolbar &&
        toolbar.top <= viewport.top + 1 &&
        toolbar.bottom > viewport.top
      ) {
        const cutoff = scrollTop + toolbar.bottom - viewport.top
        let stepId: string | undefined
        for (const [id, group] of stepItems) {
          const top = viewer.getTopForItem(id)
          if (top === undefined) continue
          if (top > cutoff) break
          stepId = id
          walkthroughStep = group
        }
        const title = stepId
          ? viewer
              .getRenderedItems()
              .find((item) => item.id === stepId)
              ?.element.querySelector("[data-walkthrough-step-title]")
              ?.getBoundingClientRect()
          : undefined
        if (
          title &&
          title.bottom > toolbar.bottom &&
          title.top < viewport.bottom
        ) {
          walkthroughStep = null
        }
      }

      setWalkthroughToolbar(walkthroughStep)
      cancelAnimationFrame(spyFrame.current)

      spyFrame.current = requestAnimationFrame(() => {
        // oxlint-disable-next-line no-shadow
        const container = viewer.getContainerElement()
        if (!container) return
        const atEnd =
          scrollTop + container.clientHeight >= container.scrollHeight - 2
        const edge =
          container.getBoundingClientRect().top +
          changesToolbarHeight.current +
          FILE_HEADER_HEIGHT
        let active: DiffEntry | null = null
        let best = -Infinity
        for (const rendered of viewer.getRenderedItems()) {
          const top = rendered.element.getBoundingClientRect().top
          // The next file starts at the band's far edge when an aligned file is folded.
          if (top < edge && top > best) {
            best = top
            active =
              entryMap.get(rendered.id) ??
              stepItems.get(rendered.id)?.entries[0] ??
              null
          }
        }
        setActive(active, atEnd)
        paintFind()
      })
    },
    [
      changesToolbar,
      entryMap,
      stepItems,
      setActive,
      setWalkthroughToolbar,
      paintFind,
    ]
  )
  const [selection, setSelection] = useState<TextSelection | null>(null)
  // Notes size themselves to the visible pane, not to the widest code line.
  useEffect(() => {
    const node = containerRef.current
    const scrollViewport = scrollRef.current

    const viewer = handle.current?.getInstance()
    if (!node || !scrollViewport || !viewer) return
    const header = viewer.getHeaderElement()

    const observer = new ResizeObserver((observations) => {
      const viewportSize = observations.find(
        ({ target }) => target === scrollViewport
      )
      if (viewportSize) {
        node.style.setProperty(
          "--review-pane-width",
          `${Math.round(viewportSize.contentRect.width)}px`
        )
      }

      if (header && changesToolbar) {
        const height = changesToolbar.getBoundingClientRect().height
        changesToolbarHeight.current = height
        node.style.setProperty("--review-changes-toolbar-height", `${height}px`)
        node.style.setProperty(
          "--review-changes-sticky-top",
          `${height - header.getBoundingClientRect().height}px`
        )
      }
      onScroll(viewer.getScrollTop(), viewer)
    })

    observer.observe(scrollViewport)
    if (header) observer.observe(header)
    if (changesToolbar) observer.observe(changesToolbar)

    return () => {
      observer.disconnect()
      cancelAnimationFrame(spyFrame.current)
    }
  }, [changesToolbar, onScroll])
  const onMouseUp = useCallback(
    (event: React.MouseEvent) => {
      const host = event.nativeEvent
        .composedPath()
        .find(
          (node): node is HTMLElement =>
            node instanceof HTMLElement && node.tagName === "DIFFS-CONTAINER"
        )
      const instance = handle.current?.getInstance()
      if (!host || !instance) return
      const rendered = instance
        .getRenderedItems()
        .find((item) => item.element === host)
      const path = rendered && entryMap.get(rendered.id)?.file.path
      const range = selectedRangeFromDiff(host)
      if (!path || !range) return
      const text = readDiffSelection(host)?.toString() ?? ""
      setSelection({
        path,
        range,
        text,
        x: event.clientX,
        y: event.clientY,
        host,
      })
    },
    [entryMap]
  )
  const clearSelection = useCallback(() => {
    setSelection((current) => {
      if (current) readDiffSelection(current.host)?.removeAllRanges()
      return null
    })
  }, [])
  const askAboutSelection = useCallback(() => {
    if (selection)
      void askAboutLines(selection.path, selection.range, {
        selection: selection.text,
      })
    clearSelection()
  }, [selection, askAboutLines, clearSelection])

  useDiffKeys(askAboutSelection)

  return (
    <EntriesContext.Provider value={entryMap}>
      <StepsContext.Provider value={stepItems}>
        <MarkersContext.Provider value={markers}>
          <WorkerPoolContextProvider
            poolOptions={DIFF_WORKER_POOL_OPTIONS}
            highlighterOptions={DIFF_WORKER_HIGHLIGHTER_OPTIONS}
          >
            <div
              ref={containerRef}
              className="relative h-full min-h-0"
              onMouseUp={onMouseUp}
              onPointerDown={clearSelection}
            >
              <CodeView<Note>
                ref={handle}
                containerRef={scrollRef}
                // Files wait for the overview above them, so they're never pushed down once painted.
                items={detailQuery.isPending ? NO_ITEMS : items}
                options={options}
                // The outline separates files without adding to CodeView's measured height.
                className="review-code-view no-scrollbar h-full overflow-y-auto [&_diffs-container]:overflow-clip [&_diffs-container:has([data-step-header])]:bg-surface-level-1 [&_diffs-container:not(:has([data-step-header]))]:shadow-[0_0_0_1px_var(--border-secondary)]"
                renderCodeViewHeader={renderHeader}
                renderCodeViewFooter={renderFooter}
                renderCustomHeader={renderCustomHeader}
                renderAnnotation={renderAnnotation}
                onScroll={onScroll}
              />
              <DiffScrollbar viewportRef={scrollRef} />
              <SelectionReply
                containerRef={containerRef}
                readPassage={pullRequestPassage}
                onReply={replyInChat}
              />
              <FindBar />
              {diff.isError && (
                <p
                  role="alert"
                  className="absolute inset-x-0 bottom-6 mx-auto w-fit rounded-lg bg-error-subtle px-space-3 py-space-2 text-xs text-error-secondary"
                >
                  Couldn&apos;t load the changes: {diff.error.message}
                </p>
              )}
              {selection && (
                <SelectionBar
                  selection={selection}
                  onAsk={askAboutSelection}
                  onComment={() => {
                    setComposer({
                      path: selection.path,
                      range: selection.range,
                      selection: selection.text,
                    })
                    clearSelection()
                  }}
                />
              )}
            </div>
          </WorkerPoolContextProvider>
        </MarkersContext.Provider>
      </StepsContext.Provider>
    </EntriesContext.Provider>
  )
})
