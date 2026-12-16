import { router, type Href } from "expo-router"

/** The thread route's id for a thread before its first message. */
export const NEW_THREAD_ID = "new"

export const newThreadHref: Href = {
  pathname: "/thread/[id]",
  params: { id: NEW_THREAD_ID },
}

export const threadHref = (id: string): Href => ({
  pathname: "/thread/[id]",
  params: { id },
})
export const changesHref = (id: string): Href => ({
  pathname: "/changes/[id]",
  params: { id },
})
export const detailsHref = (id: string): Href => ({
  pathname: "/details/[id]",
  params: { id },
})

/**
 * Show a thread, or a new one for null, from anywhere: whatever covers the
 * sidebar and its thread closes, and the thread screen takes the thread in
 * place, so the thread stack never grows.
 */
export function showThread(id: string | null) {
  router.dismissTo(id ? threadHref(id) : newThreadHref)
}

/** Close a screen opened over the threads, or show a new thread if it was opened directly. */
export function closeScreen() {
  if (router.canGoBack()) router.back()
  else showThread(null)
}
