import * as Crypto from "expo-crypto"
import AsyncStorage from "@react-native-async-storage/async-storage"

import type {
  AgentService,
  AgentVisibility,
  ModelChoice,
  ModelChoices,
} from "@/core/agentService"
import { APIError } from "@/core/apiClient"
import { makeThread, type AgentThread, type Identity } from "@/core/models"
import type { SpendLimit } from "@/core/usage"
import { Observable } from "./observable"
import {
  DEFAULT_SIDEBAR_PREFS,
  loadSidebarPrefs,
  saveSidebarPrefs,
  type SidebarPrefs,
} from "./sidebarPrefs"

const LAST_REPOSITORY_KEY = "lastRepository"

/** A message sent from this device, shown in its thread until the thread shows it itself. */
export interface PendingMessage {
  id: string
  text: string
  /** The server refused it. */
  failed?: boolean
}

const NO_PENDING: readonly PendingMessage[] = []

/**
 * The signed-in person's agents, as the inbox and lists show them.
 *
 * Changes are optimistic: the list updates at once and rolls back if the
 * server refuses.
 */
export class AgentStore extends Observable {
  identity: Identity | undefined
  threads: AgentThread[] = []
  pinnedIDs = new Set<string>()
  hasLoaded = false
  isLoading = false
  errorMessage: string | null = null
  sidebarPrefs: SidebarPrefs = DEFAULT_SIDEBAR_PREFS
  /** The repository a new agent starts in, remembered from the last one. */
  lastRepository: string | null = null
  onUnauthorized: (() => void) | null = null
  /** What composers' model menus offer; null until loaded, or when it failed to load. */
  modelChoices: ModelChoices | null = null
  private modelChoicesRequested = false
  /** The person's spend caps, as of the last time settings opened. */
  spendLimits: SpendLimit[] = []
  private pending = new Map<string, readonly PendingMessage[]>()

  constructor(readonly service: AgentService) {
    super()
    loadSidebarPrefs().then((prefs) => {
      this.sidebarPrefs = prefs
      this.changed()
    })
    AsyncStorage.getItem(LAST_REPOSITORY_KEY).then((repo) => {
      this.lastRepository = repo
    })
  }

  /** Load what the model menus offer, once; a failed load is tried again on the next call. */
  loadModelChoices() {
    if (this.modelChoicesRequested) return
    this.modelChoicesRequested = true
    this.service.modelChoices().then(
      (choices) => {
        this.modelChoices = choices
        this.changed()
      },
      () => {
        this.modelChoicesRequested = false
      }
    )
  }

  /** Refresh the spend caps; a failure keeps the last ones. */
  loadSpendLimits() {
    this.service.spendLimits().then(
      (limits) => {
        this.spendLimits = limits
        this.changed()
      },
      (error: unknown) => console.debug("Spend limits unavailable", error)
    )
  }

  setSidebarPrefs(patch: Partial<SidebarPrefs>) {
    this.sidebarPrefs = { ...this.sidebarPrefs, ...patch }
    saveSidebarPrefs(this.sidebarPrefs)
    this.changed()
  }

  isSectionCollapsed(key: string): boolean {
    return this.sidebarPrefs.collapsedSectionKeys.includes(key)
  }

  toggleSection(key: string) {
    const keys = this.sidebarPrefs.collapsedSectionKeys
    this.setSidebarPrefs({
      collapsedSectionKeys: keys.includes(key)
        ? keys.filter((collapsed) => collapsed !== key)
        : [...keys, key],
    })
  }

  async refresh() {
    if (this.isLoading) return
    this.isLoading = true
    try {
      const [threads, identity, pinned] = await Promise.all([
        this.service.threads(),
        this.service.me().catch(() => this.identity),
        this.service.pinnedThreads().catch(() => null),
      ])
      // Pinned threads show whatever the filters, as in the web sidebar.
      const pinnedThreads =
        pinned ?? this.threads.filter((thread) => this.pinnedIDs.has(thread.id))
      const pinnedIDs = new Set(pinnedThreads.map((thread) => thread.id))
      this.threads = [
        ...pinnedThreads,
        ...threads.filter((thread) => !pinnedIDs.has(thread.id)),
      ]
      this.identity = identity
      this.pinnedIDs = pinnedIDs
      this.hasLoaded = true
      this.errorMessage = null
    } catch (error) {
      this.report(error)
    } finally {
      this.isLoading = false
      this.changed()
    }
  }

  // Derived views

  thread(id: string): AgentThread | undefined {
    return this.threads.find((thread) => thread.id === id)
  }

  isPinned(id: string): boolean {
    return this.pinnedIDs.has(id)
  }

  // Changes

  upsert(thread: AgentThread) {
    const index = this.threads.findIndex(
      (candidate) => candidate.id === thread.id
    )
    this.threads =
      index === -1
        ? [thread, ...this.threads]
        : this.threads.map((candidate, i) => (i === index ? thread : candidate))
    this.changed()
  }

  markViewed(id: string) {
    const thread = this.thread(id)
    if (!thread || thread.status === "running" || thread.viewed) return
    this.upsert({ ...thread, viewed: true })
  }

  async rename(id: string, rawTitle: string) {
    const title = rawTitle.trim().slice(0, 80)
    const thread = this.thread(id)
    if (!title || !thread) return
    const previous = thread.title
    this.upsert({ ...thread, title })
    try {
      await this.service.rename(id, title)
    } catch (error) {
      const current = this.thread(id)
      if (current) this.upsert({ ...current, title: previous })
      this.report(error)
    }
  }

  async togglePin(id: string) {
    const pin = !this.pinnedIDs.has(id)
    const flip = (on: boolean) => {
      const next = new Set(this.pinnedIDs)
      if (on) next.add(id)
      else next.delete(id)
      this.pinnedIDs = next
      this.changed()
    }
    flip(pin)
    try {
      await this.service.setPinned(id, pin)
    } catch (error) {
      flip(!pin)
      this.report(error)
    }
  }

  /**
   * Stop a thread's live run. Not optimistic: showing it stopped before the
   * server agrees would leave a still-running run looking idle. Resolves with
   * whether it stopped.
   */
  async stop(id: string): Promise<boolean> {
    try {
      this.upsert(await this.service.cancel(id))
      return true
    } catch (error) {
      this.report(error)
      return false
    }
  }

  async archive(id: string) {
    const index = this.threads.findIndex((thread) => thread.id === id)
    if (index === -1) return
    const removed = this.threads[index]
    this.threads = this.threads.filter((thread) => thread.id !== id)
    this.changed()
    try {
      await this.service.setResolved(id, true)
    } catch (error) {
      const next = [...this.threads]
      next.splice(Math.min(index, next.length), 0, removed)
      this.threads = next
      this.report(error)
    }
  }

  /**
   * Start an agent; returns its thread id at once, before the server answers,
   * as the dashboard does. Its row and its prompt are seeded, so the inbox and
   * the thread page show both right away; a start the server refuses leaves
   * the prompt marked as not sent.
   */
  startAgent(
    prompt: string,
    repo: string | null,
    visibility: AgentVisibility,
    model: ModelChoice
  ): string {
    const threadID = Crypto.randomUUID().toLowerCase()
    const messageID = Crypto.randomUUID().toLowerCase()
    this.lastRepository = repo
    if (repo) AsyncStorage.setItem(LAST_REPOSITORY_KEY, repo).catch(() => {})
    else AsyncStorage.removeItem(LAST_REPOSITORY_KEY).catch(() => {})
    this.upsert(
      makeThread({
        id: threadID,
        title: prompt.split("\n")[0].slice(0, 80) || "New agent",
        repoFullName: repo ?? "",
        status: "running",
        viewed: true,
        createdAt: new Date(),
        updatedAt: new Date(),
        ownerLogin: this.identity?.login,
      })
    )
    this.addPending(threadID, { id: messageID, text: prompt })
    this.service
      .startAgent({ threadID, messageID, prompt, repo, visibility, model })
      .catch((error: unknown) => {
        this.failPending(threadID, messageID)
        const thread = this.thread(threadID)
        if (thread) this.upsert({ ...thread, status: "error" })
        this.report(error)
      })
    return threadID
  }

  // Messages sent from this device that the thread has not shown yet

  pendingMessages(threadID: string | null): readonly PendingMessage[] {
    return (threadID && this.pending.get(threadID)) || NO_PENDING
  }

  addPending(threadID: string, message: Omit<PendingMessage, "failed">) {
    this.pending.set(threadID, [...this.pendingMessages(threadID), message])
    this.changed()
  }

  /** Forget the messages the thread now shows itself, or that failed to send and were taken back. */
  removePending(threadID: string, ids: ReadonlySet<string>) {
    const current = this.pendingMessages(threadID)
    const kept = current.filter((message) => !ids.has(message.id))
    if (kept.length === current.length) return
    if (kept.length) this.pending.set(threadID, kept)
    else this.pending.delete(threadID)
    this.changed()
  }

  private failPending(threadID: string, id: string) {
    this.pending.set(
      threadID,
      this.pendingMessages(threadID).map((message) =>
        message.id === id ? { ...message, failed: true } : message
      )
    )
    this.changed()
  }

  dismissError() {
    this.errorMessage = null
    this.changed()
  }

  report(error: unknown) {
    if (error instanceof APIError && error.isUnauthorized) {
      this.onUnauthorized?.()
      return
    }
    this.errorMessage = APIError.describe(error)
    this.changed()
  }
}
