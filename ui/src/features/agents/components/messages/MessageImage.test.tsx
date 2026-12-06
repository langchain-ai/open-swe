/** @vitest-environment jsdom */

import { TooltipProvider } from "@langchain/macaw-components/Tooltip"
import { fireEvent, render, screen } from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"

import { MessageImage } from "./MessageImage"

afterEach(() => vi.restoreAllMocks())

it("downloads an expanded image under its file name", () => {
  const click = vi
    .spyOn(HTMLAnchorElement.prototype, "click")
    .mockImplementation(() => {})
  render(
    <TooltipProvider>
      <MessageImage
        chunk={{
          kind: "image",
          base64: "aGk=",
          mimeType: "image/png",
          fileName: "shot.png",
        }}
      />
    </TooltipProvider>
  )

  fireEvent.click(screen.getByRole("button", { name: "Expand shot.png" }))
  fireEvent.click(screen.getByRole("button", { name: "Download image" }))

  const anchor = click.mock.contexts[0] as HTMLAnchorElement
  expect(anchor.download).toBe("shot.png")
  expect(anchor.href).toBe("data:image/png;base64,aGk=")
})
