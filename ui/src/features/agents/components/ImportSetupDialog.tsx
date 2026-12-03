import { Button } from "@langchain/macaw-components/Button"
import { Dialog, DialogContent } from "@langchain/macaw-components/Dialog"
import { ArrowSquareInIcon } from "@phosphor-icons/react/dist/ssr/ArrowSquareIn"
import { useQuery } from "@tanstack/react-query"

import { useState } from "react"

import {
  readPreference,
  writePreference,
} from "@/features/reviews/lib/preferences"

const ANSWERED_KEY = "open-swe.agents.import-setup-offer"

/**
 * Offer once per device to import the Claude Code or Codex setup found on it,
 * or whenever `requested`, as from Settings.
 */
export function ImportSetupDialog(props: {
  onImport: () => void
  requested?: boolean
  onAnswer?: () => void
}) {
  const detect = window.openSweDesktop?.detectAgentSetups
  const [answered, setAnswered] = useState(
    () => !props.requested && readPreference(ANSWERED_KEY) !== null
  )
  const setups = useQuery({
    queryKey: ["desktop-agent-setups"],
    queryFn: () => detect?.() ?? { claude: false, codex: false },
    enabled: Boolean(detect) && !answered,
    staleTime: Infinity,
  })
  const tools = [
    setups.data?.claude && "Claude Code",
    setups.data?.codex && "Codex",
  ].filter((tool) => typeof tool === "string")

  const answer = (choice: "imported" | "dismissed") => {
    writePreference(ANSWERED_KEY, choice)
    setAnswered(true)
    props.onAnswer?.()
    if (choice === "imported") props.onImport()
  }

  return (
    <Dialog
      open={!answered && (props.requested || tools.length > 0)}
      onOpenChange={(next) => {
        if (!next) answer("dismissed")
      }}
    >
      <DialogContent
        title={`Bring over your ${tools.length ? tools.join(" and ") : "Claude Code or Codex"} setup?`}
        titleIcon={ArrowSquareInIcon}
        description="Robin will look at your sessions, skills, instructions and MCP servers, show you one checklist, and change nothing until you approve."
        showClose={false}
        className="w-[min(28rem,calc(100vw-2rem))]"
      >
        <div className="flex justify-end gap-space-2">
          <Button
            color="secondary"
            variant="outlined"
            onClick={() => answer("dismissed")}
          >
            Not now
          </Button>
          <Button
            leftDecorator={ArrowSquareInIcon}
            onClick={() => answer("imported")}
          >
            Import
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  )
}
