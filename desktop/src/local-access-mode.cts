const { readFileSync, renameSync, writeFileSync } = require("node:fs");

type LocalAccessMode = "ask" | "auto" | "full";

const MODE_RANK: Record<LocalAccessMode, number> = {
  ask: 0,
  auto: 1,
  full: 2,
};

const WIDEN_PROMPT: Record<
  Exclude<LocalAccessMode, "ask">,
  {
    type: "question" | "warning";
    title: string;
    detail: string;
    confirm: string;
  }
> = {
  auto: {
    type: "question",
    title: "Approve for me",
    detail:
      "Robin will automatically approve routine writes, file transfers, and commands cleared by its reviewer. Reads and folder listings outside a thread grant, sensitive files, and flagged actions still ask for approval.",
    confirm: "Enable Approve for me",
  },
  full: {
    type: "warning",
    title: "Full access",
    detail:
      "Robin will be able to read, write, copy files, and run commands anywhere on your computer without asking for approval, including sensitive files and credentials. You can switch back at any time from the composer.",
    confirm: "Enable Full access",
  },
};

class LocalAccessModePreference {
  private value: LocalAccessMode = "ask";
  private confirming = false;

  constructor(private readonly filename: string) {
    try {
      const parsed: unknown = JSON.parse(readFileSync(filename, "utf8"));
      if (
        typeof parsed === "object" &&
        parsed !== null &&
        !("enabled" in parsed && parsed.enabled === false) &&
        "mode" in parsed &&
        LocalAccessModePreference.isMode(parsed.mode)
      ) {
        this.value = parsed.mode;
      }
    } catch (error) {
      if (error.code !== "ENOENT")
        console.warn("Could not load local access mode preference", error);
    }
  }

  static isMode(value: unknown): value is LocalAccessMode {
    return value === "ask" || value === "auto" || value === "full";
  }

  static isWidening(from: LocalAccessMode, to: LocalAccessMode): boolean {
    return MODE_RANK[to] > MODE_RANK[from];
  }

  get current(): LocalAccessMode {
    return this.value;
  }

  private persist(mode: LocalAccessMode): void {
    const temp = `${this.filename}.tmp`;
    writeFileSync(temp, JSON.stringify({ mode }), { mode: 0o600 });
    renameSync(temp, this.filename);
    this.value = mode;
  }

  set(mode: unknown): void {
    if (!LocalAccessModePreference.isMode(mode))
      throw new Error("Invalid local access mode");
    this.persist(mode);
  }

  /**
   * Changes the mode, requiring a native OS dialog confirmation before widening
   * local permissions so the downloaded dashboard cannot elevate access silently.
   */
  async choose(
    next: unknown,
    window: Electron.BaseWindow | null,
    dialog: Pick<typeof import("electron").dialog, "showMessageBox">,
    appName: string,
  ): Promise<LocalAccessMode> {
    if (!LocalAccessModePreference.isMode(next))
      throw new Error("Invalid local access mode");
    if (next === this.value) return this.value;
    if (
      LocalAccessModePreference.isWidening(this.value, next) &&
      next !== "ask"
    ) {
      if (this.confirming) return this.value;
      this.confirming = true;
      try {
        const copy = WIDEN_PROMPT[next];
        const options: Electron.MessageBoxOptions = {
          type: copy.type,
          message: `Enable ${copy.title} for ${appName}?`,
          detail: copy.detail,
          buttons: ["Cancel", copy.confirm],
          defaultId: 0,
          cancelId: 0,
        };
        const result =
          window && !window.isDestroyed()
            ? await dialog.showMessageBox(window, options)
            : await dialog.showMessageBox(options);
        if (result.response !== 1) return this.value;
      } finally {
        this.confirming = false;
      }
    }
    this.set(next);
    return this.value;
  }
}

module.exports = { LocalAccessModePreference };
