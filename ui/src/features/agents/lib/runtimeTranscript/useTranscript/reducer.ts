/**
 * The hook's state and the rules for changing it: a pure reducer over plain
 * data and plain-object actions.
 *
 * Every update replaces only what changed (the item, its turn and the `turns`
 * array), so unchanged turns and items keep their identity.
 *
 * Actions are named for what happened, as `nounVerbed` (`turnReceived`), not
 * for how state should change.
 */
import type { Delta, Item, Page, Turn } from "./types"
import type { TranscriptError } from "./requests"

/**
 * What the hook shows as its `status`. `loading` until the first page arrives,
 * then the stream's state, until the connection gives up for good. `error` is
 * set exactly when `status` is `"error"`, so checking `status` narrows it.
 */
export type TranscriptStatus =
  | { status: "loading" | "live" | "reconnecting"; error: undefined }
  | { status: "error"; error: TranscriptError }

export type State = TranscriptStatus & {
  /** The thread and server this state belongs to (see `threadKeyOf`). */
  threadKey: string
  /** Oldest first. */
  turns: Turn[]
  /**
   * Counts the first pages read, each of which replaces the list. A previous
   * page requested for an earlier list is dropped, even when its cursor
   * matches: the server's cursors name a turn, so a fresh page often repeats one.
   */
  generation: number
  /**
   * The page before the oldest turn held, or `null` when there's none or no
   * first page yet. Every field is about the current cursor: a new cursor or
   * a new list starts it afresh.
   */
  previousPage: {
    /** The `next_cursor` of the oldest page loaded: where the previous page starts. */
    cursor: string
    /** Whether a request for this cursor is in flight. */
    isLoading: boolean
    /** Why the last request for this cursor failed. */
    error: TranscriptError | undefined
  } | null
}

export type Action = { threadKey: string } &
  /** The hook moved to another thread or server. */
  (
    | { type: "threadChanged" }
    /** The first page, or a fresh one after a reset. It replaces the list. */
    | { type: "firstPageLoaded"; page: Page }
    | { type: "streamOpened" }
    /** The stream closed, and the hook will reconnect, rereading the page first if it must. */
    | { type: "streamClosed" }
    /** The connection gave up, on the first page or on the stream. */
    | { type: "connectionFailed"; error: TranscriptError }
    | { type: "turnReceived"; turn: Omit<Turn, "items"> }
    | { type: "itemReceived"; turnId: string; item: Item }
    | { type: "deltaReceived"; delta: Delta }
    | { type: "previousPageRequested"; request: PreviousPageRequest }
    | { type: "previousPageLoaded"; request: PreviousPageRequest; page: Page }
    | {
        type: "previousPageFailed"
        request: PreviousPageRequest
        error: TranscriptError
      }
    /** The cursor's turn left the branch (a 410). The reread that follows replaces the list. */
    | { type: "previousPageAbandoned"; request: PreviousPageRequest }
  )

/** A request for a previous page: the cursor it reads from and the list it's for. */
export interface PreviousPageRequest {
  cursor: string
  generation: number
}

/**
 * The request `previousPage.load` would send now, if there's a previous page.
 * Only this request changes `previousPage`; a request from a render before the
 * list or cursor changed, and its outcome, are ignored.
 */
export function currentRequest(state: State): PreviousPageRequest | null {
  return state.previousPage === null
    ? null
    : { cursor: state.previousPage.cursor, generation: state.generation }
}

/** What state is for: one thread on one server. */
export function threadKeyOf(apiUrl: string, threadId: string) {
  return `${apiUrl}#${threadId}`
}

export function initialState(threadKey: string): State {
  return {
    threadKey,
    turns: [],
    generation: 0,
    previousPage: null,
    status: "loading",
    error: undefined,
  }
}

export function reducer(state: State, action: Action): State {
  if (action.type === "threadChanged") return initialState(action.threadKey)
  // A late action from a thread or server the hook has left.
  if (action.threadKey !== state.threadKey) return state
  switch (action.type) {
    case "firstPageLoaded":
      return {
        ...state,
        turns: [...action.page.turns].reverse(),
        generation: state.generation + 1,
        previousPage: previousPageAt(action.page.next_cursor),
        status: "live",
        error: undefined,
      }
    case "streamOpened":
      return withStatus(state, "live")
    case "streamClosed":
      return withStatus(state, "reconnecting")
    case "connectionFailed":
      return { ...state, status: "error", error: action.error }
    case "turnReceived":
      return withTurns(state, upsertTurn(state.turns, action.turn))
    case "itemReceived":
      return withTurns(
        state,
        upsertItem(state.turns, action.turnId, action.item)
      )
    case "deltaReceived":
      return withTurns(state, applyDelta(state.turns, action.delta))
    case "previousPageRequested":
      if (
        !state.previousPage ||
        !isSameRequest(action.request, currentRequest(state))
      ) {
        return state
      }
      return {
        ...state,
        previousPage: {
          ...state.previousPage,
          isLoading: true,
          error: undefined,
        },
      }
    case "previousPageLoaded":
    case "previousPageFailed":
    case "previousPageAbandoned":
      return settlePreviousPage(state, action)
  }
}

/** The previous page that starts at `cursor`, with nothing requested yet. */
function previousPageAt(cursor: string | null): State["previousPage"] {
  return cursor === null ? null : { cursor, isLoading: false, error: undefined }
}

/**
 * Settle a previous-page request. Only a page requested for the current list
 * with its current cursor fits right before the oldest turn held; any other
 * is dropped. Turns already held keep their live copy.
 */
function settlePreviousPage(
  state: State,
  action: Extract<
    Action,
    {
      type:
        | "previousPageLoaded"
        | "previousPageFailed"
        | "previousPageAbandoned"
    }
  >
): State {
  if (
    !state.previousPage ||
    !isSameRequest(action.request, currentRequest(state))
  ) {
    return state
  }
  switch (action.type) {
    case "previousPageLoaded": {
      const held = new Set(state.turns.map((turn) => turn.id))
      const older = [...action.page.turns]
        .reverse()
        .filter((turn) => !held.has(turn.id))
      return {
        ...state,
        turns: [...older, ...state.turns],
        previousPage: previousPageAt(action.page.next_cursor),
      }
    }
    case "previousPageFailed":
      return {
        ...state,
        previousPage: {
          ...state.previousPage,
          isLoading: false,
          error: action.error,
        },
      }
    case "previousPageAbandoned":
      return {
        ...state,
        previousPage: { ...state.previousPage, isLoading: false },
      }
  }
}

function isSameRequest(
  a: PreviousPageRequest | null,
  b: PreviousPageRequest | null
) {
  return (
    a !== null &&
    b !== null &&
    a.cursor === b.cursor &&
    a.generation === b.generation
  )
}

function withStatus(state: State, status: "live" | "reconnecting"): State {
  return status === state.status
    ? state
    : { ...state, status, error: undefined }
}

function withTurns(state: State, turns: Turn[]) {
  return turns === state.turns ? state : { ...state, turns }
}

/**
 * Update a turn's fields and keep its items: turn events carry none. A new turn
 * goes at the newest end. A turn the stream marks `discarded` is removed with
 * its items instead, as `/transcript` never holds one, and one the hook doesn't
 * hold isn't added.
 */
function upsertTurn(turns: Turn[], record: Omit<Turn, "items">): Turn[] {
  const found = findTurn(turns, record.id)
  if (record.status === "discarded") {
    return found ? turns.filter((_, i) => i !== found.index) : turns
  }
  if (!found) return [...turns, { ...record, items: [] }]
  const { index, turn } = found
  return replaceAt(turns, index, { ...turn, ...record, items: turn.items })
}

/**
 * Replace an item by id, or add it at the end of its turn. An item the stream
 * marks `discarded` is removed instead, as `/transcript` never holds one, and
 * one the hook doesn't hold isn't added. An `incomplete` item stays until the
 * stream discards it, which it does at the run's end if the stored turn lacks
 * it (README.md, "Rules the hook chose").
 */
function upsertItem(turns: Turn[], turnId: string, item: Item): Turn[] {
  const found = findTurn(turns, turnId)
  if (!found) {
    if (item.status === "discarded") return turns
    // The server sends a re-sent or history turn's items just before its
    // record. Hold them in the turn now; the record fills in its fields.
    return [
      ...turns,
      { id: turnId, status: "running", run_ids: [], inputs: [], items: [item] },
    ]
  }
  const { index, turn } = found
  const at =
    item.id === null ? -1 : turn.items.findIndex((i) => i.id === item.id)
  if (item.status === "discarded") {
    if (at === -1) return turns
    return replaceAt(turns, index, {
      ...turn,
      items: turn.items.filter((_, i) => i !== at),
    })
  }
  const items =
    at === -1 ? [...turn.items, item] : replaceAt(turn.items, at, item)
  return replaceAt(turns, index, { ...turn, items })
}

/**
 * Place a text or reasoning delta at its offset, never appending: a delta can
 * repeat text an item event already brought. Args deltas are ignored; the
 * tool call's next item event brings its parsed `args`. A delta that doesn't
 * fit (no such item, or past the end of its text) is dropped here, and the
 * connection rereads the page.
 */
function applyDelta(turns: Turn[], delta: Delta): Turn[] {
  if (delta.part === "args") return turns
  const found = findTurn(turns, delta.turn_id)
  if (!found) return turns
  const { index, turn } = found
  const at = turn.items.findIndex((i) => i.id === delta.item_id)
  const item = turn.items[at]
  if (item?.type !== "message") return turns
  const block =
    item.content[delta.index] ??
    (delta.index === item.content.length
      ? { type: delta.part, text: "" }
      : undefined)
  if (!block || !("text" in block) || delta.offset > block.text.length)
    return turns
  const text = block.text.slice(0, delta.offset) + delta.text
  if (text === block.text) return turns
  const content = replaceAt(item.content, delta.index, { ...block, text })
  const items = replaceAt(turn.items, at, { ...item, content })
  return replaceAt(turns, index, { ...turn, items })
}

/** A turn and its index. Searches from the newest end, where events mostly land. */
function findTurn(turns: Turn[], id: string) {
  for (let index = turns.length - 1; index >= 0; index -= 1) {
    const turn = turns[index]
    if (turn?.id === id) return { index, turn }
  }
  return undefined
}

function replaceAt<T>(list: T[], index: number, value: T): T[] {
  const next = list.slice()
  next[index] = value
  return next
}
