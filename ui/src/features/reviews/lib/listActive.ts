import { createContext } from "react"

/**
 * Whether the PR list's per-PR reads (status, review summary, card actions)
 * may run. The list renders and loads its rows regardless; these reads wait
 * until it has been fully on screen once, then keep running.
 */
export const PullRequestListActive = createContext(true)
