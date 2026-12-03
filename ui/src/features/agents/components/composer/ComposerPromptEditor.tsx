import {
  useCallback,
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useRef,
  useState,
} from "react"
import { LexicalComposer } from "@lexical/react/LexicalComposer"
import { useLexicalComposerContext } from "@lexical/react/LexicalComposerContext"
import { ContentEditable } from "@lexical/react/LexicalContentEditable"
import { LexicalErrorBoundary } from "@lexical/react/LexicalErrorBoundary"
import { HistoryPlugin } from "@lexical/react/LexicalHistoryPlugin"
import { OnChangePlugin } from "@lexical/react/LexicalOnChangePlugin"
import { PlainTextPlugin } from "@lexical/react/LexicalPlainTextPlugin"
import { Tooltip } from "@langchain/macaw-components/Tooltip"
import { FileIcon } from "@phosphor-icons/react/dist/ssr/File"
import { HashIcon } from "@phosphor-icons/react/dist/ssr/Hash"
import {
  $applyNodeReplacement,
  $createLineBreakNode,
  $createParagraphNode,
  $createRangeSelection,
  $createTextNode,
  $getRoot,
  $getSelection,
  $isElementNode,
  $isLineBreakNode,
  $isRangeSelection,
  $isTextNode,
  $setSelection,
  COMMAND_PRIORITY_HIGH,
  DecoratorNode,
  INSERT_LINE_BREAK_COMMAND,
  KEY_ARROW_DOWN_COMMAND,
  KEY_ARROW_UP_COMMAND,
  KEY_DOWN_COMMAND,
  KEY_ENTER_COMMAND,
  KEY_ESCAPE_COMMAND,
  KEY_TAB_COMMAND,
} from "lexical"

import { SlackUserMention } from "../messages/SlackMrkdwn"
import { SkillBadge } from "../SkillBadge"
import { splitPromptIntoSegments } from "./composerMentions"
import { basenameOfPath, serializeComposerFileLink } from "./composerTrigger"
import type { ReactNode } from "react"
import type { InitialConfigType } from "@lexical/react/LexicalComposer"
import type {
  EditorState,
  LexicalNode,
  NodeKey,
  SerializedLexicalNode,
  Spread,
} from "lexical"
import { cn } from "@/lib/utils"

export type ComposerCommandKey =
  | "ArrowDown"
  | "ArrowUp"
  | "Enter"
  | "Tab"
  | "Escape"

export interface ComposerPromptEditorHandle {
  focus: () => void
  focusAtEnd: () => void
  /** The prompt as plain text plus the caret offset into it, read straight from the editor. */
  readSnapshot: () => { value: string; cursor: number }
}

const EMPTY_SKILL_NAMES = new Set<string>()
const MENTION_CHIP_CLASS_NAME =
  "inline-flex max-w-full select-none items-center gap-space-1 rounded-md border border-subtle bg-surface-level-1-hover/40 px-space-1 py-px align-middle text-xxs font-medium leading-[1.1] text-primary"

type SerializedComposerMentionNode = Spread<
  { path: string; source: string; type: "composer-mention"; version: 1 },
  SerializedLexicalNode
>

type SerializedComposerSkillNode = Spread<
  { name: string; source: string; type: "composer-skill"; version: 1 },
  SerializedLexicalNode
>

function ComposerMentionChip({ path }: { path: string }) {
  return (
    <Tooltip
      side="top"
      title={path}
      tooltipClassName="max-w-[30rem] break-words text-primary"
    >
      <span
        className={MENTION_CHIP_CLASS_NAME}
        contentEditable={false}
        spellCheck={false}
      >
        <FileIcon
          aria-hidden
          className="size-3.5 shrink-0 opacity-70"
          weight="regular"
        />
        <span className="truncate leading-tight select-none">
          {basenameOfPath(path)}
        </span>
      </span>
    </Tooltip>
  )
}

/**
 * A file mention. The chip is only a presentation over the text the user
 * actually typed — `getTextContent` returns that source verbatim, so reading
 * the root's text content reconstructs the prompt exactly.
 */
class ComposerMentionNode extends DecoratorNode<React.ReactElement> {
  __path: string
  __source: string

  static override getType(): string {
    return "composer-mention"
  }

  static override clone(node: ComposerMentionNode): ComposerMentionNode {
    return new ComposerMentionNode(node.__path, node.__source, node.__key)
  }

  static override importJSON(
    serialized: SerializedComposerMentionNode
  ): ComposerMentionNode {
    return $createComposerMentionNode(
      serialized.path,
      serialized.source
    ).updateFromJSON(serialized)
  }

  constructor(path: string, source: string, key?: NodeKey) {
    super(key)
    this.__path = path
    this.__source = source
  }

  override exportJSON(): SerializedComposerMentionNode {
    return {
      ...super.exportJSON(),
      path: this.__path,
      source: this.__source,
      type: "composer-mention",
      version: 1,
    }
  }

  override createDOM(): HTMLElement {
    const dom = document.createElement("span")
    dom.className = "relative inline-flex align-middle leading-none"
    return dom
  }

  override updateDOM(): false {
    return false
  }

  override getTextContent(): string {
    return this.__source
  }

  override isInline(): true {
    return true
  }

  override decorate(): React.ReactElement {
    return <ComposerMentionChip path={this.__path} />
  }
}

function $createComposerMentionNode(
  path: string,
  source: string
): ComposerMentionNode {
  return $applyNodeReplacement(new ComposerMentionNode(path, source))
}

class ComposerSkillNode extends DecoratorNode<React.ReactElement> {
  __name: string
  __source: string

  static override getType(): string {
    return "composer-skill"
  }

  static override clone(node: ComposerSkillNode): ComposerSkillNode {
    return new ComposerSkillNode(node.__name, node.__source, node.__key)
  }

  static override importJSON(
    serialized: SerializedComposerSkillNode
  ): ComposerSkillNode {
    return $createComposerSkillNode(
      serialized.name,
      serialized.source
    ).updateFromJSON(serialized)
  }

  constructor(name: string, source: string, key?: NodeKey) {
    super(key)
    this.__name = name
    this.__source = source
  }

  override exportJSON(): SerializedComposerSkillNode {
    return {
      ...super.exportJSON(),
      name: this.__name,
      source: this.__source,
      type: "composer-skill",
      version: 1,
    }
  }

  override createDOM(): HTMLElement {
    const dom = document.createElement("span")
    dom.className = "relative inline-flex align-middle leading-none"
    return dom
  }

  override updateDOM(): false {
    return false
  }

  override getTextContent(): string {
    return this.__source
  }

  override isInline(): true {
    return true
  }

  override decorate(): React.ReactElement {
    return <SkillBadge name={this.__name} />
  }
}

function $createComposerSkillNode(
  name: string,
  source: string
): ComposerSkillNode {
  return $applyNodeReplacement(new ComposerSkillNode(name, source))
}

type SlackReferenceKind = "user" | "channel"

type SerializedComposerSlackNode = Spread<
  {
    kind: SlackReferenceKind
    referenceId: string
    name: string
    source: string
    type: "composer-slack"
    version: 1
  },
  SerializedLexicalNode
>

/** A Slack reference rendered as a chip over its canonical token. */
class ComposerSlackNode extends DecoratorNode<React.ReactElement> {
  __kind: SlackReferenceKind
  __referenceId: string
  __name: string
  __source: string

  static override getType(): string {
    return "composer-slack"
  }

  static override clone(node: ComposerSlackNode): ComposerSlackNode {
    return new ComposerSlackNode(
      node.__kind,
      node.__referenceId,
      node.__name,
      node.__source,
      node.__key
    )
  }

  static override importJSON(
    serialized: SerializedComposerSlackNode
  ): ComposerSlackNode {
    return $createComposerSlackNode(
      serialized.kind,
      serialized.referenceId,
      serialized.name,
      serialized.source
    ).updateFromJSON(serialized)
  }

  constructor(
    kind: SlackReferenceKind,
    referenceId: string,
    name: string,
    source: string,
    key?: NodeKey
  ) {
    super(key)
    this.__kind = kind
    this.__referenceId = referenceId
    this.__name = name
    this.__source = source
  }

  override exportJSON(): SerializedComposerSlackNode {
    return {
      ...super.exportJSON(),
      kind: this.__kind,
      referenceId: this.__referenceId,
      name: this.__name,
      source: this.__source,
      type: "composer-slack",
      version: 1,
    }
  }

  override createDOM(): HTMLElement {
    const dom = document.createElement("span")
    dom.className = "relative inline-flex align-middle leading-none"
    return dom
  }

  override updateDOM(): false {
    return false
  }

  override getTextContent(): string {
    return this.__source
  }

  override isInline(): true {
    return true
  }

  override decorate(): React.ReactElement {
    return (
      <span
        className={MENTION_CHIP_CLASS_NAME}
        contentEditable={false}
        spellCheck={false}
        title={this.__referenceId}
      >
        {this.__kind === "user" ? (
          <span className="truncate leading-tight select-none">
            <SlackUserMention userId={this.__referenceId} />
          </span>
        ) : (
          <>
            <HashIcon
              aria-hidden
              className="size-3.5 shrink-0 opacity-70"
              weight="regular"
            />
            <span className="truncate leading-tight select-none">
              {this.__name}
            </span>
          </>
        )}
      </span>
    )
  }
}

function $createComposerSlackNode(
  kind: SlackReferenceKind,
  referenceId: string,
  name: string,
  source: string
): ComposerSlackNode {
  return $applyNodeReplacement(
    new ComposerSlackNode(kind, referenceId, name, source)
  )
}

function isDecoratorNode(
  node: unknown
): node is ComposerMentionNode | ComposerSkillNode | ComposerSlackNode {
  return (
    node instanceof ComposerMentionNode ||
    node instanceof ComposerSkillNode ||
    node instanceof ComposerSlackNode
  )
}

function nodeTextLength(node: LexicalNode): number {
  if (isDecoratorNode(node)) return node.getTextContent().length
  if ($isTextNode(node)) return node.getTextContentSize()
  if ($isLineBreakNode(node)) return 1
  if ($isElementNode(node)) {
    return node
      .getChildren()
      .reduce((sum, child) => sum + nodeTextLength(child), 0)
  }
  return 0
}

function $rootTextLength(): number {
  return nodeTextLength($getRoot())
}

/**
 * Absolute offset of a selection point. Lexical addresses a point by node key
 * plus a local offset; the prompt is a flat string, so the two have to be
 * reconciled by walking the tree in document order.
 */
function offsetOfPoint(
  root: LexicalNode,
  key: NodeKey,
  localOffset: number
): number | null {
  let offset = 0
  let found: number | null = null

  const walk = (node: LexicalNode): boolean => {
    if (node.getKey() === key) {
      if ($isTextNode(node)) {
        found = offset + Math.min(localOffset, node.getTextContentSize())
        return true
      }
      if ($isElementNode(node)) {
        // An element point addresses a gap between children, so consume every
        // child that sits before it.
        const children = node.getChildren()
        let elementOffset = offset
        for (
          let index = 0;
          index < Math.min(localOffset, children.length);
          index += 1
        ) {
          elementOffset += nodeTextLength(children[index] as LexicalNode)
        }
        found = elementOffset
        return true
      }
      found = offset + (localOffset > 0 ? nodeTextLength(node) : 0)
      return true
    }

    if ($isElementNode(node)) {
      for (const child of node.getChildren()) {
        if (walk(child)) return true
      }
      return false
    }

    offset += nodeTextLength(node)
    return false
  }

  walk(root)
  return found
}

interface SelectionPoint {
  key: NodeKey
  offset: number
  type: "text" | "element"
}

function findPointAtOffset(
  node: LexicalNode,
  remaining: { value: number }
): SelectionPoint | null {
  if (isDecoratorNode(node)) {
    const size = nodeTextLength(node)
    const parent = node.getParent()
    if (!parent) return null
    const index = node.getIndexWithinParent()
    // A chip is atomic: the caret may sit before or after it, never inside.
    if (remaining.value === 0)
      return { key: parent.getKey(), offset: index, type: "element" }
    if (remaining.value <= size) {
      remaining.value = 0
      return { key: parent.getKey(), offset: index + 1, type: "element" }
    }
    remaining.value -= size
    return null
  }

  if ($isTextNode(node)) {
    const size = node.getTextContentSize()
    if (remaining.value <= size)
      return { key: node.getKey(), offset: remaining.value, type: "text" }
    remaining.value -= size
    return null
  }

  if ($isLineBreakNode(node)) {
    const parent = node.getParent()
    if (!parent) return null
    const index = node.getIndexWithinParent()
    if (remaining.value === 0)
      return { key: parent.getKey(), offset: index, type: "element" }
    if (remaining.value === 1) {
      remaining.value = 0
      return { key: parent.getKey(), offset: index + 1, type: "element" }
    }
    remaining.value -= 1
    return null
  }

  if ($isElementNode(node)) {
    const children = node.getChildren()
    for (const child of children) {
      const point = findPointAtOffset(child, remaining)
      if (point) return point
    }
    if (remaining.value === 0) {
      return { key: node.getKey(), offset: children.length, type: "element" }
    }
  }

  return null
}

function $setSelectionAtOffset(nextOffset: number): void {
  const root = $getRoot()
  const bounded = Math.max(0, Math.min(nextOffset, $rootTextLength()))
  const point = findPointAtOffset(root, { value: bounded }) ?? {
    key: root.getKey(),
    offset: root.getChildren().length,
    type: "element" as const,
  }
  const selection = $createRangeSelection()
  selection.anchor.set(point.key, point.offset, point.type)
  selection.focus.set(point.key, point.offset, point.type)
  $setSelection(selection)
}

function $readSelectionOffset(fallback: number): number {
  const selection = $getSelection()
  if (!$isRangeSelection(selection)) return fallback
  const offset = offsetOfPoint(
    $getRoot(),
    selection.anchor.key,
    selection.anchor.offset
  )
  return offset ?? fallback
}

function $appendTextWithLineBreaks(
  parent: ReturnType<typeof $createParagraphNode>,
  text: string
) {
  const lines = text.split("\n")
  lines.forEach((line, index) => {
    if (index > 0) parent.append($createLineBreakNode())
    if (line) parent.append($createTextNode(line))
  })
}

/** Rewrites the editor to match `value`, turning recognized tokens into chips. */
function $setComposerPrompt(
  value: string,
  skillNames: ReadonlySet<string>
): void {
  const root = $getRoot()
  root.clear()
  const paragraph = $createParagraphNode()
  for (const segment of splitPromptIntoSegments(value, skillNames)) {
    if (segment.type === "text") {
      $appendTextWithLineBreaks(paragraph, segment.text)
    } else if (segment.type === "mention") {
      paragraph.append($createComposerMentionNode(segment.path, segment.source))
    } else if (segment.type === "user") {
      paragraph.append(
        $createComposerSlackNode("user", segment.userId, "", segment.source)
      )
    } else if (segment.type === "channel") {
      paragraph.append(
        $createComposerSlackNode(
          "channel",
          segment.channelId,
          segment.name,
          segment.source
        )
      )
    } else {
      paragraph.append($createComposerSkillNode(segment.name, segment.source))
    }
  }
  root.append(paragraph)
}

type ComposerCustomKeyDown = (event: KeyboardEvent) => "new-line" | boolean

function CommandKeyPlugin({
  onCommandKeyDown,
  onCustomKeyDown,
}: {
  onCommandKeyDown?: (key: ComposerCommandKey, event: KeyboardEvent) => boolean
  onCustomKeyDown?: ComposerCustomKeyDown
}) {
  const handlerRef = useRef(onCommandKeyDown)
  const customHandlerRef = useRef(onCustomKeyDown)
  useEffect(() => {
    handlerRef.current = onCommandKeyDown
    customHandlerRef.current = onCustomKeyDown
  }, [onCommandKeyDown, onCustomKeyDown])

  const [editor] = useLexicalComposerContext()

  useEffect(() => {
    const handle = (
      key: ComposerCommandKey,
      event: KeyboardEvent | null
    ): boolean => {
      const handler = handlerRef.current
      if (!handler || !event) return false
      // An IME composition ends on Enter; swallowing it here keeps the
      // composition from being submitted as a message.
      if (key === "Enter" && (event.isComposing || event.keyCode === 229)) {
        event.stopPropagation()
        return true
      }
      const handled = handler(key, event)
      if (handled) {
        event.preventDefault()
        event.stopPropagation()
      }
      return handled
    }

    const unregister = [
      editor.registerCommand(
        KEY_DOWN_COMMAND,
        (event) => {
          if (
            event.defaultPrevented ||
            event.isComposing ||
            event.keyCode === 229
          )
            return false
          const result = customHandlerRef.current?.(event)
          if (!result) return false
          if (result === "new-line")
            editor.dispatchCommand(INSERT_LINE_BREAK_COMMAND, false)
          event.preventDefault()
          event.stopPropagation()
          return true
        },
        COMMAND_PRIORITY_HIGH
      ),
      editor.registerCommand(
        KEY_ARROW_DOWN_COMMAND,
        (e) => handle("ArrowDown", e),
        COMMAND_PRIORITY_HIGH
      ),
      editor.registerCommand(
        KEY_ARROW_UP_COMMAND,
        (e) => handle("ArrowUp", e),
        COMMAND_PRIORITY_HIGH
      ),
      editor.registerCommand(
        KEY_ENTER_COMMAND,
        (e) => handle("Enter", e),
        COMMAND_PRIORITY_HIGH
      ),
      editor.registerCommand(
        KEY_TAB_COMMAND,
        (e) => handle("Tab", e),
        COMMAND_PRIORITY_HIGH
      ),
      editor.registerCommand(
        KEY_ESCAPE_COMMAND,
        (e) => handle("Escape", e),
        COMMAND_PRIORITY_HIGH
      ),
    ]
    return () => unregister.forEach((fn) => fn())
  }, [editor])

  return null
}

interface ComposerPromptEditorProps {
  value: string
  /**
   * Where to put the caret after a programmatic `value` change (inserting a
   * mention, clearing a slash command). Ignored while the user types, so it
   * never fights the caret the browser already placed.
   */
  cursor?: number
  disabled?: boolean
  skillNames?: ReadonlySet<string>
  placeholder: string
  /** Interactive content shown after the placeholder, such as a link out. */
  placeholderAction?: ReactNode
  className?: string
  editorRef: React.RefObject<ComposerPromptEditorHandle | null>
  onChange: (value: string, cursor: number) => void
  onCommandKeyDown?: (key: ComposerCommandKey, event: KeyboardEvent) => boolean
  onCustomKeyDown?: ComposerCustomKeyDown
  onPaste?: React.ClipboardEventHandler<HTMLElement>
}

function ComposerPromptEditorInner({
  value,
  cursor,
  disabled = false,
  skillNames = EMPTY_SKILL_NAMES,
  placeholder,
  placeholderAction,
  className,
  editorRef,
  onChange,
  onCommandKeyDown,
  onCustomKeyDown,
  onPaste,
}: ComposerPromptEditorProps) {
  const [editor] = useLexicalComposerContext()
  const commandTapRef = useRef(false)
  const onChangeRef = useRef(onChange)
  const skillNamesKey = [...skillNames].sort().join("\0")
  const snapshotRef = useRef({ value, cursor: value.length, skillNamesKey })
  // Set while a controlled `value` change is being written into the editor, so
  // the resulting OnChange doesn't echo back to the parent as a user edit.
  const applyingControlledUpdateRef = useRef(false)

  useEffect(() => {
    const clearCommandTap = () => {
      commandTapRef.current = false
    }
    window.addEventListener("robin:desktop-tab-deactivated", clearCommandTap)
    return () => {
      window.removeEventListener(
        "robin:desktop-tab-deactivated",
        clearCommandTap
      )
    }
  }, [])

  useEffect(() => {
    onChangeRef.current = onChange
  }, [onChange])

  useEffect(() => {
    editor.setEditable(!disabled)
  }, [disabled, editor])

  useLayoutEffect(() => {
    if (
      snapshotRef.current.value === value &&
      snapshotRef.current.skillNamesKey === skillNamesKey
    )
      return
    const nextCursor = Math.max(
      0,
      Math.min(cursor ?? value.length, value.length)
    )
    snapshotRef.current = { value, cursor: nextCursor, skillNamesKey }
    applyingControlledUpdateRef.current = true
    editor.update(() => {
      $setComposerPrompt(value, skillNames)
      $setSelectionAtOffset(nextCursor)
    })
    queueMicrotask(() => {
      applyingControlledUpdateRef.current = false
    })
  }, [cursor, editor, skillNames, skillNamesKey, value])

  const readSnapshot = useCallback(() => {
    let snapshot = snapshotRef.current
    editor.getEditorState().read(() => {
      const nextValue = $getRoot().getTextContent()
      snapshot = {
        value: nextValue,
        cursor: Math.min(
          $readSelectionOffset(snapshotRef.current.cursor),
          nextValue.length
        ),
        skillNamesKey,
      }
    })
    snapshotRef.current = snapshot
    return snapshot
  }, [editor, skillNamesKey])

  const focusAt = useCallback(
    (offset: number) => {
      const rootElement = editor.getRootElement()
      if (!rootElement) return
      rootElement.focus({ preventScroll: true })
      editor.update(() => {
        $setSelectionAtOffset(offset)
      })
    },
    [editor]
  )

  useImperativeHandle(
    editorRef,
    () => ({
      focus: () => focusAt(snapshotRef.current.cursor),
      focusAtEnd: () => focusAt(snapshotRef.current.value.length),
      readSnapshot,
    }),
    [focusAt, readSnapshot]
  )

  const handleEditorChange = useCallback(
    (editorState: EditorState) => {
      editorState.read(() => {
        const nextValue = $getRoot().getTextContent()
        const nextCursor = Math.min(
          $readSelectionOffset(snapshotRef.current.cursor),
          nextValue.length
        )
        const previous = snapshotRef.current
        if (previous.value === nextValue && previous.cursor === nextCursor)
          return
        snapshotRef.current = {
          value: nextValue,
          cursor: nextCursor,
          skillNamesKey,
        }
        if (applyingControlledUpdateRef.current) return
        onChangeRef.current(nextValue, nextCursor)
      })
    },
    [skillNamesKey]
  )

  return (
    <div className="relative">
      <PlainTextPlugin
        ErrorBoundary={LexicalErrorBoundary}
        contentEditable={
          <ContentEditable
            aria-label="Message"
            aria-placeholder={placeholder}
            className={cn(
              "block max-h-50 w-full overflow-y-auto bg-transparent text-sm leading-relaxed break-words whitespace-pre-wrap text-primary focus:outline-none",
              className
            )}
            data-testid="composer-editor"
            onBlur={() => {
              commandTapRef.current = false
            }}
            onKeyDownCapture={(event) => {
              if (event.repeat) return
              commandTapRef.current =
                event.key === "Meta" &&
                !event.altKey &&
                !event.ctrlKey &&
                !event.shiftKey &&
                !event.nativeEvent.isComposing
            }}
            onKeyUp={(event) => {
              const releaseFocus =
                commandTapRef.current &&
                event.key === "Meta" &&
                !event.nativeEvent.isComposing
              commandTapRef.current = false
              if (releaseFocus) event.currentTarget.blur()
            }}
            onPaste={onPaste}
            placeholder={<span />}
          />
        }
        placeholder={
          <div className="pointer-events-none absolute inset-0 text-sm leading-relaxed text-placeholder">
            {placeholder}
            {placeholderAction && (
              <span className="pointer-events-auto ml-space-2 inline-flex align-middle">
                {placeholderAction}
              </span>
            )}
          </div>
        }
      />
      <OnChangePlugin onChange={handleEditorChange} />
      <CommandKeyPlugin
        {...(onCommandKeyDown ? { onCommandKeyDown } : {})}
        {...(onCustomKeyDown ? { onCustomKeyDown } : {})}
      />
      <HistoryPlugin />
    </div>
  )
}

export function ComposerPromptEditor(props: ComposerPromptEditorProps) {
  const [initialConfig] = useState<InitialConfigType>(() => ({
    namespace: "open-swe-composer",
    editable: !props.disabled,
    nodes: [ComposerMentionNode, ComposerSkillNode, ComposerSlackNode],
    editorState: () => {
      $setComposerPrompt(props.value, props.skillNames ?? new Set<string>())
    },
    onError: (error: Error) => {
      throw error
    },
  }))

  return (
    <LexicalComposer initialConfig={initialConfig}>
      <ComposerPromptEditorInner {...props} />
    </LexicalComposer>
  )
}

/** Builds the text a mention insertion replaces the trigger with (chip source + trailing space). */
export function mentionReplacementText(path: string): string {
  return `${serializeComposerFileLink(path)} `
}
