import { SlackLinks } from "@/lib/slack-links"
import {
  LaptopRegularIcon,
  PushPinRegularIcon,
} from "@langchain/macaw-components/icons"
import { ContextMenuSeparator } from "@langchain/macaw-components/ContextMenu"
import {
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
} from "@langchain/macaw-components/DropdownMenu"
import { ArchiveIcon } from "@phosphor-icons/react/dist/ssr/Archive"
import { ArrowCounterClockwiseIcon } from "@phosphor-icons/react/dist/ssr/ArrowCounterClockwise"
import { ArrowLeftIcon } from "@phosphor-icons/react/dist/ssr/ArrowLeft"
import { CaretRightIcon } from "@phosphor-icons/react/dist/ssr/CaretRight"
import { CodeIcon } from "@phosphor-icons/react/dist/ssr/Code"
import { CopyIcon } from "@phosphor-icons/react/dist/ssr/Copy"
import { ArrowSquareOutIcon } from "@phosphor-icons/react/dist/ssr/ArrowSquareOut"
import { EyeIcon } from "@phosphor-icons/react/dist/ssr/Eye"
import { EyeSlashIcon } from "@phosphor-icons/react/dist/ssr/EyeSlash"
import { PencilSimpleIcon } from "@phosphor-icons/react/dist/ssr/PencilSimple"
import { LightningIcon } from "@phosphor-icons/react/dist/ssr/Lightning"
import { LinkIcon } from "@phosphor-icons/react/dist/ssr/Link"
import { Link } from "@tanstack/react-router"
import { PushPinSlashIcon } from "@phosphor-icons/react/dist/ssr/PushPinSlash"
import { ShareNetworkIcon } from "@phosphor-icons/react/dist/ssr/ShareNetwork"
import { SlackLogoIcon } from "@phosphor-icons/react/dist/ssr/SlackLogo"
import { TrashIcon } from "@phosphor-icons/react/dist/ssr/Trash"
import { TreeStructureIcon } from "@phosphor-icons/react/dist/ssr/TreeStructure"
import { useState } from "react"

import {
  ContextMenuItem,
  DropdownMenuItem,
  DropdownMenuSubTrigger,
} from "@/components/MenuItem"
import type { AgentThread } from "@/features/agents/lib/types"
import { reportError } from "@/lib/errorReporting"

export type ThreadMenuKind = "dropdown" | "context"

const MENU = {
  dropdown: { Item: DropdownMenuItem, Separator: DropdownMenuSeparator },
  context: { Item: ContextMenuItem, Separator: ContextMenuSeparator },
} as const

const ICON_SIZE = 14

export function ThreadMenuItems({
  menu = "dropdown",
  thread,
  pinned,
  archived,
  isDeleting,
  onRename,
  openIn,
  onShare,
  onCopyLink,
  onTogglePin,
  onToggleViewed,
  onToggleArchived,
  onRevokeLocalAccess,
  onDelete,
}: {
  menu?: ThreadMenuKind
  thread: AgentThread
  pinned: boolean
  archived: boolean
  isDeleting: boolean
  openIn?: { split?: () => void; tab?: () => void; window?: () => void }
  onRename?: () => void
  onShare?: () => void
  /** Copies the open page's link, so only the header offers it. */
  onCopyLink?: () => void
  onTogglePin: () => void
  onToggleViewed: () => void
  onToggleArchived: () => void
  onRevokeLocalAccess?: () => void
  onDelete: () => void
}) {
  const { Item, Separator } = MENU[menu]
  const [submenu, setSubmenu] = useState<"diagnostics" | "open-in" | null>(null)
  const openInBrowser = window.openSweDesktop?.openInBrowser
  const diagnosticItems = (
    <>
      {thread.traceUrl && (
        <Item asChild>
          <a href={thread.traceUrl} target="_blank" rel="noreferrer">
            <TreeStructureIcon size={ICON_SIZE} />
            Open trace
          </a>
        </Item>
      )}
      <Item
        disabled={!thread.sandboxId}
        onSelect={() => {
          if (thread.sandboxId)
            void navigator.clipboard.writeText(thread.sandboxId)
        }}
      >
        <CopyIcon size={ICON_SIZE} />
        Copy sandbox ID
      </Item>
      <Item onSelect={() => void navigator.clipboard.writeText(thread.id)}>
        <CopyIcon size={ICON_SIZE} />
        Copy thread ID
      </Item>
    </>
  )
  const openItems = openIn && (
    <>
      <Item onSelect={openIn.split} disabled={!openIn.split}>
        Split view
      </Item>
      {openIn.tab && <Item onSelect={openIn.tab}>New tab</Item>}
      {openIn.window && <Item onSelect={openIn.window}>New window</Item>}
    </>
  )
  if (menu === "context" && submenu) {
    return (
      <>
        <Item
          onKeyDown={(event) => {
            if (event.key === "ArrowLeft") {
              event.preventDefault()
              setSubmenu(null)
            }
          }}
          onSelect={(event) => {
            event.preventDefault()
            setSubmenu(null)
          }}
        >
          <ArrowLeftIcon size={ICON_SIZE} />
          Back
        </Item>
        <Separator />
        {submenu === "open-in" ? openItems : diagnosticItems}
      </>
    )
  }
  return (
    <>
      {openIn &&
        (menu === "context" ? (
          <Item
            onSelect={(event) => {
              event.preventDefault()
              setSubmenu("open-in")
            }}
            onKeyDown={(event) => {
              if (event.key === "ArrowRight") {
                event.preventDefault()
                setSubmenu("open-in")
              }
            }}
          >
            <ArrowSquareOutIcon size={ICON_SIZE} />
            Open in
            <CaretRightIcon size={ICON_SIZE} className="ml-auto" />
          </Item>
        ) : (
          <DropdownMenuSub>
            <DropdownMenuSubTrigger>
              <ArrowSquareOutIcon size={ICON_SIZE} />
              Open in
              <CaretRightIcon size={ICON_SIZE} className="ml-auto" />
            </DropdownMenuSubTrigger>
            <DropdownMenuSubContent className="min-w-40 bg-popover">
              {openItems}
            </DropdownMenuSubContent>
          </DropdownMenuSub>
        ))}
      {onRename && (
        <Item onSelect={onRename}>
          <PencilSimpleIcon size={ICON_SIZE} />
          Rename
        </Item>
      )}
      <Item onSelect={onTogglePin}>
        {pinned ? (
          <PushPinSlashIcon size={ICON_SIZE} />
        ) : (
          <PushPinRegularIcon size={ICON_SIZE} />
        )}
        {pinned ? "Unpin" : "Pin"}
      </Item>
      <Item onSelect={onToggleViewed}>
        {thread.viewed ? (
          <EyeSlashIcon size={ICON_SIZE} />
        ) : (
          <EyeIcon size={ICON_SIZE} />
        )}
        {thread.viewed ? "Mark unread" : "Mark read"}
      </Item>

      {onShare && (
        <Item onSelect={onShare}>
          <ShareNetworkIcon size={ICON_SIZE} />
          Share
        </Item>
      )}

      {(openInBrowser ||
        onRevokeLocalAccess ||
        thread.sourceUrl ||
        thread.automationId) && <Separator />}
      {onRevokeLocalAccess && (
        <Item onSelect={onRevokeLocalAccess}>
          <LaptopRegularIcon size={ICON_SIZE} />
          Revoke local access
        </Item>
      )}

      {openInBrowser && onCopyLink && (
        <Item onSelect={onCopyLink}>
          <LinkIcon size={ICON_SIZE} />
          Copy thread link
        </Item>
      )}

      {openInBrowser && (
        <Item
          onSelect={() => {
            void openInBrowser(
              `/agents/${encodeURIComponent(thread.id)}`
            ).catch((error: unknown) =>
              reportError({ title: "Couldn't open the browser", error })
            )
          }}
        >
          <ArrowSquareOutIcon size={ICON_SIZE} />
          Open in Browser
        </Item>
      )}

      {thread.sourceUrl && (
        <Item asChild>
          <a
            href={SlackLinks.normalize(thread.sourceAppUrl ?? thread.sourceUrl)}
            target="_blank"
            rel="noreferrer"
          >
            <SlackLogoIcon size={ICON_SIZE} />
            Open in Slack
          </a>
        </Item>
      )}
      {thread.automationId && (
        <Item asChild>
          <Link
            to="/agents/automations/$scheduleId"
            params={{ scheduleId: thread.automationId }}
          >
            <LightningIcon size={ICON_SIZE} />
            Open automation
          </Link>
        </Item>
      )}
      <Separator />
      {menu === "context" ? (
        <Item
          onKeyDown={(event) => {
            if (event.key === "ArrowRight") {
              event.preventDefault()
              setSubmenu("diagnostics")
            }
          }}
          onSelect={(event) => {
            event.preventDefault()
            setSubmenu("diagnostics")
          }}
        >
          <CodeIcon size={ICON_SIZE} />
          Diagnostics
          <CaretRightIcon size={ICON_SIZE} className="ml-auto" />
        </Item>
      ) : (
        <DropdownMenuSub>
          <DropdownMenuSubTrigger>
            <CodeIcon size={ICON_SIZE} />
            Diagnostics
            <CaretRightIcon size={ICON_SIZE} className="ml-auto" />
          </DropdownMenuSubTrigger>
          <DropdownMenuSubContent className="min-w-40 border-default bg-elevated">
            {diagnosticItems}
          </DropdownMenuSubContent>
        </DropdownMenuSub>
      )}
      <Separator />
      <Item onSelect={onToggleArchived}>
        {archived ? (
          <ArrowCounterClockwiseIcon size={ICON_SIZE} />
        ) : (
          <ArchiveIcon size={ICON_SIZE} />
        )}
        {archived ? "Unarchive" : "Archive"}
      </Item>
      <Item
        className="text-error-secondary"
        onSelect={onDelete}
        disabled={isDeleting}
      >
        <TrashIcon size={ICON_SIZE} />
        {isDeleting ? "Deleting…" : "Delete"}
      </Item>
    </>
  )
}
