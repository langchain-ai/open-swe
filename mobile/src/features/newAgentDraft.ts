import type {
  AgentVisibility,
  ModelChoice,
  ModelChoices,
} from "@/core/agentService"
import { APIError } from "@/core/apiClient"
import type { AgentStore } from "@/state/agentStore"
import { useAgentStore } from "@/state/appModel"
import { Observable, useObserve } from "@/state/observable"

/**
 * What a new thread starts with, besides its prompt: shared by the new thread
 * page and its repository picker.
 */
export class NewAgentDraft extends Observable {
  repo: string | null = null
  visibility: AgentVisibility = "private"
  /**
   * The model the person picked in the menu: null for Auto. Undefined until
   * they pick, which runs the person's default model, as the dashboard does.
   */
  pickedModel: string | null | undefined = undefined
  repositories: string[] | null = null
  repositoriesError: string | null = null
  /** Set once the person picks a visibility, so the saved default arriving later leaves it alone. */
  private visibilityChosen = false

  constructor(private readonly store: AgentStore) {
    super()
    this.repo = store.lastRepository
    this.load()
  }

  private async load() {
    const preferred = this.store.service.defaultVisibility()
    this.store.loadModelChoices()
    try {
      const list = await this.store.service.repositories()
      this.repositories = list
      if (this.repo && !list.includes(this.repo)) this.repo = null
    } catch (error) {
      this.repositories = []
      this.repositoriesError = APIError.describe(error)
    }
    const visibility = await preferred
    if (!this.visibilityChosen) this.visibility = visibility
    this.changed()
  }

  set(patch: Partial<Pick<NewAgentDraft, "repo" | "visibility">>) {
    Object.assign(this, patch)
    if (patch.visibility !== undefined) this.visibilityChosen = true
    this.changed()
  }

  /** What the model menu offers, when the workspace lets people pick. */
  get modelChoices(): ModelChoices | null {
    const choices = this.store.modelChoices
    return choices?.enabled ? choices : null
  }

  /** The model the menu shows as chosen: null for Auto. */
  get selectedModel(): string | null {
    if (this.pickedModel !== undefined) return this.pickedModel
    return this.modelChoices?.preferred ?? null
  }

  pickModel(id: string | null) {
    this.pickedModel = id
    this.changed()
  }

  get model(): ModelChoice {
    const choices = this.modelChoices
    if (!choices) return { kind: "auto" }
    if (this.pickedModel === undefined) return { kind: "personal" }
    const model = choices.models.find(
      (candidate) => candidate.id === this.pickedModel
    )
    return model ? { kind: "model", model } : { kind: "auto" }
  }

  /** Start the agent with `prompt`; returns its thread id at once. */
  start(prompt: string): string {
    return this.store.startAgent(
      prompt.trim(),
      this.repo,
      this.visibility,
      this.model
    )
  }
}

const drafts = new WeakMap<AgentStore, NewAgentDraft>()

/** The signed-in person's new thread choices, kept for the next one, as the dashboard keeps them. */
export function newAgentDraft(store: AgentStore): NewAgentDraft {
  let draft = drafts.get(store)
  if (!draft) {
    draft = new NewAgentDraft(store)
    drafts.set(store, draft)
  }
  return draft
}

export function useNewAgentDraft(): NewAgentDraft {
  return useObserve(newAgentDraft(useAgentStore()))
}
