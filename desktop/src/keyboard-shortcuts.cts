import { readFileSync, renameSync, writeFileSync } from "node:fs";

const { MenuCommands } = require("./commands.cjs");

type Shortcut = { id: string; label: string; shortcuts: string[] };
type Change =
  | { ok: true; bindings: Record<string, string> }
  | { ok: false; error: string };

const NATIVE_SHORTCUTS: Shortcut[] = [
  { id: "quit", label: "Quit Robin", shortcuts: ["mod+q"] },
  { id: "reload", label: "Reload", shortcuts: ["mod+r"] },
  {
    id: "developer-tools",
    label: "Toggle Developer Tools",
    shortcuts: [process.platform === "darwin" ? "mod+alt+i" : "mod+shift+i"],
  },
  { id: "reset-zoom", label: "Actual Size", shortcuts: ["mod+0"] },
  { id: "zoom-in", label: "Zoom In", shortcuts: ["mod+=", "mod+shift+="] },
  { id: "zoom-out", label: "Zoom Out", shortcuts: ["mod+-"] },
  {
    id: "fullscreen",
    label: "Toggle Full Screen",
    shortcuts: [process.platform === "darwin" ? "mod+ctrl+f" : "f11"],
  },
  { id: "close-tab", label: "Close Tab", shortcuts: ["mod+w"] },
].map(({ id, ...rest }) => ({ id: `native:${id}`, ...rest }));

const TAB_SHORTCUTS: Shortcut[] = [
  { id: "new-tab", label: "New Tab", shortcuts: ["mod+t"] },
  {
    id: "close-other-tabs",
    label: "Close Other Tabs",
    shortcuts: ["mod+alt+w"],
  },
  {
    id: "next-tab",
    label: "Show Next Tab",
    shortcuts: ["mod+alt+arrowright", "ctrl+tab"],
  },
  {
    id: "previous-tab",
    label: "Show Previous Tab",
    shortcuts: ["mod+alt+arrowleft", "ctrl+shift+tab"],
  },
  ...Array.from({ length: 9 }, (_, index) => ({
    id: `tab-${index + 1}`,
    label: index === 8 ? "Show Last Tab" : `Show Tab ${index + 1}`,
    shortcuts: [`mod+${index + 1}`],
  })),
].map(({ id, ...rest }) => ({ id: `native:${id}`, ...rest }));

const BUILTIN_SHORTCUTS = [
  "mod+z",
  "mod+shift+z",
  "mod+x",
  "mod+c",
  "mod+v",
  "mod+a",
  "mod+h",
  "mod+alt+h",
  "mod+m",
  "mod+l",
  "alt+d",
  "mod+shift+r",
  "mod+p",
];

const DASHBOARD_SHORTCUT_IDS = new Set([
  "new-thread",
  "search-commands",
  "open-settings",
  "show-keyboard-shortcuts",
  "previous-thread",
  "next-thread",
  "toggle-sidebar",
  "copy-thread-reference",
  "pin-thread",
  "archive-thread",
  "composer-send",
  "composer-new-line",
  "open-model-picker",
  "composer-stop-run",
  "composer-previous-prompt",
  "composer-next-prompt",
  "conversation-find",
  "toggle-work-panel",
  "toggle-changes",
  "toggle-terminal",
  "review-next-file",
  "review-previous-file",
  "review-next-note",
  "review-previous-note",
  "review-toggle-viewed",
  "review-collapse-file",
  "review-wrap",
  "review-focus-chat",
  "review-submit",
  "review-toggle-navigator",
  "review-diff-style",
  "review-find",
  "review-find-next",
  "review-find-previous",
  "review-top",
  "review-ask-selection",
  "connections-search",
  "composer-alternate-send",
  "review-ask-lines",
  "review-add-line-comment",
  "submit-comment",
  "history-back",
  "history-forward",
  "open-threads",
  "open-skills",
  "open-automations",
  "open-reviews",
  "toggle-theme",
  "panel-open-files",
  "panel-open-browser",
  "panel-open-app",
]);

const COMPOSER_INPUT_SHORTCUTS = new Set([
  "composer-send",
  "composer-new-line",
  "composer-alternate-send",
]);
const COMMENT_INPUT_SHORTCUTS = new Set([
  "review-ask-lines",
  "review-add-line-comment",
  "submit-comment",
]);
const FIND_SHORTCUTS = new Set([
  "conversation-find",
  "review-find",
  "review-find-next",
  "review-find-previous",
]);

class KeyboardShortcuts {
  private bindings = new Map<string, string>();

  private readonly native: Shortcut[];
  private inactiveBindings = new Map<string, string>();

  constructor(
    private readonly filename: string,
    tabsEnabled = false,
  ) {
    this.native = tabsEnabled
      ? [...NATIVE_SHORTCUTS, ...TAB_SHORTCUTS]
      : NATIVE_SHORTCUTS.map((entry) =>
          entry.id === "native:close-tab"
            ? { ...entry, label: "Close Window" }
            : entry,
        );

    try {
      const stored: unknown = JSON.parse(readFileSync(filename, "utf8"));
      if (!stored || typeof stored !== "object" || Array.isArray(stored))
        return;
      const candidates = new Map<string, string>();
      for (const [id, value] of Object.entries(stored)) {
        if (
          !tabsEnabled &&
          typeof value === "string" &&
          TAB_SHORTCUTS.some((entry) => entry.id === id)
        ) {
          this.inactiveBindings.set(id, value);
          continue;
        }
        const shortcut = this.parse(id, value);
        if (shortcut) candidates.set(id, shortcut);
      }
      for (const [id, shortcut] of candidates) {
        if (!this.conflicts(id, shortcut, candidates))
          this.bindings.set(id, shortcut);
        else this.inactiveBindings.set(id, shortcut);
      }
    } catch (error) {
      if (error.code !== "ENOENT")
        console.warn("Could not load keyboard shortcuts", error);
    }
  }

  snapshot() {
    return {
      bindings: Object.fromEntries(this.bindings),
      native: this.native,
    };
  }

  static normalize(value: unknown): string | null {
    if (typeof value !== "string" || value.length > 40) return null;
    const parts = value.toLowerCase().split("+");
    const key = parts.pop();
    const modifiers = ["mod", "ctrl", "alt", "shift"];
    if (
      new Set(parts).size !== parts.length ||
      parts.some((part) => !modifiers.includes(part))
    )
      return null;
    if (
      !/^(?:[a-z0-9`,./;'[\]\\=?-]|f(?:[1-9]|1[0-9]|2[0-4])|enter|escape|space|tab|backspace|delete|arrow(?:up|down|left|right))$/.test(
        key,
      )
    )
      return null;
    return [
      ...modifiers.filter((modifier) => parts.includes(modifier)),
      key,
    ].join("+");
  }

  private static physicalKey(shortcut: string) {
    return process.platform === "darwin"
      ? shortcut
      : shortcut.replace(/^mod\+/, "ctrl+");
  }

  private static overlaps(a: string, b: string) {
    return !(
      (COMPOSER_INPUT_SHORTCUTS.has(a) && COMMENT_INPUT_SHORTCUTS.has(b)) ||
      (COMMENT_INPUT_SHORTCUTS.has(a) && COMPOSER_INPUT_SHORTCUTS.has(b)) ||
      (a === "connections-search" && FIND_SHORTCUTS.has(b)) ||
      (b === "connections-search" && FIND_SHORTCUTS.has(a))
    );
  }

  private static isStandardEditing(shortcut: string) {
    const parts = shortcut.split("+");
    const key = parts.pop();
    if (key === "backspace" || key === "delete") return true;
    const mod = parts.includes("mod");
    const ctrl = parts.includes("ctrl");
    const alt = parts.includes("alt");
    const mac = process.platform === "darwin";
    if (mac && ctrl && !mod && !alt && /^[abdefhknoptuv]$/.test(key))
      return true;
    if (!mac && (mod || ctrl) && !alt && key === "y") return true;
    if (!key.startsWith("arrow")) return false;
    return mac
      ? Number(mod) + Number(ctrl) + Number(alt) === 1
      : (mod || ctrl) && !alt;
  }

  private parse(id: string, value: unknown): string | null {
    const native = this.native.some((entry) => entry.id === id);
    if (!native && !DASHBOARD_SHORTCUT_IDS.has(id)) return null;
    const shortcut = KeyboardShortcuts.normalize(value);
    if (
      !shortcut ||
      KeyboardShortcuts.isStandardEditing(shortcut) ||
      ((FIND_SHORTCUTS.has(id) ||
        COMMENT_INPUT_SHORTCUTS.has(id) ||
        id === "connections-search") &&
        !/^(?:(?:mod|ctrl|alt)\+|(?:shift\+)?f(?:[1-9]|1[0-9]|2[0-4])$)/.test(
          shortcut,
        )) ||
      (process.platform !== "darwin" && shortcut.startsWith("mod+ctrl+")) ||
      (native && !MenuCommands.accelerator(shortcut, true))
    )
      return null;
    const key = KeyboardShortcuts.physicalKey(shortcut);
    return BUILTIN_SHORTCUTS.some(
      (builtin) => KeyboardShortcuts.physicalKey(builtin) === key,
    )
      ? null
      : shortcut;
  }

  private conflicts(
    id: string,
    shortcut: string,
    bindings: ReadonlyMap<string, string>,
  ): boolean {
    const key = KeyboardShortcuts.physicalKey(shortcut);
    for (const entry of this.native) {
      if (entry.id === id) continue;
      const override = bindings.get(entry.id);
      if (
        (override ? [override] : entry.shortcuts).some(
          (other) => KeyboardShortcuts.physicalKey(other) === key,
        )
      )
        return true;
    }
    return [...bindings].some(
      ([otherId, other]) =>
        id !== otherId &&
        KeyboardShortcuts.overlaps(id, otherId) &&
        KeyboardShortcuts.physicalKey(other) === key,
    );
  }

  set(id: unknown, value: unknown): Change {
    const invalid = {
      ok: false,
      error: "This shortcut is invalid or already in use.",
    } as const;
    if (typeof id !== "string") return invalid;
    const next = new Map(this.bindings);
    const inactive = new Map(this.inactiveBindings);
    const wasInactive = inactive.delete(id);
    if (value === null) {
      const defaults = this.native.find((entry) => entry.id === id)?.shortcuts;
      if (
        defaults &&
        [...next].some(
          ([other, shortcut]) =>
            other !== id &&
            defaults.some(
              (defaultShortcut) =>
                KeyboardShortcuts.physicalKey(defaultShortcut) ===
                KeyboardShortcuts.physicalKey(shortcut),
            ),
        )
      )
        return invalid;
      if (!next.delete(id) && !wasInactive)
        return { ok: true, bindings: Object.fromEntries(next) };
    } else {
      const shortcut = this.parse(id, value);
      if (!shortcut || this.conflicts(id, shortcut, next)) return invalid;
      next.set(id, shortcut);
      const key = KeyboardShortcuts.physicalKey(shortcut);
      for (const [other, saved] of inactive) {
        const normalized = KeyboardShortcuts.normalize(saved);
        if (
          normalized &&
          KeyboardShortcuts.overlaps(id, other) &&
          KeyboardShortcuts.physicalKey(normalized) === key
        )
          inactive.delete(other);
      }
    }
    const temp = `${this.filename}.tmp`;
    try {
      writeFileSync(
        temp,
        JSON.stringify(Object.fromEntries([...inactive, ...next])),
        {
          mode: 0o600,
        },
      );
      renameSync(temp, this.filename);
    } catch (error) {
      console.warn("Could not save keyboard shortcuts", error);
      return {
        ok: false,
        error: "Could not save keyboard shortcuts on this device.",
      };
    }
    this.bindings = next;
    this.inactiveBindings = inactive;
    return { ok: true, bindings: Object.fromEntries(next) };
  }

  accelerators(name: string): string[] {
    const id = `native:${name}`;
    const entry = this.native.find((item) => item.id === id);
    return entry
      ? this.effective(entry).flatMap(
          (shortcut) => MenuCommands.accelerator(shortcut, true) ?? [],
        )
      : [];
  }

  private effective(entry: Shortcut): string[] {
    const override = this.bindings.get(entry.id);
    return override ? [override] : entry.shortcuts;
  }

  role(
    id: string,
    role: Electron.MenuItemConstructorOptions["role"],
  ): Electron.MenuItemConstructorOptions {
    const accelerator = MenuCommands.accelerator(
      this.bindings.get(`native:${id}`),
      true,
    );
    return accelerator ? { role, accelerator } : { role };
  }

  isNativeAccelerator(accelerator: string): boolean {
    const equivalent = (shortcut: string) =>
      MenuCommands.accelerator(
        KeyboardShortcuts.physicalKey(shortcut),
        true,
      ) ===
      (process.platform === "darwin"
        ? accelerator
        : accelerator.replace(/^CmdOrCtrl\+/, "Ctrl+"));
    return (
      BUILTIN_SHORTCUTS.some(equivalent) ||
      this.native.some((entry) => this.effective(entry).some(equivalent))
    );
  }
}

module.exports = { KeyboardShortcuts };
