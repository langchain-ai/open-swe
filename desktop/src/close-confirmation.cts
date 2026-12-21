import { readFileSync, renameSync, writeFileSync } from "node:fs";

export class CloseConfirmation {
  private pending = false;
  private confirmQuitValue = false;

  constructor(
    private readonly app: Pick<Electron.App, "quit">,
    private readonly dialog: Pick<
      typeof import("electron").dialog,
      "showMessageBox"
    >,
    private readonly appName: string,
    private readonly filename?: string,
  ) {
    if (!filename) return;
    try {
      this.confirmQuitValue =
        JSON.parse(readFileSync(filename, "utf8")) === true;
    } catch (error: unknown) {
      if (
        !(
          typeof error === "object" &&
          error !== null &&
          "code" in error &&
          error.code === "ENOENT"
        )
      ) {
        console.warn("Could not load confirm quit preference", error);
      }
    }
  }

  get confirmQuit(): boolean {
    return this.confirmQuitValue;
  }

  setConfirmQuit(enabled: unknown): void {
    if (typeof enabled !== "boolean")
      throw new Error("Invalid confirm quit preference");
    if (this.filename) {
      const temp = `${this.filename}.tmp`;
      writeFileSync(temp, JSON.stringify(enabled), { mode: 0o600 });
      renameSync(temp, this.filename);
    }
    this.confirmQuitValue = enabled;
  }

  async request(action: "quit" | "close", window: Electron.BaseWindow | null) {
    if (action === "quit" && !this.confirmQuitValue) {
      this.app.quit();
      return;
    }
    if (this.pending || (action === "close" && !window)) return;
    this.pending = true;
    try {
      const options: Electron.MessageBoxOptions = {
        type: "question",
        message:
          action === "quit" ? `Quit ${this.appName}?` : "Close this window?",
        detail:
          action === "quit"
            ? process.platform === "darwin"
              ? "Quitting stops Robin from asking to act on this Mac."
              : "Quitting stops Robin from asking to act on this computer."
            : "You can reopen the window from the Dock.",
        buttons: ["Cancel", action === "quit" ? "Quit" : "Close Window"],
        defaultId: 0,
        cancelId: 0,
      };
      const result =
        window && !window.isDestroyed()
          ? await this.dialog.showMessageBox(window, options)
          : await this.dialog.showMessageBox(options);
      if (result.response !== 1) return;
      if (action === "quit") this.app.quit();
      else if (window && !window.isDestroyed()) window.close();
    } finally {
      this.pending = false;
    }
  }
}
