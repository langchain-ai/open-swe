import {
  InfoRegularIcon,
  WarningRegularIcon,
} from "@langchain/macaw-components/icons"
import {
  Component,
  createContext,
  createElement,
  memo,
  use,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react"
import { ChatCenteredTextIcon } from "@phosphor-icons/react/dist/ssr/ChatCenteredText"
import { LightbulbIcon } from "@phosphor-icons/react/dist/ssr/Lightbulb"
import { WarningOctagonIcon } from "@phosphor-icons/react/dist/ssr/WarningOctagon"
import { Button } from "@langchain/macaw-components/Button"
import { Checkbox } from "@langchain/macaw-components/Checkbox"
import { Dialog, DialogContent } from "@langchain/macaw-components/Dialog"
import { toast } from "sonner"
import {
  Streamdown,
  defaultRemarkPlugins,
  defaultUrlTransform,
} from "streamdown"
import type { ComponentProps, ReactNode } from "react"
import type { IconComponent } from "@langchain/macaw-components/Icon"
import type { Components, ExtraProps } from "streamdown"
import "streamdown/styles.css"
import { cn } from "@/lib/utils"
import {
  PreviewablePullRequestCard,
  PreviewablePullRequestLink,
} from "@/features/agents/components/PullRequestPreview"
import { CodeBlock } from "./CodeBlock"
import { useCopyAction } from "@langchain/macaw-components/CopyButton"
import { IconButton } from "@langchain/macaw-components/IconButton"
import { ArrowsOutSimpleIcon } from "@phosphor-icons/react/dist/ssr/ArrowsOutSimple"
import { CheckIcon } from "@phosphor-icons/react/dist/ssr/Check"
import { CopySimpleIcon } from "@phosphor-icons/react/dist/ssr/CopySimple"
import { MermaidDiagram } from "./MermaidDiagram"
import { TableScroll } from "./TableScroll"
import {
  orderedListGutterStyle,
  remarkGithubAlerts,
  remarkLineBreaks,
  remarkNormalizeListItemIndentation,
  remarkResolveRelativeUrls,
} from "./markdownPlugins"

interface MarkdownProps {
  content: string
  /** When true, keep Streamdown in streaming mode for the duration of the run. */
  isLive?: boolean
  /**
   * Rewrite image and attachment video `src` URLs before rendering (e.g. route
   * private GitHub attachments through an authenticated proxy). Return the URL
   * unchanged to leave it as-is.
   */
  transformMediaUrl?: (src: string) => string
  /** The workspace file the content was read from; its relative links open with `onOpenFile`. */
  workspacePath?: string
  /** Where the workspace file's relative images load from. */
  imageBase?: string
  onOpenFile?: (path: string) => void
  enlargeImages?: boolean
  /** Render a single newline as a line break, as GitHub does for PR descriptions and comments. */
  breaks?: boolean
  /** Lets the reader tick and untick task-list boxes, and sends what they changed as their reply. */
  onReply?: (answer: string) => Promise<void>
  className?: string
}

// Stand-in origins for a workspace document's relative links and images. The
// sanitizer keeps only http(s) URLs and hardening drops relative ones, so they
// travel as these and become real URLs in `urlTransform`, which runs last.
const WORKSPACE_LINK = "https://robin-workspace.invalid/"
const DOCUMENT_IMAGE = "https://robin-document.invalid/"
// Images resolve below this, so one whose `..` climbs out of the document's
// folder is dropped instead of clamped onto a file of the same name.
const DOCUMENT_FOLDER = `${DOCUMENT_IMAGE}folder/`

const REMARK_PLUGINS = [
  ...Object.values(defaultRemarkPlugins),
  remarkGithubAlerts,
  remarkNormalizeListItemIndentation,
]

const GITHUB_REMARK_PLUGINS = [...REMARK_PLUGINS, remarkLineBreaks]

/** `data-alert` is set by remarkGithubAlerts and would otherwise be sanitized away. */
const ALLOWED_TAGS = { blockquote: ["cite", "dataAlert"] }

const SHIKI_THEME: ["github-light", "github-dark"] = [
  "github-light",
  "github-dark",
]

/** GitHub's own five alert kinds; the colours live in styles/markdown.css. */
const ALERTS: Record<string, { label: string; Icon: IconComponent }> = {
  note: { label: "Note", Icon: InfoRegularIcon },
  tip: { label: "Tip", Icon: LightbulbIcon },
  important: { label: "Important", Icon: ChatCenteredTextIcon },
  warning: { label: "Warning", Icon: WarningRegularIcon },
  caution: { label: "Caution", Icon: WarningOctagonIcon },
}

/**
 * Streamdown's defaults dress every element in utility classes sized for a
 * documentation page; chat markdown is styled by `.chat-markdown` instead, so
 * these renderers emit the plain element and drop the hast node prop.
 */
function passthrough(tag: string) {
  return function PassthroughElement({ node: _node, ...props }: ExtraProps) {
    return createElement(tag, props)
  }
}

type HastElement = NonNullable<ExtraProps["node"]>

const FENCE_TITLE_ATTR =
  /(?:^|\s)(?:title|file(?:name)?)=(?:"([^"]+)"|'([^']+)'|(\S+))/i
const FENCE_FILENAME_TOKEN = /^[\w@][\w@./-]*\.[A-Za-z0-9]+$/

/** Pulls a filename out of fence meta: ```ts title="x.ts" / ```ts src/main.ts */
function fenceTitle(meta: string | undefined): string | null {
  if (!meta) return null
  const attr = FENCE_TITLE_ATTR.exec(meta)
  return (
    attr?.[1] ??
    attr?.[2] ??
    attr?.[3] ??
    meta.split(/\s+/).find((token) => FENCE_FILENAME_TOKEN.test(token)) ??
    null
  )
}

/** Streamdown leaves syntax highlighting to the host, so fences render through CodeBlock. */
function fencedCode(node: HastElement | undefined) {
  const code = node?.children.find(
    (child) => child.type === "element" && child.tagName === "code"
  )
  if (code?.type !== "element") return null
  const { className, metastring } = code.properties
  const languageClass = Array.isArray(className)
    ? className.join(" ")
    : String(className ?? "")
  return {
    text: code.children
      .map((child) => (child.type === "text" ? child.value : ""))
      .join(""),
    language: /language-([^\s]+)/.exec(languageClass)?.[1],
    title: fenceTitle(typeof metastring === "string" ? metastring : undefined),
  }
}

/** The `transformMediaUrl` a GitHub attachment video plays through. */
const MediaUrlTransform = createContext<((src: string) => string) | undefined>(
  undefined
)

const GITHUB_ATTACHMENT =
  /^https:\/\/github\.com\/user-attachments\/assets\/[\da-f-]+$/i

/** The URL of a GitHub attachment written bare as the element's only content, which GitHub embeds as a video. */
function standaloneAttachment(node: HastElement | undefined) {
  const content = node?.children.filter(
    (child) => child.type !== "text" || child.value.trim()
  )
  const link = content?.length === 1 ? content[0] : undefined
  if (link?.type !== "element" || link.tagName !== "a") return undefined
  const href = link.properties.href
  const label = link.children.length === 1 ? link.children[0] : undefined
  if (
    typeof href === "string" &&
    GITHUB_ATTACHMENT.test(href) &&
    label?.type === "text" &&
    label.value === href
  )
    return href
  return undefined
}

/** Shows the attachment's link until the browser confirms it plays as a video, since its URL doesn't say whether it is one; the video keeps its URL as hidden text for copying. */
function GithubAttachment({ href }: { href: string }) {
  const transformMediaUrl = use(MediaUrlTransform)
  const [state, setState] = useState<"probing" | "video" | "failed">("probing")
  const link = (
    <a href={href} target="_blank" rel="noreferrer">
      {href}
    </a>
  )
  if (state === "failed") return link
  return (
    <>
      {state === "probing" ? (
        link
      ) : (
        <span className="sr-only" aria-hidden>
          {href}
        </span>
      )}
      <video
        src={transformMediaUrl ? transformMediaUrl(href) : href}
        controls
        playsInline
        preload="metadata"
        hidden={state === "probing"}
        aria-label="GitHub attachment video"
        className="max-h-[70vh] max-w-full rounded-lg border border-subtle"
        onLoadedMetadata={() => setState("video")}
        onError={() => setState("failed")}
      />
    </>
  )
}

function ExternalLink({
  node: _node,
  children,
  ...props
}: ExtraProps & ComponentProps<"a">) {
  return (
    <PreviewablePullRequestLink {...props} target="_blank" rel="noreferrer">
      {children}
    </PreviewablePullRequestLink>
  )
}

/** Tab-separated rows, trimming each cell so a block such as a video adds no line break. */
function tableText(table: HTMLTableElement | null | undefined) {
  return [...(table?.rows ?? [])]
    .map((row) =>
      [...row.cells].map((cell) => cell.innerText.trim()).join("\t")
    )
    .join("\n")
}

function MarkdownTable({ children, ...props }: ComponentProps<"table">) {
  const [open, setOpen] = useState(false)
  const inline = useRef<HTMLDivElement>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  const { copied, onCopy } = useCopyAction()
  const table = <table {...props}>{children}</table>
  const copy = (
    <IconButton
      icon={copied ? CheckIcon : CopySimpleIcon}
      label={copied ? "Copied" : "Copy table"}
      size="xs"
      color="secondary"
      variant="plain"
      onClick={() => onCopy(tableText(inline.current?.querySelector("table")))}
    />
  )

  return (
    <>
      <div
        ref={inline}
        className="chat-markdown-table flex items-start gap-space-2"
      >
        <TableScroll className="min-w-0 flex-1">{table}</TableScroll>
        <div className="flex shrink-0 gap-space-1 pt-space-1">
          {copy}
          <IconButton
            ref={trigger}
            icon={ArrowsOutSimpleIcon}
            label="Expand table"
            size="xs"
            color="secondary"
            variant="plain"
            aria-haspopup="dialog"
            onClick={() => {
              for (const video of inline.current?.querySelectorAll("video") ??
                [])
                video.pause()
              setOpen(true)
            }}
          />
        </div>
      </div>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent
          title="Table"
          className="h-[calc(100dvh-2rem)] w-[calc(100vw-2rem)] max-w-none"
          childrenClassName="min-h-0 flex-1 overflow-auto"
          onCloseAutoFocus={(event) => {
            event.preventDefault()
            trigger.current?.focus({ preventScroll: true })
          }}
        >
          <div className="flex justify-end">{copy}</div>
          <div className="chat-markdown min-h-0 min-w-0">
            <TableScroll
              className="chat-markdown-table"
              viewportClassName="max-h-full"
            >
              {table}
            </TableScroll>
          </div>
        </DialogContent>
      </Dialog>
    </>
  )
}

/** A GitHub task-list item: where it starts in the message, whether the agent ticked its box, and its text. */
class TaskItem {
  private constructor(
    readonly offset: number,
    readonly checked: boolean,
    readonly text: string
  ) {}

  static from(node: HastElement | undefined): TaskItem | undefined {
    const first = node?.children.find((child) => child.type === "element")
    // A loose list puts the box inside the item's first paragraph.
    const holder =
      first?.type === "element" && first.tagName === "p" ? first : node
    const box = holder?.children.find(
      (child) => child.type === "element" && child.tagName === "input"
    )
    const offset = node?.position?.start.offset
    if (!node || offset === undefined || box?.type !== "element")
      return undefined
    return new TaskItem(
      offset,
      box.properties.checked === true,
      TaskItem.textOf(node).replace(/\s+/g, " ").trim()
    )
  }

  /** The number the item starts with, as in "4. Sessions". */
  get number(): string | undefined {
    return /^(\d+)[.):](?:\s|$)/.exec(this.text)?.[1]
  }

  private static textOf(node: HastElement): string {
    return node.children
      .map((child) => {
        if (child.type === "text") return child.value
        if (
          child.type !== "element" ||
          child.tagName === "ul" ||
          child.tagName === "ol"
        )
          return ""
        return TaskItem.textOf(child)
      })
      .join("")
  }
}

/** The message's task-list items, the boxes the reader changed, and the reply that tells the agent. */
class ChecklistChanges {
  constructor(
    private readonly content: string,
    private readonly items: ReadonlyMap<number, TaskItem> = new Map(),
    private readonly changed: ReadonlySet<number> = new Set()
  ) {}

  /** These changes while the message reads the same, else none, since its offsets now point at other items. */
  on(content: string): ChecklistChanges {
    return content === this.content ? this : new ChecklistChanges(content)
  }

  /** Records an item as it renders, so a reply knows whether another item shares its number. */
  with(item: TaskItem): ChecklistChanges {
    if (this.items.has(item.offset)) return this
    return new ChecklistChanges(
      this.content,
      new Map(this.items).set(item.offset, item),
      this.changed
    )
  }

  checked(item: TaskItem): boolean {
    return this.changed.has(item.offset) !== item.checked
  }

  toggled(item: TaskItem): ChecklistChanges {
    const changed = new Set(this.changed)
    if (!changed.delete(item.offset)) changed.add(item.offset)
    return new ChecklistChanges(this.content, this.with(item).items, changed)
  }

  cleared(): ChecklistChanges {
    return new ChecklistChanges(this.content, this.items)
  }

  /** Such as "Untick 4 and 6, tick "Add tests".", or undefined while every box is as the agent left it. */
  get reply(): string | undefined {
    const list = new Intl.ListFormat("en")
    const all = [...this.items.values()].sort((a, b) => a.offset - b.offset)
    const name = (item: TaskItem) =>
      item.number &&
      all.filter((other) => other.number === item.number).length === 1
        ? item.number
        : `"${item.text}"`
    const names = (checked: boolean) =>
      all
        .filter(
          (item) => this.changed.has(item.offset) && item.checked === checked
        )
        .map(name)
    const phrases = [
      ["untick", names(true)],
      ["tick", names(false)],
    ] as const
    const reply = phrases
      .filter(([, items]) => items.length > 0)
      .map(([verb, items]) => `${verb} ${list.format(items)}`)
      .join(", ")
    return reply
      ? `${reply.charAt(0).toUpperCase()}${reply.slice(1)}.`
      : undefined
  }
}

/** Set while the reader can change the task-list boxes and reply with what they changed. */
const Checklist = createContext<
  | {
      changes: ChecklistChanges
      add: (item: TaskItem) => void
      toggle: (item: TaskItem) => void
    }
  | undefined
>(undefined)

function ListItem({
  node,
  children,
  ...props
}: ExtraProps & ComponentProps<"li">) {
  const checklist = use(Checklist)
  const item = checklist ? TaskItem.from(node) : undefined
  const add = checklist?.add
  useEffect(() => {
    if (item) add?.(item)
  }, [add, item])
  return (
    <li {...props}>
      {checklist && item && (
        <Checkbox
          aria-label={item.text}
          checked={checklist.changes.checked(item)}
          onCheckedChange={() => checklist.toggle(item)}
          containerClassName="task-list-checkbox"
        />
      )}
      {children}
    </li>
  )
}

/** The static box GitHub draws, which a checklist's own checkbox replaces. */
function TaskBox({
  node: _node,
  ...props
}: ExtraProps & ComponentProps<"input">) {
  return use(Checklist) ? null : <input {...props} />
}

const COMPONENTS: Components = {
  h1: passthrough("h1"),
  h2: passthrough("h2"),
  h3: passthrough("h3"),
  h4: passthrough("h4"),
  h5: passthrough("h5"),
  h6: passthrough("h6"),
  p: ({ node, children, ...props }: ExtraProps & ComponentProps<"p">) => {
    const attachment = standaloneAttachment(node)
    if (attachment)
      return (
        <p {...props}>
          <GithubAttachment key={attachment} href={attachment} />
        </p>
      )
    const content = node?.children.filter(
      (child) => child.type !== "text" || child.value.trim()
    )
    const link = content?.length === 1 ? content[0] : undefined
    const href = link?.type === "element" ? link.properties.href : undefined
    const paragraph = <p {...props}>{children}</p>
    const label = link?.type === "element" ? link.children[0] : undefined
    if (
      link?.type === "element" &&
      link.tagName === "a" &&
      typeof href === "string" &&
      link.children.length === 1 &&
      label?.type === "text"
    )
      return (
        <PreviewablePullRequestCard
          href={href}
          label={label.value}
          fallback={paragraph}
        />
      )
    return paragraph
  },
  ul: passthrough("ul"),
  li: ListItem,
  input: TaskBox,
  hr: passthrough("hr"),
  strong: passthrough("strong"),
  em: passthrough("em"),
  del: passthrough("del"),
  pre: ({ node, children, ...props }: ExtraProps & ComponentProps<"pre">) => {
    const fence = fencedCode(node)
    if (!fence) return <pre {...props}>{children}</pre>
    if (fence.language === "mermaid")
      return <MermaidDiagram source={fence.text} />
    return (
      <CodeBlock
        text={fence.text}
        language={fence.language}
        title={fence.title}
      />
    )
  },
  ol: ({ node, ...props }: ExtraProps & ComponentProps<"ol">) => {
    const itemCount =
      node?.children.filter(
        (child) => child.type === "element" && child.tagName === "li"
      ).length ?? 0
    const gutter = orderedListGutterStyle(itemCount, props.start)
    return (
      <ol
        {...props}
        style={gutter ? { ...props.style, ...gutter } : props.style}
      />
    )
  },
  blockquote: ({
    node: _node,
    children,
    ...props
  }: ExtraProps & ComponentProps<"blockquote"> & { "data-alert"?: string }) => {
    const alert = ALERTS[props["data-alert"] ?? ""]
    // Not a <blockquote>: an alert's body is ordinary text under a coloured
    // title rather than a muted quote.
    if (!alert) return <blockquote {...props}>{children}</blockquote>
    return (
      <div role="note" data-alert={props["data-alert"]}>
        <p>
          <alert.Icon
            size={14}
            weight="regular"
            aria-hidden
            className="shrink-0"
          />
          {alert.label}
        </p>
        {children}
      </div>
    )
  },
  table: ({ node: _node, ...props }: ExtraProps & ComponentProps<"table">) => (
    <MarkdownTable {...props} />
  ),
  thead: passthrough("thead"),
  th: passthrough("th"),
  td: ({ node, children, ...props }: ExtraProps & ComponentProps<"td">) => {
    const href = standaloneAttachment(node)
    return (
      <td {...props}>
        {href ? <GithubAttachment key={href} href={href} /> : children}
      </td>
    )
  },
  inlineCode: ({
    node: _node,
    ...props
  }: ExtraProps & ComponentProps<"code">) => <code {...props} />,
  img: ({ src, alt }: ExtraProps & ComponentProps<"img">) => (
    <img
      src={typeof src === "string" ? src : undefined}
      alt={alt ?? ""}
      loading="lazy"
      className="border border-subtle"
    />
  ),
  a: ExternalLink,
}

interface BoundaryProps {
  content: string
  children: ReactNode
}

interface BoundaryState {
  failed: boolean
  key: string
}

// A render-time throw anywhere in the markdown tree would otherwise white-screen
// the whole page; contain it and fall back to the raw markdown text.
class MarkdownErrorBoundary extends Component<BoundaryProps, BoundaryState> {
  state: BoundaryState = { failed: false, key: this.props.content }

  static getDerivedStateFromError(): Partial<BoundaryState> {
    return { failed: true }
  }

  static getDerivedStateFromProps(
    props: BoundaryProps,
    state: BoundaryState
  ): Partial<BoundaryState> | null {
    if (props.content !== state.key)
      return { failed: false, key: props.content }
    return null
  }

  render(): ReactNode {
    if (this.state.failed) {
      return (
        <pre className="font-sans [overflow-wrap:anywhere] break-words whitespace-pre-wrap text-primary">
          {this.props.content}
        </pre>
      )
    }
    return this.props.children
  }
}

export const Markdown = memo(function Markdown({
  content,
  isLive = false,
  transformMediaUrl,
  workspacePath,
  imageBase,
  onOpenFile,
  enlargeImages = false,
  breaks = false,
  onReply,
  className,
}: MarkdownProps) {
  const [image, setImage] = useState<{ src: string; alt: string } | null>(null)
  const [checklist, setChecklist] = useState(
    () => new ChecklistChanges(content)
  )
  const changes = checklist.on(content)
  const change = (update: (changes: ChecklistChanges) => ChecklistChanges) =>
    setChecklist((current) => update(current.on(content)))
  const [sending, setSending] = useState(false)
  const reply = changes.reply
  // Streaming mode parses each block on its own, so only a static render
  // gives every task-list item an offset of its own.
  const send = isLive ? undefined : onReply
  const components = useMemo(
    () => ({
      ...COMPONENTS,
      ...(workspacePath !== undefined &&
        onOpenFile && {
          a: ({ node, href, ...props }: ExtraProps & ComponentProps<"a">) =>
            href?.startsWith(WORKSPACE_LINK) ? (
              <a
                {...props}
                href="#"
                onClick={(event) => {
                  event.preventDefault()
                  onOpenFile(
                    decodeURIComponent(new URL(href).pathname.slice(1))
                  )
                }}
              />
            ) : (
              <ExternalLink {...props} node={node} href={href} />
            ),
        }),
      ...(enlargeImages && {
        img: ({ src, alt }: ExtraProps & ComponentProps<"img">) => (
          <img
            src={typeof src === "string" ? src : undefined}
            alt={alt ?? ""}
            loading="lazy"
            role="button"
            tabIndex={0}
            aria-label={`Enlarge ${alt || "image"}`}
            className="cursor-zoom-in border border-subtle focus-visible:ring-2 focus-visible:ring-focus focus-visible:outline-none"
            onClick={(event) => {
              event.preventDefault()
              event.stopPropagation()
              if (typeof src === "string") setImage({ src, alt: alt ?? "" })
            }}
            onKeyDown={(event) => {
              if (event.key === "Enter" || event.key === " ") {
                event.preventDefault()
                event.currentTarget.click()
              }
            }}
          />
        ),
      }),
    }),
    [enlargeImages, workspacePath, onOpenFile]
  )
  const urlTransform = useMemo(() => {
    if (!transformMediaUrl && workspacePath === undefined) return undefined
    return (
      url: string,
      key: string,
      node: Parameters<typeof defaultUrlTransform>[2]
    ) => {
      if (key === "src" && url.startsWith(DOCUMENT_IMAGE)) {
        // Returned as is: the default would empty the desktop's preview scheme.
        return imageBase && url.startsWith(DOCUMENT_FOLDER)
          ? new URL(url.slice(DOCUMENT_FOLDER.length), imageBase).href
          : ""
      }
      if (key === "src" && transformMediaUrl) return transformMediaUrl(url)
      return defaultUrlTransform(url, key, node)
    }
  }, [transformMediaUrl, workspacePath, imageBase])

  const remarkPlugins = breaks ? GITHUB_REMARK_PLUGINS : REMARK_PLUGINS

  return (
    <div
      className={cn(
        "chat-markdown max-w-full min-w-0 text-sm leading-[1.6] [overflow-wrap:anywhere] break-words text-primary",
        className
      )}
    >
      <MarkdownErrorBoundary content={content}>
        <MediaUrlTransform value={transformMediaUrl}>
          <Checklist
            value={
              send && {
                changes,
                add: (item) => change((current) => current.with(item)),
                toggle: (item) => change((current) => current.toggled(item)),
              }
            }
          >
            <Streamdown
              mode={isLive ? "streaming" : "static"}
              parseIncompleteMarkdown={isLive}
              isAnimating={isLive}
              shikiTheme={SHIKI_THEME}
              className="streamdown-agent max-w-full min-w-0 space-y-0"
              components={components}
              remarkPlugins={
                workspacePath !== undefined
                  ? [
                      ...remarkPlugins,
                      [
                        remarkResolveRelativeUrls,
                        {
                          images: `${DOCUMENT_FOLDER}document`,
                          links: `${WORKSPACE_LINK}${workspacePath}`,
                        },
                      ],
                    ]
                  : remarkPlugins
              }
              allowedTags={ALLOWED_TAGS}
              urlTransform={urlTransform}
            >
              {content}
            </Streamdown>
          </Checklist>
        </MediaUrlTransform>
      </MarkdownErrorBoundary>
      {send && reply && (
        <div className="mt-space-3 flex flex-wrap items-center gap-space-2">
          <span className="text-secondary">{reply}</span>
          <Button
            loading={sending}
            disabled={sending}
            onClick={() => {
              setSending(true)
              send(reply)
                .then(() => change((current) => current.cleared()))
                .catch(() => toast.error("Could not send your answer"))
                .finally(() => setSending(false))
            }}
          >
            Send
          </Button>
        </div>
      )}
      <Dialog
        open={image !== null}
        onOpenChange={(open) => {
          if (!open) setImage(null)
        }}
      >
        <DialogContent
          title={image?.alt || "Image preview"}
          className="h-[calc(100dvh-2rem)] w-[95vw] max-w-[95vw]"
          childrenClassName="flex-1 items-center justify-center"
        >
          {image && (
            <img
              src={image.src}
              alt={image.alt}
              className="h-full min-h-0 w-full object-contain"
            />
          )}
        </DialogContent>
      </Dialog>
    </div>
  )
})
