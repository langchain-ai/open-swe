import { Button } from "@langchain/macaw-components/Button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@langchain/macaw-components/DropdownMenu"
import { ArrowDownIcon, ArrowUpIcon } from "@langchain/macaw-components/icons"

import { MenuChoiceGroup } from "@/features/agents/components/MenuCheckItem"
import type { ReviewSort } from "../search"

type SortDirection = "asc" | "desc"

const fields = [
  { value: "createdAt", label: "Created" },
  { value: "updatedAt", label: "Last updated" },
] as const satisfies ReadonlyArray<{ value: ReviewSort; label: string }>

const orders = [
  { value: "desc", label: "Newest first" },
  { value: "asc", label: "Oldest first" },
] as const satisfies ReadonlyArray<{ value: SortDirection; label: string }>

/** Picks the date the open pull request list is ordered by, and which way. */
export function PullRequestSort({
  sort,
  direction,
  onChange,
}: {
  sort: ReviewSort
  direction: SortDirection
  onChange: (sort: ReviewSort, direction: SortDirection) => void
}) {
  const field = fields.find((option) => option.value === sort)?.label
  const order = orders.find((option) => option.value === direction)?.label
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          size="sm"
          color="secondary"
          variant="outlined"
          className="shrink-0"
          leftDecorator={direction === "asc" ? ArrowUpIcon : ArrowDownIcon}
          aria-label={`Sort by ${field}, ${order?.toLowerCase()}`}
        >
          {field}
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end">
        <MenuChoiceGroup<ReviewSort>
          label="Sort by"
          value={sort}
          onChange={(next) => onChange(next, direction)}
          options={fields}
        />
        <DropdownMenuSeparator />
        <MenuChoiceGroup<SortDirection>
          label="Order"
          value={direction}
          onChange={(next) => onChange(sort, next)}
          options={orders}
        />
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
