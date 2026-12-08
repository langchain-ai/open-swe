import { createContext } from "react"

/** The desktop split layout supplies this per keyed page, independently of stream activity. */
export const ThreadPaneContext = createContext<{
  /** Only this pane may publish window-level effects or receive global shortcuts. */
  focused: boolean
  /** This pane shares the available width and should render without its right panel. */
  split: boolean
  /** Reveal this thread at full width without remounting its page. */
  onExpand?: () => void
} | null>(null)
