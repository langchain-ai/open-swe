import { Button } from "@langchain/macaw-components/Button"
import { Input } from "@langchain/macaw-components/Input"
import { useId, useState } from "react"

import {
  DESIGN_QA_REPOSITORY,
  parsePullRequestInput,
  repositoryOf,
  supportsRepository,
} from "../lib/pullRequest"
import { useRouter } from "../lib/router"

/** Opens the Design QA page of a pull request someone types or pastes, once they submit it. */
export function OpenPullRequestInput() {
  const { navigate } = useRouter()
  const hintId = useId()
  const [value, setValue] = useState("")
  const [invalid, setInvalid] = useState(false)

  const open = (text: string) => {
    const pr = parsePullRequestInput(text, [DESIGN_QA_REPOSITORY])
    if (!pr || !supportsRepository(repositoryOf(pr))) {
      setInvalid(text.trim().length > 0)
      return
    }
    setValue("")
    setInvalid(false)
    navigate({ page: "pull", pr, run: null })
  }

  return (
    <form
      className="w-full"
      onSubmit={(event) => {
        event.preventDefault()
        open(value)
      }}
    >
      <div className="flex items-start gap-space-2">
        <Input
          size="sm"
          className="min-w-0 flex-1"
          debounceMs={0}
          aria-label="Open Design QA for a pull request"
          isError={invalid}
          aria-describedby={invalid ? hintId : undefined}
          placeholder="PR number or link"
          value={value}
          onChange={(next) => {
            setValue(next)
            setInvalid(false)
          }}
        />
        <Button size="sm" type="submit">
          Open PR
        </Button>
      </div>
      {invalid && (
        <p
          id={hintId}
          role="alert"
          className="mt-space-2 text-xs text-error-secondary"
        >
          Enter a langchainplus PR number or GitHub pull request link.
        </p>
      )}
    </form>
  )
}
