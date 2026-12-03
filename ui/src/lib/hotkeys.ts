import { useIsHydrated } from "@/lib/hydration"

interface ParsedCombo {
  key: string
  mod: boolean
  meta: boolean
  ctrl: boolean
  alt: boolean
  shift: boolean
}

export type ShortcutPlatform = "mac" | "other"

export function shortcutPlatform(): ShortcutPlatform {
  if (typeof navigator === "undefined") return "other"
  return /mac|iphone|ipad|ipod/i.test(navigator.platform || navigator.userAgent)
    ? "mac"
    : "other"
}

function parseCombo(combo: string): ParsedCombo {
  const parsed: ParsedCombo = {
    key: "",
    mod: false,
    meta: false,
    ctrl: false,
    alt: false,
    shift: false,
  }
  for (const part of combo
    .toLowerCase()
    .split("+")
    .map((value) => value.trim())) {
    switch (part) {
      case "":
        break
      case "mod":
        parsed.mod = true
        break
      case "meta":
      case "cmd":
      case "command":
        parsed.meta = true
        break
      case "ctrl":
      case "control":
        parsed.ctrl = true
        break
      case "alt":
      case "option":
        parsed.alt = true
        break
      case "shift":
        parsed.shift = true
        break
      default:
        parsed.key = part
    }
  }
  return parsed
}

/**
 * Browser navigation the app must never take over, even where a page could
 * intercept it. Find (⌘F, ⌘G) is left to pages with their own, such as a
 * virtualized diff the browser's find can't see into.
 */
const BROWSER_SHORTCUTS = [
  "mod+l",
  "alt+d",
  "mod+t",
  "mod+w",
  "mod+r",
  "mod+shift+r",
  "mod+p",
  "mod+[",
  "mod+]",
]

function resolvedComboId(combo: ParsedCombo, platform: ShortcutPlatform) {
  return [
    (combo.meta || (combo.mod && platform === "mac")) && "meta",
    (combo.ctrl || (combo.mod && platform !== "mac")) && "ctrl",
    combo.alt && "alt",
    combo.shift && "shift",
    combo.key,
  ]
    .filter(Boolean)
    .join("+")
}

const PUNCTUATION_CODES: Record<string, string> = {
  Backquote: "`",
  Comma: ",",
  Period: ".",
  Slash: "/",
  Semicolon: ";",
  Quote: "'",
  BracketLeft: "[",
  BracketRight: "]",
  Backslash: "\\",
  Equal: "=",
  Minus: "-",
}
const DESKTOP_KEY =
  /^(?:[a-z0-9`,./;'[\]\\=?-]|f(?:[1-9]|1[0-9]|2[0-4])|enter|escape|space|tab|backspace|delete|arrow(?:up|down|left|right))$/

type DesktopKeyEvent = Pick<
  KeyboardEvent,
  "key" | "metaKey" | "ctrlKey" | "altKey" | "isComposing"
> &
  Partial<Pick<KeyboardEvent, "code" | "shiftKey" | "repeat">>

export class DesktopShortcutKey {
  static capture(event: DesktopKeyEvent): string | null {
    if (event.isComposing || event.repeat) return null
    let key = event.key === " " ? "space" : event.key.toLowerCase()
    if (event.code && (event.shiftKey || event.altKey)) {
      key =
        PUNCTUATION_CODES[event.code] ??
        (/^Key[A-Z]$/.test(event.code)
          ? event.code.slice(-1).toLowerCase()
          : /^Digit[0-9]$/.test(event.code)
            ? event.code.slice(-1)
            : key)
    }
    if (!DESKTOP_KEY.test(key)) return null
    const mac = shortcutPlatform() === "mac"
    if (event.metaKey && !mac) return null
    return [
      (mac ? event.metaKey : event.ctrlKey) && "mod",
      mac && event.ctrlKey && "ctrl",
      event.altKey && "alt",
      event.shiftKey && "shift",
      key,
    ]
      .filter(Boolean)
      .join("+")
  }

  static id(shortcut: string) {
    const normalized = shortcut === "?" ? "shift+/" : shortcut
    return resolvedComboId(parseCombo(normalized), shortcutPlatform())
  }

  static matches(event: DesktopKeyEvent, shortcut: string) {
    const captured = this.capture(event)
    return captured !== null && this.id(captured) === this.id(shortcut)
  }

  /** Like `matches`, but a held key keeps matching as it repeats. */
  static matchesHeld(event: DesktopKeyEvent, shortcut: string) {
    const { key, code, metaKey, ctrlKey, altKey, shiftKey, isComposing } = event
    return this.matches(
      { key, code, metaKey, ctrlKey, altKey, shiftKey, isComposing },
      shortcut
    )
  }

  static isBrowserReserved(shortcut: string) {
    return ["mod+l", "alt+d", "mod+shift+r", "mod+p", "f11"].some(
      (reserved) => this.id(reserved) === this.id(shortcut)
    )
  }

  static isBareEscape(event: DesktopKeyEvent) {
    return (
      event.key === "Escape" &&
      !event.metaKey &&
      !event.ctrlKey &&
      !event.altKey &&
      !event.shiftKey
    )
  }

  static isStandardEditing(shortcut: string) {
    const combo = parseCombo(shortcut)
    if (combo.key === "backspace" || combo.key === "delete") return true
    const mac = shortcutPlatform() === "mac"
    if (
      mac &&
      combo.ctrl &&
      !combo.mod &&
      !combo.alt &&
      /^[abdefhknoptuv]$/.test(combo.key)
    )
      return true
    if (!mac && (combo.mod || combo.ctrl) && !combo.alt && combo.key === "y")
      return true
    if (!combo.key.startsWith("arrow")) return false
    return mac
      ? Number(combo.mod) + Number(combo.ctrl) + Number(combo.alt) === 1
      : (combo.mod || combo.ctrl) && !combo.alt
  }

  static isModifier(key: string) {
    return ["Control", "Meta", "Alt", "AltGraph", "Shift"].includes(key)
  }

  static isFunctionKey(shortcut: string) {
    return /^f(?:[1-9]|1[0-9]|2[0-4])$/.test(parseCombo(shortcut).key)
  }

  static ariaLabel(shortcut: string) {
    const combo = parseCombo(shortcut)
    const mac = shortcutPlatform() === "mac"
    const arrow = /^arrow(up|down|left|right)$/.exec(combo.key)?.[1]
    const key = arrow
      ? `Arrow${arrow[0]?.toUpperCase()}${arrow.slice(1)}`
      : combo.key.length === 1 || DesktopShortcutKey.isFunctionKey(shortcut)
        ? combo.key.toUpperCase()
        : combo.key[0]?.toUpperCase() + combo.key.slice(1)
    return [
      (combo.meta || (combo.mod && mac)) && "Meta",
      (combo.ctrl || (combo.mod && !mac)) && "Control",
      combo.alt && "Alt",
      combo.shift && "Shift",
      key,
    ]
      .filter(Boolean)
      .join("+")
  }
}

export function eventMatchesShortcut(
  event: KeyboardEvent,
  shortcut: string,
  platform = shortcutPlatform()
): boolean {
  const combo = parseCombo(shortcut)
  const id = resolvedComboId(combo, platform)
  if (
    BROWSER_SHORTCUTS.some(
      (reserved) => resolvedComboId(parseCombo(reserved), platform) === id
    )
  )
    return false
  if (event.key.toLowerCase() !== combo.key) return false
  const expectMeta = combo.meta || (combo.mod && platform === "mac")
  const expectCtrl = combo.ctrl || (combo.mod && platform !== "mac")
  const bareQuestionMark =
    combo.key === "?" &&
    !combo.mod &&
    !combo.meta &&
    !combo.ctrl &&
    !combo.alt &&
    !combo.shift
  return (
    event.metaKey === expectMeta &&
    event.ctrlKey === expectCtrl &&
    event.altKey === combo.alt &&
    (event.shiftKey === combo.shift || bareQuestionMark)
  )
}

function shortcutKeyLabel(key: string): string {
  const labels: Record<string, string> = {
    escape: "Esc",
    enter: "Enter",
    space: "Space",
    tab: "Tab",
    backspace: "Backspace",
    delete: "Delete",
    arrowup: "↑",
    arrowdown: "↓",
    arrowleft: "←",
    arrowright: "→",
  }
  return (
    labels[key] ??
    (key.length === 1 || /^f\d+$/.test(key) ? key.toUpperCase() : key)
  )
}

export function formatShortcut(
  shortcut: string,
  platform = shortcutPlatform()
): string {
  const combo = parseCombo(shortcut)
  if (combo.key === "?" && combo.shift) return "?"

  if (platform === "mac") {
    const modifiers = [
      combo.mod || combo.meta ? "⌘" : "",
      combo.ctrl ? "⌃" : "",
      combo.alt ? "⌥" : "",
      combo.shift ? "⇧" : "",
    ].join("")
    return `${modifiers}${shortcutKeyLabel(combo.key)}`
  }

  const modifiers = [
    combo.mod || combo.ctrl ? "Ctrl" : "",
    combo.meta ? "Meta" : "",
    combo.alt ? "Alt" : "",
    combo.shift ? "Shift" : "",
  ].filter(Boolean)
  return [...modifiers, shortcutKeyLabel(combo.key)].join(" ")
}

export function useShortcutLabel(shortcut: string): string {
  const hydrated = useIsHydrated()
  return hydrated ? formatShortcut(shortcut) : formatShortcut(shortcut, "other")
}

function closestElement(target: EventTarget | null): Element | null {
  if (typeof Element === "undefined" || !(target instanceof Element))
    return null
  return target
}

export function isTypingContext(target: EventTarget | null): boolean {
  return Boolean(
    closestElement(target)?.closest(
      'input:not([type="range"]), textarea, select, iframe, [role="textbox"], [role="searchbox"], [contenteditable]:not([contenteditable="false"])'
    )
  )
}

export function isHotkeySuppressed(target: EventTarget | null): boolean {
  return Boolean(closestElement(target)?.closest('[data-hotkeys="ignore"]'))
}

/**
 * Whether a shortcut should stay active while the user is typing. Modifier
 * combos (e.g. Cmd/Ctrl+N) qualify; bare keys like `c` do not.
 */
export function isTypingSafeShortcut(shortcut: string): boolean {
  const combo = parseCombo(shortcut)
  return combo.mod || combo.meta || combo.ctrl || combo.alt
}
