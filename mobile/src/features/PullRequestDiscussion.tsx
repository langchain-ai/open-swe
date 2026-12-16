import * as Haptics from "expo-haptics"
import { useCallback, useEffect, useMemo, useState } from "react"
import {
  ActivityIndicator,
  Linking,
  Pressable,
  StyleSheet,
  Text,
  TextInput,
  View,
} from "react-native"

import { compactAge } from "@/core/models"
import {
  openConversations,
  plainFirstLine,
  REVIEW_STATE_WORDS,
  threadLocation,
  timeline,
  type Author,
  type Block,
  type Conversation,
  type PullRequestRef,
  type Reply,
  type ReviewDetail,
  type ReviewThread,
  type Said,
} from "@/core/review"
import { Card, Symbol } from "@/design/components"
import { MarkdownText } from "@/design/MarkdownText"
import { Theme } from "@/design/theme"
import { useAgentStore } from "@/state/appModel"

const NO_MIRRORED: ReadonlySet<number> = new Set()

/**
 * The pull request's discussion as the dashboard shows it: a box to comment,
 * the inline threads still open, then everything said and pushed, newest first.
 */
export function PullRequestDiscussion({
  pr,
  review,
}: {
  pr: PullRequestRef
  review: ReviewDetail | null
}) {
  const store = useAgentStore()
  const [conversation, setConversation] = useState<Conversation | null>(null)
  const [failed, setFailed] = useState(false)
  const key = `${pr.owner}/${pr.repo}#${pr.number}`

  const load = useCallback(
    () =>
      store.service.conversation(pr).then(
        (value) => {
          setConversation(value)
          setFailed(false)
        },
        (error: unknown) => {
          console.debug("Conversation unavailable", error)
          setFailed(true)
        }
      ),
    // The ref is rebuilt each render; its key is what changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [store, key]
  )
  useEffect(() => {
    void load()
  }, [load])

  const open = useMemo(
    () =>
      conversation
        ? openConversations(
            conversation.threads,
            review?.mirroredThreadIDs ?? NO_MIRRORED
          )
        : [],
    [conversation, review]
  )
  const blocks = useMemo(
    () => (conversation ? timeline(conversation) : []),
    [conversation]
  )

  return (
    <View style={{ gap: 20 }}>
      <CommentBox pr={pr} onPosted={load} />
      {conversation === null ? (
        failed ? (
          <Text style={styles.note}>Couldn't load the discussion.</Text>
        ) : (
          <ActivityIndicator style={{ paddingVertical: 24 }} />
        )
      ) : (
        <>
          {open.length > 0 ? (
            <View style={{ gap: 8 }}>
              <Text style={styles.sectionTitle}>
                Open conversations · {open.length}
              </Text>
              <Card radius={16}>
                {open.map((thread, index) => (
                  <OpenThread
                    key={thread.id}
                    thread={thread}
                    first={index === 0}
                  />
                ))}
              </Card>
            </View>
          ) : null}
          {blocks.length === 0 ? (
            <Text style={styles.note}>No one has commented yet.</Text>
          ) : (
            <View style={{ gap: 12 }}>
              {blocks.map((block) => (
                <TimelineBlock key={block.key} block={block} />
              ))}
            </View>
          )}
        </>
      )}
    </View>
  )
}

function CommentBox({
  pr,
  onPosted,
}: {
  pr: PullRequestRef
  onPosted: () => Promise<void>
}) {
  const store = useAgentStore()
  const [body, setBody] = useState("")
  const [posting, setPosting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const canPost = body.trim().length > 0 && !posting

  const post = async () => {
    setPosting(true)
    setError(null)
    try {
      await store.service.postComment(pr, body.trim())
      setBody("")
      await onPosted()
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Couldn't comment.")
    } finally {
      setPosting(false)
    }
  }

  return (
    <Card radius={16} style={{ padding: 12, gap: 10 }}>
      <TextInput
        value={body}
        onChangeText={setBody}
        placeholder="Leave a comment"
        placeholderTextColor={Theme.textTertiary}
        multiline
        style={styles.input}
      />
      {error ? <Text style={styles.error}>{error}</Text> : null}
      <Pressable
        onPress={post}
        disabled={!canPost}
        style={[styles.commentButton, { opacity: canPost ? 1 : 0.4 }]}
      >
        {posting ? (
          <ActivityIndicator color={Theme.onBrand} />
        ) : (
          <Text
            style={{ color: Theme.onBrand, fontSize: 15, fontWeight: "600" }}
          >
            Comment
          </Text>
        )}
      </Pressable>
    </Card>
  )
}

/** An open inline thread: where it was left, and its comments when expanded. */
function OpenThread({
  thread,
  first,
}: {
  thread: ReviewThread
  first: boolean
}) {
  const [expanded, setExpanded] = useState(false)
  const last = thread.comments.at(-1)
  return (
    <View style={[!first && styles.divider]}>
      <Pressable
        onPress={() => {
          void Haptics.selectionAsync()
          setExpanded((value) => !value)
        }}
        style={styles.threadRow}
      >
        <Symbol
          name={expanded ? "chevron.down" : "chevron.right"}
          size={12}
          color={Theme.textTertiary}
        />
        <Text style={styles.location} numberOfLines={1}>
          {threadLocation(thread)}
        </Text>
        {thread.outdated ? <Text style={styles.meta}>Outdated</Text> : null}
        <View style={{ flex: 1 }} />
        <Text style={styles.meta}>
          {thread.comments.length}{" "}
          {thread.comments.length === 1 ? "comment" : "comments"}
          {last ? ` · ${compactAge(last.createdAt)}` : ""}
        </Text>
      </Pressable>
      {expanded ? (
        <View style={{ paddingHorizontal: 14, paddingBottom: 12, gap: 12 }}>
          {thread.comments.map((comment) => (
            <View key={comment.id} style={{ gap: 4 }}>
              <Byline
                author={comment.author}
                verb="commented"
                at={comment.createdAt}
              />
              <MarkdownText source={comment.body} />
            </View>
          ))}
        </View>
      ) : null}
    </View>
  )
}

function TimelineBlock({ block }: { block: Block }) {
  switch (block.kind) {
    case "commits":
      return <PushedCommits block={block} />
    case "replies":
      return (
        <Card radius={16} style={styles.item}>
          <Byline
            author={block.author}
            verb={`replied in ${block.replies.length} ${block.replies.length === 1 ? "thread" : "threads"}`}
            at={block.replies[0]?.comment.createdAt}
          />
          <Replies replies={block.replies} />
        </Card>
      )
    case "item":
      return <SaidItem block={block} />
  }
}

function SaidItem({ block }: { block: Extract<Block, { kind: "item" }> }) {
  const { item, earlier, started, replies } = block
  const bot = item.author?.bot === true
  const [expanded, setExpanded] = useState(!bot)
  const verb = said(item, started.length)
  const firstLine = plainFirstLine(item.body)

  return (
    <Card radius={16} style={styles.item}>
      <Pressable
        onPress={() => {
          void Haptics.selectionAsync()
          setExpanded((value) => !value)
        }}
        disabled={!bot}
        style={{ gap: 4 }}
      >
        <View style={{ flexDirection: "row", alignItems: "center", gap: 6 }}>
          <View style={{ flex: 1 }}>
            <Byline author={item.author} verb={verb} at={item.createdAt} />
          </View>
          {earlier.length > 0 ? (
            <Text style={styles.meta}>×{earlier.length + 1}</Text>
          ) : null}
          <Pressable onPress={() => Linking.openURL(item.url)} hitSlop={8}>
            <Symbol
              name="arrow.up.right"
              size={12}
              color={Theme.textTertiary}
            />
          </Pressable>
        </View>
        {item.body.trim() ? (
          expanded ? (
            <MarkdownText source={item.body} />
          ) : firstLine ? (
            <Text style={styles.folded} numberOfLines={1}>
              {firstLine}
            </Text>
          ) : null
        ) : null}
      </Pressable>
      {started.length > 0 ? (
        <View style={styles.nested}>
          {started.map((thread) => (
            <StartedThread key={thread.id} thread={thread} />
          ))}
        </View>
      ) : null}
      {replies.length > 0 ? <Replies replies={replies} /> : null}
    </Card>
  )
}

/** "commented", "approved", or "left 3 comments" for a review that only opened threads. */
function said(item: Said, started: number): string {
  if (item.kind === "comment") return "commented"
  if (item.state === "COMMENTED" && !item.body.trim() && started > 0)
    return `left ${started} ${started === 1 ? "comment" : "comments"}`
  return item.state ? REVIEW_STATE_WORDS[item.state] : "reviewed"
}

/** A thread a review opened: where, and its first comment. */
function StartedThread({ thread }: { thread: ReviewThread }) {
  const first = thread.comments[0]
  if (!first) return null
  return (
    <View style={{ gap: 4 }}>
      <Text style={styles.location}>
        {threadLocation(thread)}
        {thread.resolved
          ? "  · Resolved"
          : thread.outdated
            ? "  · Outdated"
            : ""}
      </Text>
      <MarkdownText source={first.body} />
    </View>
  )
}

function Replies({ replies }: { replies: Reply[] }) {
  return (
    <View style={styles.nested}>
      {replies.map(({ thread, comment }) => (
        <View key={comment.id} style={{ gap: 4 }}>
          <Text style={styles.location}>{threadLocation(thread)}</Text>
          <MarkdownText source={comment.body} />
        </View>
      ))}
    </View>
  )
}

function PushedCommits({
  block,
}: {
  block: Extract<Block, { kind: "commits" }>
}) {
  const [expanded, setExpanded] = useState(false)
  const { commits } = block
  const newest = commits[0]
  return (
    <View style={{ paddingHorizontal: 4 }}>
      <Pressable
        onPress={() => {
          void Haptics.selectionAsync()
          setExpanded((value) => !value)
        }}
        style={{ flexDirection: "row", alignItems: "center", gap: 8 }}
      >
        <Symbol
          name="arrow.triangle.branch"
          size={13}
          color={Theme.textTertiary}
        />
        <Text style={[styles.meta, { flex: 1 }]} numberOfLines={1}>
          <Text style={{ color: Theme.textPrimary, fontWeight: "500" }}>
            {newest?.author?.login ?? "Someone"}
          </Text>{" "}
          pushed {commits.length} {commits.length === 1 ? "commit" : "commits"}
          {newest ? ` · ${compactAge(newest.createdAt)}` : ""}
        </Text>
        <Symbol
          name={expanded ? "chevron.down" : "chevron.right"}
          size={12}
          color={Theme.textTertiary}
        />
      </Pressable>
      {expanded ? (
        <View style={{ paddingLeft: 21, paddingTop: 8, gap: 6 }}>
          {commits.map((commit) => (
            <Pressable
              key={commit.sha}
              onPress={() => Linking.openURL(commit.url)}
              style={{ flexDirection: "row", gap: 8 }}
            >
              <Text
                style={[styles.meta, { flex: 1, color: Theme.textPrimary }]}
                numberOfLines={1}
              >
                {commit.message.split("\n")[0]}
              </Text>
              <Text style={[styles.meta, styles.sha]}>
                {commit.sha.slice(0, 7)}
              </Text>
            </Pressable>
          ))}
        </View>
      ) : null}
    </View>
  )
}

function Byline({
  author,
  verb,
  at,
}: {
  author: Author | null
  verb: string
  at?: Date
}) {
  return (
    <Text style={styles.meta} numberOfLines={1}>
      <Text style={{ color: Theme.textPrimary, fontWeight: "600" }}>
        {author?.login ?? "Someone"}
      </Text>
      {author?.bot ? " (bot)" : ""} {verb}
      {at ? ` · ${compactAge(at)}` : ""}
    </Text>
  )
}

const styles = StyleSheet.create({
  note: {
    fontSize: 15,
    color: Theme.textSecondary,
    textAlign: "center",
    paddingVertical: 24,
  },
  sectionTitle: {
    fontSize: 15,
    fontWeight: "600",
    color: Theme.textSecondary,
    paddingHorizontal: 4,
  },
  input: {
    minHeight: 64,
    maxHeight: 180,
    fontSize: 16,
    color: Theme.textPrimary,
    textAlignVertical: "top",
  },
  error: { fontSize: 13, color: Theme.error },
  commentButton: {
    alignSelf: "flex-end",
    height: 36,
    minWidth: 96,
    paddingHorizontal: 16,
    borderRadius: 18,
    alignItems: "center",
    justifyContent: "center",
    backgroundColor: Theme.brand,
  },
  divider: {
    borderTopWidth: StyleSheet.hairlineWidth,
    borderTopColor: Theme.separator,
  },
  threadRow: {
    flexDirection: "row",
    alignItems: "center",
    gap: 8,
    paddingHorizontal: 14,
    paddingVertical: 12,
  },
  location: {
    fontSize: 13,
    fontFamily: "Menlo",
    color: Theme.textSecondary,
    flexShrink: 1,
  },
  meta: { fontSize: 13, color: Theme.textTertiary },
  item: { padding: 14, gap: 10 },
  folded: { fontSize: 15, color: Theme.textSecondary },
  nested: {
    gap: 12,
    paddingLeft: 12,
    borderLeftWidth: 2,
    borderLeftColor: Theme.stroke,
  },
  sha: { fontFamily: "Menlo" },
})
