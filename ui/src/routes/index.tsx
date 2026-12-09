import { createFileRoute } from "@tanstack/react-router"

import { MovedNotice } from "./__root"

export const Route = createFileRoute("/")({
  component: MovedNotice,
})
