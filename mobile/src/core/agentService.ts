import * as Crypto from "expo-crypto"

import type { APIClient } from "./apiClient"
import { APIError, type LangGraphConnection } from "./apiClient"
import {
  decodeBranchDiff,
  decodeIdentity,
  decodePullRequestHealth,
  decodeThread,
  healthDescribes,
  isAutomaticallyDelegatedWorker,
  isObject,
  stringAt,
  type AgentThread,
  type BranchDiff,
  type Identity,
  type PullRequestHealth,
  type PullRequestSummary,
} from "./models"
import {
  decodeConversation,
  decodeReviewDetail,
  type Conversation,
  type PullRequestRef,
  type ReviewDetail,
  type ReviewEvent,
} from "./review"
import { decodeSpendLimits, type SpendLimit } from "./usage"

/**
 * A new agent to start. Its thread and prompt message ids are minted by the
 * app, so the thread page can show both before the server answers.
 */
export interface AgentStart {
  threadID: string
  messageID: string
  prompt: string
  repo: string | null
  visibility: AgentVisibility
  model: ModelChoice
}

/** The fix-up agent's thread, and whether one was already working on the pull request. */
export interface FixUpResult {
  threadID: string | null
  alreadyRunning: boolean
}

/** Who can see a new agent: just its owner, or everyone in the workspace. */
export type AgentVisibility = "private" | "workspace"

export const VISIBILITY_TITLES: Record<AgentVisibility, string> = {
  private: "Private",
  workspace: "Shared",
}

/** A model the person can pick for a thread, from the dashboard's `/options`. */
export interface ModelOption {
  id: string
  label: string
  defaultEffort: string
}

/** What the composer's model menu offers. */
export interface ModelChoices {
  /** False when the workspace leaves the model to Auto; the menu is then hidden. */
  enabled: boolean
  models: ModelOption[]
  /** The person's default model from their profile, when it is one of `models`. */
  preferred: string | null
}

/**
 * The model a new agent runs: Auto, the person's own default, or a model picked
 * in the composer, configured as the dashboard configures it.
 */
export type ModelChoice =
  | { kind: "auto" }
  | { kind: "personal" }
  | { kind: "model"; model: ModelOption }

export function modelConfigurable(
  choice: ModelChoice
): Record<string, string | boolean> {
  switch (choice.kind) {
    case "auto":
      return { model_selection: "auto" }
    case "personal":
      return { use_personal_model: true }
    case "model":
      return {
        agent_model_id: choice.model.id,
        agent_effort: choice.model.defaultEffort,
        model_selection: "explicit",
      }
  }
}

/**
 * A follow-up's model: null carries no model, so the thread keeps the one it
 * runs; a choice changed in the composer switches the thread to it, as the
 * dashboard's follow-ups do.
 */
export function followUpConfigurable(
  changed: ModelChoice | null
): Record<string, string | boolean> {
  return changed
    ? { ...modelConfigurable(changed), model_selection_changed: true }
    : {}
}

/** Everything the app reads and changes about the signed-in person's agents. */
export interface AgentService {
  readonly threadPageBase: string | null
  /** What a thread's runs stream through, or null without an Agent Server (the demo). */
  readonly langGraph: LangGraphConnection | null

  me(): Promise<Identity>
  threads(): Promise<AgentThread[]>
  /** The person's pinned threads, which the web sidebar lists whatever its filters. */
  pinnedThreads(): Promise<AgentThread[]>
  thread(id: string): Promise<AgentThread>
  branchDiff(id: string): Promise<BranchDiff>
  /** Live GitHub health of `pr`, one of the pull requests the thread tracks. */
  pullRequestHealth(
    id: string,
    pr: PullRequestSummary
  ): Promise<PullRequestHealth | null>

  /** The dashboard's review of a pull request: its walkthrough and Robin's findings. */
  review(pr: PullRequestRef): Promise<ReviewDetail>
  /** The pull request's GitHub discussion: comments, reviews, pushes and review threads. */
  conversation(pr: PullRequestRef): Promise<Conversation>
  /** Comment on the pull request on GitHub. */
  postComment(pr: PullRequestRef, body: string): Promise<void>
  /** Approve, request changes or comment on the pull request as a GitHub review. */
  submitReview(
    pr: PullRequestRef,
    event: ReviewEvent,
    body: string
  ): Promise<void>
  /** Ask Robin to look the pull request over and fix what is clearly broken. */
  fixUp(pr: PullRequestRef): Promise<FixUpResult>

  /** Repositories the person can start agents in, as `owner/name`. */
  repositories(): Promise<string[]>
  defaultVisibility(): Promise<AgentVisibility>
  modelChoices(): Promise<ModelChoices>
  /** The person's gateway spend caps; empty when the gateway can't say. */
  spendLimits(): Promise<SpendLimit[]>
  /** Start a new agent; resolves once the server accepted its first run. */
  startAgent(start: AgentStart): Promise<void>

  /** A stored image a message links to (`TranscriptImage.path`), as a data URL. */
  image(path: string): Promise<string>

  /** End the session on the server, revoking what it holds for it. */
  signOut(): Promise<void>

  rename(id: string, title: string): Promise<void>
  setPinned(id: string, pinned: boolean): Promise<void>
  setResolved(id: string, resolved: boolean): Promise<void>
  /** Stop the thread's live run and the runs queued behind it; answers with the thread as it is now. */
  cancel(id: string): Promise<AgentThread>
}

/**
 * The human message a prompt becomes on the graph. Its id is minted in the
 * app, so the graph's message and the transcript row share it.
 */
export function promptMessage(
  text: string,
  id = Crypto.randomUUID().toLowerCase()
) {
  return {
    id,
    type: "human" as const,
    content: [{ type: "text" as const, text: text.trim() }],
  }
}

/** The `run.start` command the dashboard posts to `/threads/{id}/commands`. */
export function runCommand(
  threadID: string,
  message: ReturnType<typeof promptMessage>,
  configurable: Record<string, string | boolean>
) {
  return {
    id: 1,
    method: "run.start",
    params: {
      input: { messages: [message] },
      config: { configurable: { ...configurable, thread_id: threadID } },
      assistant_id: "agent",
    },
  }
}

/** The Robin dashboard API, called the way the web dashboard calls it. */
export class LiveAgentService implements AgentService {
  readonly langGraph: LangGraphConnection
  private readonly images = new Map<string, Promise<string>>()

  constructor(readonly client: APIClient) {
    this.langGraph = client.langGraph()
  }

  get threadPageBase(): string {
    return `${this.client.backend}/agents`
  }

  private threadPath(id: string, suffix = ""): string {
    return `/threads/${encodeURIComponent(id)}${suffix}`
  }

  async me(): Promise<Identity> {
    return decodeIdentity(await this.client.get("/me"))
  }

  /**
   * The web sidebar's recents with its default filters: the person's own
   * unresolved, interactive threads, Slack threads left out, newest activity
   * first, with task workers nested under their coordinators. Resolving is how
   * the app archives.
   */
  async threads(): Promise<AgentThread[]> {
    const all: AgentThread[] = []
    while (true) {
      const page = await this.client.get("/threads/page", {
        hierarchy: "true",
        limit: "100",
        offset: String(all.length),
        resolved: "false",
        scope: "interactive",
        owned: "true",
        exclude_source: "slack",
        sort_by: "updated_at",
      })
      const items =
        isObject(page) && Array.isArray(page.items)
          ? page.items.map(decodeThread)
          : []
      all.push(...items)
      if (!isObject(page) || page.hasMore !== true || items.length === 0)
        return all.filter((thread) => !isAutomaticallyDelegatedWorker(thread))
    }
  }

  async pinnedThreads(): Promise<AgentThread[]> {
    const pinned = await this.client.get("/threads/pinned")
    return Array.isArray(pinned)
      ? pinned
          .map(decodeThread)
          .filter((thread) => !isAutomaticallyDelegatedWorker(thread))
      : []
  }

  async thread(id: string): Promise<AgentThread> {
    return decodeThread(await this.client.get(this.threadPath(id)))
  }

  async branchDiff(id: string): Promise<BranchDiff> {
    return decodeBranchDiff(
      await this.client.get(this.threadPath(id, "/branch-diff"))
    )
  }

  async pullRequestHealth(
    id: string,
    pr: PullRequestSummary
  ): Promise<PullRequestHealth | null> {
    const response = await this.client.get(
      this.threadPath(id, "/pull-request-status")
    )
    const all =
      isObject(response) && Array.isArray(response.pullRequests)
        ? response.pullRequests.map(decodePullRequestHealth)
        : []
    return all.find((health) => healthDescribes(health, pr)) ?? null
  }

  private reviewPath({ owner, repo, number }: PullRequestRef): string {
    return `/reviews/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/${number}`
  }

  async review(pr: PullRequestRef): Promise<ReviewDetail> {
    return decodeReviewDetail(await this.client.get(this.reviewPath(pr)))
  }

  async conversation(pr: PullRequestRef): Promise<Conversation> {
    return decodeConversation(
      await this.client.get(`${this.reviewPath(pr)}/conversation`)
    )
  }

  async postComment(pr: PullRequestRef, body: string): Promise<void> {
    await this.client.send(
      "POST",
      `${this.reviewPath(pr)}/conversation/comments`,
      {
        json: { body },
      }
    )
  }

  async submitReview(
    pr: PullRequestRef,
    event: ReviewEvent,
    body: string
  ): Promise<void> {
    await this.client.send("POST", `${this.reviewPath(pr)}/submit-review`, {
      json: { event, body },
    })
  }

  async fixUp({ owner, repo, number }: PullRequestRef): Promise<FixUpResult> {
    const text = await this.client.send(
      "POST",
      `/repos/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/pulls/${number}/thread`,
      { json: { intent: "fix-up", context: null } }
    )
    const response: unknown = text ? JSON.parse(text) : null
    return {
      threadID: stringAt(response, "thread_id") ?? null,
      alreadyRunning: isObject(response) && response.already_running === true,
    }
  }

  async repositories(): Promise<string[]> {
    const payload = await this.client.get("/repos")
    const repositories =
      isObject(payload) && Array.isArray(payload.repositories)
        ? payload.repositories
        : []
    return repositories
      .filter((repo) => isObject(repo) && repo.archived !== true)
      .map((repo) => stringAt(repo, "full_name"))
      .filter((name): name is string => !!name)
      .sort((a, b) => a.localeCompare(b, undefined, { sensitivity: "base" }))
  }

  image(path: string): Promise<string> {
    let image = this.images.get(path)
    if (!image) {
      image = this.client.imageDataURL(path)
      // A failed load is tried again the next time the image shows.
      image.catch(() => this.images.delete(path))
      this.images.set(path, image)
    }
    return image
  }

  async defaultVisibility(): Promise<AgentVisibility> {
    try {
      const preferences = await this.client.get("/me/preferences")
      return stringAt(preferences, "default_visibility") === "public"
        ? "workspace"
        : "private"
    } catch {
      return "private"
    }
  }

  /**
   * The dashboard's own creation path: the first `run.start` on a client-minted
   * thread id creates the thread.
   */
  async modelChoices(): Promise<ModelChoices> {
    const [options, profile] = await Promise.all([
      this.client.get("/options"),
      this.client.get("/profile").catch(() => null),
    ])
    const models = (
      isObject(options) && Array.isArray(options.models) ? options.models : []
    ).flatMap((model): ModelOption[] => {
      const id = stringAt(model, "id")
      const defaultEffort = stringAt(model, "default_effort")
      if (!id || !defaultEffort || !isObject(model) || model.hidden === true)
        return []
      return [{ id, label: stringAt(model, "label") ?? id, defaultEffort }]
    })
    const preferredID = stringAt(profile, "default_thread_model")
    const preferred = models.find((model) => model.id === preferredID)
    return {
      enabled:
        isObject(options) &&
        options.model_selection_enabled === true &&
        models.length > 0,
      models,
      preferred: preferred?.id ?? null,
    }
  }

  async spendLimits(): Promise<SpendLimit[]> {
    return decodeSpendLimits(await this.client.get("/analytics/gateway-spend"))
  }

  async startAgent({
    threadID,
    messageID,
    prompt,
    repo,
    visibility,
    model,
  }: AgentStart): Promise<void> {
    const configurable: Record<string, string | boolean> = {
      ...modelConfigurable(model),
      thread_type: visibility === "private" ? "private" : "workspace",
      ...(repo ? { repo } : { repo_explicitly_none: true }),
    }
    await this.run(
      threadID,
      runCommand(threadID, promptMessage(prompt, messageID), configurable)
    )
  }

  /** Best effort: the app forgets the session either way. */
  async signOut(): Promise<void> {
    try {
      await this.client.send("POST", "/auth/logout")
    } catch {
      // The session is gone from the app regardless; nothing else to do.
    }
  }

  async rename(id: string, title: string): Promise<void> {
    await this.client.send("PATCH", this.threadPath(id), { json: { title } })
  }

  async setPinned(id: string, pinned: boolean): Promise<void> {
    await this.client.send(
      pinned ? "POST" : "DELETE",
      this.threadPath(id, "/pin")
    )
  }

  async cancel(id: string): Promise<AgentThread> {
    return decodeThread(
      JSON.parse(await this.client.send("POST", this.threadPath(id, "/cancel")))
    )
  }

  async setResolved(id: string, resolved: boolean): Promise<void> {
    await this.client.send("POST", this.threadPath(id, "/resolve"), {
      json: { resolved },
    })
  }

  private async run(threadID: string, command: ReturnType<typeof runCommand>) {
    const text = await this.client.send(
      "POST",
      this.threadPath(threadID, "/commands"),
      { json: command }
    )
    let reply: unknown = null
    try {
      reply = JSON.parse(text)
    } catch {
      return
    }
    if (stringAt(reply, "type") === "error") {
      throw new APIError(
        400,
        stringAt(reply, "message") ??
          stringAt(reply, "error") ??
          "The agent did not accept the message."
      )
    }
  }
}
