import { Button } from "@langchain/macaw-components/Button"
import { CaretRightIcon } from "@langchain/macaw-components/icons"
import { useId, useState } from "react"
import type { ReactNode } from "react"

import { cn } from "@/lib/utils"

export function ExpandableMessageChip({
  label,
  actions,
  children,
  testId,
  accessibleLabel,
  messageIds,
  expanded,
  onExpandedChange,
}: {
  label: ReactNode
  actions?: ReactNode
  children: ReactNode
  testId?: string
  accessibleLabel?: string
  messageIds?: string[]
  expanded?: boolean
  onExpandedChange?: (expanded: boolean) => void
}) {
  const [internalOpen, setInternalOpen] = useState(false)
  const open = expanded ?? internalOpen
  const contentId = useId()

  return (
    <div>
      <div
        className="group/row flex max-w-full items-center gap-space-1"
        data-message-id={open ? undefined : messageIds?.[0]}
        data-message-ids={messageIds ? JSON.stringify(messageIds) : undefined}
      >
        <Button
          color="secondary"
          variant="plain"
          size="xs"
          type="button"
          data-testid={testId}
          aria-label={accessibleLabel}
          aria-labelledby={accessibleLabel ? undefined : `${contentId}-label`}
          aria-expanded={open}
          aria-controls={open ? contentId : undefined}
          onClick={() => {
            setInternalOpen(!open)
            onExpandedChange?.(!open)
          }}
          className="min-w-0 shrink gap-space-2 rounded-full border border-default bg-surface-level-2 px-space-2 py-space-1 text-secondary hover:bg-surface-level-2-hover hover:text-primary focus-visible:ring-2 focus-visible:ring-focus focus-visible:outline-none"
        >
          <CaretRightIcon
            size={12}
            weight="bold"
            aria-hidden
            className={cn(
              "shrink-0 transition-transform duration-fast",
              open && "rotate-90"
            )}
          />
          <span id={`${contentId}-label`} className="min-w-0 truncate">
            {label}
          </span>
        </Button>
        {actions}
      </div>
      {open && <div id={contentId}>{children}</div>}
    </div>
  )
}
