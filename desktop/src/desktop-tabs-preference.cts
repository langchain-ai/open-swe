const { readFileSync, renameSync, writeFileSync } = require("node:fs");

class DesktopTabsPreference {
  readonly enabled: boolean;
  private value = false;

  constructor(private readonly filename: string) {
    try {
      this.value = JSON.parse(readFileSync(filename, "utf8")) === true;
    } catch (error) {
      if (error.code !== "ENOENT")
        console.warn("Could not load desktop tabs preference", error);
    }
    this.enabled = this.value;
  }

  get saved() {
    return this.value;
  }

  set(enabled: unknown) {
    if (typeof enabled !== "boolean")
      throw new Error("Invalid tabs preference");
    const temp = `${this.filename}.tmp`;
    writeFileSync(temp, JSON.stringify(enabled), { mode: 0o600 });
    renameSync(temp, this.filename);
    this.value = enabled;
  }
}

module.exports = { DesktopTabsPreference };
