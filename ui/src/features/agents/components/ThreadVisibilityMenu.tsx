import { GlobeRegularIcon } from "@langchain/macaw-components/icons"
import type { IconComponent } from "@langchain/macaw-components/Icon"
import { Button } from "@langchain/macaw-components/Button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@langchain/macaw-components/DropdownMenu"
import { LockIcon } from "@phosphor-icons/react/dist/ssr/Lock"
import { LinkIcon } from "@phosphor-icons/react/dist/ssr/Link"
import { ShareNetworkIcon } from "@phosphor-icons/react/dist/ssr/ShareNetwork"

import { DropdownMenuItem } from "@/components/MenuItem"
import { MenuCheckItem } from "@/features/agents/components/MenuCheckItem"
import type { ThreadVisibility } from "@/lib/api"
import { useId } from "react"

const OPTIONS: Record<
  ThreadVisibility,
  { label: string; description: string; Icon: IconComponent }
> = {
  private: {
    label: "Private",
    description: "Only you can view",
    Icon: LockIcon,
  },
  public: {
    label: "Shared",
    description: "Anyone with the link can view",
    Icon: GlobeRegularIcon,
  },
}
const ORDER: ThreadVisibility[] = ["private", "public"]
// A private thread's trigger invites sharing rather than restating its state.
const UNSHARED_TRIGGER = { label: "Share", Icon: ShareNetworkIcon }

export function ThreadVisibilityMenu({
  value,
  onChange,
  onCopyLink,
  disabledValues = [],
  busy = false,
  open,
  onOpenChange,
  showPrivateLabel = false,
}: {
  value: ThreadVisibility
  onChange: (next: ThreadVisibility) => void
  onCopyLink?: () => void
  disabledValues?: ThreadVisibility[]
  busy?: boolean
  open?: boolean
  onOpenChange?: (open: boolean) => void
  showPrivateLabel?: boolean
}) {
  const trigger =
    value === "private" && !showPrivateLabel ? UNSHARED_TRIGGER : OPTIONS[value]
  const descriptionId = useId()
  return (
    <DropdownMenu open={open} onOpenChange={onOpenChange}>
      <DropdownMenuTrigger asChild>
        <Button
          color="secondary"
          variant={value === "private" ? "plain" : "outlined"}
          aria-label="Thread visibility"
          aria-busy={busy}
          disabled={busy}
          data-no-drag=""
          leftDecorator={trigger.Icon}
          className="shrink-0 data-[state=open]:bg-elevated-hover/80 dark:data-[state=open]:bg-elevated-hover/40"
        >
          {trigger.label}
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="min-w-56 p-space-2">
        <DropdownMenuLabel className="px-0.5 pt-0.5 pb-2.5 text-sm font-medium text-primary">
          Share thread
        </DropdownMenuLabel>
        {ORDER.map((option) => {
          const { label, description, Icon } = OPTIONS[option]
          return (
            <MenuCheckItem
              key={option}
              type="radio"
              indicator="end"
              className="items-start px-1.5"
              aria-describedby={`${descriptionId}-${option}`}
              checked={option === value}
              disabled={disabledValues.includes(option)}
              onSelect={() => {
                if (option !== value) onChange(option)
              }}
            >
              <Icon
                size={14}
                weight="regular"
                className="mt-0.75 mr-0.5 shrink-0 text-icon-secondary"
              />
              <span className="flex min-w-0 flex-col">
                <span>{label}</span>
                <span
                  id={`${descriptionId}-${option}`}
                  aria-hidden="true"
                  className="text-xs text-quaternary"
                >
                  {description}
                </span>
              </span>
            </MenuCheckItem>
          )
        })}
        {onCopyLink && (
          <>
            <DropdownMenuSeparator className="mt-space-3 mb-space-2" />
            <div className="flex justify-end">
              {/* A menu item styled as a button, so arrow keys and Enter still reach it. */}
              <DropdownMenuItem
                onSelect={onCopyLink}
                className="h-6 min-h-0 gap-1.5 rounded-sm border border-transparent bg-elevated-hover/80 px-space-2 text-xs text-secondary hover:bg-elevated-hover focus:bg-elevated-hover dark:bg-elevated-hover/40 dark:hover:bg-elevated-hover/80 dark:focus:bg-elevated-hover/80"
              >
                <LinkIcon
                  aria-hidden
                  size={14}
                  weight="regular"
                  className="text-icon-secondary"
                />
                Copy thread link
              </DropdownMenuItem>
            </div>
          </>
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
