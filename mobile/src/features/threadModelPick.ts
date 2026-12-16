import type { ModelChoice, ModelChoices } from "@/core/agentService"
import type { AgentStore } from "@/state/agentStore"
import { Observable } from "@/state/observable"

const picks = new WeakMap<AgentStore, Map<string, ThreadModelPick>>()

/**
 * The model menu in a thread's follow-up composer, as on the dashboard: it
 * shows the model the thread runs until the person picks another, and only
 * the next message they send carries the pick. A pick outlives the thread
 * screen, so it is still chosen, and still sent, after leaving and coming back.
 */
export class ThreadModelPick extends Observable {
  /** Picked and not sent yet: null for Auto, undefined when nothing was picked. */
  private picked: string | null | undefined = undefined

  private constructor(
    private readonly store: AgentStore,
    private readonly threadID: string
  ) {
    super()
    store.loadModelChoices()
  }

  static of(store: AgentStore, threadID: string): ThreadModelPick {
    let byThread = picks.get(store)
    if (!byThread) {
      byThread = new Map()
      picks.set(store, byThread)
    }
    let pick = byThread.get(threadID)
    if (!pick) {
      pick = new ThreadModelPick(store, threadID)
      byThread.set(threadID, pick)
    }
    return pick
  }

  /** What the menu offers, when the workspace lets people pick. */
  get choices(): ModelChoices | null {
    const choices = this.store.modelChoices
    return choices?.enabled ? choices : null
  }

  /** The model the menu shows as chosen: null for Auto. */
  get selected(): string | null {
    if (this.picked !== undefined) return this.picked
    const thread = this.store.thread(this.threadID)
    const model = thread?.modelSelection === "explicit" ? thread.model : null
    return this.choices?.models.some((option) => option.id === model)
      ? (model ?? null)
      : null
  }

  pick(id: string | null) {
    this.picked = id
    this.changed()
  }

  /**
   * Take the pick for a message being sent: null when nothing was picked, so
   * the thread keeps its model. `restore` hands it back if the send fails.
   */
  claim(): ModelChoice | null {
    const choices = this.choices
    if (this.picked === undefined || !choices) return null
    const id = this.picked
    this.picked = undefined
    this.changed()
    const model = choices.models.find((option) => option.id === id)
    // The menu keeps showing the pick until the thread's row reports it.
    const thread = this.store.thread(this.threadID)
    if (thread)
      this.store.upsert(
        model
          ? {
              ...thread,
              model: model.id,
              effort: model.defaultEffort,
              modelSelection: "explicit",
            }
          : { ...thread, modelSelection: "auto" }
      )
    return model ? { kind: "model", model } : { kind: "auto" }
  }

  /** Give back a claimed pick whose message was not sent, unless another was picked since. */
  restore(claimed: ModelChoice | null) {
    if (!claimed || this.picked !== undefined) return
    this.picked = claimed.kind === "model" ? claimed.model.id : null
    this.changed()
  }
}
