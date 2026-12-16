import { Redirect } from "expo-router"

import { newThreadHref } from "@/navigation/routes"

/** The app opens on a new thread, as the dashboard does. */
export default function Home() {
  return <Redirect href={newThreadHref} />
}
