import type { Query } from "@tanstack/react-query"

/**
 * Topics the backend invalidates when data changes
 * (`openswe/ui_invalidations/topics.py`). A query lists the ones it reads in
 * `meta.invalidatedBy`; an invalidation of any of them refetches it, so it
 * never needs a `refetchInterval`.
 */
type Topic = "settings" | "routing" | "announcements" | "slack-channels"
/** Topics whose records each have one of their own, `<topic>/<key>`. */
type KeyedTopic =
  | "threads"
  | "required-checks"
  | "notifications"
  | "gateway-spend"
  | "review-styles"
  | "pull-requests"
  | "pull-request-checks"
  | "pull-request-state"
  | "thread-queues"
  | "thread-browsers"
  | "thread-background-work"
  | "task-workers"
  | "plugin-documents"
  | "plugin-chat-calls"
  | "app-previews"

export type InvalidationTopic = string

export function invalidationTopic(name: Topic | KeyedTopic): InvalidationTopic
export function invalidationTopic(
  name: KeyedTopic,
  key: string
): InvalidationTopic
export function invalidationTopic(
  name: Topic | KeyedTopic,
  key?: string
): InvalidationTopic {
  return key === undefined ? name : `${name}/${key}`
}

/** The topics a query reads: listed in `meta.invalidatedBy`, or read from its data. */
export function queryTopics(query: Query): readonly InvalidationTopic[] {
  const topics = query.meta?.invalidatedBy
  return typeof topics === "function"
    ? topics(query.state.data)
    : (topics ?? [])
}
